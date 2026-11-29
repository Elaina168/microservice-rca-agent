"""最终诊断报告的证据越界强校验、候选服务核验与兜底收敛构造器。"""
from __future__ import annotations

import re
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

_TEXT_FIELDS = {
    "service_rankings": "rationale",
    "observations": "statement",
    "unverified_mechanisms": "mechanism",
}
_INLINE_ID = re.compile(r"(?<![a-zA-Z0-9_])ev_\d+(?![a-zA-Z0-9_])")
_CLAUSE = re.compile(r"[，,；;。！？\n]|(?:但是|但)(?=其|该|仍|未|自身|[a-zA-Z])")
_NO_CHANGE = re.compile(
    r"(?:无|未见|未发现|未显示|没有|不见|不显示)(?:明显|显著|任何)?(?:变化|异常|阶跃|报错|错误|资源指标异常|资源瓶颈)"
    r"|(?<!不|非)正常|平稳|稳定|持平|基本不变|无波动|变化(?:幅度)?(?:较|很)?小|恒为\s*0",
    re.IGNORECASE,
)
_LIMITATION = re.compile(
    r"未(?:查询|检查|采样|覆盖|验证|核查|测量|提供)|缺少|缺失|未采集|无法|不能|待(?:验证|核对|确认|查询)"
    r"|(?:是否|能否).*(?:[?？]|待|未明)|覆盖(?:度|率|有限)|状态码|statusCode"
)
_METRIC_NAMES = {
    "cpu": re.compile(r"(?<![a-z])cpu(?![a-z])|处理器|计算资源", re.IGNORECASE),
    "mem": re.compile(r"(?<![a-z])mem(?:ory)?(?![a-z])|内存", re.IGNORECASE),
    "diskio": re.compile(r"(?<![a-z])disk(?:io)?(?![a-z])|磁盘", re.IGNORECASE),
    "socket": re.compile(r"(?<![a-z])sockets?(?![a-z])|连接数", re.IGNORECASE),
    "latency": re.compile(r"(?<![a-z])latency(?![a-z])|延迟", re.IGNORECASE),
    "error": re.compile(r"(?<![a-z])error(?![a-z])|错误率|错误指标", re.IGNORECASE),
    "workload": re.compile(r"(?<![a-z])workload(?![a-z])|流量", re.IGNORECASE),
}
_RESOURCES = {"cpu", "mem", "diskio"}
_EDGE_COUNT = re.compile(r"(\d+)\s*条\s*(?:下游)?(?:调用)?边")
_UNIFORM_OPERATIONS = re.compile(
    r"(?:(\d+)\s*个\s*(?:本地)?操作|全部(?:\s*(\d+)\s*个)?操作)"
    r"[^。；;！？]{0,150}?(?:一致|均|都|统一)[^。；;！？]{0,12}?"
    r"(?:增加|抬升|上升)\s*(?:约|近)?\s*(\d+(?:\.\d+)?)\s*(ms|毫秒|秒|s)(?![a-z])",
    re.IGNORECASE,
)
_EDGE_ATTRIBUTION = re.compile(
    r"(?:延迟|增量)[^。；;，,]{0,20}(?:几乎全部|全部|完全|主要由单条)"
    r"[^。；;，,]{0,15}(?:来自|归因|贡献|导致|由)"
)


def _query_kind(evidence: EvidenceItem) -> str | None:
    locator, snapshot = evidence.locator, evidence.metrics_snapshot
    if locator.modality == "metrics" and locator.column:
        if evidence.tool_name == "get_metric" and snapshot.get("before") and snapshot.get("after"):
            return locator.column.split("_", 1)[-1].split("-", 1)[0]
        if evidence.tool_name == "rank_anomalies" and all(
            snapshot.get(key) is not None for key in ("before_p95", "after_p95")
        ):
            return locator.column.split("_", 1)[-1].split("-", 1)[0]
    if evidence.tool_name == "search_logs" and locator.zero_match and (
        not locator.pattern or re.search(r"error|exception|报错|异常", locator.pattern, re.IGNORECASE)
    ):
        return "日志"
    if evidence.tool_name == "compare_call_edges" and locator.caller and locator.callee and (
        locator.zero_match or (snapshot.get("before") and snapshot.get("after"))
    ):
        return "调用边"
    return None


