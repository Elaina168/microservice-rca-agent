"""读取冻结的离线评测归档（Phase 2 / Phase 4 Batch 1 / Batch 3 RAG）供评测大盘展示。

仅返回脱敏后的聚合指标与统计结论，不包含任何按案真值标签或原始预测轨迹。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_METHOD_LABELS: dict[str, str] = {
    "baro": "BARO 指标基线",
    "oneshot": "单次摘要 LLM (One-shot)",
    "official_react": "RCAEval 官方参考 ReAct",
    "our_agent": "本项目 LangGraph Agent（完整路线 B）",
    "our_agent_no_edges": "消融：禁用调用边对比 (no_edges)",
}

_RAG_CONFIG_ORDER = ("lexical_only", "vector_only", "hybrid_rrf", "hybrid_rrf_rerank")


def default_eval_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "eval"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_eval_summary(eval_dir: Path | None = None) -> dict[str, Any]:
    """加载三组冻结评测汇总：Phase 2 主表、证据质量复核对比、Runbook 28+8 RAG 消融。"""
    base = eval_dir or default_eval_dir()
    p2_dir = base / "phase2-results"
    p4_dir = base / "phase4-results"

    p2_summary = _load_json(p2_dir / "summary.json")
    c_main = _load_json(p2_dir / "our_agent-citations.json")
    c_ablation = _load_json(p2_dir / "our_agent_no_edges-citations.json")
    p2_audit = _load_json(p2_dir / "manual-evidence-audit.json")
    b1_audit = _load_json(p4_dir / "batch1-manual-evidence-audit.json")
    rag_eval = _load_json(p4_dir / "rag-eval-summary.json")

    methods_out: list[dict[str, Any]] = []
    for key in ("baro", "oneshot", "official_react", "our_agent", "our_agent_no_edges"):
        m = p2_summary["methods"][key]
        methods_out.append(
            {
                "method": key,
                "label": _METHOD_LABELS[key],
                "n_cases": m["n_cases"],
                "ac1_hits": m["ac1_hits"],
                "ac1_rate": m["ac1_rate"],
                "ac3_hits": m["ac3_hits"],
                "ac3_rate": m["ac3_rate"],
                "ac5_hits": m["ac5_hits"],
                "ac5_rate": m["ac5_rate"],
                "avg5": m["avg5"],
                "wall_time_mean_s": m["wall_time_mean_s"],
                "wall_time_p95_s": m["wall_time_p95_s"],
                "tokens_mean": m["tokens_mean"],
                "cost_mean_usd": m["cost_mean_usd"],
                "tool_calls_mean": m["tool_calls_mean"],
                "steps_mean": m["steps_mean"],
                "stop_reasons": m["stop_reasons"],
            }
        )

    paired_out: list[dict[str, Any]] = []
    for pair_key, pair_data in p2_summary.get("paired_comparisons", {}).items():
        paired_out.append(
            {
                "comparison": pair_key,
                "n_improved": pair_data["n_improved"],
                "n_tied": pair_data["n_tied"],
                "n_degraded": pair_data["n_degraded"],
            }
        )

    citations_out = [
        {
            "method": c["method"],
            "label": _METHOD_LABELS.get(c["method"], c["method"]),
            "n_cases": c["n_cases"],
            "unique_verified": c["unique_verified"],
            "unique_total": c["unique_total"],
            "unique_rate": c["unique_rate"],
            "claim_refs_verified": c["claim_refs_verified"],
            "claim_refs_total": c["claim_refs_total"],
            "claim_refs_rate": c["claim_refs_rate"],
        }
        for c in (c_main, c_ablation)
    ]

    b1_versions: dict[str, dict[str, Any]] = {}
    for version in ("before", "after"):
        runs = [r for r in b1_audit["runs"] if r["version"] == version]
        reviewed = sum(int(r["reviewed"]) for r in runs)
        supported = sum(int(r["supported"]) for r in runs)
        b1_versions[version] = {
            "n_cases": len(runs),
            "reviewed_total": reviewed,
            "supported_total": supported,
            "disputed_total": reviewed - supported,
            "support_rate": round(supported / reviewed, 4) if reviewed else 0.0,
            "per_case": [
                {
                    "case_id": r["case_id"],
                    "reviewed": int(r["reviewed"]),
                    "supported": int(r["supported"]),
                    "disputed": int(r["reviewed"]) - int(r["supported"]),
                }
                for r in runs
            ],
        }

    rag_configs_out: list[dict[str, Any]] = []
    for cfg_key in _RAG_CONFIG_ORDER:
        if cfg_key not in rag_eval["configs"]:
            continue
        item = rag_eval["configs"][cfg_key]
        rag_configs_out.append(
            {
                "config": cfg_key,
                "description": item["description"],
                "answerable_total": item["answerable_total"],
                "recall_at_3": item["recall_at_3"],
                "recall_at_5": item["recall_at_5"],
                "mrr_at_5": item["mrr_at_5"],
                "false_refusals": item["false_refusals"],
                "false_refusal_rate": item["false_refusal_rate"],
                "out_of_scope_total": item["out_of_scope_total"],
                "true_refusals": item["true_refusals"],
                "true_refusal_rate": item["true_refusal_rate"],
                "latency_mean_ms": item["latency_mean_ms"],
                "latency_p95_ms": item["latency_p95_ms"],
            }
        )

    return {
        "phase2_benchmark": {
            "split": p2_summary["split"],
            "n_cases": p2_summary["n_cases"],
            "frozen_note": "Phase 2 18 案盲态留出集冻结成绩（deepseek/deepseek-chat，统一四维硬预算与单案 Bubblewrap 沙箱）",
            "methods": methods_out,
            "paired_comparisons": paired_out,
            "strict_citations": citations_out,
        },
        "evidence_quality": {
            "phase2_holdout_audit": {
                "n_cases": len(p2_audit["sample_case_ids"]),
                "reviewed_total": p2_audit["reviewed_total"],
                "supported_total": p2_audit["supported_total"],
                "disputed_total": p2_audit["disputed_total"],
                "support_rate": p2_audit["support_rate"],
                "protocol": p2_audit["audit_protocol"],
            },
            "phase4_batch1_dev_audit": {
                "baseline_commit": b1_audit["baseline_commit"],
                "sample_case_ids": b1_audit["sample_case_ids"],
                "before": b1_versions["before"],
                "after": b1_versions["after"],
                "delta_support_rate": round(
                    b1_versions["after"]["support_rate"] - b1_versions["before"]["support_rate"], 4
                ),
            },
        },
        "rag_ablation": {
            "dataset_version": rag_eval["dataset_version"],
            "embedding_model": rag_eval["embedding_model"],
            "embedding_revision": rag_eval["embedding_revision"],
            "answerable_total": rag_eval["answerable_total"],
            "out_of_scope_total": rag_eval["out_of_scope_total"],
            "rerank_degradation_verified": rag_eval["rerank_degradation_verified"],
            "default_strategy_decision": rag_eval["default_strategy_decision"],
            "decision_rationale": rag_eval["decision_rationale"],
            "configs": rag_configs_out,
        },
    }
