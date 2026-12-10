"""Repository memory tools: inspect and persist enduring codebase conventions."""

from __future__ import annotations

from forgex.context.repo_memory import RepoMemory
from forgex.sandbox.permissions import Permission
from forgex.tools.base import SimpleTool, Tool, ToolCall, ToolContext, ToolResult


async def _read_project_memory(call: ToolCall, ctx: ToolContext) -> ToolResult:
    mem = RepoMemory(ctx.workspace, max_entries=ctx.config.memory.max_entries)
    content = mem.load_context(budget=6_000)
    return ToolResult(
        ok=True,
        output=content or "(no project memory or AGENTS.md recorded yet)",
        data={"entries": len(mem.entries())},
    )


async def _remember_project_fact(call: ToolCall, ctx: ToolContext) -> ToolResult:
    rule = str(call.arguments.get("rule", "") or "").strip()
    category = str(call.arguments.get("category", "convention") or "convention").strip()
    if not rule:
        return ToolResult(ok=False, error="missing required argument: rule")
    if not ctx.config.memory.enabled:
        return ToolResult(ok=False, error="repository memory is disabled in config")

    mem = RepoMemory(ctx.workspace, max_entries=ctx.config.memory.max_entries)
    added = mem.remember(rule, category=category)
    if added:
        return ToolResult(ok=True, output=f"saved project memory rule ({category}): {rule}")
    return ToolResult(ok=True, output="rule already recorded in project memory")


def create_tools() -> list[Tool]:
    return [
        SimpleTool(
            name="read_project_memory",
            handler=_read_project_memory,
            permissions={Permission.READ},
            description="Read AGENTS.md, CLAUDE.md, and .forgex/memory.md conventions for this project.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
        ),
        SimpleTool(
            name="remember_project_fact",
            handler=_remember_project_fact,
            permissions={Permission.WRITE},
            description=(
                "Save a concise, reusable project convention or quirk (e.g. build/test command, "
                "framework version rule) into .forgex/memory.md so future runs never repeat mistakes."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "rule": {"type": "string", "description": "Concise 1-line reusable rule (no secrets)"},
                    "category": {
                        "type": "string",
                        "description": "Category tag (e.g. convention, build, test, dependency)",
                    },
                },
                "required": ["rule"],
                "additionalProperties": False,
            },
        ),
    ]
