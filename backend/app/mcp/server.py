"""面向外部 Agent 客户端（Cursor / Claude Code / Codex）的标准化只读 MCP Server。

安全边界：
1. 全部 8 个工具均为只读操作，绝不暴露写接口、答案文件或原始带标签目录；
2. 复用 CaseRegistry（禁止访问留出测试集）与 Bubblewrap 单案只读进程隔离；
3. 支持可选静态令牌鉴权（RCA_MCP_AUTH_TOKEN，使用常量时间比对）。
"""
from __future__ import annotations

import hmac
import json
import os
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP

from app.api.case_registry import CaseRegistry
from app.config import AppConfig
from app.tools.sandbox import CaseSandboxSession, truncate_tool_result
from app.tools.schemas import validate_tool_args


class MCPAuthError(PermissionError):
    """MCP 令牌鉴权失败。"""


def _verify_token(expected_token: Optional[str], provided_token: Optional[str]) -> None:
    if not expected_token:
        return
    if not provided_token or not hmac.compare_digest(expected_token.encode("utf-8"), provided_token.encode("utf-8")):
        raise MCPAuthError("MCP 访问令牌缺失或无效")


def create_mcp_server(
    config: Optional[AppConfig] = None,
    *,
    auth_token: Optional[str] = None,
) -> FastMCP:
    """构建只读 MCP Server 实例（支持 stdio 与测试注入配置）。"""
    cfg = config or AppConfig.from_env()
    expected_token = auth_token if auth_token is not None else os.environ.get("RCA_MCP_AUTH_TOKEN")
    registry = CaseRegistry(
        blind_root=cfg.blind_root,
        split_file=cfg.split_file,
        allow_holdout=False,
    )
    runbook_index: Any = None
    if cfg.database_url:
        from app.rag import RunbookIndex

        runbook_index = RunbookIndex(cfg.database_url)
        runbook_index.setup()

    server = FastMCP(
        name="train-ticket-rca-readonly",
        instructions=(
            "面向 TrainTicket 微服务故障定位的只读遥测与 Runbook MCP 工具网关。"
            "仅允许访问授权的开发集盲测案例；所有遥测查询均在单案 Bubblewrap 只读沙箱中执行。"
        ),
    )

    def _run_sandbox_tool(case_id: str, tool_name: str, raw_args: dict[str, Any], token: Optional[str]) -> str:
        _verify_token(expected_token, token)
        case_dir = registry.resolve_case_dir(case_id)
        validated = validate_tool_args(tool_name, raw_args)
        with CaseSandboxSession(
            case_dir,
            runtime=cfg.sandbox_runtime,
            wsl_distro=cfg.wsl_distro,
            timeout_s=cfg.sandbox_timeout_s,
            max_chars=cfg.tool_max_chars,
        ) as sandbox:
            res = sandbox.call_tool(tool_name, validated)
        return json.dumps(truncate_tool_result(res, max_chars=cfg.tool_max_chars), ensure_ascii=False)

    @server.tool(description="列出当前授权可访问的开发集盲测案例（自动隐藏留出测试集）。")
    def list_dev_cases(auth_token: Optional[str] = None) -> str:
        _verify_token(expected_token, auth_token)
        return json.dumps({"cases": registry.list_cases()}, ensure_ascii=False)

    @server.tool(description="读取授权案例的基本信息：标准观测窗口、故障注入时间与候选服务列表。")
    def describe_case(case_id: str, auth_token: Optional[str] = None) -> str:
        return _run_sandbox_tool(case_id, "describe_case", {}, auth_token)

    @server.tool(description="按指标/日志/Trace延迟/Trace错误模态对授权案例执行官方异常排序（BARO 基线）。")
    def rank_anomalies(
        case_id: str,
        modality: str = "metrics",
        top_k: int = 10,
        auth_token: Optional[str] = None,
    ) -> str:
        return _run_sandbox_tool(case_id, "rank_anomalies", {"modality": modality, "top_k": top_k}, auth_token)

    @server.tool(description="读取指定服务指标在注入前后的统计摘要与下采样时序（含物理单位）。")
    def get_metric(
        case_id: str,
        name: str,
        start: Optional[int] = None,
        end: Optional[int] = None,
        points: int = 40,
        auth_token: Optional[str] = None,
    ) -> str:
        args: dict[str, Any] = {"name": name, "points": points}
        if start is not None:
            args["start"] = start
        if end is not None:
            args["end"] = end
        return _run_sandbox_tool(case_id, "get_metric", args, auth_token)

    @server.tool(description="按正则表达式检索授权案例的原始日志，返回注入前后模板命中与代表行号。")
    def search_logs(
        case_id: str,
        pattern: str = "error|exception|timeout|fail",
        service: Optional[str] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        limit: int = 15,
        auth_token: Optional[str] = None,
    ) -> str:
        args: dict[str, Any] = {"pattern": pattern, "limit": limit}
        if service is not None:
            args["service"] = service
        if start is not None:
            args["start"] = start
        if end is not None:
            args["end"] = end
        return _run_sandbox_tool(case_id, "search_logs", args, auth_token)

    @server.tool(description="汇总指定服务（或全局）Trace 操作在注入前后的 P50/P90/P95 延迟变化与覆盖度。")
    def trace_summary(
        case_id: str,
        service: Optional[str] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        top_k: int = 15,
        auth_token: Optional[str] = None,
    ) -> str:
        args: dict[str, Any] = {"top_k": top_k}
        if service is not None:
            args["service"] = service
        if start is not None:
            args["start"] = start
        if end is not None:
            args["end"] = end
        return _run_sandbox_tool(case_id, "trace_summary", args, auth_token)

    @server.tool(description="对比实际观测到的跨服务父子调用边（caller -> callee）注入前后延迟变化与覆盖限制。")
    def compare_call_edges(
        case_id: str,
        caller: Optional[str] = None,
        callee: Optional[str] = None,
        start: Optional[int] = None,
        end: Optional[int] = None,
        top_k: int = 20,
        auth_token: Optional[str] = None,
    ) -> str:
        args: dict[str, Any] = {"top_k": top_k}
        if caller is not None:
            args["caller"] = caller
        if callee is not None:
            args["callee"] = callee
        if start is not None:
            args["start"] = start
        if end is not None:
            args["end"] = end
        return _run_sandbox_tool(case_id, "compare_call_edges", args, auth_token)

    @server.tool(description="只读检索 TrainTicket SRE Runbook 应急处置条款（需配置 PostgreSQL + pgvector）。")
    def search_runbooks(
        query: str,
        fault_type: Optional[str] = None,
        limit: int = 5,
        auth_token: Optional[str] = None,
    ) -> str:
        _verify_token(expected_token, auth_token)
        if runbook_index is None:
            return json.dumps(
                {"available": False, "detail": "当前未配置 RCA_DATABASE_URL，Runbook 检索未启用。", "chunks": []},
                ensure_ascii=False,
            )
        result = runbook_index.search(query, fault_type=fault_type, limit=limit)
        return json.dumps({"available": True, **result}, ensure_ascii=False)

    return server


def main() -> None:
    server = create_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
