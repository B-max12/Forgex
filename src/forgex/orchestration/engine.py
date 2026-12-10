"""FORGEX build engine (spec sections 1, 12, 34, 35, 36, 53, 57, 58).

Connects planning, per-task Builder + review, verification, supervision,
and the bounded self-healing repair loop.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from forgex.agents.architect import build_planner, plan_project
from forgex.agents.builder import BuilderAgent, build_builder, execute_task
from forgex.agents.ensemble import BindingRouter
from forgex.agents.expert_coder import build_coder, review_work
from forgex.agents.supervisor import build_supervisor, supervise
from forgex.context.repo_memory import RepoMemory
from forgex.models.router import ModelRouter
from forgex.orchestration.arena import run_repair_arena
from forgex.orchestration.checkpoints import create_checkpoint
from forgex.orchestration.lockfile import RunLock
from forgex.orchestration.stores import ProjectStores
from forgex.orchestration.workflow import transition
from forgex.orchestration.worktree import (
    WorktreeHandle,
    apply_worktree_changes,
    capture_worktree_changes,
    create_isolated_worktree,
    remove_worktree,
    select_parallel_wave,
)
from forgex.sandbox.permissions import permission_set_for
from forgex.schemas.agent import AgentRole, BuilderResult, SupervisorReport
from forgex.schemas.error import ErrorRecord, ProjectError
from forgex.schemas.event import EventType
from forgex.schemas.project import ProjectState, RunState, RunStatus, WorkflowStatus
from forgex.schemas.result import TestResults
from forgex.schemas.task import Task, TaskPriority, TaskStatus, ready_tasks
from forgex.tools import ToolExecutor, build_tool_registry, create_context
from forgex.tools.git import git_changed_files, git_diff
from forgex.tools.testing import detect_test_command
from forgex.tools.verification import detect_build_command

logger = logging.getLogger("forgex.engine")

ProgressFn = Callable[[str], None]


class BuildRunResult(BaseModel):
    """Outcome of one build run (rendered per spec sections 57/58)."""

    status: Literal["completed", "failed"]
    verdict: Literal["pass", "fail", "needs_review"] | None = None
    reason: str = ""
    tasks_total: int = 0
    tasks_completed: int = 0
    remaining_tasks: list[str] = Field(default_factory=list)
    changed_files: list[str] = Field(default_factory=list)
    tests: TestResults | None = None
    build_ok: bool | None = None
    iterations: int = 0
    checkpoint: str | None = None
    warnings: list[str] = Field(default_factory=list)
    usage: dict[str, Any] | None = None


class DryRunReport(BaseModel):
    planned_tasks: list[dict[str, Any]] = Field(default_factory=list)
    planned_files: list[str] = Field(default_factory=list)
    libraries: list[str] = Field(default_factory=list)
    detected_tests: list[str] | None = None
    detected_build: list[str] | None = None
    agent_sequence: list[str] = Field(default_factory=list)
    max_iterations: int = 5


class BuildEngine:
    def __init__(
        self,
        *,
        stores: ProjectStores,
        config: Any,
        approval: Callable[[str], bool] | None = None,
        progress: ProgressFn | None = None,
        agents: dict[str, Any] | None = None,
        max_iterations: int | None = None,
    ) -> None:
        self._stores = stores
        self._config = config
        self._approval = approval
        self._progress_cb = progress
        self._fakes = agents or {}
        self._max_iterations = (
            max_iterations
            if max_iterations is not None
            else getattr(getattr(config, "workflow", None), "max_iterations", 5)
        )
        self._router: ModelRouter | None = None
        self._run: RunState | None = None
        self._resuming: bool = False
        self._last_repair_notes: tuple[list[str], list[str]] | None = None
        self._arena_enabled: bool = bool(
            getattr(getattr(config, "workflow", None), "arena_repair", False)
        )
        self._arena_candidates: int = int(
            getattr(getattr(config, "workflow", None), "arena_candidates", 2)
        )

    def _progress(self, msg: str) -> None:
        if self._progress_cb:
            self._progress_cb(msg)

    def _state(self) -> ProjectState:
        st = self._stores.state.load()
        if st is None:
            raise ProjectError("Project is not initialized — run `forgex init` first.")
        return st

    async def _ensure_agents(self) -> None:
        if self._router is None:
            self._router = ModelRouter(self._config, usage=self._stores.usage)

    async def _cleanup(self) -> None:
        if self._router:
            await self._router.aclose()
            self._router = None

    def _incomplete_tasks(self) -> list[str]:
        tasks = self._stores.tasks.load()
        # Non-repair incomplete tasks
        return [
            t.id
            for t in tasks
            if not t.id.startswith("REPAIR-") and t.status != TaskStatus.COMPLETED
        ]

    async def _ensure_plan(self, request: str | None) -> None:
        state = self._state()
        if state.architecture_plan is not None and (not request or self._resuming):
            return

        effective_request = request or state.user_request
        if not effective_request:
            raise ProjectError("No user request provided and no plan exists. Specify a request.")

        self._progress("Architect: analyzing and creating implementation plan...")
        state.status = transition(state.status, WorkflowStatus.ANALYZING)
        self._stores.save_state(state)

        planner = self._fakes.get("planner") or build_planner(
            config=self._config,
            workspace=self._stores.root,
            stores=self._stores,
            router=self._router,
            run_id=self._run.run_id if self._run else None,
        )

        res = await plan_project(
            planner,
            stores=self._stores,
            request=effective_request,
            dry_run=False,
            progress=self._progress,
        )
        self._progress(f"Plan created: {len(res.plan.tasks)} tasks.")

    async def _execute_parallel_wave(
        self,
        wave: list[Task],
        *,
        coder: Any,
    ) -> None:
        """Execute a wave of disjoint ready tasks concurrently across isolated git worktrees,
        distributing load across distinct configured providers when available."""
        state = self._state()
        if state.status != WorkflowStatus.BUILDING:
            state.status = transition(state.status, WorkflowStatus.BUILDING)
            self._stores.save_state(state)

        pool = (
            self._router.candidate_pool("builder", max_count=len(wave))
            if self._router is not None
            else []
        )
        wave_ids = ", ".join(t.id for t in wave)
        self._progress(f"Parallel DAG wave ({len(wave)} tasks in isolated worktrees): {wave_ids}")

        # Mark all wave tasks IN_PROGRESS up front
        all_tasks = self._stores.tasks.load()
        wave_id_set = {t.id for t in wave}
        for t in all_tasks:
            if t.id in wave_id_set:
                t.status = TaskStatus.IN_PROGRESS
                t.attempts += 1
                t.updated_at = datetime.now(UTC)
        self._stores.save_tasks(all_tasks, project_id=state.project_id)

        async def _run_worker(idx: int, task: Task) -> tuple[Task, BuilderResult | None, Any, Exception | None]:
            handle: WorktreeHandle | None = None
            try:
                handle = create_isolated_worktree(self._stores.root, label=f"task-{task.id}")
                if self._fakes.get("builder") is not None:
                    worker_builder = self._fakes["builder"]
                else:
                    if pool and self._router is not None:
                        prov, model = pool[idx % len(pool)]
                        worker_router: Any = BindingRouter(self._router, prov, model)
                    else:
                        worker_router = self._router
                    t_ctx = create_context(
                        workspace=handle.path,
                        config=self._config,
                        events=self._stores.recorder,
                        approval=self._approval,
                        run_id=self._run.run_id if self._run else None,
                        agent=AgentRole.BUILDER,
                    )
                    t_exec = ToolExecutor(
                        registry=build_tool_registry(),
                        permissions=permission_set_for(AgentRole.BUILDER),
                        context=t_ctx,
                    )
                    worker_builder = BuilderAgent(
                        router=worker_router,
                        tools=t_exec,
                        events=self._stores.recorder,
                        run_id=self._run.run_id if self._run else None,
                    )

                res = await worker_builder.execute(
                    task,
                    plan=state.architecture_plan,
                    research=state.research,
                )
                patch = capture_worktree_changes(handle)
                return task, res, patch, None
            except Exception as exc:  # noqa: BLE001
                return task, None, None, exc
            finally:
                if handle is not None:
                    remove_worktree(self._stores.root, handle)

        outcomes = await asyncio.gather(
            *(_run_worker(i, t) for i, t in enumerate(wave))
        )

        # Apply patches and update stores sequentially to keep state/git atomic
        for task, b_res, patch, exc in outcomes:
            label = f"Task {task.id}"
            all_tasks = self._stores.tasks.load()
            target_task = next((t for t in all_tasks if t.id == task.id), task)
            state = self._state()

            if exc is not None or b_res is None:
                err_msg = str(exc) if exc else "builder returned no result"
                logger.error("Parallel task %s crashed: %s", task.id, err_msg)
                self._progress(f"{label} FAILED — {err_msg}")
                target_task.status = TaskStatus.FAILED
                target_task.result = f"builder error: {err_msg}"
                target_task.updated_at = datetime.now(UTC)
                if task.id not in state.failed_tasks:
                    state.failed_tasks.append(task.id)
                state.errors.append(
                    ErrorRecord(
                        source="builder",
                        kind=type(exc).__name__ if exc else "BuilderError",
                        message=err_msg,
                        run_id=self._run.run_id if self._run else None,
                    )
                )
                self._stores.save_tasks(all_tasks, project_id=state.project_id)
                self._stores.save_state(state)
                continue

            applied_files = apply_worktree_changes(self._stores.root, patch) if patch else []
            changed = sorted(set(applied_files) | set(b_res.changed_files))
            for f in changed:
                if f not in state.changed_files:
                    state.changed_files.append(f)

            if b_res.status == "completed":
                target_task.status = TaskStatus.COMPLETED
                if task.id not in state.completed_tasks:
                    state.completed_tasks.append(task.id)
                if task.id in state.failed_tasks:
                    state.failed_tasks.remove(task.id)
            else:
                target_task.status = TaskStatus.FAILED
                if task.id not in state.failed_tasks:
                    state.failed_tasks.append(task.id)

            target_task.result = b_res.summary
            target_task.updated_at = datetime.now(UTC)
            self._stores.save_tasks(all_tasks, project_id=state.project_id)
            self._stores.save_state(state)

            create_checkpoint(
                f"parallel-{task.id}",
                stores=self._stores,
                description=f"Parallel task {task.id} merged",
                run_id=self._run.run_id if self._run else None,
            )

            # Review pass
            state = self._state()
            if state.status != WorkflowStatus.REVIEWING:
                state.status = transition(state.status, WorkflowStatus.REVIEWING)
                self._stores.save_state(state)
            self._progress(f"{label}: reviewing changes...")
            try:
                await review_work(
                    stores=self._stores,
                    config=self._config,
                    task_id=task.id,
                    coder=coder,
                    approval=self._approval,
                )
            except (KeyboardInterrupt, asyncio.CancelledError):
                raise
            except Exception as rev_exc:  # noqa: BLE001
                logger.error("Review of parallel task %s crashed: %s", task.id, rev_exc, exc_info=True)
                self._progress(f"{label} review failed — continuing: {rev_exc}")

    async def _task_loop(self) -> None:
        builder = self._fakes.get("builder") or build_builder(
            config=self._config,
            workspace=self._stores.root,
            stores=self._stores,
            router=self._router,
            approval=self._approval,
            run_id=self._run.run_id if self._run else None,
        )
        coder = self._fakes.get("coder") or build_coder(
            config=self._config,
            workspace=self._stores.root,
            stores=self._stores,
            router=self._router,
            approval=self._approval,
            run_id=self._run.run_id if self._run else None,
        )

        parallel_on = bool(getattr(getattr(self._config, "workflow", None), "parallel_tasks", True))
        max_parallel = int(getattr(getattr(self._config, "workflow", None), "max_parallel_tasks", 3))

        while True:
            tasks = self._stores.tasks.load()
            ready = ready_tasks(tasks)
            # Exclude repair tasks from normal task loop
            ready = [t for t in ready if not t.id.startswith("REPAIR-")]
            if not ready:
                break

            if parallel_on and max_parallel > 1 and len(ready) > 1:
                wave = select_parallel_wave(ready, max_parallel=max_parallel)
                if len(wave) > 1:
                    await self._execute_parallel_wave(wave, coder=coder)
                    continue

            task = ready[0]
            label = f"Task {task.id}"
            state = self._state()

            # State transition to BUILDING
            if state.status != WorkflowStatus.BUILDING:
                state.status = transition(state.status, WorkflowStatus.BUILDING)
                self._stores.save_state(state)

            self._progress(f"{label}: {task.description}...")
            try:
                b_res = await execute_task(
                    task,
                    builder=builder,
                    stores=self._stores,
                    config=self._config,
                    plan=state.architecture_plan,
                    research=state.research,
                )
            except (KeyboardInterrupt, asyncio.CancelledError):
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("Task %s crashed: %s", task.id, exc, exc_info=True)
                self._progress(f"{label} FAILED — {exc}")
                task.status = TaskStatus.FAILED
                if not task.result:
                    task.result = f"builder error: {exc}"
                self._stores.save_tasks(
                    [t if t.id != task.id else task for t in self._stores.tasks.load()],
                    project_id=self._state().project_id,
                )
                state = self._state()
                if not any(e.message == str(exc) for e in state.errors):
                    state.errors.append(
                        ErrorRecord(
                            source="builder",
                            kind=type(exc).__name__,
                            message=str(exc),
                            run_id=self._run.run_id if self._run else None,
                        )
                    )
                    self._stores.save_state(state)
                continue

            # Review pass (Expert Coder)
            state = self._state()
            state.status = transition(state.status, WorkflowStatus.REVIEWING)
            self._stores.save_state(state)

            self._progress(f"{label}: reviewing changes...")
            try:
                await review_work(
                    stores=self._stores,
                    config=self._config,
                    task_id=task.id,
                    coder=coder,
                    approval=self._approval,
                )
            except (KeyboardInterrupt, asyncio.CancelledError):
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("Review of task %s crashed: %s", task.id, exc, exc_info=True)
                self._progress(f"{label} review failed — continuing: {exc}")

    async def _verify_and_supervise(self) -> SupervisorReport:
        state = self._state()
        if state.status != WorkflowStatus.TESTING:
            state.status = transition(state.status, WorkflowStatus.TESTING)
            self._stores.save_state(state)

        self._progress("Testing and quality verification...")

        state = self._state()
        state.status = transition(state.status, WorkflowStatus.SUPERVISING)
        self._stores.save_state(state)

        self._progress("Supervisor: auditing repository...")
        supervisor = self._fakes.get("supervisor") or build_supervisor(
            config=self._config,
            workspace=self._stores.root,
            stores=self._stores,
            router=self._router,
            approval=self._approval,
            run_id=self._run.run_id if self._run else None,
        )

        report = await supervise(
            stores=self._stores,
            config=self._config,
            approval=self._approval,
            supervisor=supervisor,
        )
        return report

    async def _repair(self, report: SupervisorReport, incomplete: list[str]) -> None:
        state = self._state()
        state.status = transition(state.status, WorkflowStatus.REPAIRING)
        state.iteration += 1
        self._stores.save_state(state)

        self._stores.recorder.record(
            EventType.REPAIR_STARTED,
            {"iteration": state.iteration, "required_changes": report.required_changes},
            run_id=self._run.run_id if self._run else None,
        )

        repair_id = f"REPAIR-{state.iteration:03d}"
        criteria = list(report.required_changes)
        if incomplete:
            criteria.append(f"Incomplete tasks to finish: {', '.join(incomplete)}")

        repair_task = Task(
            id=repair_id,
            description=f"Self-healing repair iteration {state.iteration}",
            priority=TaskPriority.CRITICAL,
            acceptance_criteria=criteria,
            status=TaskStatus.PENDING,
        )

        extra_ctx = (
            f"<supervisor_report>\nStatus: {report.status}\nSummary: {report.summary}\n"
            f"Required changes:\n" + "\n".join(f"- {c}" for c in criteria) + "\n</supervisor_report>"
        )

        # Arena Tournament Mode: run N distinct model bindings in parallel isolated worktrees
        if self._arena_enabled and self._fakes.get("coder") is None and self._router is not None:
            pool = self._router.candidate_pool("expert_coder", max_count=self._arena_candidates)
            if len(pool) >= 2:
                outcome = await run_repair_arena(
                    stores=self._stores,
                    config=self._config,
                    router=self._router,
                    task=repair_task,
                    plan=state.architecture_plan,
                    research=state.research,
                    errors=state.errors[-5:],
                    extra_context=extra_ctx,
                    approval=self._approval,
                    run_id=self._run.run_id if self._run else None,
                    max_candidates=self._arena_candidates,
                    progress=self._progress,
                )
                if outcome.winner is not None:
                    self._last_repair_notes = (criteria, outcome.winner.improvements)
                    return

        self._progress(f"Self-healing repair iteration {state.iteration}...")
        coder = self._fakes.get("coder") or build_coder(
            config=self._config,
            workspace=self._stores.root,
            stores=self._stores,
            router=self._router,
            approval=self._approval,
            run_id=self._run.run_id if self._run else None,
        )

        rev_res = await coder.review(
            task=repair_task,
            plan=state.architecture_plan,
            research=state.research,
            diff=git_diff(self._stores.root),
            changed_files=git_changed_files(self._stores.root),
            errors=state.errors[-5:],
            extra_context=extra_ctx,
        )
        improvements = list(getattr(rev_res, "improvements", []) or [])
        self._last_repair_notes = (criteria, improvements)

    def _finish_success(self, report: SupervisorReport) -> BuildRunResult:
        state = self._state()
        state.status = transition(state.status, WorkflowStatus.COMPLETED)
        self._stores.save_state(state)

        cp = create_checkpoint(
            f"completed-run-{self._run.run_id[:8]}" if self._run else "completed",
            stores=self._stores,
            description="Build completed successfully",
            run_id=self._run.run_id if self._run else None,
        )

        if self._run:
            self._run.status = RunStatus.COMPLETED
            self._run.phase = WorkflowStatus.COMPLETED
            self._run.finished_at = datetime.now(UTC)
            self._run.summary = "Build completed successfully with supervisor approval"
            if self._stores.runs is not None:
                self._stores.runs.update(self._run)

        self._stores.recorder.record(
            EventType.RUN_COMPLETED,
            {"status": "completed", "verdict": report.status},
            run_id=self._run.run_id if self._run else None,
        )

        # Auto-learn repository memory lesson if a self-healing repair succeeded
        mem_cfg = getattr(self._config, "memory", None)
        if (
            self._last_repair_notes is not None
            and mem_cfg is not None
            and mem_cfg.enabled
            and mem_cfg.auto_learn
        ):
            try:
                req_changes, improvements = self._last_repair_notes
                RepoMemory(self._stores.root, max_entries=mem_cfg.max_entries).record_repair_lesson(
                    req_changes, improvements
                )
            except Exception:
                logger.debug("Failed to record auto-learned repair lesson", exc_info=True)
            finally:
                self._last_repair_notes = None

        tasks = [t for t in self._stores.tasks.load() if not t.id.startswith("REPAIR-")]
        completed = [t for t in tasks if t.status == TaskStatus.COMPLETED]

        usage_totals = None
        if self._stores.usage is not None:
            try:
                usage_totals = self._stores.usage.totals()
            except Exception as exc:
                logger.warning("Failed to calculate usage totals: %s", exc)

        return BuildRunResult(
            status="completed",
            verdict=report.status,
            reason="Build complete and verified by supervisor",
            tasks_total=len(tasks),
            tasks_completed=len(completed),
            changed_files=state.changed_files,
            tests=report.tests,
            build_ok=report.build.ok if report.build else True,
            iterations=state.iteration,
            checkpoint=cp.git_commit if cp else None,
            warnings=report.warnings,
            usage=usage_totals,
        )

    def _finish_failure(self, reason: str, report: SupervisorReport | None = None) -> BuildRunResult:
        state = self._state()
        state.status = transition(state.status, WorkflowStatus.FAILED)
        self._stores.save_state(state)

        if self._run:
            self._run.status = RunStatus.FAILED
            self._run.phase = WorkflowStatus.FAILED
            self._run.finished_at = datetime.now(UTC)
            self._run.error = reason
            if self._stores.runs is not None:
                self._stores.runs.update(self._run)

        self._stores.recorder.record(
            EventType.RUN_FAILED,
            {"status": "failed", "reason": reason},
            run_id=self._run.run_id if self._run else None,
        )

        tasks = [t for t in self._stores.tasks.load() if not t.id.startswith("REPAIR-")]
        completed = [t for t in tasks if t.status == TaskStatus.COMPLETED]
        remaining = [t.id for t in tasks if t.status != TaskStatus.COMPLETED]

        usage_totals = None
        if self._stores.usage is not None:
            try:
                usage_totals = self._stores.usage.totals()
            except Exception as exc:
                logger.warning("Failed to calculate usage totals: %s", exc)

        return BuildRunResult(
            status="failed",
            verdict=report.status if report else "fail",
            reason=reason,
            tasks_total=len(tasks),
            tasks_completed=len(completed),
            remaining_tasks=remaining,
            changed_files=state.changed_files,
            tests=report.tests if report else None,
            build_ok=report.build.ok if report and report.build else False,
            iterations=state.iteration,
            checkpoint=None,
            warnings=report.warnings if report else [],
            usage=usage_totals,
        )

    def _handle_interrupt(self) -> None:
        state = self._state()
        state.status = WorkflowStatus.CANCELLED
        self._stores.save_state(state)

        if self._run:
            self._run.status = RunStatus.CANCELLED
            self._run.phase = WorkflowStatus.CANCELLED
            self._run.finished_at = datetime.now(UTC)
            self._run.error = "Interrupted by user"
            if self._stores.runs is not None:
                self._stores.runs.update(self._run)

        self._stores.recorder.record(
            EventType.INTERRUPTED,
            {"stage": "engine_interrupted"},
            run_id=self._run.run_id if self._run else None,
        )

    async def run(
        self,
        request: str | None = None,
        *,
        dry_run: bool = False,
        resume: bool = False,
    ) -> BuildRunResult | DryRunReport:
        state = self._state()
        await self._ensure_agents()

        if dry_run:
            # Plan without persisting
            planner = self._fakes.get("planner") or build_planner(
                config=self._config,
                workspace=self._stores.root,
                stores=self._stores,
                router=self._router,
            )
            req = request or state.user_request or "Default project build"
            res = await planner.plan(req)
            return DryRunReport(
                planned_tasks=[t.model_dump() for t in res.plan.tasks],
                planned_files=list({f for t in res.plan.tasks for f in t.files}),
                libraries=res.plan.libraries,
                detected_tests=detect_test_command(self._stores.root),
                detected_build=detect_build_command(self._stores.root),
                agent_sequence=["architect", "builder", "expert_coder", "supervisor"],
                max_iterations=self._config.workflow.max_iterations,
            )

        lock = RunLock(self._stores.forgex_dir / "run.lock")
        lock.acquire()

        # Handle resume
        if resume:
            self._resuming = True
            tasks = self._stores.tasks.load()
            for t in tasks:
                if t.status in (TaskStatus.IN_PROGRESS, TaskStatus.FAILED):
                    t.status = TaskStatus.PENDING
            self._stores.save_tasks(tasks, project_id=state.project_id)
            if state.status in (
                WorkflowStatus.COMPLETED,
                WorkflowStatus.FAILED,
                WorkflowStatus.CANCELLED,
                WorkflowStatus.SUPERVISING,
                WorkflowStatus.TESTING,
                WorkflowStatus.REPAIRING,
                WorkflowStatus.REVIEWING,
            ):
                state.status = WorkflowStatus.BUILDING
            self._stores.save_state(state)

        run = RunState(
            run_id=uuid.uuid4().hex,
            project_id=state.project_id,
            request=request or state.user_request or "build",
            phase=state.status,
        )
        if self._stores.runs is not None:
            self._stores.runs.create(run)
        self._run = run
        state.current_run_id = run.run_id
        self._stores.save_state(state)

        self._stores.recorder.record(
            EventType.RUN_STARTED,
            {"request": run.request, "run_id": run.run_id},
            run_id=run.run_id,
        )

        try:
            await self._ensure_plan(request)
            await self._task_loop()

            while True:
                try:
                    report = await self._verify_and_supervise()
                except (KeyboardInterrupt, asyncio.CancelledError):
                    raise
                except Exception as exc:
                    logger.error("Supervisor crashed: %s", exc, exc_info=True)
                    return self._finish_failure(f"Supervisor error: {exc}")

                incomplete = self._incomplete_tasks()

                # Gate 0: Implementation complete check
                if report.status == "pass" and not incomplete:
                    return self._finish_success(report)

                if report.status == "needs_review":
                    return self._finish_failure(
                        "supervisor verdict: needs_review (cannot verify)", report
                    )

                state = self._state()
                if state.iteration >= self._max_iterations:
                    return self._finish_failure(
                        f"maximum repair iterations reached ({self._max_iterations})",
                        report,
                    )

                try:
                    await self._repair(report, incomplete)
                except (KeyboardInterrupt, asyncio.CancelledError):
                    raise
                except Exception as exc:
                    logger.error("Repair iteration crashed: %s", exc, exc_info=True)
                    return self._finish_failure(f"Repair error: {exc}", report)

        except (KeyboardInterrupt, asyncio.CancelledError):
            self._handle_interrupt()
            raise
        finally:
            await self._cleanup()
            lock.release()

    async def fix(
        self,
        *,
        arena: bool | None = None,
        candidates: int | None = None,
    ) -> BuildRunResult:
        """§12/§22 `forgex fix`: on-demand repair loop without replanning (optional Arena mode)."""
        if arena is not None:
            self._arena_enabled = arena
        if candidates is not None:
            self._arena_candidates = max(1, min(4, candidates))
        state = self._state()
        await self._ensure_agents()
        self._resuming = True
        if state.status in (
            WorkflowStatus.COMPLETED,
            WorkflowStatus.FAILED,
            WorkflowStatus.CANCELLED,
            WorkflowStatus.INITIALIZING,
        ):
            logger.debug("fix() from state %s — resetting to testing", state.status.value)
            state.status = WorkflowStatus.TESTING
        elif state.status != WorkflowStatus.TESTING:
            state.status = WorkflowStatus.TESTING
        state.iteration = 0
        self._stores.save_state(state)

        lock = RunLock(self._stores.forgex_dir / "run.lock")
        lock.acquire()

        run = RunState(
            run_id=uuid.uuid4().hex,
            project_id=state.project_id,
            request="fix",
            phase=state.status,
        )
        if self._stores.runs is not None:
            self._stores.runs.create(run)
        self._run = run
        state.current_run_id = run.run_id
        self._stores.save_state(state)

        self._stores.recorder.record(
            EventType.RUN_STARTED,
            {"mode": "fix", "run_id": run.run_id},
            run_id=run.run_id,
        )

        try:
            while True:
                try:
                    report = await self._verify_and_supervise()
                except (KeyboardInterrupt, asyncio.CancelledError):
                    raise
                except Exception as exc:
                    logger.error("Supervisor crashed in fix mode: %s", exc, exc_info=True)
                    return self._finish_failure(f"Supervisor error: {exc}")

                incomplete = self._incomplete_tasks()
                if report.status == "pass":
                    return self._finish_success(report)
                if report.status == "needs_review":
                    return self._finish_failure(
                        "supervisor verdict: needs_review (cannot verify)", report
                    )
                state = self._state()
                if state.iteration >= self._max_iterations:
                    return self._finish_failure(
                        f"maximum repair iterations reached ({self._max_iterations})",
                        report,
                    )
                try:
                    await self._repair(report, incomplete)
                except (KeyboardInterrupt, asyncio.CancelledError):
                    raise
                except Exception as exc:
                    logger.error("Repair iteration crashed in fix mode: %s", exc, exc_info=True)
                    return self._finish_failure(f"Repair error: {exc}", report)
        except (KeyboardInterrupt, asyncio.CancelledError):
            self._handle_interrupt()
            raise
        finally:
            await self._cleanup()
            lock.release()

    build = run
