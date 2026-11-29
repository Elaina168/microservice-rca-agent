"""评测大盘只读汇总接口 GET /api/eval/summary 单元测试。"""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.api.app import create_app
from app.config import AppConfig


def test_eval_summary_endpoint_returns_all_frozen_sections_without_answer_leak(tmp_path):
    cfg = AppConfig(runs_dir=tmp_path / "runs", live_enabled=False)
    with TestClient(create_app(cfg)) as client:
        resp = client.get("/api/eval/summary")
        assert resp.status_code == 200
        data = resp.json()

    # 1) Phase 2 冻结主表与严格引用回查
    p2 = data["phase2_benchmark"]
    assert p2["split"] == "test"
    assert p2["n_cases"] == 18
    by_method = {m["method"]: m for m in p2["methods"]}
    assert set(by_method) == {"baro", "oneshot", "official_react", "our_agent", "our_agent_no_edges"}
    assert by_method["our_agent"]["ac1_hits"] == 17
    assert by_method["official_react"]["ac1_hits"] == 18
    assert by_method["baro"]["ac1_hits"] == 12
    citations = {c["method"]: c for c in p2["strict_citations"]}
    assert citations["our_agent"]["unique_verified"] == 690
    assert citations["our_agent"]["unique_total"] == 690
    assert citations["our_agent_no_edges"]["unique_verified"] == 650

    # 2) 证据质量人工复核（Phase 2 冻结 + Phase 4 Batch 1 开发集对照）
    eq = data["evidence_quality"]
    assert eq["phase2_holdout_audit"]["supported_total"] == 91
    assert eq["phase2_holdout_audit"]["reviewed_total"] == 104
    b1 = eq["phase4_batch1_dev_audit"]
    assert b1["before"]["supported_total"] == 20
    assert b1["before"]["reviewed_total"] == 54
    assert b1["after"]["supported_total"] == 35
    assert b1["after"]["reviewed_total"] == 63
    assert b1["delta_support_rate"] > 0.18

    # 3) Batch 3 Runbook 28+8 四路消融
    rag = data["rag_ablation"]
    assert rag["answerable_total"] == 28
    assert rag["out_of_scope_total"] == 8
    assert rag["default_strategy_decision"] == "hybrid_rrf"
    assert rag["rerank_degradation_verified"] is True
    rag_by_cfg = {c["config"]: c for c in rag["configs"]}
    assert set(rag_by_cfg) == {"lexical_only", "vector_only", "hybrid_rrf", "hybrid_rrf_rerank"}
    assert rag_by_cfg["hybrid_rrf"]["mrr_at_5"] == 1.0
    assert rag_by_cfg["vector_only"]["true_refusals"] == 8
    assert rag_by_cfg["vector_only"]["recall_at_3"] == 0.9821
    assert "recall_at_3_hits" not in rag_by_cfg["vector_only"]

    # 4) 脱敏检查：不泄露逐案 true_service 字段
    serialized = json.dumps(data, ensure_ascii=False)
    assert "true_service" not in serialized
