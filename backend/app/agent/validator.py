"""最终诊断报告的证据越界强校验、候选服务核验与兜底收敛构造器。"""
from __future__ import annotations

from typing import Any

from app.models import (
    EvidenceItem,
    FinalReport,
    ObservationClaim,
    RankChange,
    RankedService,
    StopReason,
    UnverifiedMechanism,
)


class CitationViolationError(ValueError):
    """报告包含未在本次运行登记的越界 evidence_id 或非法候选服务名。"""

    def __init__(self, violations: list[str]) -> None:
        self.violations = violations
        super().__init__("报告引用越界校验失败: " + "；".join(violations))


def compute_rank_changes(baseline_ranks: list[str], final_ranks: list[str]) -> list[RankChange]:
    """计算最终服务排名相对于 BARO 基线的位次升降。"""
    base_pos = {svc: idx + 1 for idx, svc in enumerate(baseline_ranks)}
    changes: list[RankChange] = []
    for idx, svc in enumerate(final_ranks):
        f_rank = idx + 1
        b_rank = base_pos.get(svc)
        if b_rank is None:
            changes.append(RankChange(service=svc, baseline_rank=None, final_rank=f_rank, delta=None, direction="new"))
        else:
            delta = b_rank - f_rank
            direction = "up" if delta > 0 else ("down" if delta < 0 else "unchanged")
            changes.append(
                RankChange(
                    service=svc,
                    baseline_rank=b_rank,
                    final_rank=f_rank,
                    delta=delta,
                    direction=direction,
                )
            )
    return changes


def validate_report_citations(
    draft: dict[str, Any],
    *,
    valid_evidence_ids: set[str],
    candidate_services: set[str],
    strict: bool = False,
) -> list[str]:
    """核验报告草稿中的每一条 evidence_id 与候选服务名是否合法。"""
    violations: list[str] = []

    seen_services: set[str] = set()
    for idx, item in enumerate(draft.get("service_rankings") or []):
        svc = item.get("service")
        if svc not in candidate_services:
            violations.append(f"service_rankings[{idx}].service={svc!r} 不在候选服务清单内")
        elif svc in seen_services:
            violations.append(f"service_rankings[{idx}].service={svc!r} 重复出现")
        else:
            seen_services.add(svc)

        ev_ids = item.get("evidence_ids") or []
        if not ev_ids:
            violations.append(f"service_rankings[{idx}] 未绑定任何 evidence_id")
        for eid in ev_ids:
            if eid not in valid_evidence_ids:
                violations.append(f"service_rankings[{idx}] 存在越界引用 {eid!r}")

    for idx, obs in enumerate(draft.get("observations") or []):
        svc = obs.get("service")
        if svc is not None and svc not in candidate_services:
            violations.append(f"observations[{idx}].service={svc!r} 不在候选服务清单内")
        ev_ids = obs.get("evidence_ids") or []
        if not ev_ids:
            violations.append(f"observations[{idx}] 未绑定任何 evidence_id")
        for eid in ev_ids:
            if eid not in valid_evidence_ids:
                violations.append(f"observations[{idx}] 存在越界引用 {eid!r}")

    for idx, mech in enumerate(draft.get("unverified_mechanisms") or []):
        svc = mech.get("service")
        if svc is not None and svc not in candidate_services:
            violations.append(f"unverified_mechanisms[{idx}].service={svc!r} 不在候选服务清单内")
        for eid in mech.get("evidence_ids") or []:
            if eid not in valid_evidence_ids:
                violations.append(f"unverified_mechanisms[{idx}] 存在越界引用 {eid!r}")

    if strict and violations:
        raise CitationViolationError(violations)
    return violations


