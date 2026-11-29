"""用 Phase 2 实际争议陈述和投影后的证据索引回归报告边界。"""
import json
from pathlib import Path

import pytest

from app.agent.validator import build_validated_final_report, validate_report_citations
from app.models import EvidenceItem


ROOT = Path(__file__).resolve().parents[1]
AUDIT = json.loads((ROOT / "eval/phase2-results/manual-evidence-audit.json").read_text(encoding="utf-8"))
EVIDENCE = json.loads((ROOT / "tests/fixtures/phase4-disputed-evidence.json").read_text(encoding="utf-8"))
DISPUTED = [row for row in AUDIT["claims"] if row["verdict"] == "disputed"]
TEXT_FIELDS = {"service_rankings": "rationale", "observations": "statement", "unverified_mechanisms": "mechanism"}
EXPECTED = ["日志", "资源", "socket", "cpu", "cpu", "资源", "cpu", "调用边", "操作", "归因", "操作", "ev_0023", "ev_0023"]


def _evidence(case_id):
    return {
        eid: EvidenceItem(evidence_id=eid, case_id=case_id, step=0, summary="", **row)
        for eid, row in EVIDENCE[case_id].items()
    }


def _validate(case_id, section, service, text, ids):
    evidence = _evidence(case_id)
    return validate_report_citations(
        {section: [{"service": service, TEXT_FIELDS[section]: text, "evidence_ids": ids}]},
        evidence_map=evidence,
        candidate_services={item.service for item in evidence.values() if item.service} | ({service} if service else set()),
    )


@pytest.mark.parametrize(("claim", "expected"), list(zip(DISPUTED, EXPECTED, strict=True)),
                         ids=[f"{row['case_id']}-{row['claim_id']}" for row in DISPUTED])
def test_disputed_claims_are_intercepted(claim, expected):
    assert any(expected in violation for violation in _validate(
        claim["case_id"], claim["section"], claim["service"], claim["claim_text"], claim["cited_evidence_ids"],
    ))


@pytest.mark.parametrize(("case_id", "section", "service", "text", "ids"), [
    ("re2-tt-0013", "observations", "ts-seat-service", "该窗内日志未见错误", ["ev_0046"]),
    ("re2-tt-0013", "observations", "ts-seat-service", "自身 CPU、mem、diskio 均无异常", ["ev_0042", "ev_0044", "ev_0045"]),
    ("re2-tt-0076", "service_rankings", "ts-basic-service", "到 ts-route-service 的边延迟上升（ev_0058）", ["ev_0058"]),
    ("re2-tt-0076", "unverified_mechanisms", "ts-basic-service", "未查询 CPU，需核对；缺少入口 Span 无法完成归因", ["ev_0058"]),
    ("re2-tt-0055", "observations", "ts-order-service", "3 个本地操作延迟均增加约 200ms", ["ev_0038", "ev_0039", "ev_0040"]),
    ("re2-tt-0027", "observations", "ts-travel-service", "下游 5 条调用边均正常", ["ev_0052", "ev_0053", "ev_0054", "ev_0055", "ev_0056"]),
])
def test_supported_or_explicitly_unverified_statements_pass(case_id, section, service, text, ids):
    assert _validate(case_id, section, service, text, ids) == []


def test_inline_reference_rejects_unknown_or_wrong_service():
    for eid in ("ev_0023", "ev_987654"):
        ids = ["ev_0058", eid] if eid == "ev_0023" else ["ev_0058"]
        errors = _validate("re2-tt-0076", "observations", "ts-basic-service", f"本服务响应变慢（{eid}）", ids)
        assert any(eid in error for error in errors)


def test_last_submission_removes_unsupported_prose_before_archiving():
    case = "re2-tt-0076"
    service = "ts-basic-service"
    evidence = _evidence(case)
    invalid = "CPU无异常，且本服务响应变慢（ev_0023）"
    draft = {
        "service_rankings": [{"service": service, "rationale": invalid, "evidence_ids": ["ev_0058"]}],
        "observations": [{
            "service": service, "statement": "到 ts-route-service 的边延迟上升（ev_0058）",
            "evidence_ids": ["ev_0058"],
        }],
    }
    violations = validate_report_citations(draft, evidence_map=evidence, candidate_services={service})
    assert any("cpu" in item for item in violations)
    assert any("ev_0023" in item for item in violations)
    report = build_validated_final_report(
        run_id="quality-test", case_id=case, stop_reason="insufficient_evidence",
        stop_detail="保留可核查观测", baseline_service_ranks=[service],
        working_service_ranks=[service], candidate_services=[service],
        evidence_map=evidence, draft=draft, prior_intercepts=violations, data_coverage_notes=[],
    )
    assert invalid not in report.model_dump_json()
    assert report.observations[0].statement == draft["observations"][0]["statement"]
    assert report.citation_intercepts == violations
