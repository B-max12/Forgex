"""Smart git branch isolation & workspace mismatch guard.

Protects the user's primary branch (e.g. main) by running autonomous builds
on an isolated ``forgex/<slug>`` branch with one-command ``accept`` / ``discard``.
"""

from __future__ import annotations

import json
import re
import subprocess
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from forgex.schemas.error import ProjectError

BRANCH_META_FILE = "branch.json"

_NEW_APP_RE = re.compile(
    r"\b(?:make|build|create|scaffold|generate)\s+(?:me\s+)?(?:a\s+|an\s+)?(?:new\s+)?(?:clone\s+of|website|web\s+app|app|game|portfolio|landing\s+page|dashboard|bot|cli)\b",
    re.IGNORECASE,
)


def slugify_request(request: str, *, max_len: int = 36) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", request.lower()).strip("-")
    if not cleaned:
        cleaned = "task"
    return cleaned[:max_len].strip("-") or "task"


def _git(workspace: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        check=False,
    )


def detect_workspace_mismatch(workspace: Path, request: str) -> str | None:
    """Detect when a user asks to scaffold a brand-new unrelated app inside $HOME
    or inside an existing populated repository."""
    ws = Path(workspace).resolve()
    try:
        if ws == Path.home().resolve():
            return (
                f"Workspace is your home directory ({ws}). Consider running inside a dedicated "
                "project folder (e.g. `mkdir my-app && cd my-app`)."
            )
    except RuntimeError:
        pass

    if not _NEW_APP_RE.search(request):
        return None

    has_existing_manifest = any(
        (ws / marker).exists()
        for marker in ("pyproject.toml", "package.json", "Cargo.toml", "go.mod", "pom.xml")
    )
    has_src_tree = (ws / "src").is_dir() or (ws / "lib").is_dir()
    if has_existing_manifest and has_src_tree:
        repo_name = ws.name.lower()
        if repo_name and repo_name not in request.lower():
            return (
                f"You are asking to build a new app inside existing codebase '{ws.name}'. "
                "Use `forgex branch start` (or `--isolate-branch`) to protect your current branch, "
                "or switch to a fresh directory with `cd <dir>`."
            )
    return None


@dataclass
class BranchSession:
    branch: str
    base_branch: str
    request: str
    created_at: str


class BranchIsolationManager:
    """Manages isolated ``forgex/*`` feature branches with accept/discard flows."""

    def __init__(self, workspace: Path) -> None:
        self.workspace = Path(workspace).resolve()
        self._meta_path = self.workspace / ".forgex" / BRANCH_META_FILE

    def is_git_repo(self) -> bool:
        return (self.workspace / ".git").exists()

    def current_branch(self) -> str | None:
        if not self.is_git_repo():
            return None
        proc = _git(self.workspace, "rev-parse", "--abbrev-ref", "HEAD")
        if proc.returncode != 0:
            return None
        name = proc.stdout.strip()
        return name if name and name != "HEAD" else None

    def has_commits(self) -> bool:
        if not self.is_git_repo():
            return False
        return _git(self.workspace, "rev-parse", "--verify", "HEAD").returncode == 0

    def active_session(self) -> BranchSession | None:
        if not self._meta_path.is_file():
            return None
        try:
            raw = json.loads(self._meta_path.read_text(encoding="utf-8"))
            return BranchSession(**raw)
        except Exception:
            return None

    def _save_session(self, session: BranchSession) -> None:
        self._meta_path.parent.mkdir(parents=True, exist_ok=True)
        self._meta_path.write_text(json.dumps(asdict(session), indent=2), encoding="utf-8")

    def _clear_session(self) -> None:
        try:
            self._meta_path.unlink(missing_ok=True)
        except OSError:
            pass

    def start(self, request: str) -> BranchSession:
        """Create and check out an isolated ``forgex/<slug>-<id>`` branch."""
        if not self.is_git_repo():
            raise ProjectError("Branch isolation requires a git repository.")
        if not self.has_commits():
            raise ProjectError("Git repository has no commits yet; commit initial state before branching.")

        existing = self.active_session()
        curr = self.current_branch()
        if existing and curr == existing.branch:
            return existing

        base = curr or "main"
        slug = slugify_request(request)
        branch_name = f"forgex/{slug}-{uuid.uuid4().hex[:6]}"
        proc = _git(self.workspace, "checkout", "-b", branch_name)
        if proc.returncode != 0:
            raise ProjectError(f"Failed to create isolated branch '{branch_name}': {proc.stderr.strip()}")

        session = BranchSession(
            branch=branch_name,
            base_branch=base,
            request=request,
            created_at=datetime.now(UTC).isoformat(),
        )
        self._save_session(session)
        return session

    def accept(self, *, squash: bool = True, message: str | None = None) -> tuple[bool, str]:
        """Merge the isolated FORGEX branch back into its base branch and clean up."""
        session = self.active_session()
        if session is None:
            return False, "No active FORGEX isolated branch session found."

        curr = self.current_branch()
        if curr != session.branch:
            chk = _git(self.workspace, "checkout", session.branch)
            if chk.returncode != 0:
                return False, f"Could not switch to '{session.branch}': {chk.stderr.strip()}"

        # Commit any remaining workspace changes on the isolated branch first
        status = _git(self.workspace, "status", "--porcelain")
        if status.stdout.strip():
            _git(self.workspace, "add", "-A")
            _git(self.workspace, "commit", "-m", f"forgex: finalize {session.branch}")

        chk_base = _git(self.workspace, "checkout", session.base_branch)
        if chk_base.returncode != 0:
            return False, f"Failed to switch back to '{session.base_branch}': {chk_base.stderr.strip()}"

        commit_msg = message or f"forgex: {session.request[:72]}"
        if squash:
            merge_proc = _git(self.workspace, "merge", "--squash", session.branch)
            if merge_proc.returncode != 0:
                return False, f"Squash merge conflict into '{session.base_branch}': {merge_proc.stderr.strip()}"
            # Commit squashed diff if anything staged
            staged = _git(self.workspace, "diff", "--cached", "--quiet")
            if staged.returncode != 0:
                c_proc = _git(self.workspace, "commit", "-m", commit_msg)
                if c_proc.returncode != 0:
                    return False, f"Failed to commit squashed changes: {c_proc.stderr.strip()}"
        else:
            merge_proc = _git(self.workspace, "merge", "--no-ff", "-m", commit_msg, session.branch)
            if merge_proc.returncode != 0:
                return False, f"Merge conflict into '{session.base_branch}': {merge_proc.stderr.strip()}"

        _git(self.workspace, "branch", "-D", session.branch)
        self._clear_session()
        return True, f"Accepted '{session.branch}' into '{session.base_branch}' and removed temporary branch."

    def discard(self) -> tuple[bool, str]:
        """Abort and delete the isolated FORGEX branch, returning cleanly to base branch."""
        session = self.active_session()
        if session is None:
            return False, "No active FORGEX isolated branch session found."

        _git(self.workspace, "reset", "--hard")
        _git(self.workspace, "clean", "-fd")
        chk_base = _git(self.workspace, "checkout", session.base_branch)
        if chk_base.returncode != 0:
            return False, f"Failed to switch back to '{session.base_branch}': {chk_base.stderr.strip()}"

        _git(self.workspace, "branch", "-D", session.branch)
        self._clear_session()
        return True, f"Discarded '{session.branch}' and restored '{session.base_branch}'."