def build_validated_final_report(
    *,
    run_id: str,
    case_id: str,
    stop_reason: StopReason,
    stop_detail: str,
    baseline_service_ranks: list[str],
    working_service_ranks: list[str],
    candidate_services: list[str],
    evidence_map: dict[str, EvidenceItem],
    draft: dict[str, Any] | None,
    prior_intercepts: list[str],
    data_coverage_notes: list[str],
) -> FinalReport:
    """将模型草稿（或预算耗尽时的工作状态）清洗并构造为通过严格引用校验的 FinalReport。"""
    valid_eids = set(evidence_map.keys())
    candidates_set = set(candidate_services)
    intercepts = list(prior_intercepts)

    # 为每个服务收集已登记的真实证据编号，供降级兜底使用
    svc_to_eids: dict[str, list[str]] = {}
    global_eids: list[str] = []
    for eid, ev in evidence_map.items():
        if ev.service:
            svc_to_eids.setdefault(ev.service, []).append(eid)
        else:
            global_eids.append(eid)

    rankings: list[RankedService] = []
    observations: list[ObservationClaim] = []
    mechanisms: list[UnverifiedMechanism] = []

    if draft is not None:
        seen_svc: set[str] = set()
        for raw_item in draft.get("service_rankings") or []:
            svc = raw_item.get("service")
            if svc not in candidates_set or svc in seen_svc:
                intercepts.append(f"拦截非法或重复候选服务: {svc!r}")
                continue
            kept_eids = [eid for eid in (raw_item.get("evidence_ids") or []) if eid in valid_eids]
            bad_eids = [eid for eid in (raw_item.get("evidence_ids") or []) if eid not in valid_eids]
            for bad in bad_eids:
                intercepts.append(f"拦截越界引用: {bad}")
            if not kept_eids:
                intercepts.append(f"拦截无有效证据支撑的排名项: {svc}")
                continue
            seen_svc.add(svc)
            rankings.append(
                RankedService(
                    rank=len(rankings) + 1,
                    service=svc,
                    fault_type=raw_item.get("fault_type", "unknown"),
                    confidence=raw_item.get("confidence", "medium"),
                    rationale=raw_item.get("rationale") or "基于已登记遥测证据推断",
                    evidence_ids=kept_eids,
                )
            )

        for raw_obs in draft.get("observations") or []:
            svc = raw_obs.get("service")
            if svc is not None and svc not in candidates_set:
                svc = None
            kept_eids = [eid for eid in (raw_obs.get("evidence_ids") or []) if eid in valid_eids]
            bad_eids = [eid for eid in (raw_obs.get("evidence_ids") or []) if eid not in valid_eids]
            for bad in bad_eids:
                intercepts.append(f"拦截越界引用: {bad}")
            if not kept_eids:
                continue
            observations.append(
                ObservationClaim(
                    polarity=raw_obs.get("polarity", "supporting"),
                    service=svc,
                    statement=raw_obs.get("statement") or "已核实遥测观测记录",
                    evidence_ids=kept_eids,
                )
            )

        for raw_mech in draft.get("unverified_mechanisms") or []:
            svc = raw_mech.get("service")
            if svc is not None and svc not in candidates_set:
                svc = None
            kept_eids = [eid for eid in (raw_mech.get("evidence_ids") or []) if eid in valid_eids]
            bad_eids = [eid for eid in (raw_mech.get("evidence_ids") or []) if eid not in valid_eids]
            for bad in bad_eids:
                intercepts.append(f"拦截越界引用: {bad}")
            mechanisms.append(
                UnverifiedMechanism(
                    service=svc,
                    mechanism=raw_mech.get("mechanism") or "具体故障机制待确认",
                    missing_evidence=raw_mech.get("missing_evidence") or "缺少更细粒度的状态或探针证据",
                    evidence_ids=kept_eids,
                )
            )

    # 若预算触顶或全部越界被清空，基于真实已收集证据与当前工作排名构建确定性报告
    if not rankings and evidence_map:
        fallback_eid = next(iter(evidence_map))
        seed_order = [s for s in working_service_ranks if s in candidates_set] or [
            s for s in baseline_service_ranks if s in candidates_set
        ] or candidate_services[:5]
        for svc in seed_order[:5]:
            eids = (svc_to_eids.get(svc) or global_eids or [fallback_eid])[:3]
            rankings.append(
                RankedService(
                    rank=len(rankings) + 1,
                    service=svc,
                    fault_type="unknown",
                    confidence="low",
                    rationale="依据当前已核实的异常序列与调查工作状态保留候选位次（故障机制未定）",
                    evidence_ids=eids,
                )
            )

    if not observations:
        for ev in list(evidence_map.values())[:5]:
            observations.append(
                ObservationClaim(
                    polarity="supporting" if ev.service else "neutral",
                    service=ev.service if ev.service in candidates_set else None,
                    statement=ev.summary,
                    evidence_ids=[ev.evidence_id],
                )
            )

    if not mechanisms and data_coverage_notes:
        cov_eids = [
            ev.evidence_id
            for ev in evidence_map.values()
            if ev.locator.modality in ("traces", "call_edges")
        ][:2]
        mechanisms.append(
            UnverifiedMechanism(
                service=rankings[0].service if rankings else None,
                mechanism="单请求端到端传播链路与底层精确故障机制",
                missing_evidence="；".join(data_coverage_notes),
                evidence_ids=cov_eids,
            )
        )

    # 拼合完整服务序列（保持与 RCAEval 评分器兼容：排名前列为 Agent 判断，其后补齐基线去重候选）
    final_service_ranks: list[str] = []
    for item in rankings:
        if item.service not in final_service_ranks:
            final_service_ranks.append(item.service)
    for svc in baseline_service_ranks:
        if svc in candidates_set and svc not in final_service_ranks:
            final_service_ranks.append(svc)

    # 落盘前执行严格后置不变量断言，确保绝无越界引用漏网
    strict_check_payload = {
        "service_rankings": [r.model_dump() for r in rankings],
        "observations": [o.model_dump() for o in observations],
        "unverified_mechanisms": [m.model_dump() for m in mechanisms],
    }
    validate_report_citations(
        strict_check_payload,
        valid_evidence_ids=valid_eids,
        candidate_services=candidates_set,
        strict=True,
    )

    dedup_intercepts = list(dict.fromkeys(intercepts))
    return FinalReport(
        run_id=run_id,
        case_id=case_id,
        stop_reason=stop_reason,
        stop_detail=stop_detail,
        baseline_service_ranks=baseline_service_ranks,
        final_service_ranks=final_service_ranks,
        rank_changes=compute_rank_changes(baseline_service_ranks, final_service_ranks[: max(10, len(rankings))]),
        service_rankings=rankings,
        observations=observations,
        unverified_mechanisms=mechanisms,
        data_coverage_notes=list(dict.fromkeys(data_coverage_notes)),
        citation_intercepts=dedup_intercepts,
    )
