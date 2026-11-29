"""将工具输出绑定为可回查的 EvidenceItem，并将分配的 evidence_id 内联注入工具结果。"""
from __future__ import annotations

import copy
from typing import Any

from app.models import EvidenceItem, SourceLocator, TimeWindow


def _next_id(counter: int) -> str:
    return f"ev_{counter:04d}"


def register_tool_evidence(
    *,
    case_id: str,
    step: int,
    tool_name: str,
    tool_result: dict[str, Any],
    default_window: TimeWindow,
    next_seq: int,
) -> tuple[dict[str, Any], list[EvidenceItem], int]:
    """从工具返回结构生成 EvidenceItem 列表，并在返回给模型的 JSON 中内联标注 evidence_id。"""
    enriched = copy.deepcopy(tool_result)
    items: list[EvidenceItem] = []
    seq = next_seq

    raw_win = enriched.get("time_window")
    window = TimeWindow.model_validate(raw_win) if isinstance(raw_win, dict) else default_window

    def _mint(
        service: str | None,
        locator_dict: dict[str, Any],
        summary: str,
        snapshot: dict[str, Any],
    ) -> str:
        nonlocal seq
        ev_id = _next_id(seq)
        seq += 1
        items.append(
            EvidenceItem(
                evidence_id=ev_id,
                case_id=case_id,
                step=step,
                tool_name=tool_name,
                service=service,
                time_window=window,
                locator=SourceLocator.model_validate(locator_dict),
                summary=summary,
                metrics_snapshot=snapshot,
            )
        )
        return ev_id

    if tool_name == "describe_case" and "locator" in enriched:
        loc = enriched.pop("locator")
        ev_id = _mint(
            None,
            loc,
            f"案例 {case_id} 标准观测窗口 [{default_window.start}, {default_window.end})，候选服务 {len(enriched.get('candidate_services', []))} 个",
            {"inject_time": enriched.get("inject_time"), "n_candidate_metrics": enriched.get("n_candidate_metrics")},
        )
        enriched["evidence_id"] = ev_id
        return enriched, items, seq

    if tool_name == "get_metric" and "locator" in enriched:
        loc = enriched.pop("locator")
        svc = enriched.get("service")
        name = enriched.get("name")
        b_p95 = (enriched.get("before_inject") or {}).get("p95")
        a_p95 = (enriched.get("after_inject") or {}).get("p95")
        unit = enriched["unit"]
        ev_id = _mint(
            svc,
            loc,
            f"指标 {name} 注入前后 P95（{unit}）: {b_p95} -> {a_p95}",
            {"metric": name, "unit": unit, "before": enriched.get("before_inject"), "after": enriched.get("after_inject")},
        )
        enriched["evidence_id"] = ev_id
        return enriched, items, seq

    if tool_name == "rank_anomalies":
        modality = enriched.get("modality", "metrics")
        ranked = enriched.get("ranked", [])
        # 为前 10 条高分异常序列分配独立可回查 evidence_id，避免单次排序产生过多冗余索引
        for idx, entry in enumerate(ranked):
            loc = entry.pop("locator", None)
            if loc is None:
                continue
            if idx < 10:
                ev_id = _mint(
                    entry.get("service"),
                    loc,
                    f"{modality} 异常排名 #{idx + 1}: {entry.get('name')} (score={entry.get('score')})"
                    + (f"，原序列 P95 单位 {entry['unit']}" if "unit" in entry else ""),
                    {k: v for k, v in entry.items() if k != "template"},
                )
                entry["evidence_id"] = ev_id
        zero_loc = enriched.pop("zero_locator", None)
        if not ranked and zero_loc is not None:
            ev_id = _mint(
                None,
                zero_loc,
                f"{modality} 在观测窗口内无波动异常序列",
                {"modality": modality, "n_series": 0},
            )
            enriched["evidence_id"] = ev_id
        return enriched, items, seq

    if tool_name == "search_logs":
        groups = enriched.get("groups", [])
        for idx, grp in enumerate(groups):
            loc = grp.pop("locator", None)
            if loc is None:
                continue
            if idx < 10:
                ev_id = _mint(
                    grp.get("service"),
                    loc,
                    f"服务 {grp.get('service')} 日志模板命中 before={grp.get('before')} -> after={grp.get('after')}",
                    {"before": grp.get("before"), "after": grp.get("after"), "delta": grp.get("delta")},
                )
                grp["evidence_id"] = ev_id
        zero_loc = enriched.pop("zero_locator", None)
        if not groups and zero_loc is not None:
            svc = enriched.get("service")
            ev_id = _mint(
                svc,
                zero_loc,
                f"日志检索匹配 0 行（service={svc or 'ALL'}, pattern={zero_loc.get('pattern') or 'ALL'}）",
                {"matches": 0},
            )
            enriched["evidence_id"] = ev_id
        return enriched, items, seq

    if tool_name == "trace_summary":
        rows = enriched.get("rows", [])
        for idx, row in enumerate(rows):
            loc = row.pop("locator", None)
            raw_op = row.pop("raw_operation", None)
            if loc is None:
                continue
            if idx < 10:
                b_p95 = (row.get("before") or {}).get("p95_ms")
                a_p95 = (row.get("after") or {}).get("p95_ms")
                ev_id = _mint(
                    row.get("service"),
                    loc,
                    f"Trace 操作 {row.get('service')}::{raw_op} P95(ms): {b_p95} -> {a_p95} (P90倍率={row.get('change_ratio_p90')})",
                    {
                        "unit": enriched["unit"],
                        "before": row.get("before"),
                        "after": row.get("after"),
                        "change_ratio_p90": row.get("change_ratio_p90"),
                        "delta_p95_ms": row.get("delta_p95_ms"),
                    },
                )
                row["evidence_id"] = ev_id
        # 为窗口级 Trace 覆盖缺失说明分配独立可回查证据，方便报告诚实引用缺失事实
        zero_loc = enriched.pop("zero_locator", None)
        if enriched.get("missing_evidence_notes") or zero_loc:
            cov_ev_id = _mint(
                enriched.get("service"),
                zero_loc or {"file": "traces.csv", "modality": "traces"},
                "Trace 覆盖度核查: " + "；".join(enriched.get("missing_evidence_notes", [])),
                {
                    "has_status_code": enriched.get("has_status_code"),
                    "dashboard_span_count": enriched.get("dashboard_span_count"),
                },
            )
            enriched["coverage_evidence_id"] = cov_ev_id
        return enriched, items, seq

    if tool_name == "compare_call_edges":
        edges = enriched.get("edges", [])
        for idx, edge in enumerate(edges):
            loc = edge.pop("locator", None)
            if loc is None:
                continue
            if idx < 10:
                b_p95 = (edge.get("before") or {}).get("p95_ms")
                a_p95 = (edge.get("after") or {}).get("p95_ms")
                ev_id = _mint(
                    edge.get("callee"),
                    loc,
                    f"调用边 {edge.get('caller')} -> {edge.get('callee')} 子 Span P95(ms): {b_p95} -> {a_p95} (delta={edge.get('delta_p95_ms')}ms)",
                    {
                        "unit": enriched["unit"],
                        "caller": edge.get("caller"),
                        "callee": edge.get("callee"),
                        "before": edge.get("before"),
                        "after": edge.get("after"),
                        "delta_p95_ms": edge.get("delta_p95_ms"),
                        "ratio_p90": edge.get("ratio_p90"),
                    },
                )
                edge["evidence_id"] = ev_id
        cov = enriched.get("coverage", {})
        cov_ev_id = _mint(
            None,
            enriched.pop("zero_locator", {"file": "traces.csv", "modality": "call_edges"}),
            "调用链覆盖与路线 B 限制: " + "；".join(enriched.get("missing_evidence_notes", [])),
            cov,
        )
        enriched["coverage_evidence_id"] = cov_ev_id
        return enriched, items, seq

    return enriched, items, seq
