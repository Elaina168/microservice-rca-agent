"""处置台账和审计。会话锁串行化同一次诊断的审批与恢复。"""
from contextlib import contextmanager

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row


class RemediationStore:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def setup(self) -> None:
        # Checkpointer 的迁移与业务建表同样可能被多个服务实例同时触发。
        with self.locked("remediation:schema") as conn:
            PostgresSaver(conn).setup()
            conn.execute("""
                CREATE TABLE IF NOT EXISTS action_ledger (
                    remediation_id text NOT NULL,
                    plan_version integer NOT NULL,
                    plan_sha256 text NOT NULL,
                    action_fingerprint text NOT NULL UNIQUE,
                    status text NOT NULL CHECK (
                        status IN ('claimed', 'succeeded', 'failed', 'unknown_needs_reconcile')
                    ),
                    detail text NOT NULL,
                    claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    PRIMARY KEY (remediation_id, plan_version)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS remediation_audit (
                    audit_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    remediation_id text NOT NULL,
                    event text NOT NULL,
                    detail text NOT NULL,
                    at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    UNIQUE (remediation_id, event)
                )
            """)

    @contextmanager
    def locked(self, key: str):
        # 认领事务提交后仍持有会话锁。进程退出时 PostgreSQL 释放锁，读取方才可对账。
        with psycopg.connect(
            self.dsn, autocommit=True, row_factory=dict_row, prepare_threshold=0, connect_timeout=5,
        ) as conn:
            conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (key,))
            yield conn

    @staticmethod
    def ledger(conn, remediation_id: str, version: int) -> dict | None:
        row = conn.execute(
            "SELECT * FROM action_ledger WHERE remediation_id = %s AND plan_version = %s",
            (remediation_id, version),
        ).fetchone()
        if row:
            for field in ("claimed_at", "updated_at"):
                row[field] = row[field].isoformat()
        return row

    @staticmethod
    def record(conn, remediation_id: str, event: str, detail: str) -> None:
        conn.execute(
            """INSERT INTO remediation_audit (remediation_id, event, detail)
               VALUES (%s, %s, %s) ON CONFLICT (remediation_id, event) DO NOTHING""",
            (remediation_id, event, detail),
        )

    def claim(self, conn, plan: dict, fingerprint: str) -> bool:
        with conn.transaction():
            row = conn.execute(
                """INSERT INTO action_ledger
                   (remediation_id, plan_version, plan_sha256, action_fingerprint, status, detail)
                   VALUES (%s, %s, %s, %s, 'claimed', %s) ON CONFLICT DO NOTHING RETURNING status""",
                (plan["remediation_id"], plan["plan_version"], plan["plan_sha256"],
                 fingerprint, "已认领获批方案，等待 Dry-Run 结果。"),
            ).fetchone()
            if row:
                self.record(conn, plan["remediation_id"], "claimed", f"已认领 Dry-Run {fingerprint}")
        return row is not None

    def finish(self, conn, plan: dict, status: str, detail: str) -> None:
        with conn.transaction():
            row = conn.execute(
                """UPDATE action_ledger SET status = %s, detail = %s, updated_at = clock_timestamp()
                   WHERE remediation_id = %s AND plan_version = %s AND status = 'claimed' RETURNING status""",
                (status, detail, plan["remediation_id"], plan["plan_version"]),
            ).fetchone()
            if row:
                self.record(conn, plan["remediation_id"], status, detail)

    @staticmethod
    def audit(conn, remediation_id: str) -> list[dict]:
        rows = conn.execute(
            "SELECT event, detail, at FROM remediation_audit WHERE remediation_id = %s ORDER BY audit_id",
            (remediation_id,),
        ).fetchall()
        return [dict(row, at=row["at"].isoformat()) for row in rows]
