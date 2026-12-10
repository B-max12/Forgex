"""`forgex memory` — view and add episodic repository memory rules."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from forgex.cli.ui import JsonFlag, PlainFlag, ui_from
from forgex.context.repo_memory import RepoMemory
from forgex.utils.paths import find_project_root

app = typer.Typer(no_args_is_help=True, help="Inspect and update repository memory (.forgex/memory.md).")


@app.command("show")
def show_command(
    ctx: typer.Context,
    json_out: JsonFlag = False,
    plain: PlainFlag = False,
) -> None:
    """Show AGENTS.md, CLAUDE.md, and learned .forgex/memory.md rules."""
    ui = ui_from(ctx, json_out=json_out, plain=plain)
    root = find_project_root() or Path.cwd()
    mem = RepoMemory(root)
    rendered = mem.load_context(budget=8_000)
    ui.data({"entries": mem.entries(), "context": rendered})
    ui.text(escape(rendered) if rendered else "(no repository memory recorded yet)")


@app.command("add")
def add_command(
    ctx: typer.Context,
    rule: Annotated[str, typer.Argument(help="Concise reusable project rule to remember")],
    category: Annotated[str, typer.Option("--category", "-c", help="Rule category tag")] = "convention",
    json_out: JsonFlag = False,
    plain: PlainFlag = False,
) -> None:
    """Save a project convention or quirk into .forgex/memory.md."""
    ui = ui_from(ctx, json_out=json_out, plain=plain)
    root = find_project_root() or Path.cwd()
    mem = RepoMemory(root)
    added = mem.remember(rule, category=category)
    ui.data({"added": added, "rule": rule, "category": category})
    if added:
        ui.ok(f"Added memory rule ({escape(category)}): {escape(rule)}")
    else:
        ui.text("Rule already recorded in .forgex/memory.md.")
