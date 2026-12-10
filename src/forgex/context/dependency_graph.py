"""Polyglot import dependency graph with PageRank centrality (spec section 17)."""

from __future__ import annotations

import posixpath
from collections import defaultdict, deque
from typing import Any

from forgex.context.indexer import IndexData


def _match(files: dict[str, Any], candidates: list[str]) -> str | None:
    for c in candidates:
        if c in files:
            return c
    for c in candidates:
        matching = [f for f in files if f.endswith("/" + c) or f == c]
        if matching:
            return min(matching, key=len)
    return None


def _resolve_python(imp: str, importer_rel: str, files: dict[str, Any]) -> str | None:
    importer_dir = posixpath.dirname(importer_rel)
    if imp.startswith("."):
        level = len(imp) - len(imp.lstrip("."))
        sub = imp.lstrip(".").replace(".", "/")
        target_dir = importer_dir
        for _ in range(level - 1):
            target_dir = posixpath.dirname(target_dir)
        base = posixpath.normpath(posixpath.join(target_dir, sub)) if sub else target_dir
        return _match(files, [f"{base}.py", f"{base}/__init__.py"])

    base = imp.replace(".", "/")
    return _match(files, [f"{base}.py", f"{base}/__init__.py"])


def _resolve_js(imp: str, importer_rel: str, files: dict[str, Any]) -> str | None:
    if not imp.startswith("."):
        return None
    importer_dir = posixpath.dirname(importer_rel)
    base = posixpath.normpath(posixpath.join(importer_dir, imp))
    candidates = [
        base,
        f"{base}.js",
        f"{base}.jsx",
        f"{base}.ts",
        f"{base}.tsx",
        f"{base}/index.js",
        f"{base}/index.ts",
    ]
    return _match(files, candidates)


def _resolve_rust(imp: str, importer_rel: str, files: dict[str, Any]) -> str | None:
    importer_dir = posixpath.dirname(importer_rel)
    if imp.startswith("mod::"):
        mod_name = imp[5:]
        base = posixpath.normpath(posixpath.join(importer_dir, mod_name))
        return _match(files, [f"{base}.rs", f"{base}/mod.rs"])
    if imp.startswith("crate::"):
        parts = imp[7:].split("::")
        for cut in range(len(parts), 0, -1):
            sub = "/".join(parts[:cut])
            hit = _match(files, [f"src/{sub}.rs", f"src/{sub}/mod.rs", f"{sub}.rs"])
            if hit:
                return hit
    return None


def _resolve_go(imp: str, importer_rel: str, files: dict[str, Any]) -> str | None:
    parts = [p for p in imp.split("/") if p]
    if not parts:
        return None
    suffix = parts[-1]
    for f in sorted(files):
        if f.endswith(".go") and f != importer_rel:
            d = posixpath.dirname(f)
            if d == suffix or d.endswith("/" + suffix):
                return f
    return None


def _resolve_java(imp: str, importer_rel: str, files: dict[str, Any]) -> str | None:
    rel = imp.replace(".", "/") + ".java"
    return _match(files, [rel])


def _resolve_cpp(imp: str, importer_rel: str, files: dict[str, Any]) -> str | None:
    importer_dir = posixpath.dirname(importer_rel)
    joined = posixpath.normpath(posixpath.join(importer_dir, imp))
    return _match(files, [joined, imp])


class DependencyGraph:
    def __init__(self, index: IndexData) -> None:
        self._index = index
        self._imports: dict[str, list[str]] = defaultdict(list)
        self._importers: dict[str, list[str]] = defaultdict(list)
        self._pagerank_cache: dict[str, float] | None = None
        self._build_graph()

    def _build_graph(self) -> None:
        files = self._index.files
        for rel_path, entry in files.items():
            for raw_import in entry.imports:
                target = None
                if entry.language == "python":
                    target = _resolve_python(raw_import, rel_path, files)
                elif entry.language in ("javascript", "typescript"):
                    target = _resolve_js(raw_import, rel_path, files)
                elif entry.language == "rust":
                    target = _resolve_rust(raw_import, rel_path, files)
                elif entry.language == "go":
                    target = _resolve_go(raw_import, rel_path, files)
                elif entry.language == "java":
                    target = _resolve_java(raw_import, rel_path, files)
                elif entry.language in ("c", "cpp"):
                    target = _resolve_cpp(raw_import, rel_path, files)

                if target and target != rel_path:
                    if target not in self._imports[rel_path]:
                        self._imports[rel_path].append(target)
                    if rel_path not in self._importers[target]:
                        self._importers[target].append(rel_path)

    def imports_of(self, file: str, max_depth: int = 1) -> dict[str, int]:
        results: dict[str, int] = {}
        queue: deque[tuple[str, int]] = deque([(file, 0)])
        seen = {file}

        while queue:
            curr, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for target in self._imports.get(curr, []):
                if target not in seen:
                    seen.add(target)
                    results[target] = depth + 1
                    queue.append((target, depth + 1))
        return results

    def importers_of(self, file: str, max_depth: int = 1) -> dict[str, int]:
        results: dict[str, int] = {}
        queue: deque[tuple[str, int]] = deque([(file, 0)])
        seen = {file}

        while queue:
            curr, depth = queue.popleft()
            if depth >= max_depth:
                continue
            for importer in self._importers.get(curr, []):
                if importer not in seen:
                    seen.add(importer)
                    results[importer] = depth + 1
                    queue.append((importer, depth + 1))
        return results

    def pagerank(self, *, damping: float = 0.85, iterations: int = 20) -> dict[str, float]:
        """Compute structural PageRank importance across all indexed files.

        Files imported by many other core files receive higher rank, surfacing the
        true architectural backbone of the repository.
        """
        if self._pagerank_cache is not None and damping == 0.85 and iterations == 20:
            return dict(self._pagerank_cache)

        nodes = list(self._index.files.keys())
        n = len(nodes)
        if n == 0:
            return {}

        ranks: dict[str, float] = {node: 1.0 / n for node in nodes}
        base = (1.0 - damping) / n

        for _ in range(iterations):
            dangling_sum = sum(
                ranks[node] for node in nodes if not self._imports.get(node)
            )
            dangling_share = damping * dangling_sum / n
            next_ranks: dict[str, float] = {}
            for node in nodes:
                incoming = 0.0
                for importer in self._importers.get(node, []):
                    out_deg = len(self._imports.get(importer, []))
                    if out_deg > 0:
                        incoming += ranks[importer] / out_deg
                next_ranks[node] = base + dangling_share + damping * incoming
            ranks = next_ranks

        if damping == 0.85 and iterations == 20:
            self._pagerank_cache = dict(ranks)
        return ranks
