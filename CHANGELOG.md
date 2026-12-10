# Changelog

All notable changes to this project will be documented in this file.

## [0.3.0] - 2026-12-11

### Added
- **Surgical `edit_file` Patching & Pre-Commit Syntax Gate**: 3-stage fuzzy search/replace (`exact` → `whitespace_normalized` → `indentation_adjusted`), multi-hunk batches, line-range `read_file`, symbol-level `read_symbol`, and in-memory Python/JSON/TOML syntax validation before writing to disk.
- **Parallel DAG Execution in Isolated Git Worktrees**: Disjoint ready tasks execute concurrently across isolated `.forgex/worktrees/` sandboxes with automatic multi-provider load balancing and atomic sequential patch merging.
- **Managed Background Dev-Server Probe (`preview_server`) & Daemon Guard**: `run_command` blocks long-running dev servers (`npm start`, `vite`, `uvicorn`, `http.server`) from ever hanging; `preview_server` launches servers in isolated process groups, audits HTTP status, DOM landmarks, and local CSS/JS/image assets for 404s, and deterministically kills the entire process tree.
- **Tournament Mode (`forgex fix --arena`)**: Races 2–4 distinct model bindings concurrently in isolated git worktrees against the real verification suite (tests, build, lint), scoring objectively and applying the highest-scoring minimal patch.
- **Adaptive Self-Healing Router & Rolling Context Compaction**: Automatic cooldown & failover on hard endpoint errors (HTTP 404/401/502/503/504), automatic multi-provider fallback population in `forgex config setup`, multi-account unique env vars, and automatic transcript compaction at 65% budget + emergency compaction on `ContextLengthExceededError`.
- **Polyglot Code Graph, PageRank Repo Map & Native MCP Client**: Expanded symbol/import indexing to Python, JS/TS (with exact line numbers), Rust, Go, Java, and C/C++; iterative PageRank `repo_map()`; native JSON-RPC 2.0 MCP client (`stdio` + `http` transports) bridging external MCP servers (`[mcp.servers.<name>]`) directly into FORGEX's `ToolRegistry`.
- **Smart Branch Isolation & Self-Learning Repository Memory**: `forgex branch start/status/accept/discard`, top-level `forgex accept` / `forgex discard`, workspace mismatch guard, `AGENTS.md`/`CLAUDE.md`/`.forgex/memory.md` injection, `read_project_memory`/`remember_project_fact` tools, `forgex memory show/add`, and automatic post-repair lesson distillation.

## [0.2.0] - 2026-10-26

### Added
- **Delimiter Stack Auto-Closing**: `_repair_json_string` uses a bracket stack to auto-close nested truncated JSON objects and arrays in correct nesting order.
- **Provider Reference Validation**: `ForgexConfig` validates on load that all agent model bindings point to existing providers.
- **Asynchronous Health Queries**: `health_all_async()` in `ModelRouter` for non-blocking provider diagnostics.
- **Dedicated JSON Repair Test Suite**: Full coverage for markdown fencing, unescaped newlines/tabs, escaped quotes, trailing commas, and truncated output.

### Changed
- **Builder Crash Isolation**: Unhandled exceptions in builder tasks record `ErrorRecord` with exception type, mark task `FAILED`, and isolate crashes from halting the entire run.
- **Review & Repair Error Boundaries**: Expert Coder review pass and repair iteration crashes are caught and gracefully degraded with error logging.
- **Supervisor Graceful Degradation**: Supervisor audit crashes trigger `_finish_failure` cleanly instead of leaving dangling locks.
- **Provider Resilience**: OpenAI-compatible provider now cleanly catches JSON decode errors, catches and flags empty choices arrays, and detects context length exceeded errors for fast short-circuiting.
- **Protocol Parity**: Protocol mode now catches `PermissionDeniedError` matching native mode, and includes soft transcript warning at 75% budget.
- **REPL Logging**: History creation and prompt session fallbacks now log informative debug/warning messages instead of swallowing exceptions silently.

## [0.1.0] - 2026-10-06

### Added
- Multi-agent AI software engineering system (Architect, Builder, Expert Coder, Supervisor).
- Permission-gated tool execution layer.
- SQLite durable state and JSONL event store.
- Git checkpointing with reversible rollback.
- Self-healing repair loop with deterministic quality gates.
- Context intelligence (AST indexing, import dependency graph, chunking, retrieval).
- Multi-model ensemble review.
- Docker sandbox execution isolation.
- Typer CLI with full suite of commands.
