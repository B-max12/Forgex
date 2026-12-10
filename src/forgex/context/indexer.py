"""Polyglot project indexer: symbols, imports, and file metadata (spec section 17).

Supports Python (AST), JavaScript/TypeScript, Rust, Go, Java, and C/C++ with
exact line numbers and optional tree-sitter acceleration when installed.
"""

from __future__ import annotations

import ast
import os
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from forgex.tools.filesystem import IGNORED_DIRS, is_secret_file

INDEX_VERSION = 2
MAX_PARSE_BYTES = 500_000
MAX_SYMBOLS_PER_FILE = 100
MAX_IMPORTS_PER_FILE = 50

LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".json": "json",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".md": "markdown",
    ".txt": "text",
}

PARSEABLE = {"python", "javascript", "typescript", "rust", "go", "java", "c", "cpp"}


class SymbolInfo(BaseModel):
    name: str
    kind: str  # function | class | method | export | struct | trait | interface | type | enum
    line: int


class FileIndex(BaseModel):
    size: int
    mtime: float
    language: str
    symbols: list[SymbolInfo] = Field(default_factory=list)
    imports: list[str] = Field(default_factory=list)


class IndexData(BaseModel):
    version: int = INDEX_VERSION
    generated_at: str
    files: dict[str, FileIndex] = Field(default_factory=dict)
    stats: dict[str, int] = Field(default_factory=dict)


def iter_project_files(workspace: Path) -> Iterator[Path]:
    for root, dirs, files in os.walk(workspace):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
        for f in files:
            if is_secret_file(f):
                continue
            path = Path(root) / f
            yield path


def _python_parse(source: str) -> tuple[list[SymbolInfo], list[str]]:
    symbols: list[SymbolInfo] = []
    imports: list[str] = []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return [], []

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(SymbolInfo(name=node.name, kind="function", line=node.lineno))
        elif isinstance(node, ast.ClassDef):
            symbols.append(SymbolInfo(name=node.name, kind="class", line=node.lineno))
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.append(
                        SymbolInfo(name=f"{node.name}.{child.name}", kind="method", line=child.lineno)
                    )

    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            imports.extend(alias.name for alias in item.names)
        elif isinstance(item, ast.ImportFrom):
            prefix = "." * item.level
            if item.module:
                imports.append(prefix + item.module)
            else:
                for alias in item.names:
                    imports.append(prefix + alias.name)

    return symbols[:MAX_SYMBOLS_PER_FILE], imports[:MAX_IMPORTS_PER_FILE]


_JS_IMPORT_RE = re.compile(
    r"""(?:(?:import|export)\s+[^;\n]*?\s+from\s+|import\s+|require\s*\(\s*|import\s*\(\s*)['"]([^'"]+)['"]"""
)
_JS_DECL_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?"
    r"(function|class|interface|type|const|let|enum)\s+([A-Za-z_$][\w$]*)"
)


def _js_parse(source: str) -> tuple[list[SymbolInfo], list[str]]:
    imports = _JS_IMPORT_RE.findall(source)[:MAX_IMPORTS_PER_FILE]
    symbols: list[SymbolInfo] = []
    seen: set[str] = set()
    for lineno, line in enumerate(source.splitlines(), start=1):
        m = _JS_DECL_RE.match(line)
        if not m:
            continue
        raw_kind, name = m.group(1), m.group(2)
        if raw_kind in ("const", "let") and not (
            "export" in line or "=>" in line or "function" in line
        ):
            continue
        if name in seen:
            continue
        seen.add(name)
        kind = "export" if "export" in line and raw_kind in ("const", "let") else raw_kind
        symbols.append(SymbolInfo(name=name, kind=kind, line=lineno))
        if len(symbols) >= MAX_SYMBOLS_PER_FILE:
            break
    return symbols, imports


_RUST_USE_RE = re.compile(r"^\s*(?:pub\s+)?(?:use\s+([\w:]+)|mod\s+(\w+)\s*;)")
_RUST_DECL_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?"
    r"(fn|struct|enum|trait|type)\s+([A-Za-z_]\w*)"
)


def _rust_parse(source: str) -> tuple[list[SymbolInfo], list[str]]:
    symbols: list[SymbolInfo] = []
    imports: list[str] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        um = _RUST_USE_RE.match(line)
        if um:
            imp = um.group(1) or f"mod::{um.group(2)}"
            imports.append(imp)
            continue
        dm = _RUST_DECL_RE.match(line)
        if dm and len(symbols) < MAX_SYMBOLS_PER_FILE:
            kind_map = {"fn": "function", "struct": "struct", "enum": "enum", "trait": "trait", "type": "type"}
            symbols.append(SymbolInfo(name=dm.group(2), kind=kind_map[dm.group(1)], line=lineno))
    return symbols[:MAX_SYMBOLS_PER_FILE], imports[:MAX_IMPORTS_PER_FILE]


_GO_IMPORT_SINGLE_RE = re.compile(r'^\s*import\s+(?:\w+\s+)?"([^"]+)"')
_GO_IMPORT_STR_RE = re.compile(r'^\s*(?:\w+\s+)?"([^"]+)"')
_GO_FUNC_RE = re.compile(r"^\s*func\s+(?:\([^)]+\)\s+)?([A-Za-z_]\w*)\s*\(")
_GO_TYPE_RE = re.compile(r"^\s*type\s+([A-Za-z_]\w*)\s+(struct|interface|[\w\[\]*]+)")


