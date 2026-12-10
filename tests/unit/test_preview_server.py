from __future__ import annotations

import sys
from pathlib import Path

from forgex.config import load_config
from forgex.sandbox.permissions import permission_set_for
from forgex.schemas.agent import AgentRole
from forgex.tools import ToolCall, ToolExecutor, build_tool_registry, create_context
from forgex.tools.terminal import is_blocking_daemon_command


def test_daemon_command_detection():
    assert is_blocking_daemon_command(["npm", "run", "start"]) is not None
    assert is_blocking_daemon_command(["npm", "run", "dev"]) is not None
    assert is_blocking_daemon_command(["python3", "-m", "http.server", "8000"]) is not None
    assert is_blocking_daemon_command(["uvicorn", "app:app"]) is not None
    assert is_blocking_daemon_command(["vite"]) is not None

    # Non-blocking commands must be allowed
    assert is_blocking_daemon_command(["npm", "test"]) is None
    assert is_blocking_daemon_command(["npm", "run", "build"]) is None
    assert is_blocking_daemon_command(["vite", "build"]) is None
    assert is_blocking_daemon_command(["python3", "-m", "pytest", "-q"]) is None
    assert is_blocking_daemon_command(["uvicorn", "--version"]) is None


async def test_run_command_blocks_dev_server(tmp_path: Path):
    ctx = create_context(workspace=tmp_path, config=load_config(), agent=AgentRole.BUILDER)
    ex = ToolExecutor(
        registry=build_tool_registry(),
        permissions=permission_set_for(AgentRole.BUILDER),
        context=ctx,
    )
    res = await ex.execute(
        ToolCall(name="run_command", arguments={"command": ["python3", "-m", "http.server", "9999"]})
    )
    assert not res.ok
    assert "preview_server" in (res.error or "")


async def test_preview_server_probes_dom_and_detects_missing_assets(tmp_path: Path):
    (tmp_path / "index.html").write_text(
        "<!doctype html><html><head><title>Demo App</title>"
        '<link rel="stylesheet" href="styles.css">'
        '<script src="missing.js"></script>'
        "</head><body><main><form><input type='text'><button>Go</button></form></main></body></html>",
        encoding="utf-8",
    )
    (tmp_path / "styles.css").write_text("body { margin: 0; }", encoding="utf-8")

    cfg = load_config()
    cfg.permissions.mode = "auto"
    ctx = create_context(workspace=tmp_path, config=cfg, agent=AgentRole.BUILDER)
    ex = ToolExecutor(
        registry=build_tool_registry(),
        permissions=permission_set_for(AgentRole.BUILDER),
        context=ctx,
    )

    res = await ex.execute(
        ToolCall(
            name="preview_server",
            arguments={
                "command": [sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
                "paths": ["/"],
                "startup_timeout": 8.0,
            },
        )
    )
    # Because missing.js returns 404, overall ok should be False and report broken asset
    assert res.data["ready"] is True
    assert not res.ok
    assert any("missing.js" in item for item in res.data["broken_assets"])
    assert res.data["probes"][0]["title"] == "Demo App"
    assert res.data["probes"][0]["landmarks"]["form"] == 1

    # Now add missing.js and verify clean HTTP 200 pass
    (tmp_path / "missing.js").write_text("console.log('ok');", encoding="utf-8")
    res2 = await ex.execute(
        ToolCall(
            name="preview_server",
            arguments={
                "command": [sys.executable, "-m", "http.server", "{port}", "--bind", "127.0.0.1"],
                "paths": ["/"],
                "startup_timeout": 8.0,
            },
        )
    )
    assert res2.ok, res2.output
    assert res2.data["broken_assets"] == []
