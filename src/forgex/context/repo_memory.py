"""Episodic self-learning repository memory (.forgex/memory.md + AGENTS.md / CLAUDE.md).

Loads enduring project conventions and automatically records lessons learned
whenever a self-healing repair loop resolves a failure, so FORGEX gets smarter
on every run inside a repository.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from pathlib import Path

from forgex.utils.redact import redact_patterns

logger = logging.getLogger("forgex.memory")

MEMORY_HEADER = """# FORGEX Repository Memory

Project conventions, build/test quirks, and lessons learned automatically by FORGEX.
You can edit this file freely — FORGEX injects it into Architect, Builder, and Expert Coder context.
"""

_INSTRUCTION_FILES = ("AGENTS.md", "CLAUDE.md")


def _normalize_rule(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip()).lower()


class RepoMemory:
    """Manages reading AGENTS.md / CLAUDE.md and reading/writing .forgex/memory.md."""

    def __init__(self, workspace: Path, *, max_entries: int = 50) -> None:
        self.workspace = Path(workspace).resolve()
        self.max_entries = max(5, max_entries)
        self.memory_path = self.workspace / ".forgex" / "memory.md"

    def entries(self) -> list[str]:
        """Return bulleted memory entries stored in .forgex/memory.md."""
        if not self.memory_path.is_file():
            return []
        try:
            text = self.memory_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        result: list[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("- "):
                item = stripped[2:].strip()
                if item:
                    result.append(item)
        return result

    def remember(self, rule: str, *, category: str = "lesson") -> bool:
        """Persist a deduplicated, secret-redacted rule into .forgex/memory.md.

        Returns True if newly added, False if already known or empty.
        """
        cleaned = redact_patterns(re.sub(r"\s+", " ", rule).strip())
        if not cleaned or len(cleaned) < 6:
            return False
        if len(cleaned) > 300:
            cleaned = cleaned[:297] + "..."

        existing = self.entries()
        norm_new = _normalize_rule(cleaned)
        for item in existing:
            # Strip optional leading [category] tag for dedup comparison
            bare = re.sub(r"^\[[^\]]+\]\s*", "", item)
            if _normalize_rule(bare) == norm_new or _normalize_rule(item) == norm_new:
                return False

        stamp = datetime.now(UTC).strftime("%Y-%m-%d")
        tagged = f"[{category} {stamp}] {cleaned}"
        existing.append(tagged)
        if len(existing) > self.max_entries:
            existing = existing[-self.max_entries :]

        try:
            self.memory_path.parent.mkdir(parents=True, exist_ok=True)
            body = MEMORY_HEADER.rstrip() + "\n\n" + "\n".join(f"- {e}" for e in existing) + "\n"
            self.memory_path.write_text(body, encoding="utf-8")
            return True
        except OSError as exc:
            logger.warning("Failed to persist repository memory: %s", exc)
            return False

    def record_repair_lesson(
        self,
        required_changes: list[str],
        improvements: list[str] | None = None,
    ) -> str | None:
        """Distill and persist a concise rule after a repair loop resolves failures."""
        cause = next((c.strip() for c in required_changes if c and c.strip()), "")
        fix = next((i.strip() for i in (improvements or []) if i and i.strip()), "")
        if not cause and not fix:
            return None
        if cause and fix:
            lesson = f"When encountering '{cause[:110]}': {fix[:140]}"
        elif fix:
            lesson = fix[:220]
        else:
            lesson = f"Watch out for: {cause[:220]}"

        if self.remember(lesson, category="repair"):
            return lesson
        return None

    def load_context(self, *, budget: int = 4_000) -> str:
        """Assemble bounded context from AGENTS.md, CLAUDE.md, and .forgex/memory.md."""
        sections: list[str] = []
        remaining = budget

        for fname in _INSTRUCTION_FILES:
            if remaining <= 100:
                break
            fpath = self.workspace / fname
            if not fpath.is_file():
                continue
            try:
                raw = redact_patterns(fpath.read_text(encoding="utf-8", errors="replace").strip())
            except OSError:
                continue
            if not raw:
                continue
            if len(raw) > remaining:
                raw = raw[:remaining] + "\n... [truncated]"
            sections.append(f"### {fname}\n{raw}")
            remaining -= len(raw)

        items = self.entries()
        if items and remaining > 100:
            mem_lines = "\n".join(f"- {e}" for e in items[-25:])
            if len(mem_lines) > remaining:
                mem_lines = mem_lines[:remaining] + "\n... [truncated]"
            sections.append(f"### Learned Repository Memory (.forgex/memory.md)\n{mem_lines}")

        return "\n\n".join(sections)
