# FORGEX

**Plan. Build. Refine. Verify.**

FORGEX is a CLI-first autonomous AI software engineering system. Specialized
agents — **Architect**, **Builder**, **Expert Coder**, **Supervisor** —
collaborate on a real repository through permission-gated tools, Git
checkpoints, a deterministic verification harness, and a bounded self-healing
repair loop.

> FORGEX is not a chatbot and not a code generator: it is an AI software
> engineering *runtime* — with the safety rails that implies.

```
request → Architect → research → plan → [ Builder → Expert Coder →
tests → Supervisor → PASS? done : repair ↺ ] (bounded by max_iterations)
```

**Status: v0.3.0** — autonomous multi-agent software engineering CLI with any
OpenAI-compatible provider (Groq, NVIDIA, OpenRouter, OpenAI, local servers).
Features surgical `edit_file` patching with pre-commit syntax validation,
parallel DAG execution in isolated Git worktrees, Best-of-N **Arena** repair
tournaments (`forgex fix --arena`), managed live `preview_server` auditing,
adaptive multi-provider failover, rolling context compaction, polyglot
PageRank repo maps, native MCP client bridging, smart branch isolation, and
episodic self-learning repository memory.

## Installation

### One-Line Install (Zero Environment Activation)

```bash
curl -sSL https://raw.githubusercontent.com/B-max12/Forgex/main/install.sh | bash
```
*(Or clone and run `./install.sh`)*

### Via `pipx` or `uv tool`

```bash
pipx install forgex-cli
# or directly from GitHub:
pipx install "git+https://github.com/B-max12/Forgex.git"
```

### From source (Developers):

```bash
git clone https://github.com/B-max12/Forgex.git && cd Forgex
pip install -e ".[dev]"
```

Python 3.12+. Optional: Git (checkpoints — strongly recommended),
Docker (sandboxing), ripgrep (faster search).

## Quickstart

### The Universal Way (Zero Learning Curve)

Simply run `forgex` and describe what you want in plain English:

```bash
forgex
```

```text
forgex ❯ Build me a FastAPI Todo API with SQLite and pytest
```

FORGEX handles the complete lifecycle automatically:
1. **Auto-initializes** the project workspace and git repository if needed
2. **Plans** architecture and task breakdown (Architect agent)
3. **Implements** code and tests across tasks (Builder + Expert Coder)
4. **Verifies** deterministically (tests, lint, typecheck)
5. **Self-heals** and auto-repairs if any verification gates fail
6. **Snapshots** a clean, reversible Git checkpoint on success!

Follow up naturally with conversational context:
```text
forgex ❯ now add rate limiting to those endpoints
forgex ❯ fix the failing tests in users.py
```

### One-Shot CLI / CI/CD Mode

Run tasks directly from your shell without opening the REPL:

```bash
forgex "Create a FastAPI Todo API with SQLite and pytest"
# Or:
forgex do "Add JWT authentication with refresh tokens"
```

### Granular Power User Commands

For granular manual control, individual pipeline stages remain available:

```bash
forgex plan "Add caching layer"     # run architect planning only
forgex build                         # execute existing plan tasks
forgex verify                        # run tests and lint deterministically
forgex fix                           # verify + repair loop without replanning
forgex checkpoint "Stable release"   # snapshot Git state
forgex rollback                      # undo to previous checkpoint
```

## Commands

| Command | Purpose |
|---|---|
| `forgex init [DIR]` | initialize a project (state, events, SQLite index) |
| `forgex plan [REQUEST] [--dry-run]` | Architect: analysis → registry research → implementation plan |
| `forgex build [REQUEST] [--file F] [--resume] [--dry-run]` | full pipeline with the repair loop |
| `forgex fix [--arena] [--candidates N]` | verify + supervise + repair (or Best-of-N Arena tournament) until green |
| `forgex run [-- CMD]` | run the project's start command (policy-gated) |
| `forgex task list / run ID` | inspect / execute single tasks (Builder + review) |
| `forgex review [TASK] [--base C]` | Expert Coder review — single model or ensemble |
| `forgex verify` | deterministic tests/build/lint — no LLM |
| `forgex supervise` | verification + LLM audit + quality gates → verdict |
| `forgex branch [start\|status]` | smart branch isolation for safe feature work |
| `forgex accept / discard` | squash-merge or cleanly discard active FORGEX branch |
| `forgex memory [show\|add\|clear]` | inspect or manage episodic repository memory |
| `forgex status / logs / diff` | project state, event stream, git diff |
| `forgex checkpoint / rollback` | Git checkpoints; reversible rollback |
| `forgex models [catalog\|health]` | bindings, capability catalog, live provider ping |
| `forgex context stats\|search` | polyglot PageRank context index and relevance retrieval |
| `forgex tools list\|run` | inspect / manually run agent & MCP tools |
| `forgex config show\|get\|set\|setup` | layered configuration & multi-provider setup wizard |
| `forgex doctor [--ping]` | environment and provider health |

Every command supports `--json` and `--plain` (CI/SSH friendly).

## Providers

| Type | Target | Notes |
|---|---|---|
| `groq` | Groq API | default binding: llama-3.3-70b-versatile |
| `openai_compatible` | OpenAI & any compatible endpoint | set base_url |
| `local` | Ollama, llama.cpp, vLLM, LM Studio | base_url required, keyless |

Provider-independent by design: per-agent model bindings, capability-aware
routing, retry with backoff, fallback chains, and multi-model ensemble
review (`[ensemble] enabled = true` — e.g. Groq + OpenAI reviewing the same
diff in parallel, findings corroborated before fixes are applied).

## Security

- Agents act only through permission-gated tools; every path is workspace-confined; `.forgex/`, `.git/` and secret files are untouchable.
- Commands are argv-only (no shells), policy-filtered (deny list, optional allowlist, network approval), and — with `[sandbox] enabled = true` — run in hardened Docker containers (no network by default, host FS invisible).
- Secrets never enter prompts: env-only storage, sanitized child environments, pattern-based content scrubbing.
- Deterministic quality gates: no model verdict can pass a red test suite or an incomplete build.

Full model + residual risks: `docs/security.md`.

## License

MIT
