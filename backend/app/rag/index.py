"""PostgreSQL 全文索引与 pgvector 余弦检索。"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
from typing import Any

import httpx
import jieba
import psycopg
from psycopg.rows import dict_row

EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
EMBEDDING_DIM = 512
EMBEDDING_REVISION = "7999e1d3359715c523056ef9478215996d62a620"
EMBEDDING_CHECKPOINT_SHA256 = "354763b9b1357bc9c44f62c6be2276321081ed2567773608c0d0785b61d5a026"
REPLAY_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："
REPLAY_QUERY = "微服务延迟根因机制不明确，调用链和资源证据有限，如何只读核查下游依赖、操作延迟、状态码与指标，并判断是否需要审批处置？"
_DATA = Path(__file__).resolve().parents[1] / "runbooks"
_TOKEN = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+", re.IGNORECASE)
_TEXT_FIELDS = "chunk_id, doc_id, doc_title, section_title, text, fault_types, action_type, risk_level"

_SCHEMA = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS rca_runbook_embedding_meta (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    embedding_model text NOT NULL,
    embedding_dim integer NOT NULL,
    embedding_revision text NOT NULL,
    checkpoint_sha256 text NOT NULL,
    corpus_sha256 text NOT NULL
);
CREATE TABLE IF NOT EXISTS rca_runbook_chunks (
    chunk_id text PRIMARY KEY,
    doc_id text NOT NULL,
    doc_title text NOT NULL,
    section_title text NOT NULL,
    text text NOT NULL,
    fault_types text[] NOT NULL,
    action_type text NOT NULL CHECK (action_type IN ('measure', 'restart', 'rollback', 'rate_limit')),
    risk_level text NOT NULL CHECK (risk_level IN ('low', 'high')),
    search_tokens text NOT NULL,
    search_vector tsvector GENERATED ALWAYS AS (to_tsvector('simple', search_tokens)) STORED,
    embedding vector(512) NOT NULL
);
CREATE INDEX IF NOT EXISTS rca_runbook_search_gin ON rca_runbook_chunks USING gin (search_vector);
"""

_SEARCH = """
WITH p AS (
    SELECT CASE WHEN %(terms)s = '' THEN ''::tsquery ELSE to_tsquery('simple', %(terms)s) END AS terms,
           %(embedding)s::vector AS embedding
),
lexical_top AS (
    SELECT c.chunk_id, ts_rank_cd(c.search_vector, p.terms) AS score
    FROM rca_runbook_chunks c CROSS JOIN p
    WHERE %(use_lexical)s
      AND (%(fault)s::text IS NULL OR %(fault)s = ANY(c.fault_types))
      AND %(terms)s <> ''
      AND c.search_vector @@ p.terms
    ORDER BY score DESC, c.chunk_id
    LIMIT %(pool)s
),
vector_top AS (
    SELECT c.chunk_id, c.embedding <=> p.embedding AS distance
    FROM rca_runbook_chunks c CROSS JOIN p
    WHERE %(use_vector)s
      AND p.embedding IS NOT NULL
      AND (%(fault)s::text IS NULL OR %(fault)s = ANY(c.fault_types))
    ORDER BY distance, c.chunk_id
    LIMIT %(pool)s
),
lexical AS (
    SELECT *, row_number() OVER (ORDER BY score DESC, chunk_id) AS position FROM lexical_top
),
semantic AS (
    SELECT *, row_number() OVER (ORDER BY distance, chunk_id) AS position FROM vector_top
),
rrf AS (
    SELECT chunk_id, lexical.score AS lexical_score, 1.0 - semantic.distance AS vector_score,
           (coalesce(1.0 / (60 + lexical.position), 0)
              + coalesce(1.0 / (60 + semantic.position), 0))::double precision AS rrf_score
    FROM lexical FULL JOIN semantic USING (chunk_id)
)
SELECT c.chunk_id, c.doc_id, c.doc_title, c.section_title, c.text, c.fault_types, c.action_type, c.risk_level,
       rrf.lexical_score, rrf.vector_score, rrf.rrf_score
FROM rrf JOIN rca_runbook_chunks c USING (chunk_id)
ORDER BY rrf.rrf_score DESC, c.chunk_id
LIMIT %(limit)s
"""


def _tokens(text: str) -> list[str]:
    # 检索模式分词将长词与短词一并纳入 PostgreSQL 词法通路。
    return [
        token
        for part in jieba.cut_for_search(text.lower())
        for token in _TOKEN.findall(part)
        if len(token) >= 2
    ]


def _vector(values: list[float]) -> str:
    if len(values) != EMBEDDING_DIM or not all(
        type(value) in (int, float) and math.isfinite(value) for value in values
    ) or not any(values):
        raise ValueError(f"Runbook 向量必须包含 {EMBEDDING_DIM} 个有限数值且非零")
    return json.dumps(values, separators=(",", ":"), allow_nan=False)


