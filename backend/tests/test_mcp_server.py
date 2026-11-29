"""标准化只读 MCP Server 真实协议客户端回归测试（覆盖工具列表、Bubblewrap 查边、留出集拦截、鉴权与 Runbook 检索）。"""
from __future__ import annotations

import json

import anyio
from mcp.client.session import ClientSession
import pytest

from app.config import AppConfig
from app.mcp.server import create_mcp_server


async def _run_with_client(server, callback):
    c2s_send, c2s_recv = anyio.create_memory_object_stream(16)
    s2c_send, s2c_recv = anyio.create_memory_object_stream(16)
    init_opts = server._mcp_server.create_initialization_options()

    async with anyio.create_task_group() as tg:
        async def _serve():
            await server._mcp_server.run(c2s_recv, s2c_send, init_opts)

        tg.start_soon(_serve)
        async with ClientSession(s2c_recv, c2s_send) as session:
            await session.initialize()
            result = await callback(session)
        tg.cancel_scope.cancel()
        return result


def test_mcp_server_readonly_tools_sandbox_and_holdout_boundary(synthetic_blind_env):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
        allow_holdout=True,
    )
    server = create_mcp_server(cfg, auth_token="mcp-secret-42")

    async def _exercise(session: ClientSession):
        tools_resp = await session.list_tools()
        names = {t.name for t in tools_resp.tools}
        assert names == {
            "list_dev_cases",
            "describe_case",
            "rank_anomalies",
            "get_metric",
            "search_logs",
            "trace_summary",
            "compare_call_edges",
            "search_runbooks",
        }

        # 1) 缺少或错误令牌必须拒绝
        denied = await session.call_tool("list_dev_cases", {"auth_token": "wrong"})
        assert denied.isError is True

        # 2) 正确令牌列出开发集案例，隐藏留出集 re2-tt-9002
        ok_cases = await session.call_tool("list_dev_cases", {"auth_token": "mcp-secret-42"})
        assert ok_cases.isError is False
        cases_data = json.loads(ok_cases.content[0].text)
        assert [c["case_id"] for c in cases_data["cases"]] == ["re2-tt-9001"]

        # 3) 通过真实 Bubblewrap 沙箱查询跨服务调用边
        edges_resp = await session.call_tool(
            "compare_call_edges",
            {"case_id": "re2-tt-9001", "auth_token": "mcp-secret-42"},
        )
        assert edges_resp.isError is False
        edges_data = json.loads(edges_resp.content[0].text)
        assert edges_data["edges"][0]["caller"] == "ts-travel-service"
        assert edges_data["edges"][0]["callee"] == "ts-route-service"

        # 4) 尝试访问留出测试集 re2-tt-9002 必须被 CaseRegistry 拦截
        holdout = await session.call_tool(
            "describe_case",
            {"case_id": "re2-tt-9002", "auth_token": "mcp-secret-42"},
        )
        assert holdout.isError is True

        # 5) 未配置数据库时 search_runbooks 清晰提示未启用而不崩溃
        rb = await session.call_tool(
            "search_runbooks",
            {"query": "CPU 节流", "auth_token": "mcp-secret-42"},
        )
        assert rb.isError is False
        assert json.loads(rb.content[0].text)["available"] is False

    anyio.run(_run_with_client, server, _exercise)


@pytest.mark.postgres
def test_mcp_server_search_runbooks_against_postgres(postgres_dsn, synthetic_blind_env):
    cfg = AppConfig(
        blind_root=synthetic_blind_env["blind_root"],
        split_file=synthetic_blind_env["split_file"],
        runs_dir=synthetic_blind_env["runs_dir"],
        database_url=postgres_dsn,
    )
    server = create_mcp_server(cfg, auth_token=None)

    async def _exercise(session: ClientSession):
        resp = await session.call_tool(
            "search_runbooks",
            {"query": "内存 OOMKilled 候选 Pod 安全重启", "fault_type": "mem", "limit": 3},
        )
        assert resp.isError is False
        data = json.loads(resp.content[0].text)
        assert data["available"] is True
        assert data["chunks"] and any(c["chunk_id"] == "rb_memory_restart" for c in data["chunks"])

    anyio.run(_run_with_client, server, _exercise)
