"""run_command tool (spec section 19) — gated through policy → approval → executor."""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from forgex.sandbox.permissions import Permission
from forgex.schemas.error import ToolError
from forgex.tools.base import SimpleTool, Tool, ToolCall, ToolContext, ToolResult

_NON_BLOCKING_FLAGS = {"--help", "-h", "--version", "-v", "-V"}


def is_blocking_daemon_command(argv: list[str]) -> str | None:
    """Detect long-lived dev servers / daemons that would hang a blocking command call.

    Returns a descriptive reason string if blocking, otherwise None.
    """
    if not argv:
        return None
    if any(arg in _NON_BLOCKING_FLAGS for arg in argv[1:]):
        return None

    base = Path(argv[0]).name.lower().removesuffix(".exe")
    norm_base = re.sub(r"[0-9.]+$", "", base)
    rest = [a.lower() for a in argv[1:]]

    # Package manager dev/start scripts
    if norm_base in {"npm", "pnpm", "yarn", "bun"}:
        if rest and rest[0] in {"start", "dev", "serve"}:
            return f"'{shlex.join(argv)}' starts a persistent server"
        if len(rest) >= 2 and rest[0] == "run" and rest[1] in {"start", "dev", "serve", "preview"}:
            return f"'{shlex.join(argv)}' starts a persistent server"

    # Python built-in or ASGI/WSGI web servers
    if norm_base == "python":
        if len(rest) >= 2 and rest[0] == "-m" and rest[1] in {"http.server", "uvicorn", "gunicorn", "flask"}:
            if "flask" not in rest[1] or "run" in rest[2:]:
                return f"'{shlex.join(argv)}' starts a persistent HTTP server"
        if any(a.endswith("manage.py") for a in rest) and "runserver" in rest:
            return f"'{shlex.join(argv)}' starts Django runserver"

    if norm_base in {"uvicorn", "gunicorn", "hypercorn", "daphne", "nodemon", "live-server", "http-server"}:
        return f"'{base}' is a persistent server daemon"

    if norm_base == "flask" and "run" in rest:
        return "'flask run' starts a persistent server"

    # Frontend bundlers in dev/preview mode
    if norm_base in {"vite", "next", "nuxt", "astro"}:
        sub = next((a for a in rest if not a.startswith("-")), None)
        if sub in {None, "dev", "start", "preview", "serve"}:
            if norm_base == "vite" and sub == "build":
                return None
            return f"'{shlex.join(argv)}' starts a persistent dev server"

    if norm_base == "npx" and rest:
        sub_cmd = rest[0].split("@")[0]
        if sub_cmd in {"vite", "serve", "http-server", "live-server", "nodemon", "next"}:
            if "build" not in rest:
                return f"'{shlex.join(argv)}' starts a persistent server"

    return None


async def _run_command(call: ToolCall, ctx: ToolContext) -> ToolResult:
    command = call.arguments.get("command")
    if command is None:
        raise ToolError("missing required argument: command")

    if isinstance(command, str):
        try:
            parsed_argv = shlex.split(command)
        except ValueError as exc:
            return ToolResult(ok=False, error=f"invalid command quoting: {exc}")
    elif isinstance(command, list):
        parsed_argv = [str(x) for x in command]
    else:
        raise ToolError("command must be a string or list of strings")

    daemon_reason = is_blocking_daemon_command(parsed_argv)
    if daemon_reason is not None:
        return ToolResult(
            ok=False,
            error=(
                f"Blocked in run_command: {daemon_reason} and would hang indefinitely. "
                "Use the 'preview_server' tool instead — it launches the server in a managed "
                "background session, probes HTTP status/DOM/static assets, and terminates the "
                "entire process tree automatically."
            ),
        )

    cwd = str(call.arguments.get("cwd", ".") or ".")
    timeout = call.arguments.get("timeout")
    env = call.arguments.get("env")

    result = await ctx.executor.run(
        parsed_argv,
        cwd=cwd,
        timeout=float(timeout) if timeout is not None else None,
        env=env,
    )

    head = f"$ {shlex.join(result.argv)}"
    status = "killed (timeout)" if result.timed_out else f"exit code {result.exit_code}"
    sections = [
        head,
        status,
        "--- stdout ---",
        result.stdout or "(empty)",
        "--- stderr ---",
        result.stderr or "(empty)",
    ]
    return ToolResult(
        ok=(result.exit_code == 0 and not result.timed_out),
        output="\n".join(sections),
        data={
            "command": result.argv,
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "duration_ms": round(result.duration_ms, 1),
            "truncated": result.truncated,
        },
    )


def create_tools() -> list[Tool]:
    return [
        SimpleTool(
            name="run_command",
            handler=_run_command,
            permissions={Permission.TERMINAL},
            description=(
                "Run a non-interactive, terminating command in the project workspace. Prefer an "
                "argv array (['python', '-m', 'pytest']). Strings are parsed with shlex — NO shell "
                "features (no pipes, &&, or redirects). For dev servers ('npm run dev', "
                "'python -m http.server', 'uvicorn', 'vite'), ALWAYS use 'preview_server' instead."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "description": "Argv array (preferred) or shlex-parsable string.",
                        "oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}],
                    },
                    "cwd": {"type": "string", "description": "Workspace-relative working directory"},
                    "timeout": {"type": "integer", "description": "Timeout in seconds"},
                    "env": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Extra environment variables (parent env is NOT inherited)",
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
        ),
    ]
