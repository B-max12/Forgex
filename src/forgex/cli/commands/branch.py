"""`forgex branch` / `forgex accept` / `forgex discard` — isolated feature branch workflow."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Annotated

import typer

from forgex.cli.ui import JsonFlag, PlainFlag, ui_from
from forgex.orchestration.branches import BranchIsolationManager
from forgex.schemas.error import ProjectError
from forgex.utils.paths import find_project_root

app = typer.Typer(no_args_is_help=True, help="Manage isolated FORGEX feature branches.")


def _resolve_root() -> Path:
    root = find_project_root() or Path.cwd()
    return root


@app.command("start")
def start_command(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Task description or slug for the isolated branch")],
    json_out: JsonFlag = False,
    plain: PlainFlag = False,
) -> None:
    """Start an isolated forgex/<slug> branch to protect your main branch."""
    ui = ui_from(ctx, json_out=json_out, plain=plain)
    mgr = BranchIsolationManager(_resolve_root())
    session = mgr.start(name)
    ui.data(asdict(session))
    ui.ok(f"Switched to isolated branch '{session.branch}' (base: {session.base_branch})")


@app.command("status")
def status_command(
    ctx: typer.Context,
    json_out: JsonFlag = False,
    plain: PlainFlag = False,
) -> None:
    """Show the active isolated FORGEX branch session, if any."""
    ui = ui_from(ctx, json_out=json_out, plain=plain)
    mgr = BranchIsolationManager(_resolve_root())
    session = mgr.active_session()
    if session is None:
        ui.data({"active": False, "current_branch": mgr.current_branch()})
        ui.text(f"No active FORGEX branch session (current git branch: {mgr.current_branch() or 'none'}).")
        return
    ui.data({"active": True, **asdict(session)})
    ui.text(
        f"Active isolated branch: {session.branch}\n"
        f"Base branch: {session.base_branch}\n"
        f"Request: {session.request}"
    )


@app.command("accept")
def accept_command(
    ctx: typer.Context,
    squash: Annotated[bool, typer.Option("--squash/--no-squash", help="Squash-merge changes into base branch.")] = True,
    message: Annotated[str | None, typer.Option("--message", "-m", help="Custom merge commit message.")] = None,
    json_out: JsonFlag = False,
    plain: PlainFlag = False,
) -> None:
    """Accept and merge the active FORGEX isolated branch into its base branch."""
    ui = ui_from(ctx, json_out=json_out, plain=plain)
    mgr = BranchIsolationManager(_resolve_root())
    ok, detail = mgr.accept(squash=squash, message=message)
    ui.data({"ok": ok, "detail": detail})
    if not ok:
        raise ProjectError(detail)
    ui.ok(detail)


@app.command("discard")
def discard_command(
    ctx: typer.Context,
    json_out: JsonFlag = False,
    plain: PlainFlag = False,
) -> None:
    """Discard the active FORGEX isolated branch and restore the base branch."""
    ui = ui_from(ctx, json_out=json_out, plain=plain)
    mgr = BranchIsolationManager(_resolve_root())
    ok, detail = mgr.discard()
    ui.data({"ok": ok, "detail": detail})
    if not ok:
        raise ProjectError(detail)
    ui.ok(detail)
