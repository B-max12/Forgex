from __future__ import annotations

import sys
from pathlib import Path

from forgex.config.schema import ForgexConfig, MCPConfig, MCPServerConfig
from forgex.context.dependency_graph import DependencyGraph
from forgex.context.indexer import build
from forgex.context.manager import ContextManager
from forgex.sandbox.permissions import permission_set_for
from forgex.schemas.agent import AgentRole
from forgex.tools import ToolCall, ToolExecutor, build_tool_registry, create_context
from forgex.tools.mcp_bridge import attach_mcp_tools


def test_polyglot_indexer_and_pagerank_repo_map(tmp_path: Path):
    (tmp_path / "src").mkdir()
    # Rust
    (tmp_path / "src/core.rs").write_text(
        "pub struct Engine {}\npub fn start() {}\n", encoding="utf-8"
    )
    (tmp_path / "src/main.rs").write_text(
        "mod core;\nuse crate::core::Engine;\nfn main() {}\n", encoding="utf-8"
    )
    # Go
    (tmp_path / "server.go").write_text(
        'package main\nimport "fmt"\ntype Server struct{}\nfunc Serve() {}\n',
        encoding="utf-8",
    )
    # Python hub + leaves for PageRank test
    (tmp_path / "hub.py").write_text("class CoreHub:\n    pass\n", encoding="utf-8")
    (tmp_path / "a.py").write_text("import hub\ndef fa(): pass\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("import hub\ndef fb(): pass\n", encoding="utf-8")
    (tmp_path / "c.py").write_text("import hub\ndef fc(): pass\n", encoding="utf-8")

    idx = build(tmp_path)
    assert {"Engine", "start"} <= {s.name for s in idx.files["src/core.rs"].symbols}
    assert {"Server", "Serve"} <= {s.name for s in idx.files["server.go"].symbols}

    graph = DependencyGraph(idx)
    assert "src/core.rs" in graph.imports_of("src/main.rs")

    ranks = graph.pagerank()
    assert ranks["hub.py"] > ranks["a.py"]
    assert ranks["hub.py"] > ranks["b.py"]

    rmap = ContextManager(tmp_path).repo_map(budget=4000)
    assert "hub.py" in rmap
    assert "CoreHub" in rmap


async def test_native_mcp_stdio_client_and_tool_bridge(tmp_path: Path):
    # Tiny standalone JSON-RPC 2.0 MCP server over stdio
    server_script = tmp_path / "fake_mcp_server.py"
    server_script.write_text(
        """
import json, sys

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {}}}
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
    elif method == "tools/list":
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "echo_upper",
                        "description": "Echo text in uppercase",
                        "inputSchema": {
                            "type": "object",
                            "properties": {"text": {"type": "string"}},
                            "required": ["text"],
                        },
                    }
                ]
            },
        }
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
    elif method == "tools/call":
        args = msg.get("params", {}).get("arguments", {})
        out = str(args.get("text", "")).upper()
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": out}], "isError": False},
        }
        sys.stdout.write(json.dumps(resp) + "\\n")
        sys.stdout.flush()
""",
        encoding="utf-8",
    )

    cfg = ForgexConfig(
        mcp=MCPConfig(
            enabled=True,
            servers={
                "demo": MCPServerConfig(
                    transport="stdio",
                    command=sys.executable,
                    args=[str(server_script)],
                    timeout_seconds=10.0,
                )
            },
        )
    )

    registry = build_tool_registry()
    manager = await attach_mcp_tools(registry, cfg)
    try:
        assert registry.get("mcp__demo__echo_upper") is not None
        ctx = create_context(workspace=tmp_path, config=cfg, agent=AgentRole.BUILDER)
        ex = ToolExecutor(
            registry=registry,
            permissions=permission_set_for(AgentRole.BUILDER),
            context=ctx,
        )
        res = await ex.execute(
            ToolCall(name="mcp__demo__echo_upper", arguments={"text": "forgex mcp works"})
        )
        assert res.ok, res.error
        assert res.output == "FORGEX MCP WORKS"
    finally:
        await manager.aclose()