def _claim_violations(
    item: dict[str, Any],
    text_field: str,
    evidence_map: dict[str, EvidenceItem],
    candidate_services: set[str],
    coverage: dict[tuple[str, str], set[str]],
) -> list[str]:
    text = item.get(text_field) or ""
    service = item.get("service")
    bound = set(item.get("evidence_ids") or [])
    cited = [evidence_map[eid] for eid in sorted(bound) if eid in evidence_map]
    errors = []
    mentions = set(re.findall(r"\bts-[a-z0-9-]+", text)) & candidate_services
    subject = service or (next(iter(mentions)) if len(mentions) == 1 else None)

    for clause in _CLAUSE.split(text):
        for eid in dict.fromkeys(_INLINE_ID.findall(clause)):
            evidence = evidence_map.get(eid)
            if evidence is None:
                errors.append(f"正文引用 {eid} 未在本次运行登记")
            elif eid not in bound:
                errors.append(f"正文引用 {eid} 未绑定在本条 evidence_ids")
            elif service and evidence.service and evidence.service != service and (
                evidence.locator.modality != "call_edges"
                and evidence.service not in re.findall(r"\bts-[a-z0-9-]+", clause)
                and not _LIMITATION.search(clause)
            ):
                errors.append(f"正文引用 {eid} 属于 {evidence.service}，与本条服务 {service} 不符")

        if _LIMITATION.search(clause):
            continue
        if _EDGE_ATTRIBUTION.search(clause):
            # 跨源窗口聚合的分位数不能分解单次请求的耗时。
            errors.append("路线 B 的窗口聚合不能支持将服务延迟近乎全部归因于下游调用")
        if not _NO_CHANGE.search(clause):
            continue
        kinds: set[str] = set()
        if re.search(r"调用边|(?:下游|出边).{0,12}(?:条|延迟|调用)", clause):
            kinds.add("调用边")
        elif re.search(r"日志", clause):
            kinds.add("日志")
        elif re.search(r"资源(?:指标|瓶颈)", clause) and not any(
            _METRIC_NAMES[kind].search(clause) for kind in _RESOURCES
        ):
            kinds.update(_RESOURCES)
        else:
            kinds.update(kind for kind, pattern in _METRIC_NAMES.items() if pattern.search(clause))
        clause_services = set(re.findall(r"\bts-[a-z0-9-]+", clause)) & candidate_services
        for kind in sorted(kinds):
            target = subject
            if kind != "调用边" and len(clause_services) == 1:
                target = next(iter(clause_services))
            available = coverage.get((target, kind), set()) if target else set()
            if not available & bound:
                problem = "本条未绑定对应查询证据" if available else "本次未找到对应查询证据"
                metric = f"资源指标 {kind}" if kind in _RESOURCES else kind
                errors.append(f"{target or '未明确服务'} 的 {metric} 负向断言：{problem}")
        edge_count = _EDGE_COUNT.search(clause)
        if "调用边" in kinds and edge_count:
            outgoing = {
                ev.locator.callee for ev in cited
                if ev.locator.caller == subject and _query_kind(ev) == "调用边" and not ev.locator.zero_match
            }
            if len(outgoing) < int(edge_count[1]):
                errors.append("调用边数量超过本条已绑定的可比出边")

    for match in _UNIFORM_OPERATIONS.finditer(text):
        amount = float(match[3]) * (1000 if match[4].lower() in {"s", "秒"} else 1)
        count = match[1] or match[2]
        operations = {}
        for ev in cited:
            if ev.tool_name != "trace_summary" or not ev.locator.operation or (subject and ev.service != subject):
                continue
            before = ev.metrics_snapshot.get("before") or {}
            after = ev.metrics_snapshot.get("after") or {}
            if "p90_ms" in before and "p90_ms" in after:
                operations[(ev.service, ev.locator.operation)] = after["p90_ms"] - before["p90_ms"]
        if len(operations) < (int(count) if count else 1) or any(
            abs(delta - amount) > max(5, 0.2 * abs(amount)) for delta in operations.values()
        ):
            errors.append("操作级 P90 增量或覆盖数量与所声称的一致变化不符")
    return errors


def _query_coverage(evidence_map: dict[str, EvidenceItem]) -> dict[tuple[str, str], set[str]]:
    coverage: dict[tuple[str, str], set[str]] = {}
    for eid, evidence in evidence_map.items():
        kind = _query_kind(evidence)
        service = evidence.locator.caller if kind == "调用边" else evidence.service
        if service and kind:
            coverage.setdefault((service, kind), set()).add(eid)
    return coverage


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
    evidence_map: dict[str, EvidenceItem],
    candidate_services: set[str],
    strict: bool = False,
) -> list[str]:
    """核验报告草稿中的每一条 evidence_id 与候选服务名是否合法。"""
    violations: list[str] = []
    coverage = _query_coverage(evidence_map)
    seen_services: set[str] = set()
    for section, field in _TEXT_FIELDS.items():
        for idx, item in enumerate(draft.get(section) or []):
            label = f"{section}[{idx}]"
            service = item.get("service")
            if (service is not None or section == "service_rankings") and service not in candidate_services:
                violations.append(f"{label}.service={service!r} 不在候选服务清单内")
            elif section == "service_rankings":
                if service in seen_services:
                    violations.append(f"{label}.service={service!r} 重复出现")
                seen_services.add(service)
            ids = item.get("evidence_ids") or []
            if not ids and section != "unverified_mechanisms":
                violations.append(f"{label} 未绑定任何 evidence_id")
            violations.extend(f"{label} 存在越界引用 {eid!r}" for eid in ids if eid not in evidence_map)
            violations.extend(
                f"{label}.{field} {reason}"
                for reason in _claim_violations(item, field, evidence_map, candidate_services, coverage)
            )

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
        coverage = _query_coverage(evidence_map)
        draft = {
            section: [
                item for item in draft.get(section) or []
                if not _claim_violations(item, field, evidence_map, candidates_set, coverage)
            ]
            for section, field in _TEXT_FIELDS.items()
        }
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
        evidence_map=evidence_map,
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
