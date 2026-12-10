from __future__ import annotations

import subprocess
from pathlib import Path

from typer.testing import CliRunner

from forgex.cli.app import app
from forgex.config import load_config
from forgex.context.repo_memory import RepoMemory
from forgex.orchestration.branches import BranchIsolationManager, detect_workspace_mismatch
from forgex.sandbox.permissions import permission_set_for
from forgex.schemas.agent import AgentRole
from forgex.tools import ToolCall, ToolExecutor, build_tool_registry, create_context


def _init_git(root: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=root, check=True)
    (root / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-m", "init", "-q"], cwd=root, check=True)


def test_repo_memory_loads_agents_md_dedups_and_records_lessons(tmp_path: Path):
    (tmp_path / "AGENTS.md").write_text("Always run pytest with -q.\n", encoding="utf-8")
    mem = RepoMemory(tmp_path)

    assert mem.remember("Use pnpm instead of npm in this repo", category="build") is True
    assert mem.remember("use pnpm instead of npm in this repo", category="build") is False

    lesson = mem.record_repair_lesson(
        ["Missing Tailwind v4 import"],
        ["Use @import 'tailwindcss' in styles.css"],
    )
    assert lesson is not None

    ctx = mem.load_context()
    assert "Always run pytest with -q." in ctx
    assert "Use pnpm instead of npm" in ctx
    assert "@import 'tailwindcss'" in ctx


async def test_memory_tools_roundtrip(tmp_path: Path):
    ctx = create_context(workspace=tmp_path, config=load_config(), agent=AgentRole.BUILDER)
    ex = ToolExecutor(
        registry=build_tool_registry(),
        permissions=permission_set_for(AgentRole.BUILDER),
        context=ctx,
    )
    w = await ex.execute(
        ToolCall(
            name="remember_project_fact",
            arguments={"rule": "Run ruff check before committing", "category": "lint"},
        )
    )
    assert w.ok, w.error

    r = await ex.execute(ToolCall(name="read_project_memory", arguments={}))
    assert r.ok
    assert "Run ruff check before committing" in r.output


def test_branch_isolation_accept_and_discard(tmp_path: Path):
    _init_git(tmp_path)
    mgr = BranchIsolationManager(tmp_path)

    # Start -> modify -> accept (squash merge back to main)
    session = mgr.start("add dark mode")
    assert session.branch.startswith("forgex/add-dark-mode-")
    assert mgr.current_branch() == session.branch

    (tmp_path / "theme.css").write_text("body { background: #111; }\n", encoding="utf-8")
    ok, msg = mgr.accept(squash=True)
    assert ok, msg
    assert mgr.current_branch() == "main"
    assert (tmp_path / "theme.css").is_file()
    assert mgr.active_session() is None

    # Start -> modify -> discard
    session2 = mgr.start("experimental rewrite")
    (tmp_path / "bad.txt").write_text("oops", encoding="utf-8")
    ok2, msg2 = mgr.discard()
    assert ok2, msg2
    assert mgr.current_branch() == "main"
    assert not (tmp_path / "bad.txt").exists()


def test_workspace_mismatch_guard(tmp_path: Path):
    repo = tmp_path / "MyExistingTool"
    (repo / "src").mkdir(parents=True)
    (repo / "pyproject.toml").write_text('[project]\nname="tool"\n', encoding="utf-8")

    warn = detect_workspace_mismatch(repo, "make a clone of google home page")
    assert warn is not None and "MyExistingTool" in warn

    # Modifying the repo itself should NOT trigger mismatch
    assert detect_workspace_mismatch(repo, "fix bug in MyExistingTool parser") is None


def test_new_cli_commands_help():
    runner = CliRunner()
    for cmd in ("branch", "accept", "discard", "memory"):
        res = runner.invoke(app, [cmd, "--help"])
        assert res.exit_code == 0, (cmd, res.output)
