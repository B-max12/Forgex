"""Tournament Mode ("Best-of-N Arena") for hard bug repair.

Spawns N distinct model bindings concurrently inside isolated git worktrees,
runs deterministic verification (tests, build, lint) in every candidate worktree,
and applies the objectively highest-scoring patch (passing tests + smallest diff wins).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from forgex.agents.ensemble import BindingRouter
from forgex.agents.expert_coder import ExpertCoderAgent
from forgex.config.schema import ForgexConfig
from forgex.models.router import ModelRouter
from forgex.orchestration.stores import ProjectStores
from forgex.orchestration.worktree import (
    WorktreeHandle,
    WorktreePatch,
    apply_worktree_changes,
    capture_worktree_changes,
    create_isolated_worktree,
    remove_worktree,
)
from forgex.sandbox.executor import build_executor
from forgex.sandbox.permissions import permission_set_for
from forgex.schemas.agent import AgentRole, ExpertCoderResult
from forgex.schemas.error import ErrorRecord
from forgex.schemas.plan import ArchitecturePlan
from forgex.schemas.research import ResearchNote
from forgex.schemas.result import VerificationOutcome
from forgex.schemas.task import Task
from forgex.tools import ToolExecutor, build_tool_registry, create_context
from forgex.tools.git import git_changed_files, git_diff
from forgex.tools.verification import run_verification

logger = logging.getLogger("forgex.arena")


@dataclass
class ArenaCandidateResult:
    provider: str
    model: str
    score: float
    verification_passed: bool = False
    tests_ok: bool = False
    tests_passed: int = 0
    tests_failed: int = 0
    build_ok: bool = False
    diff_lines: int = 0
    changed_files: list[str] = field(default_factory=list)
    improvements: list[str] = field(default_factory=list)
    summary: str = ""
    error: str | None = None
    patch: WorktreePatch | None = None


@dataclass
class ArenaOutcome:
    winner: ArenaCandidateResult | None
    candidates: list[ArenaCandidateResult] = field(default_factory=list)
    applied_files: list[str] = field(default_factory=list)


def score_candidate(
    verification: VerificationOutcome,
    patch: WorktreePatch,
) -> tuple[float, bool, bool, bool, int, int]:
    """Deterministic objective judge for Arena candidates.

    Priority order:
      1. All checks passing (tests + build + lint)
      2. Test suite passing & higher pass count / zero failures
      3. Build passing
      4. Parsimony (smaller non-empty diff wins ties)
    """
    tests_ok = verification.tests.ok if verification.tests is not None else True
    build_ok = verification.build.ok if verification.build is not None else True
    lint_ok = verification.lint.ok if verification.lint is not None else True
    has_any_check = (
        verification.tests is not None
        or verification.build is not None
        or verification.lint is not None
    )
    all_passed = has_any_check and tests_ok and build_ok and lint_ok

    t_passed = (verification.tests.passed or 0) if verification.tests else 0
    t_failed = ((verification.tests.failed or 0) + (verification.tests.errors or 0)) if verification.tests else 0

    score = 0.0
    if all_passed:
        score += 1000.0
    if verification.tests is not None:
        if tests_ok:
            score += 300.0
        score += 5.0 * t_passed
        score -= 30.0 * t_failed
    if verification.build is not None and build_ok:
        score += 100.0
    if verification.lint is not None and lint_ok:
        score += 50.0

    if not patch.changed_files:
        score -= 75.0
    else:
        # Parsimony tie-breaker: prefer minimal focused fixes
        score -= min(40.0, 0.05 * patch.total_changed_lines)

    return round(score, 2), all_passed, tests_ok, build_ok, t_passed, t_failed


async def _run_one_candidate(
    *,
    repo_root: Path,
    idx: int,
    provider: str,
    model: str,
    coder_factory: Callable[[Path], Any],
    task: Task,
    config: ForgexConfig,
    plan: ArchitecturePlan | None,
    research: list[ResearchNote] | None,
    errors: list[ErrorRecord] | None,
    extra_context: str,
    approval: Callable[[str], bool] | None,
) -> ArenaCandidateResult:
    handle: WorktreeHandle | None = None
    try:
        handle = create_isolated_worktree(repo_root, label=f"arena-{idx}-{provider}")
        coder = coder_factory(handle.path)

        res: ExpertCoderResult = await coder.review(
            task=task,
            plan=plan,
            research=research,
            diff=git_diff(handle.path),
            changed_files=git_changed_files(handle.path),
            errors=errors,
            extra_context=extra_context,
        )

        patch = capture_worktree_changes(handle)
        wt_executor = build_executor(workspace=handle.path, config=config, approval=approval)
        verification = await run_verification(handle.path, wt_executor)

        score, all_ok, tests_ok, build_ok, t_passed, t_failed = score_candidate(verification, patch)
        return ArenaCandidateResult(
            provider=provider,
            model=model,
            score=score,
            verification_passed=all_ok,
            tests_ok=tests_ok,
            tests_passed=t_passed,
            tests_failed=t_failed,
            build_ok=build_ok,
            diff_lines=patch.total_changed_lines,
            changed_files=patch.changed_files,
            improvements=list(res.improvements),
            summary=res.summary,
            patch=patch,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Arena candidate %s/%s failed: %s", provider, model, exc)
        logger.debug("Arena candidate %s/%s traceback", provider, model, exc_info=True)
        return ArenaCandidateResult(
            provider=provider,
            model=model,
            score=-999.0,
            error=str(exc),
        )
    finally:
        if handle is not None:
            remove_worktree(repo_root, handle)


async def run_repair_arena(
    *,
    stores: ProjectStores,
    config: ForgexConfig,
    router: ModelRouter,
    task: Task,
    plan: ArchitecturePlan | None = None,
    research: list[ResearchNote] | None = None,
    errors: list[ErrorRecord] | None = None,
    extra_context: str = "",
    approval: Callable[[str], bool] | None = None,
    run_id: str | None = None,
    max_candidates: int = 2,
    progress: Callable[[str], None] | None = None,
    candidate_factories: list[tuple[str, str, Callable[[Path], Any]]] | None = None,
) -> ArenaOutcome:
    """Run N candidate repair agents concurrently in isolated worktrees and apply the winner."""
    jobs: list[tuple[str, str, Callable[[Path], Any]]] = []

    if candidate_factories is not None:
        jobs = list(candidate_factories)[:max_candidates]
    else:
        pool = router.candidate_pool("expert_coder", max_count=max_candidates)
        for prov, model in pool:
            def _make_factory(p: str = prov, m: str = model) -> Callable[[Path], Any]:
                def _factory(wt_path: Path) -> ExpertCoderAgent:
                    b_router = BindingRouter(router, p, m)
                    t_ctx = create_context(
                        workspace=wt_path,
                        config=config,
                        events=stores.recorder,
                        approval=approval,
                        run_id=run_id,
                        agent=AgentRole.EXPERT_CODER,
                    )
                    t_exec = ToolExecutor(
                        registry=build_tool_registry(),
                        permissions=permission_set_for(AgentRole.EXPERT_CODER),
                        context=t_ctx,
                    )
                    return ExpertCoderAgent(
                        router=b_router,  # type: ignore[arg-type]
                        tools=t_exec,
                        events=stores.recorder,
                        run_id=run_id,
                    )
                return _factory

            jobs.append((prov, model, _make_factory()))

    if not jobs:
        return ArenaOutcome(winner=None, candidates=[])

    if progress:
        labels = ", ".join(f"{p}:{m}" for p, m, _ in jobs)
        progress(f"Arena tournament ({len(jobs)} candidates in isolated worktrees): {labels}")

    coros = [
        _run_one_candidate(
            repo_root=stores.root,
            idx=idx,
            provider=prov,
            model=model,
            coder_factory=factory,
            task=task,
            config=config,
            plan=plan,
            research=research,
            errors=errors,
            extra_context=extra_context,
            approval=approval,
        )
        for idx, (prov, model, factory) in enumerate(jobs, start=1)
    ]
    results = list(await asyncio.gather(*coros))

    valid = [r for r in results if r.error is None and r.patch is not None]
    if not valid:
        return ArenaOutcome(winner=None, candidates=results)

    valid.sort(key=lambda r: (-r.score, r.diff_lines, r.provider))
    winner = valid[0]

    applied: list[str] = []
    if winner.patch and winner.patch.changed_files:
        applied = apply_worktree_changes(stores.root, winner.patch)

    if progress:
        progress(
            f"Arena winner: {winner.provider}:{winner.model} "
            f"(score={winner.score}, verified={winner.verification_passed}, files={len(applied)})"
        )

    return ArenaOutcome(winner=winner, candidates=results, applied_files=applied)
