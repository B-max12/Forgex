"""JSON-RPC 2.0 Model Context Protocol (MCP) client over stdio and HTTP transports.

Allows FORGEX to plug directly into external MCP servers (GitHub, Postgres,
Supabase, Cloudflare, Chrome DevTools, Figma, custom tools) declared under
``[mcp.servers.<name>]`` in config.toml.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any

import httpx

from forgex.config.schema import ForgexConfig, MCPServerConfig
from forgex.schemas.error import ToolError

logger = logging.getLogger("forgex.mcp")

PROTOCOL_VERSION = "2024-11-05"


@dataclass
class MCPToolDescriptor:
    server: str
    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})


class MCPClient:
    """Async JSON-RPC 2.0 client for a single MCP server (stdio or http)."""

    def __init__(self, server_name: str, config: MCPServerConfig) -> None:
        self.server_name = server_name
        self.config = config
        self._proc: asyncio.subprocess.Process | None = None
        self._http: httpx.AsyncClient | None = None
        self._req_id = 0
        self._initialized = False
        self._lock = asyncio.Lock()

    def _next_id(self) -> int:
        self._req_id += 1
        return self._req_id

    async def connect(self) -> None:
        if self._initialized:
            return
        if self.config.transport == "stdio":
            if not self.config.command:
                raise ToolError(f"MCP server '{self.server_name}' missing 'command' for stdio transport")
            child_env = dict(os.environ)
            child_env.update(self.config.env)
            self._proc = await asyncio.create_subprocess_exec(
                self.config.command,
                *self.config.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=child_env,
            )
        elif self.config.transport == "http":
            if not self.config.url:
                raise ToolError(f"MCP server '{self.server_name}' missing 'url' for http transport")
            self._http = httpx.AsyncClient(
                timeout=self.config.timeout_seconds,
                headers={"Content-Type": "application/json", **self.config.headers},
            )
        else:
            raise ToolError(f"Unsupported MCP transport: {self.config.transport}")

        await self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "forgex", "version": "0.3.0"},
            },
        )
        await self._notify("notifications/initialized", {})
        self._initialized = True

    async def _send_stdio(self, payload: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise ToolError(f"MCP stdio server '{self.server_name}' is not running")
        line = (json.dumps(payload) + "\n").encode("utf-8")
        self._proc.stdin.write(line)
        await self._proc.stdin.drain()

    async def _recv_stdio(self, expected_id: int) -> dict[str, Any]:
        if self._proc is None or self._proc.stdout is None:
            raise ToolError(f"MCP stdio server '{self.server_name}' stdout unavailable")

        deadline = asyncio.get_running_loop().time() + self.config.timeout_seconds
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise ToolError(f"MCP server '{self.server_name}' timed out waiting for response {expected_id}")
            raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=remaining)
            if not raw:
                raise ToolError(f"MCP server '{self.server_name}' closed stdout unexpectedly")
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                msg = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(msg, dict) and msg.get("id") == expected_id:
                return msg

    async def _notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if self.config.transport == "stdio":
            await self._send_stdio(payload)
        elif self._http is not None and self.config.url:
            try:
                await self._http.post(self.config.url, json=payload)
            except httpx.HTTPError:
                pass

    async def _request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        async with self._lock:
            req_id = self._next_id()
            payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
            if params is not None:
                payload["params"] = params

            if self.config.transport == "stdio":
                await self._send_stdio(payload)
                resp = await self._recv_stdio(req_id)
            else:
                if self._http is None or not self.config.url:
                    raise ToolError(f"MCP HTTP server '{self.server_name}' not connected")
                r = await self._http.post(self.config.url, json=payload)
                if r.status_code >= 400:
                    raise ToolError(f"MCP HTTP {r.status_code} from '{self.server_name}': {r.text[:200]}")
                resp = r.json()

            if "error" in resp and resp["error"] is not None:
                err = resp["error"]
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                raise ToolError(f"MCP error from '{self.server_name}' ({method}): {msg}")

            result = resp.get("result")
            return result if isinstance(result, dict) else {"value": result}

    async def list_tools(self) -> list[MCPToolDescriptor]:
        await self.connect()
        result = await self._request("tools/list", {})
        raw_tools = result.get("tools", [])
        descriptors: list[MCPToolDescriptor] = []
        for item in raw_tools:
            if not isinstance(item, dict) or "name" not in item:
                continue
            raw_schema = item.get("inputSchema")
            input_schema: dict[str, Any] = (
                raw_schema if isinstance(raw_schema, dict) else {"type": "object", "properties": {}}
            )
            descriptors.append(
                MCPToolDescriptor(
                    server=self.server_name,
                    name=str(item["name"]),
                    description=str(item.get("description", "")),
                    input_schema=input_schema,
                )
            )
        return descriptors

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[bool, str]:
        await self.connect()
        result = await self._request(
            "tools/call",
            {"name": name, "arguments": arguments or {}},
        )
        is_error = bool(result.get("isError", False))
        content = result.get("content", [])
        parts: list[str] = []
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    if block.get("type") == "text":
                        parts.append(str(block.get("text", "")))
                    else:
                        parts.append(json.dumps(block))
                else:
                    parts.append(str(block))
        else:
            parts.append(str(content))
        return (not is_error), "\n".join(parts).strip()

    async def aclose(self) -> None:
        self._initialized = False
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        if self._proc is not None:
            try:
                if self._proc.stdin:
                    self._proc.stdin.close()
            except Exception:
                pass
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), timeout=2.0)
            except Exception:
                try:
                    self._proc.kill()
                except ProcessLookupError:
                    pass
            self._proc = None


class MCPManager:
    """Manages multiple configured MCP servers with fail-open discovery."""

    def __init__(self, config: ForgexConfig) -> None:
        self._config = config
        self._clients: dict[str, MCPClient] = {}

    async def discover_tools(self) -> list[tuple[MCPClient, MCPToolDescriptor]]:
        if not self._config.mcp.enabled or not self._config.mcp.servers:
            return []

        discovered: list[tuple[MCPClient, MCPToolDescriptor]] = []
        for name, srv_cfg in self._config.mcp.servers.items():
            if not srv_cfg.enabled:
                continue
            client = self._clients.get(name) or MCPClient(name, srv_cfg)
            self._clients[name] = client
            try:
                tools = await client.list_tools()
                for desc in tools:
                    discovered.append((client, desc))
            except Exception as exc:  # noqa: BLE001
                logger.warning("MCP server '%s' discovery failed (skipping): %s", name, exc)
                await client.aclose()
                self._clients.pop(name, None)
        return discovered

    async def aclose(self) -> None:
        for client in list(self._clients.values()):
            await client.aclose()
        self._clients.clear()
