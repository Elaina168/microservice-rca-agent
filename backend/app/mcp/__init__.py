"""标准化只读 MCP Server（复用 CaseRegistry 授权边界、Bubblewrap 单案只读沙箱与 Runbook 检索）。"""
from .server import create_mcp_server

__all__ = ["create_mcp_server"]
