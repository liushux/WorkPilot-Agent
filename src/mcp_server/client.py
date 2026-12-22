"""
多 MCP Server 客户端聚合桥（Host-Client-Server 架构）：
同时挂载：
  1. workspace_mcp（本地工作区文档/混合 RAG/代码检索）
  2. scholar_mcp  （arXiv 实时学术论文检索与 BibTeX 格式化）
对主 Agent 透明暴露标准 OpenAI Function Schemas，并由 Host 层强制注入 workspace_id 以防止越权。
"""
import asyncio
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Dict, List, Optional

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from src.config import LIMITS, PROJECT_ROOT

WORKSPACE_SERVER_SCRIPT = PROJECT_ROOT / "src" / "mcp_server" / "workspace_mcp.py"
SCHOLAR_SERVER_SCRIPT = PROJECT_ROOT / "src" / "mcp_server" / "scholar_mcp.py"


class MultiMCPBridge:
    def __init__(self, workspace_id: str, enable_scholar: bool = True):
        self.workspace_id = workspace_id
        self.enable_scholar = enable_scholar
        self._stack: Optional[AsyncExitStack] = None
        self._sessions: Dict[str, ClientSession] = {}
        self._tool_routing: Dict[str, str] = {}  # tool_name -> server_name
        self._openai_schemas: List[Dict[str, Any]] = []
        self.connected_servers: List[str] = []

    async def __aenter__(self) -> "MultiMCPBridge":
        self._stack = AsyncExitStack()
        await self._stack.__aenter__()

        servers = [("workspace", WORKSPACE_SERVER_SCRIPT)]
        if self.enable_scholar:
            servers.append(("scholar", SCHOLAR_SERVER_SCRIPT))

        for srv_name, script_path in servers:
            try:
                params = StdioServerParameters(
                    command=sys.executable,
                    args=[str(script_path)],
                    cwd=str(PROJECT_ROOT),
                )
                read_s, write_s = await self._stack.enter_async_context(stdio_client(params))
                session = await self._stack.enter_async_context(ClientSession(read_s, write_s))
                await asyncio.wait_for(session.initialize(), timeout=15.0)
                tools_resp = await asyncio.wait_for(session.list_tools(), timeout=10.0)
                self._sessions[srv_name] = session
                self.connected_servers.append(srv_name)

                for t in tools_resp.tools:
                    # 从暴露给大模型的 Schema 中剥离 workspace_id，由 Host 侧强制注入防越权
                    schema = dict(t.inputSchema or {"type": "object", "properties": {}})
                    props = dict(schema.get("properties") or {})
                    req = [r for r in (schema.get("required") or []) if r != "workspace_id"]
                    props.pop("workspace_id", None)
                    clean_schema = {"type": "object", "properties": props, "required": req}

                    self._tool_routing[t.name] = srv_name
                    self._openai_schemas.append(
                        {
                            "type": "function",
                            "function": {
                                "name": t.name,
                                "description": f"[MCP:{srv_name}] {t.description or t.name}",
                                "parameters": clean_schema,
                            },
                        }
                    )
            except Exception:
                # 单个 MCP 服务启动异常时隔离降级，不阻塞其余服务
                continue
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._stack is not None:
            try:
                await self._stack.aclose()
            except Exception:
                pass
        self._sessions.clear()
        self._tool_routing.clear()
        self._openai_schemas.clear()

    @property
    def openai_tools(self) -> List[Dict[str, Any]]:
        return list(self._openai_schemas)

    def has_tool(self, name: str) -> bool:
        return name in self._tool_routing

    def server_of(self, name: str) -> str:
        return self._tool_routing.get(name, "")

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> str:
        srv_name = self._tool_routing.get(name)
        if not srv_name or srv_name not in self._sessions:
            raise ValueError(f"MCP 工具不可用：{name}")
        args = dict(arguments or {})
        if srv_name == "workspace":
            args["workspace_id"] = self.workspace_id
        session = self._sessions[srv_name]
        result = await asyncio.wait_for(
            session.call_tool(name, arguments=args),
            timeout=float(LIMITS.mcp_call_timeout_sec),
        )
        parts: List[str] = []
        for item in getattr(result, "content", []) or []:
            txt = getattr(item, "text", None)
            if txt:
                parts.append(txt)
        return "\n".join(parts).strip() if parts else "(无输出)"