def _corpus_sha(documents: list[dict[str, Any]]) -> str:
    canonical = json.dumps(documents, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class RunbookIndex:
    """只读查询使用已安装的索引，首次 setup 原子地建表并导入固定语料。"""

    def __init__(self, dsn: str, *, reranker: Any = None) -> None:
        self.dsn = dsn
        self._replay_vector: str | None = None
        self._embedding_base = os.environ.get("RCA_EMBEDDING_API_BASE", "").rstrip("/")
        self._embedding_key = os.environ.get("RCA_EMBEDDING_API_KEY")
        self._rerank_base = os.environ.get("RCA_RERANK_API_BASE", "").rstrip("/")
        self._rerank_key = os.environ.get("RCA_RERANK_API_KEY")
        self._rerank_model = os.environ.get("RCA_RERANK_MODEL", "BAAI/bge-reranker-base")
        self._reranker = reranker

    def setup(self) -> None:
        documents = json.loads((_DATA / "corpus.json").read_text(encoding="utf-8"))
        seed = json.loads((_DATA / "embeddings.json").read_text(encoding="utf-8"))
        checksum = _corpus_sha(documents)
        expected = (EMBEDDING_MODEL, EMBEDDING_DIM, EMBEDDING_REVISION)
        if (
            (seed["model"], seed["dimensions"], seed["revision"]) != expected
            or seed["corpus_sha256"] != checksum
            or seed["checkpoint_sha256"] != EMBEDDING_CHECKPOINT_SHA256
        ):
            raise RuntimeError("Runbook 语料与向量不匹配，请重建 Runbook 索引")
        checkpoint_sha = seed["checkpoint_sha256"]
        if seed["replay"]["query"] != REPLAY_QUERY or seed["replay"]["case_id"] != "re2-tt-0009":
            raise RuntimeError("Runbook 演示查询必须与已预计算的案例和文本一致")
        demo_vector = _vector(seed["replay"]["vector"])
        chunks = [(doc, chunk) for doc in documents for chunk in doc["chunks"]]
        chunk_ids = [chunk["chunk_id"] for _, chunk in chunks]
        if len(set(chunk_ids)) != len(chunk_ids) or set(chunk_ids) != set(seed["vectors"]):
            raise RuntimeError("Runbook 条款编号与向量索引不匹配")

        with psycopg.connect(self.dsn) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext('rca-runbook-index-v1'))")
            cursor.execute(_SCHEMA)
            actual_type = cursor.execute("""
                SELECT format_type(atttypid, atttypmod)
                FROM pg_attribute
                WHERE attrelid = 'rca_runbook_chunks'::regclass AND attname = 'embedding' AND NOT attisdropped
                """).fetchone()[0]
            if actual_type != f"vector({EMBEDDING_DIM})":
                raise RuntimeError("Runbook 数据库向量列维度不匹配，请重建 Runbook 索引")
            stored = cursor.execute("""
                SELECT embedding_model, embedding_dim, embedding_revision, checkpoint_sha256, corpus_sha256
                FROM rca_runbook_embedding_meta
                WHERE singleton
                """).fetchone()
            if stored and stored[:4] != (*expected, checkpoint_sha):
                raise RuntimeError("Runbook 数据库已使用其他向量模型、版本或维度，请重建 Runbook 索引")
            if not stored or stored[4] != checksum:
                cursor.executemany("""
                    INSERT INTO rca_runbook_chunks (
                        chunk_id, doc_id, doc_title, section_title, text, fault_types, action_type,
                        risk_level, search_tokens, embedding
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::vector)
                    ON CONFLICT (chunk_id) DO UPDATE SET
                        doc_id = EXCLUDED.doc_id, doc_title = EXCLUDED.doc_title, section_title = EXCLUDED.section_title,
                        text = EXCLUDED.text, fault_types = EXCLUDED.fault_types, action_type = EXCLUDED.action_type,
                        risk_level = EXCLUDED.risk_level, search_tokens = EXCLUDED.search_tokens,
                        embedding = EXCLUDED.embedding
                    """, [
                        (
                            chunk["chunk_id"], doc["doc_id"], doc["title"], chunk["section_title"], chunk["text"],
                            chunk["fault_types"], chunk["action_type"], chunk["risk_level"],
                            " ".join(_tokens(" ".join((doc["title"], chunk["section_title"], chunk["text"])))),
                            _vector(seed["vectors"][chunk["chunk_id"]]),
                        )
                        for doc, chunk in chunks
                    ])
                cursor.execute("DELETE FROM rca_runbook_chunks WHERE NOT (chunk_id = ANY(%s))", (chunk_ids,))
                cursor.execute("""
                    INSERT INTO rca_runbook_embedding_meta (
                        embedding_model, embedding_dim, embedding_revision, checkpoint_sha256, corpus_sha256
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (singleton) DO UPDATE SET corpus_sha256 = EXCLUDED.corpus_sha256
                    """, (*expected, checkpoint_sha, checksum))
        self._replay_vector = demo_vector

    def _embed_query(self, query: str) -> str:
        headers = {"Authorization": f"Bearer {self._embedding_key}"} if self._embedding_key else {}
        response = httpx.post(
            self._embedding_base + "/embeddings", headers=headers,
            json={"model": EMBEDDING_MODEL, "input": REPLAY_QUERY_PREFIX + query}, timeout=5.0,
        )
        response.raise_for_status()
        result = response.json()
        if result["model"] != EMBEDDING_MODEL:
            raise ValueError("外部 Embedding 服务返回了不同的 Runbook 向量模型")
        return _vector(result["data"][0]["embedding"])

    def _apply_rerank(self, query: str, rows: list[dict[str, Any]], *, reranker: Any = None) -> tuple[list[dict[str, Any]], bool]:
        """可选精排：支持外部 Rerank HTTP 接口或注入的函数，异常或超时时自动降级保留 RRF 原序。"""
        active_reranker = reranker if reranker is not None else self._reranker
        if not rows or (active_reranker is None and not self._rerank_base):
            return rows, False
        try:
            if active_reranker is not None:
                scores = active_reranker(query, rows)
                if len(scores) != len(rows):
                    raise ValueError("Reranker 返回分数长度与候选数不一致")
                scored = []
                for row, sc in zip(rows, scores, strict=True):
                    val = float(sc)
                    if not math.isfinite(val):
                        raise ValueError("Reranker 返回非有限分数")
                    scored.append({**row, "rerank_score": round(val, 6)})
                scored.sort(key=lambda r: (r["rerank_score"], r["rrf_score"]), reverse=True)
                return scored, False

            headers = {"Authorization": f"Bearer {self._rerank_key}"} if self._rerank_key else {}
            docs = [f"{r['doc_title']}：{r['section_title']}\n{r['text']}" for r in rows]
            resp = httpx.post(
                self._rerank_base + "/rerank",
                headers=headers,
                json={"model": self._rerank_model, "query": query, "documents": docs, "top_n": len(docs)},
                timeout=3.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            results = payload.get("results") or []
            if not results:
                raise ValueError("外部 Rerank 服务未返回 results")
            by_idx = {int(item["index"]): float(item["relevance_score"]) for item in results}
            scored = [{**row, "rerank_score": round(by_idx.get(i, 0.0), 6)} for i, row in enumerate(rows)]
            scored.sort(key=lambda r: (r["rerank_score"], r["rrf_score"]), reverse=True)
            return scored, False
        except Exception:
            degraded = [{**row, "rerank_score": None} for row in rows]
            return degraded, True

    def search(
        self,
        query: str,
        *,
        fault_type: str | None = None,
        limit: int = 5,
        replay: bool = False,
        strategy: str = "hybrid",
        query_embedding: list[float] | None = None,
        reranker: Any = None,
    ) -> dict:
        """仅对已预计算的固定查询、显式传入向量或明确配置的外部服务启用语义检索；可选精排失败自动降级。"""
        query = query.strip()
        if not 1 <= limit <= 30:
            raise ValueError("Runbook 结果数必须在 1–30 之间")
        if strategy not in ("hybrid", "lexical_only", "vector_only"):
            raise ValueError(f"不支持的检索策略: {strategy}")

        terms = " | ".join(list(dict.fromkeys(_tokens(query)))[:64])
        use_lexical = strategy in ("hybrid", "lexical_only")
        use_vector = strategy in ("hybrid", "vector_only")

        embedding = None
        if use_vector:
            if query_embedding is not None:
                embedding = _vector(query_embedding)
            elif replay and query == REPLAY_QUERY:
                embedding = self._replay_vector
            elif self._embedding_base and query:
                embedding = self._embed_query(query)

        if strategy == "vector_only":
            mode = "vector_only" if embedding else "unavailable"
        elif strategy == "lexical_only":
            mode = "lexical_only"
        else:
            mode = "hybrid" if embedding else "lexical_fallback"

        if (not use_lexical or not terms) and (not use_vector or not embedding):
            return {"retrieval_mode": mode, "rerank_degraded": False, "chunks": []}

        pool = max(10, limit * 3)
        fetch_limit = pool if (reranker is not None or self._reranker is not None or self._rerank_base) else limit
        with psycopg.connect(self.dsn, row_factory=dict_row) as connection:
            rows = connection.execute(_SEARCH, {
                "terms": terms,
                "embedding": embedding,
                "fault": fault_type,
                "use_lexical": use_lexical,
                "use_vector": use_vector,
                "pool": pool,
                "limit": fetch_limit,
            }).fetchall()
        rows, rerank_degraded = self._apply_rerank(query, rows, reranker=reranker)
        return {"retrieval_mode": mode, "rerank_degraded": rerank_degraded, "chunks": rows[:limit]}

    def get_chunk(self, chunk_id: str) -> dict | None:
        with psycopg.connect(self.dsn, row_factory=dict_row) as connection:
            return connection.execute(
                f"SELECT {_TEXT_FIELDS} FROM rca_runbook_chunks WHERE chunk_id = %s", (chunk_id,),
            ).fetchone()
