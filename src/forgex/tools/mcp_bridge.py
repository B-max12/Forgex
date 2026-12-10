"""Bridge external MCP server tools into FORGEX's permission-gated ToolRegistry."""

from __future__ import annotations

import logging
from typing import Any

from forgex.config.schema import ForgexConfig
from forgex.mcp.client import MCPClient, MCPManager, MCPToolDescriptor
from forgex.sandbox.permissions import Permission
from forgex.tools.base import SimpleTool, Tool, ToolCall, ToolContext, ToolRegistry, ToolResult
from forgex.utils.redact import redact_patterns

logger = logging.getLogger("forgex.mcp.bridge")


def wrap_mcp_tool(client: MCPClient, desc: MCPToolDescriptor) -> Tool:
    """Wrap one MCPToolDescriptor as a FORGEX SimpleTool."""
    full_name = f"mcp__{desc.server}__{desc.name}"

    async def _handler(call: ToolCall, ctx: ToolContext) -> ToolResult:
        try:
            ok, output = await client.call_tool(desc.name, dict(call.arguments))
            cleaned = redact_patterns(output)
            if ok:
                return ToolResult(
                    ok=True,
                    output=cleaned or "ok",
                    data={"mcp_server": desc.server, "mcp_tool": desc.name},
                )
            return ToolResult(
                ok=False,
                error=cleaned or f"MCP tool {full_name} returned error",
                data={"mcp_server": desc.server, "mcp_tool": desc.name},
            )
        except Exception as exc:  # noqa: BLE001
            return ToolResult(ok=False, error=f"MCP call {full_name} failed: {exc}")

    schema: dict[str, Any] = dict(desc.input_schema or {"type": "object", "properties": {}})
    if "type" not in schema:
        schema["type"] = "object"

    return SimpleTool(
        name=full_name,
        handler=_handler,
        permissions={Permission.READ},
        description=f"[MCP:{desc.server}] {desc.description or desc.name}",
        parameters=schema,
    )


async def attach_mcp_tools(registry: ToolRegistry, config: ForgexConfig) -> MCPManager:
    """Discover enabled MCP servers and register their tools on *registry*.

    Caller should call ``await manager.aclose()`` when done.
    """
    manager = MCPManager(config)
    discovered = await manager.discover_tools()
    for client, desc in discovered:
        tool = wrap_mcp_tool(client, desc)
        registry.register(tool)
        logger.debug("Registered MCP tool %s", tool.name)
    return manager
