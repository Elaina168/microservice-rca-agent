"""命令行单案真实模型诊断执行与全量报告引用接口回查验收工具。"""
from __future__ import annotations

import argparse
import json
import sys

from fastapi.testclient import TestClient

from app.api.app import create_app
from app.config import AppConfig
from app.models import BudgetLimits


def collect_report_evidence_ids(report: dict) -> list[str]:
    """提取报告三部分引用的全部去重 evidence_id。"""
    found: list[str] = []
    for item in report.get("service_rankings") or []:
        for eid in item.get("evidence_ids") or []:
            if eid not in found:
                found.append(eid)
    for obs in report.get("observations") or []:
        for eid in obs.get("evidence_ids") or []:
            if eid not in found:
                found.append(eid)
    for mech in report.get("unverified_mechanisms") or []:
        for eid in mech.get("evidence_ids") or []:
            if eid not in found:
                found.append(eid)
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description="运行单案诊断并通过 FastAPI 接口逐条核验报告证据回查")
    parser.add_argument("--case-id", default="re2-tt-0009", help="开发集匿名案例 ID（如 re2-tt-0009）")
    parser.add_argument("--max-steps", type=int, default=None)
    parser.add_argument("--max-tokens", type=int, default=None)
    parser.add_argument("--max-cost-usd", type=float, default=None)
    parser.add_argument("--max-duration-s", type=float, default=None)
    args = parser.parse_args()

    cfg = AppConfig.from_env()
    budgets = BudgetLimits(
        max_steps=args.max_steps or cfg.default_max_steps,
        max_tokens=args.max_tokens or cfg.default_max_tokens,
        max_cost_usd=args.max_cost_usd if args.max_cost_usd is not None else cfg.default_max_cost_usd,
        max_duration_s=args.max_duration_s or cfg.default_max_duration_s,
    )

    fastapi_app = create_app(cfg)
    client = TestClient(fastapi_app)

    create_resp = client.post(
        "/api/runs",
        json={"case_id": args.case_id, "budgets": budgets.model_dump(), "wait": True},
    )
    if create_resp.status_code != 201:
        print(json.dumps({"ok": False, "status": create_resp.status_code, "detail": create_resp.json()}, ensure_ascii=False))
        return 1

    run_record = create_resp.json()
    run_id = run_record["run_id"]
    if run_record["status"] != "completed":
        print(json.dumps({"ok": False, "run": run_record}, ensure_ascii=False, indent=2))
        return 1

    report_resp = client.get(f"/api/runs/{run_id}/report")
    assert report_resp.status_code == 200, report_resp.text
    report = report_resp.json()

    cited_eids = collect_report_evidence_ids(report)
    verified: list[dict] = []
    for eid in cited_eids:
        ev_resp = client.get(f"/api/runs/{run_id}/evidence/{eid}")
        if ev_resp.status_code != 200:
            print(
                json.dumps(
                    {"ok": False, "failed_evidence_id": eid, "status": ev_resp.status_code, "body": ev_resp.text},
                    ensure_ascii=False,
                )
            )
            return 1
        body = ev_resp.json()
        verified.append(
            {
                "evidence_id": eid,
                "raw_file": body["raw_file"],
                "n_records": len(body.get("records") or []),
                "window_stats": body.get("window_stats"),
            }
        )

    summary = {
        "ok": True,
        "run_id": run_id,
        "case_id": args.case_id,
        "model": run_record["model"],
        "stop_reason": report["stop_reason"],
        "usage": run_record["usage"],
        "baseline_top5": report["baseline_service_ranks"][:5],
        "final_top5": report["final_service_ranks"][:5],
        "cited_count": len(cited_eids),
        "verified_count": len(verified),
        "verified_citations": verified,
        "trajectory_path": str((cfg.runs_dir / run_id / "trajectory.json").resolve()),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
