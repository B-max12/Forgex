"""Managed background dev-server probe & live HTTP/DOM verification tool.

Starts a web/API server in an isolated process group, polls readiness on localhost,
audits HTTP status, HTML DOM structure, and linked local static assets (CSS/JS/images),
and deterministically terminates the entire process tree in a finally block.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
import socket
import sys
import time
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlparse

import httpx

from forgex.sandbox.executor import _SAFE_ENV_VARS
from forgex.sandbox.permissions import Permission
from forgex.sandbox.policies import CommandPolicy, Decision, resolve_approval
from forgex.schemas.error import CommandDeniedError, SandboxError, ToolError
from forgex.tools.base import SimpleTool, Tool, ToolCall, ToolContext, ToolResult
from forgex.utils.paths import resolve_in_workspace

_LANDMARK_TAGS = {"header", "nav", "main", "footer", "form", "input", "button", "img", "script", "link", "h1"}


class _DOMInspector(HTMLParser):
    """Lightweight HTML structure and local asset extractor."""

    def __init__(self) -> None:
        super().__init__()
        self.in_title = False
        self.title_parts: list[str] = []
        self.tag_counts: dict[str, int] = {}
        self.local_assets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower == "title":
            self.in_title = True
        if lower in _LANDMARK_TAGS:
            self.tag_counts[lower] = self.tag_counts.get(lower, 0) + 1

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        ref = ""
        if lower in {"script", "img"}:
            ref = attr_map.get("src", "").strip()
        elif lower == "link":
            rel = attr_map.get("rel", "").lower()
            if "stylesheet" in rel or "icon" in rel:
                ref = attr_map.get("href", "").strip()

        if ref and not ref.startswith(("http://", "https://", "//", "data:", "mailto:", "#")):
            parsed = urlparse(ref)
            clean_path = parsed.path
            if clean_path and clean_path not in self.local_assets:
                if not clean_path.startswith("/"):
                    clean_path = "/" + clean_path
                self.local_assets.append(clean_path)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)

    @property
    def title(self) -> str:
        return "".join(self.title_parts).strip()


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    if sys.platform != "win32" and proc.pid:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (ProcessLookupError, OSError):
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def _preview_server(call: ToolCall, ctx: ToolContext) -> ToolResult:
    command = call.arguments.get("command")
    if command is None:
        raise ToolError("missing required argument: command")

    if isinstance(command, str):
        try:
            raw_argv = shlex.split(command)
        except ValueError as exc:
            return ToolResult(ok=False, error=f"invalid command quoting: {exc}")
    elif isinstance(command, list):
        raw_argv = [str(x) for x in command]
    else:
        raise ToolError("command must be an argv list or string")

    if not raw_argv:
        return ToolResult(ok=False, error="empty command")

    port_arg = call.arguments.get("port")
    port = int(port_arg) if port_arg is not None else find_free_port()
    argv = [arg.replace("{port}", str(port)) for arg in raw_argv]

    # Enforce CommandPolicy and user approval just like run_command
    policy = CommandPolicy.from_config(ctx.config)
    decision = policy.check(argv)
    if decision.decision is Decision.DENY:
        raise CommandDeniedError(f"Command denied by policy: {decision.reason}")
    if decision.decision is Decision.APPROVAL:
        approved = resolve_approval(policy.approval_mode, f"[preview_server] {shlex.join(argv)}", ctx.approval)
        if not approved:
            raise CommandDeniedError(f"Server preview not approved: {shlex.join(argv)}")

    cwd_raw = str(call.arguments.get("cwd", ".") or ".")
    try:
        workdir = resolve_in_workspace(ctx.workspace, cwd_raw)
    except Exception as exc:
        raise SandboxError(f"Working directory escapes workspace: {exc}") from exc

    raw_paths = call.arguments.get("paths") or ["/"]
    paths = [p if str(p).startswith("/") else f"/{p}" for p in raw_paths]
    startup_timeout = min(30.0, max(2.0, float(call.arguments.get("startup_timeout", 12.0))))
    check_assets = bool(call.arguments.get("check_assets", True))

    child_env: dict[str, str] = {}
    for var in _SAFE_ENV_VARS:
        val = os.environ.get(var)
        if val is not None:
            child_env[var] = val
    child_env["PORT"] = str(port)
    child_env["HOST"] = "127.0.0.1"
    extra_env = call.arguments.get("env")
    if isinstance(extra_env, dict):
        for k, v in extra_env.items():
            child_env[str(k)] = str(v)

    extra_kwargs: dict[str, Any] = {}
    if sys.platform != "win32":
        extra_kwargs["start_new_session"] = True

    start = time.perf_counter()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(workdir),
            env=child_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **extra_kwargs,
        )
    except FileNotFoundError:
        return ToolResult(ok=False, error=f"command not found: {argv[0]}")
    except OSError as exc:
        return ToolResult(ok=False, error=f"failed to launch server: {exc}")

    base_url = f"http://127.0.0.1:{port}"
    probe_results: list[dict[str, Any]] = []
    broken_assets: list[str] = []
    ready = False
    early_exit_code: int | None = None

    try:
        async with httpx.AsyncClient(timeout=2.5, follow_redirects=True) as client:
            deadline = time.perf_counter() + startup_timeout
            while time.perf_counter() < deadline:
                if proc.returncode is not None:
                    early_exit_code = proc.returncode
                    break
                try:
                    resp = await client.get(f"{base_url}{paths[0]}")
                    if resp.status_code < 502:
                        ready = True
                        break
                except httpx.HTTPError:
                    await asyncio.sleep(0.15)

            if ready:
                for p in paths:
                    url = f"{base_url}{p}"
                    try:
                        r = await client.get(url)
                    except httpx.HTTPError as exc:
                        probe_results.append({"path": p, "ok": False, "error": str(exc)})
                        continue

                    ct = r.headers.get("content-type", "")
                    entry: dict[str, Any] = {
                        "path": p,
                        "status_code": r.status_code,
                        "ok": 200 <= r.status_code < 400,
                        "content_type": ct,
                        "bytes": len(r.content),
                    }

                    if "html" in ct.lower() or r.text.lstrip().startswith("<!") or "<html" in r.text[:300].lower():
                        inspector = _DOMInspector()
                        try:
                            inspector.feed(r.text[:200_000])
                        except Exception:
                            pass
                        entry["title"] = inspector.title
                        entry["landmarks"] = inspector.tag_counts
                        entry["assets"] = inspector.local_assets[:10]

                        if check_assets:
                            for asset_path in inspector.local_assets[:10]:
                                try:
                                    ar = await client.get(f"{base_url}{asset_path}")
                                    if ar.status_code >= 400:
                                        broken_assets.append(f"{asset_path} (HTTP {ar.status_code})")
                                except httpx.HTTPError as exc:
                                    broken_assets.append(f"{asset_path} ({exc})")
                    else:
                        entry["snippet"] = r.text[:400]

                    probe_results.append(entry)
    finally:
        _kill_process_tree(proc)
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=2.0)
        except Exception:
            stdout_b, stderr_b = b"", b""

    duration_ms = round((time.perf_counter() - start) * 1000, 1)
    stderr_text = stderr_b.decode("utf-8", errors="replace").strip()[-1500:]
    stdout_text = stdout_b.decode("utf-8", errors="replace").strip()[-1000:]

    if not ready:
        detail = (
            f"Server exited prematurely with code {early_exit_code}"
            if early_exit_code is not None
            else f"Server did not become reachable on {base_url} within {startup_timeout}s"
        )
        out_lines = [
            f"$ {shlex.join(argv)} (port {port})",
            detail,
            "--- stderr ---",
            stderr_text or "(empty)",
            "--- stdout ---",
            stdout_text or "(empty)",
        ]
        return ToolResult(
            ok=False,
            error=detail,
            output="\n".join(out_lines),
            data={"ready": False, "port": port, "duration_ms": duration_ms},
        )

    all_routes_ok = all(item.get("ok", False) for item in probe_results)
    overall_ok = all_routes_ok and not broken_assets

    summary_lines = [
        f"$ {shlex.join(argv)} -> ready on {base_url} ({duration_ms} ms, process tree cleanly terminated)",
    ]
    for item in probe_results:
        if "status_code" in item:
            line = f"GET {item['path']} -> HTTP {item['status_code']} ({item['bytes']} bytes)"
            if item.get("title"):
                line += f" | title={item['title']!r}"
            if item.get("landmarks"):
                tags_summary = ", ".join(f"<{k}>x{v}" for k, v in sorted(item["landmarks"].items()))
                line += f" | DOM: {tags_summary}"
            summary_lines.append(line)
        else:
            summary_lines.append(f"GET {item['path']} -> ERROR: {item.get('error')}")

    if broken_assets:
        summary_lines.append(f"Broken static assets ({len(broken_assets)}): {', '.join(broken_assets)}")
    if stderr_text:
        summary_lines.append(f"--- server logs ---\n{stderr_text[-600:]}")

    return ToolResult(
        ok=overall_ok,
        output="\n".join(summary_lines),
        error=(f"Broken assets: {', '.join(broken_assets)}" if broken_assets else None),
        data={
            "ready": True,
            "port": port,
            "probes": probe_results,
            "broken_assets": broken_assets,
            "duration_ms": duration_ms,
        },
    )


def create_tools() -> list[Tool]:
    return [
        SimpleTool(
            name="preview_server",
            handler=_preview_server,
            permissions={Permission.TERMINAL},
            description=(
                "Launch a web/API dev server in a managed background process group, wait until "
                "localhost responds, verify HTTP status codes, HTML DOM landmarks, and linked local "
                "CSS/JS/image assets for 404s, then automatically terminate the entire server process "
                "tree. Use '{port}' in command args (e.g. ['python3', '-m', 'http.server', '{port}']) "
                "or rely on the injected PORT environment variable."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "command": {
                        "description": "Server startup argv array or string (may use '{port}' placeholder)",
                        "oneOf": [{"type": "array", "items": {"type": "string"}}, {"type": "string"}],
                    },
                    "port": {"type": "integer", "description": "Optional explicit localhost port (auto-picked if omitted)"},
                    "paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Routes to probe once server is ready (default: ['/'])",
                    },
                    "cwd": {"type": "string", "description": "Workspace-relative working directory"},
                    "startup_timeout": {"type": "number", "description": "Max seconds to wait for server readiness (default: 12)"},
                    "check_assets": {"type": "boolean", "description": "Verify linked local CSS/JS/images return HTTP 200 (default: true)"},
                    "env": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Extra environment variables",
                    },
                },
                "required": ["command"],
                "additionalProperties": False,
            },
        ),
    ]
