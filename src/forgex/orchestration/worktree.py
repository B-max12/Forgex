"""Isolated git worktree (and snapshot fallback) manager for parallel DAG tasks & Arena mode."""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from forgex.schemas.task import Task
from forgex.tools.filesystem import IGNORED_DIRS

logger = logging.getLogger("forgex.worktree")


def _safe_label(raw: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", raw).strip("-")[:32] or "worker"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def _snapshot_hashes(root: Path) -> dict[str, str]:
    """Compute relative path -> sha256 digest for all non-ignored workspace files."""
    hashes: dict[str, str] = {}
    root = root.resolve()
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in IGNORED_DIRS for part in rel.parts):
            continue
        try:
            hashes[rel.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
    return hashes


@dataclass
class WorktreePatch:
    written: dict[str, bytes] = field(default_factory=dict)
    deleted: list[str] = field(default_factory=list)

    @property
    def changed_files(self) -> list[str]:
        return sorted(set(self.written.keys()) | set(self.deleted))

    @property
    def total_changed_lines(self) -> int:
        total = 0
        for data in self.written.values():
            total += data.count(b"\n") + 1
        total += len(self.deleted)
        return total


@dataclass
class WorktreeHandle:
    path: Path
    label: str
    is_git_worktree: bool
    baseline_hashes: dict[str, str] = field(default_factory=dict)


def _sync_dirty_workspace_to_worktree(repo_root: Path, wt_path: Path) -> None:
    """Copy any uncommitted modified/untracked files from repo_root into wt_path."""
    proc = _git(repo_root, "status", "--porcelain")
    if proc.returncode != 0 or not proc.stdout.strip():
        return
    for raw_line in proc.stdout.splitlines():
        if len(raw_line) < 4:
            continue
        status_code = raw_line[:2]
        rel = raw_line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1].strip()
        if rel.startswith((".forgex/", ".git/")):
            continue
        src = repo_root / rel
        dst = wt_path / rel
        if "D" in status_code and not src.exists():
            dst.unlink(missing_ok=True)
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def create_isolated_worktree(repo_root: Path, label: str) -> WorktreeHandle:
    """Create an isolated git worktree (or snapshot copy fallback) under .forgex/worktrees/."""
    repo_root = Path(repo_root).resolve()
    wt_root = repo_root / ".forgex" / "worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / f"{_safe_label(label)}-{uuid.uuid4().hex[:8]}"

    has_git = (repo_root / ".git").exists() and _git(repo_root, "rev-parse", "--verify", "HEAD").returncode == 0
    is_git_wt = False

    if has_git:
        proc = _git(repo_root, "worktree", "add", "--detach", str(wt_path), "HEAD")
        if proc.returncode == 0:
            is_git_wt = True
            _sync_dirty_workspace_to_worktree(repo_root, wt_path)
        else:
            logger.debug("git worktree add failed (%s); falling back to directory copy", proc.stderr.strip())

    if not is_git_wt:
        shutil.copytree(
            repo_root,
            wt_path,
            ignore=shutil.ignore_patterns(*IGNORED_DIRS),
            dirs_exist_ok=True,
        )

    baseline = _snapshot_hashes(wt_path)
    return WorktreeHandle(path=wt_path, label=label, is_git_worktree=is_git_wt, baseline_hashes=baseline)


def capture_worktree_changes(handle: WorktreeHandle) -> WorktreePatch:
    """Diff the worktree against its baseline snapshot to extract added/modified/deleted files."""
    current = _snapshot_hashes(handle.path)
    patch = WorktreePatch()

    for rel, digest in current.items():
        if handle.baseline_hashes.get(rel) != digest:
            try:
                patch.written[rel] = (handle.path / rel).read_bytes()
            except OSError:
                continue

    for rel in handle.baseline_hashes:
        if rel not in current:
            patch.deleted.append(rel)

    return patch


def apply_worktree_changes(target_root: Path, patch: WorktreePatch) -> list[str]:
    """Apply a captured WorktreePatch cleanly onto *target_root*."""
    target_root = Path(target_root).resolve()
    applied: list[str] = []

    for rel, content in patch.written.items():
        if rel.startswith((".forgex/", ".git/")):
            continue
        dst = (target_root / rel).resolve()
        try:
            dst.relative_to(target_root)
        except ValueError:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(content)
        applied.append(rel)

    for rel in patch.deleted:
        if rel.startswith((".forgex/", ".git/")):
            continue
        dst = (target_root / rel).resolve()
        try:
            dst.relative_to(target_root)
        except ValueError:
            continue
        if dst.is_file():
            dst.unlink()
            applied.append(rel)

    return sorted(set(applied))


def remove_worktree(repo_root: Path, handle: WorktreeHandle) -> None:
    """Force-remove a temporary worktree and prune git worktree metadata."""
    repo_root = Path(repo_root).resolve()
    if handle.is_git_worktree:
        _git(repo_root, "worktree", "remove", "--force", str(handle.path))
        _git(repo_root, "worktree", "prune")
    if handle.path.exists():
        shutil.rmtree(handle.path, ignore_errors=True)


def select_parallel_wave(ready: list[Task], *, max_parallel: int = 3) -> list[Task]:
    """Select up to *max_parallel* ready tasks whose target files are non-empty and pairwise disjoint.

    Guarantees conflict-free concurrent execution across isolated worktrees.
    If tasks lack declared file lists or overlap, falls back to [ready[0]].
    """
    if len(ready) <= 1 or max_parallel <= 1:
        return ready[:1]

    wave: list[Task] = []
    claimed_files: set[str] = set()

    for task in ready:
        if len(wave) >= max_parallel:
            break
        declared = {f.strip().lstrip("./") for f in task.files if f and f.strip()}
        if not declared:
            # Undeclared file targets could conflict with any sibling task
            if not wave:
                return [task]
            continue
        if declared & claimed_files:
            continue
        wave.append(task)
        claimed_files |= declared

    return wave or ready[:1]