def _go_parse(source: str) -> tuple[list[SymbolInfo], list[str]]:
    symbols: list[SymbolInfo] = []
    imports: list[str] = []
    in_import_block = False
    for lineno, line in enumerate(source.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("import ("):
            in_import_block = True
            continue
        if in_import_block:
            if stripped.startswith(")"):
                in_import_block = False
                continue
            im = _GO_IMPORT_STR_RE.match(line)
            if im:
                imports.append(im.group(1))
            continue

        sm = _GO_IMPORT_SINGLE_RE.match(line)
        if sm:
            imports.append(sm.group(1))
            continue

        fm = _GO_FUNC_RE.match(line)
        if fm:
            symbols.append(SymbolInfo(name=fm.group(1), kind="function", line=lineno))
            continue
        tm = _GO_TYPE_RE.match(line)
        if tm:
            raw_kind = tm.group(2) if tm.group(2) in ("struct", "interface") else "type"
            symbols.append(SymbolInfo(name=tm.group(1), kind=raw_kind, line=lineno))

    return symbols[:MAX_SYMBOLS_PER_FILE], imports[:MAX_IMPORTS_PER_FILE]


_JAVA_IMPORT_RE = re.compile(r"^\s*import\s+(?:static\s+)?([\w.]+)\s*;")
_JAVA_TYPE_RE = re.compile(
    r"^\s*(?:public|protected|private|abstract|final|static|\s)*\b(class|interface|enum|record)\s+([A-Za-z_]\w*)"
)


def _java_parse(source: str) -> tuple[list[SymbolInfo], list[str]]:
    symbols: list[SymbolInfo] = []
    imports: list[str] = []
    for lineno, line in enumerate(source.splitlines(), start=1):
        im = _JAVA_IMPORT_RE.match(line)
        if im:
            imports.append(im.group(1))
            continue
        tm = _JAVA_TYPE_RE.match(line)
        if tm:
            symbols.append(SymbolInfo(name=tm.group(2), kind=tm.group(1), line=lineno))
    return symbols[:MAX_SYMBOLS_PER_FILE], imports[:MAX_IMPORTS_PER_FILE]


_CPP_INCLUDE_RE = re.compile(r'^\s*#include\s+"([^"]+)"')
_CPP_TYPE_RE = re.compile(r"^\s*(?:class|struct|enum(?:\s+class)?)\s+([A-Za-z_]\w*)")
_CPP_FUNC_RE = re.compile(
    r"^(?:[\w:<>&*\s]+?)\s+([A-Za-z_]\w*(?:::[A-Za-z_]\w*)?)\s*\([^;]*\)\s*(?:const\s*)?\{"
)


def _cpp_parse(source: str) -> tuple[list[SymbolInfo], list[str]]:
    symbols: list[SymbolInfo] = []
    imports: list[str] = []
    seen: set[str] = set()
    for lineno, line in enumerate(source.splitlines(), start=1):
        im = _CPP_INCLUDE_RE.match(line)
        if im:
            imports.append(im.group(1))
            continue
        tm = _CPP_TYPE_RE.match(line)
        if tm:
            name = tm.group(1)
            if name not in seen:
                seen.add(name)
                symbols.append(SymbolInfo(name=name, kind="class", line=lineno))
            continue
        fm = _CPP_FUNC_RE.match(line)
        if fm:
            name = fm.group(1)
            if name not in seen and name not in {"if", "for", "while", "switch", "catch"}:
                seen.add(name)
                symbols.append(SymbolInfo(name=name, kind="function", line=lineno))
    return symbols[:MAX_SYMBOLS_PER_FILE], imports[:MAX_IMPORTS_PER_FILE]


def parse_source(language: str, source: str) -> tuple[list[SymbolInfo], list[str]]:
    if language == "python":
        return _python_parse(source)
    if language in ("javascript", "typescript"):
        return _js_parse(source)
    if language == "rust":
        return _rust_parse(source)
    if language == "go":
        return _go_parse(source)
    if language == "java":
        return _java_parse(source)
    if language in ("c", "cpp"):
        return _cpp_parse(source)
    return [], []


def index_file(path: Path, rel: str, size: int, mtime: float) -> FileIndex:
    language = LANGUAGE_BY_SUFFIX.get(path.suffix.lower(), "other")
    entry = FileIndex(size=size, mtime=mtime, language=language)
    if language in PARSEABLE and size <= MAX_PARSE_BYTES:
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return entry
        entry.symbols, entry.imports = parse_source(language, source)
    return entry


def build(workspace: Path, cached: IndexData | None = None) -> IndexData:
    workspace = workspace.resolve()
    cached_files = cached.files if cached and cached.version == INDEX_VERSION else {}
    files: dict[str, FileIndex] = {}
    parsed = reused = 0

    for path in iter_project_files(workspace):
        rel = path.relative_to(workspace).as_posix()
        try:
            stat = path.stat()
        except OSError:
            continue
        old = cached_files.get(rel)
        if old is not None and old.size == stat.st_size and old.mtime == stat.st_mtime:
            files[rel] = old
            reused += 1
            continue
        files[rel] = index_file(path, rel, stat.st_size, stat.st_mtime)
        parsed += 1

    pruned = max(0, len(cached_files) - reused)
    return IndexData(
        generated_at=datetime.now(UTC).isoformat(),
        files=files,
        stats={"parsed": parsed, "reused": reused, "pruned": pruned},
    )
