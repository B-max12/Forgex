"""Filesystem tools (spec sections 18, 46, 75).

Every agent filesystem operation routes through resolve_in_workspace().
Protected paths (.forgex/, .git/, workspace root) and secret files (.env*, keys)
are guarded. Includes surgical 3-stage edit_file patching, line-range read_file,
symbol-level read_symbol, and pre-commit AST/syntax validation.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import re
import tomllib
from pathlib import Path
from typing import Any

from forgex.sandbox.permissions import Permission
from forgex.schemas.error import PathViolationError, ToolError
from forgex.tools.base import SimpleTool, Tool, ToolCall, ToolContext, ToolResult
from forgex.utils.paths import resolve_in_workspace
from forgex.utils.redact import redact_patterns

IGNORED_DIRS: set[str] = {
    ".git",
    ".forgex",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
}

_SECRET_FILE_PATTERNS = [
    ".env*",
    "*.pem",
    "id_rsa*",
    "id_ed25519*",
    ".npmrc",
    "*.key",
    "*credentials*",
    "*secret*",
]

MAX_READ_BYTES = 200_000
MAX_READ_LINES = 2000
MAX_LIST_COUNT = 500


def is_secret_file(name: str) -> bool:
    lower = name.lower()
    return any(fnmatch.fnmatch(lower, pat) for pat in _SECRET_FILE_PATTERNS)


def validate_syntax(path: Path, content: str) -> str | None:
    """Validate syntax in memory before writing to disk.

    Returns None when valid (or unsupported extension), or a descriptive error string.
    """
    suffix = path.suffix.lower()
    if suffix == ".py":
        try:
            ast.parse(content, filename=path.name)
        except SyntaxError as exc:
            loc = f"line {exc.lineno}" + (f", col {exc.offset}" if exc.offset else "")
            return f"Python SyntaxError at {loc}: {exc.msg}"
    elif suffix == ".json":
        try:
            json.loads(content)
        except json.JSONDecodeError as exc:
            return f"JSON syntax error at line {exc.lineno}, col {exc.colno}: {exc.msg}"
    elif suffix == ".toml":
        try:
            tomllib.loads(content)
        except tomllib.TOMLDecodeError as exc:
            return f"TOML syntax error: {exc}"
    return None


def _leading_ws(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def apply_surgical_edit(
    source: str,
    target: str,
    replacement: str,
    *,
    allow_multiple: bool = False,
) -> tuple[str, str]:
    """Apply a 3-stage surgical patch: exact -> whitespace-normalized -> indentation-adjusted.

    Returns (updated_source, match_strategy). Raises ValueError on miss or ambiguity.
    """
    if not target:
        raise ValueError("edit target must not be empty")

    # Stage 1: Exact substring match
    exact_count = source.count(target)
    if exact_count == 1 or (exact_count > 1 and allow_multiple):
        return source.replace(target, replacement), "exact"
    if exact_count > 1:
        locs: list[int] = []
        pos = 0
        while True:
            idx = source.find(target, pos)
            if idx == -1:
                break
            locs.append(source.count("\n", 0, idx) + 1)
            pos = idx + 1
        line_hint = ", ".join(str(n) for n in locs[:6])
        raise ValueError(
            f"Ambiguous target: matched {exact_count} locations (lines {line_hint}). "
            "Include more surrounding lines for unique context or set allow_multiple=true."
        )

    newline = "\r\n" if "\r\n" in source else "\n"
    had_trailing_nl = source.endswith(("\n", "\r\n"))
    src_lines = source.splitlines()
    tgt_lines = target.splitlines()
    rep_lines = replacement.splitlines()
    n_tgt = len(tgt_lines)

    if n_tgt == 0 or n_tgt > len(src_lines):
        raise ValueError(
            "Target block not found in file. Read the file first to inspect its exact contents."
        )

    # Stage 2: Trailing-whitespace & CRLF normalized match
    norm_tgt = [ln.rstrip() for ln in tgt_lines]
    norm_matches: list[int] = []
    for i in range(len(src_lines) - n_tgt + 1):
        if [ln.rstrip() for ln in src_lines[i : i + n_tgt]] == norm_tgt:
            norm_matches.append(i)

    if len(norm_matches) == 1 or (len(norm_matches) > 1 and allow_multiple):
        out_lines = list(src_lines)
        for idx in reversed(norm_matches):
            out_lines[idx : idx + n_tgt] = rep_lines
        joined = newline.join(out_lines) + (newline if had_trailing_nl and out_lines else "")
        return joined, "whitespace_normalized"
    if len(norm_matches) > 1:
        line_hint = ", ".join(str(i + 1) for i in norm_matches[:6])
        raise ValueError(
            f"Ambiguous whitespace-normalized target: matched {len(norm_matches)} locations "
            f"(lines {line_hint}). Include more context."
        )

    # Stage 3: Indentation-preserving fuzzy match
    stripped_tgt = [ln.strip() for ln in tgt_lines]
    if any(stripped_tgt):
        fuzzy_matches: list[int] = []
        for i in range(len(src_lines) - n_tgt + 1):
            if [ln.strip() for ln in src_lines[i : i + n_tgt]] == stripped_tgt:
                fuzzy_matches.append(i)

        if len(fuzzy_matches) == 1 or (len(fuzzy_matches) > 1 and allow_multiple):
            # Compute indentation shift from first non-empty line
            tgt_anchor = next((ln for ln in tgt_lines if ln.strip()), "")
            tgt_indent = len(_leading_ws(tgt_anchor).expandtabs(4))

            out_lines = list(src_lines)
            for idx in reversed(fuzzy_matches):
                src_anchor = next((ln for ln in src_lines[idx : idx + n_tgt] if ln.strip()), "")
                src_ws = _leading_ws(src_anchor)
                src_indent = len(src_ws.expandtabs(4))
                delta = src_indent - tgt_indent

                adjusted_rep: list[str] = []
                for r_ln in rep_lines:
                    if not r_ln.strip():
                        adjusted_rep.append("")
                        continue
                    cur_indent = len(_leading_ws(r_ln).expandtabs(4))
                    new_indent = max(0, cur_indent + delta)
                    adjusted_rep.append((" " * new_indent) + r_ln.lstrip(" \t"))
                out_lines[idx : idx + n_tgt] = adjusted_rep

            joined = newline.join(out_lines) + (newline if had_trailing_nl and out_lines else "")
            return joined, "indentation_adjusted"
        if len(fuzzy_matches) > 1:
            line_hint = ", ".join(str(i + 1) for i in fuzzy_matches[:6])
            raise ValueError(
                f"Ambiguous indentation-adjusted target: matched {len(fuzzy_matches)} locations "
                f"(lines {line_hint}). Include more surrounding lines."
            )

    raise ValueError(
        "Target block not found in file (checked exact, whitespace-normalized, and "
        "indentation-adjusted matching). Use read_file to inspect current lines first."
    )


def _extract_python_symbol(source: str, symbol: str) -> tuple[int, int] | None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    cls_filter: str | None = None
    target_name = symbol
    if "." in symbol:
        cls_filter, _, target_name = symbol.partition(".")

    for node in tree.body:
        if cls_filter is None and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == target_name:
                start = min([node.lineno] + [d.lineno for d in node.decorator_list])
                end = getattr(node, "end_lineno", node.lineno) or node.lineno
                return start, end
        if isinstance(node, ast.ClassDef):
            if cls_filter is not None and node.name != cls_filter:
                continue
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == target_name:
                    start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                    end = getattr(child, "end_lineno", child.lineno) or child.lineno
                    return start, end
    return None


def _extract_brace_symbol(source: str, symbol: str) -> tuple[int, int] | None:
    lines = source.splitlines()
    short_name = symbol.split(".")[-1]
    escaped = re.escape(short_name)
    decl_re = re.compile(
        rf"\b(?:function|class|interface|type|const|let|fn|struct|enum|trait|impl|func|def)\b[^\n;]*?\b{escaped}\b"
        rf"|\b{escaped}\s*\([^;\n]*\)\s*\{{?"
    )

    start_idx: int | None = None
    for idx, line in enumerate(lines):
        if decl_re.search(line):
            start_idx = idx
            break
    if start_idx is None:
        return None

    depth = 0
    saw_open = False
    max_end = min(len(lines), start_idx + 300)
    for idx in range(start_idx, max_end):
        in_str: str | None = None
        esc = False
        for ch in lines[idx]:
            if in_str:
                if ch == in_str and not esc:
                    in_str = None
                esc = (ch == "\\" and not esc)
                continue
            if ch in ('"', "'", "`"):
                in_str = ch
                esc = False
            elif ch == "{":
                depth += 1
                saw_open = True
            elif ch == "}":
                depth = max(0, depth - 1)
                if saw_open and depth == 0:
                    return start_idx + 1, idx + 1
        if not saw_open and lines[idx].rstrip().endswith(";"):
            return start_idx + 1, idx + 1

    return start_idx + 1, min(len(lines), start_idx + 40)


def _resolve_path(ctx: ToolContext, raw: str) -> Path:
    try:
        return resolve_in_workspace(ctx.workspace, raw)
    except PathViolationError as exc:
        raise ToolError(str(exc)) from exc
    except (ValueError, OSError) as exc:
        raise ToolError(f"invalid path: {exc}") from exc


def _rel(ctx: ToolContext, path: Path) -> str:
    try:
        return str(path.relative_to(ctx.workspace))
    except ValueError:
        return str(path)


def _assert_mutable(ctx: ToolContext, path: Path, raw: str) -> None:
    if path == ctx.workspace.resolve():
        raise ToolError("refusing to modify the workspace root")

    lexical = Path(raw)
    if not lexical.is_absolute():
        lexical = ctx.workspace / lexical
    if lexical.is_symlink():
        raise ToolError(f"refusing to modify through a symlink: {raw}")

    rel = Path(_rel(ctx, path))
    top = rel.parts[0] if rel.parts else ""
    if top in {".forgex", ".git"}:
        raise ToolError("refusing to modify protected path (.forgex/ and .git/ are system-owned)")


async def _list_files(call: ToolCall, ctx: ToolContext) -> ToolResult:
    sub = str(call.arguments.get("path", ".") or ".")
    pattern = call.arguments.get("pattern")
    target = _resolve_path(ctx, sub)

    if not target.is_dir():
        return ToolResult(ok=False, error=f"Not a directory: {sub}")

    entries: list[str] = []
    truncated = False

    for item in sorted(target.rglob("*")):
        rel = item.relative_to(ctx.workspace)
        parts = rel.parts
        if any(p in IGNORED_DIRS for p in parts):
            continue
        if item.is_file():
            if pattern and not fnmatch.fnmatch(item.name, pattern):
                continue
            entries.append(rel.as_posix())
            if len(entries) >= MAX_LIST_COUNT:
                truncated = True
                break

    lines = list(entries)
    if truncated:
        lines.append(f"... [truncated at {MAX_LIST_COUNT} entries]")

    return ToolResult(
        ok=True,
        output="\n".join(lines) or "(empty)",
        data={"count": len(entries), "truncated": truncated},
    )


async def _read_file(call: ToolCall, ctx: ToolContext) -> ToolResult:
    path_arg = call.arguments.get("path")
    if not path_arg:
        return ToolResult(ok=False, error="missing required argument: path")

    target = _resolve_path(ctx, str(path_arg))

    if is_secret_file(target.name):
        return ToolResult(ok=False, error=f"refusing to read secret-bearing file: {target.name}")

    if not target.is_file():
        return ToolResult(ok=False, error=f"file not found: {path_arg}")

    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        return ToolResult(ok=False, error=f"failed to read file: {exc}")

    text = redact_patterns(raw_bytes[:MAX_READ_BYTES].decode("utf-8", errors="replace"))
    all_lines = text.splitlines()
    total_lines = len(all_lines)

    start_line = call.arguments.get("start_line")
    end_line = call.arguments.get("end_line")
    with_numbers = bool(call.arguments.get("line_numbers", False))

    s_idx = max(1, int(start_line)) if start_line is not None else 1
    e_idx = min(total_lines, int(end_line)) if end_line is not None else total_lines
    if total_lines == 0:
        sliced: list[str] = []
    elif s_idx > total_lines:
        return ToolResult(
            ok=False,
            error=f"start_line ({s_idx}) exceeds file length ({total_lines} lines)",
        )
    else:
        e_idx = max(s_idx, e_idx)
        sliced = all_lines[s_idx - 1 : e_idx]

    truncated = False
    if len(raw_bytes) > MAX_READ_BYTES or len(sliced) > MAX_READ_LINES:
        truncated = True
        sliced = sliced[:MAX_READ_LINES]

    if with_numbers:
        rendered = [f"{s_idx + idx}: {line}" for idx, line in enumerate(sliced)]
    else:
        rendered = list(sliced)

    if truncated:
        rendered.append("... [file truncated]")

    return ToolResult(
        ok=True,
        output="\n".join(rendered),
        data={
            "path": _rel(ctx, target),
            "lines": len(sliced),
            "total_lines": total_lines,
            "start_line": s_idx,
            "end_line": min(e_idx, s_idx + len(sliced) - 1) if sliced else 0,
            "truncated": truncated,
        },
    )


async def _read_symbol(call: ToolCall, ctx: ToolContext) -> ToolResult:
    path_arg = call.arguments.get("path")
    symbol = call.arguments.get("symbol")
    if not path_arg or not symbol:
        return ToolResult(ok=False, error="missing required argument: path and symbol")

    target = _resolve_path(ctx, str(path_arg))
    if is_secret_file(target.name):
        return ToolResult(ok=False, error=f"refusing to read secret-bearing file: {target.name}")
    if not target.is_file():
        return ToolResult(ok=False, error=f"file not found: {path_arg}")

    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        return ToolResult(ok=False, error=f"failed to read file: {exc}")

    source = redact_patterns(raw_bytes[:MAX_READ_BYTES].decode("utf-8", errors="replace"))
    span = (
        _extract_python_symbol(source, str(symbol))
        if target.suffix.lower() == ".py"
        else _extract_brace_symbol(source, str(symbol))
    )
    if span is None:
        return ToolResult(ok=False, error=f"symbol '{symbol}' not found in {path_arg}")

    start_ln, end_ln = span
    lines = source.splitlines()[start_ln - 1 : end_ln]
    numbered = [f"{start_ln + i}: {ln}" for i, ln in enumerate(lines)]
    return ToolResult(
        ok=True,
        output="\n".join(numbered),
        data={
            "path": _rel(ctx, target),
            "symbol": str(symbol),
            "start_line": start_ln,
            "end_line": end_ln,
        },
    )


async def _edit_file(call: ToolCall, ctx: ToolContext) -> ToolResult:
    path_arg = call.arguments.get("path")
    if not path_arg:
        return ToolResult(ok=False, error="missing required argument: path")

    target_path = _resolve_path(ctx, str(path_arg))
    _assert_mutable(ctx, target_path, str(path_arg))

    if is_secret_file(target_path.name):
        return ToolResult(ok=False, error=f"refusing to modify secret-bearing file: {target_path.name}")
    if not target_path.is_file():
        return ToolResult(ok=False, error=f"file not found: {path_arg}")

    edits_raw = call.arguments.get("edits")
    hunks: list[dict[str, Any]] = []
    if isinstance(edits_raw, list) and edits_raw:
        for idx, item in enumerate(edits_raw):
            if not isinstance(item, dict) or "target" not in item or "replacement" not in item:
                return ToolResult(
                    ok=False,
                    error=f"invalid hunk at edits[{idx}]: must contain 'target' and 'replacement'",
                )
            hunks.append(item)
    else:
        tgt = call.arguments.get("target")
        rep = call.arguments.get("replacement")
        if tgt is None or rep is None:
            return ToolResult(
                ok=False,
                error="edit_file requires either ('target' and 'replacement') or 'edits' list",
            )
        hunks.append(
            {
                "target": str(tgt),
                "replacement": str(rep),
                "allow_multiple": bool(call.arguments.get("allow_multiple", False)),
            }
        )

    try:
        original = target_path.read_text(encoding="utf-8")
    except OSError as exc:
        return ToolResult(ok=False, error=f"failed to read file: {exc}")

    updated = original
    strategies: list[str] = []
    for idx, hunk in enumerate(hunks, start=1):
        try:
            updated, strategy = apply_surgical_edit(
                updated,
                str(hunk["target"]),
                str(hunk["replacement"]),
                allow_multiple=bool(hunk.get("allow_multiple", call.arguments.get("allow_multiple", False))),
            )
            strategies.append(strategy)
        except ValueError as exc:
            prefix = f"hunk {idx}/{len(hunks)} failed: " if len(hunks) > 1 else ""
            return ToolResult(ok=False, error=f"{prefix}{exc}")

    if bool(call.arguments.get("validate_syntax", True)):
        syntax_err = validate_syntax(target_path, updated)
        if syntax_err is not None:
            return ToolResult(
                ok=False,
                error=f"Refused to save edit due to syntax error — {syntax_err}. Fix the replacement and retry.",
            )

    try:
        target_path.write_text(updated, encoding="utf-8")
    except OSError as exc:
        return ToolResult(ok=False, error=f"failed to write edited file: {exc}")

    return ToolResult(
        ok=True,
        output=(
            f"applied {len(hunks)} edit hunk(s) to {path_arg} "
            f"(match: {', '.join(strategies)})"
        ),
        data={"path": _rel(ctx, target_path), "hunks": len(hunks), "strategies": strategies},
    )


async def _write_file(call: ToolCall, ctx: ToolContext) -> ToolResult:
    path_arg = call.arguments.get("path")
    content = call.arguments.get("content")
    if path_arg is None or content is None:
        return ToolResult(ok=False, error="missing path or content argument")

    target = _resolve_path(ctx, str(path_arg))
    _assert_mutable(ctx, target, str(path_arg))

    text = str(content)
    if bool(call.arguments.get("validate_syntax", True)):
        syntax_err = validate_syntax(target, text)
        if syntax_err is not None:
            return ToolResult(
                ok=False,
                error=f"Refused to write file due to syntax error — {syntax_err}. Fix syntax and retry.",
            )

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return ToolResult(ok=True, output=f"wrote {len(text)} characters to {path_arg}")
    except OSError as exc:
        return ToolResult(ok=False, error=f"failed to write file: {exc}")


async def _create_file(call: ToolCall, ctx: ToolContext) -> ToolResult:
    path_arg = call.arguments.get("path")
    content = call.arguments.get("content", "")
    if path_arg is None:
        return ToolResult(ok=False, error="missing path argument")

    target = _resolve_path(ctx, str(path_arg))
    _assert_mutable(ctx, target, str(path_arg))

    if target.exists():
        return ToolResult(ok=False, error=f"file already exists: {path_arg}")

    text = str(content)
    if text and bool(call.arguments.get("validate_syntax", True)):
        syntax_err = validate_syntax(target, text)
        if syntax_err is not None:
            return ToolResult(
                ok=False,
                error=f"Refused to create file due to syntax error — {syntax_err}. Fix syntax and retry.",
            )

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return ToolResult(ok=True, output=f"created file {path_arg}")
    except OSError as exc:
        return ToolResult(ok=False, error=f"failed to create file: {exc}")


async def _delete_file(call: ToolCall, ctx: ToolContext) -> ToolResult:
    path_arg = call.arguments.get("path")
    if not path_arg:
        return ToolResult(ok=False, error="missing path argument")

    target = _resolve_path(ctx, str(path_arg))
    _assert_mutable(ctx, target, str(path_arg))

    if not target.exists():
        return ToolResult(ok=False, error=f"file not found: {path_arg}")
    if target.is_dir():
        return ToolResult(ok=False, error=f"refusing to delete directory: {path_arg}")

    try:
        target.unlink()
        return ToolResult(ok=True, output=f"deleted file {path_arg}")
    except OSError as exc:
        return ToolResult(ok=False, error=f"failed to delete file: {exc}")


async def _move_file(call: ToolCall, ctx: ToolContext) -> ToolResult:
    src_arg = call.arguments.get("source")
    dst_arg = call.arguments.get("destination")
    if not src_arg or not dst_arg:
        return ToolResult(ok=False, error="missing source or destination argument")

    src = _resolve_path(ctx, str(src_arg))
    dst = _resolve_path(ctx, str(dst_arg))
    _assert_mutable(ctx, src, str(src_arg))
    _assert_mutable(ctx, dst, str(dst_arg))

    if not src.exists():
        return ToolResult(ok=False, error=f"source file not found: {src_arg}")

    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        return ToolResult(ok=True, output=f"moved {src_arg} -> {dst_arg}")
    except OSError as exc:
        return ToolResult(ok=False, error=f"failed to move file: {exc}")


def create_tools() -> list[Tool]:
    path_prop = {"type": "string", "description": "Workspace-relative file path"}
    return [
        SimpleTool(
            name="list_files",
            handler=_list_files,
            permissions={Permission.READ},
            description="List files in the workspace (ignores git/cache/build noise).",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Subdirectory (default: workspace root)"},
                    "pattern": {"type": "string", "description": "Optional glob filter on file names"},
                },
                "additionalProperties": False,
            },
        ),
        SimpleTool(
            name="read_file",
            handler=_read_file,
            permissions={Permission.READ},
            description=(
                "Read a file or a specific line range (capped at 200KB / 2000 lines; "
                "secret files like .env are refused)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": path_prop,
                    "start_line": {"type": "integer", "description": "Optional 1-based start line"},
                    "end_line": {"type": "integer", "description": "Optional 1-based inclusive end line"},
                    "line_numbers": {"type": "boolean", "description": "Prefix each line with its line number"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        SimpleTool(
            name="read_symbol",
            handler=_read_symbol,
            permissions={Permission.READ},
            description=(
                "Read a specific function, class, or method definition by symbol name "
                "(e.g. 'MyClass.my_method' or 'parse_data') with line numbers."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": path_prop,
                    "symbol": {"type": "string", "description": "Function, class, or Class.method name"},
                },
                "required": ["path", "symbol"],
                "additionalProperties": False,
            },
        ),
        SimpleTool(
            name="edit_file",
            handler=_edit_file,
            permissions={Permission.WRITE},
            description=(
                "Apply surgical search-and-replace edit(s) to an existing file without rewriting "
                "the entire file. Supports single (target, replacement) or multi-hunk (edits list) "
                "with whitespace/indentation tolerance and pre-commit syntax validation."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": path_prop,
                    "target": {"type": "string", "description": "Exact existing block of lines to replace"},
                    "replacement": {"type": "string", "description": "New lines to replace target with"},
                    "edits": {
                        "type": "array",
                        "description": "Optional batch of hunks: [{'target': '...', 'replacement': '...'}]",
                        "items": {
                            "type": "object",
                            "properties": {
                                "target": {"type": "string"},
                                "replacement": {"type": "string"},
                                "allow_multiple": {"type": "boolean"},
                            },
                            "required": ["target", "replacement"],
                        },
                    },
                    "allow_multiple": {
                        "type": "boolean",
                        "description": "Replace all occurrences when target appears multiple times",
                    },
                    "validate_syntax": {
                        "type": "boolean",
                        "description": "Validate Python/JSON/TOML syntax before saving (default: true)",
                    },
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        SimpleTool(
            name="write_file",
            handler=_write_file,
            permissions={Permission.WRITE},
            description=(
                "Write a full file (overwrites; creates parent directories; validates syntax). "
                "Prefer edit_file when modifying existing files."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "path": path_prop,
                    "content": {"type": "string"},
                    "validate_syntax": {"type": "boolean"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        ),
        SimpleTool(
            name="create_file",
            handler=_create_file,
            permissions={Permission.WRITE},
            description="Create a new file; fails if it already exists.",
            parameters={
                "type": "object",
                "properties": {
                    "path": path_prop,
                    "content": {"type": "string"},
                    "validate_syntax": {"type": "boolean"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        ),
        SimpleTool(
            name="delete_file",
            handler=_delete_file,
            permissions={Permission.DELETE},
            description="Delete a single file (never directories).",
            parameters={
                "type": "object",
                "properties": {"path": path_prop},
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        SimpleTool(
            name="move_file",
            handler=_move_file,
            permissions={Permission.WRITE},
            description="Move or rename a file inside the workspace.",
            parameters={
                "type": "object",
                "properties": {
                    "source": path_prop,
                    "destination": path_prop,
                },
                "required": ["source", "destination"],
                "additionalProperties": False,
            },
        ),
    ]
