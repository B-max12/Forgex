from __future__ import annotations

import subprocess
from pathlib import Path

from forgex.config import load_config
from forgex.models.router import ModelRouter
from forgex.orchestration.arena import run_repair_arena
from forgex.orchestration.engine import BuildEngine
from forgex.orchestration.stores import open_stores
from forgex.orchestration.worktree import select_parallel_wave
from forgex.project import initialize_project
from forgex.schemas.agent import BuilderResult, ExpertCoderResult, SupervisorJudgment
from forgex.schemas.plan import ArchitecturePlan
from forgex.schemas.task import Task


def _seed_repo(tmp_path: Path, monkeypatch, *, test_body: str, tasks_data: list[dict]) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir(exist_ok=True)
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@test.com"], cwd=tmp_path, check=True)
    initialize_project(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname="demo"\ndependencies=["pytest"]\n', encoding="utf-8"
    )
    (tmp_path / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (tmp_path / "test_app.py").write_text(test_body, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init", "-q"], cwd=tmp_path, check=True)

    with open_stores(tmp_path) as stores:
        tasks = [
            Task(
                id=t["id"],
                description=t["description"],
                files=t.get("files", []),
                depends_on=t.get("depends_on", []),
            )
            for t in tasks_data
        ]
        state = stores.state.load()
        state.architecture_plan = ArchitecturePlan.model_validate({"goal": "demo", "tasks": tasks_data})
        stores.save_state(state)
        stores.save_tasks(tasks, project_id=state.project_id)


def test_select_parallel_wave_respects_disjoint_files():
    t1 = Task(id="TASK-001", description="a", files=["a.py"])
    t2 = Task(id="TASK-002", description="b", files=["b.py"])
    t3 = Task(id="TASK-003", description="c", files=["a.py", "c.py"])
    t4 = Task(id="TASK-004", description="d", files=[])

    wave = select_parallel_wave([t1, t2, t3, t4], max_parallel=3)
    assert [t.id for t in wave] == ["TASK-001", "TASK-002"]


async def test_parallel_dag_wave_execution_in_engine(tmp_path: Path, monkeypatch):
    tasks_data = [
        {"id": "TASK-001", "description": "Create alpha", "files": ["alpha.txt"]},
        {"id": "TASK-002", "description": "Create beta", "files": ["beta.txt"]},
    ]
    _seed_repo(tmp_path, monkeypatch, test_body="def test_ok():\n    assert True\n", tasks_data=tasks_data)

    seen_tasks: list[str] = []

    class FakeParallelBuilder:
        async def execute(self, task, *, plan, research=None):
            seen_tasks.append(task.id)
            return BuilderResult(status="completed", summary=f"done {task.id}", changed_files=list(task.files))

        async def aclose(self):
            pass

    class FakeCoder:
        async def review(self, **kwargs):
            return ExpertCoderResult(status="completed", summary="clean")

        async def aclose(self):
            pass

    class FakeSup:
        async def audit(self, **kwargs):
            return SupervisorJudgment(status="pass", summary="all green")

        async def aclose(self):
            pass

    progress_msgs: list[str] = []
    with open_stores(tmp_path) as stores:
        engine = BuildEngine(
            stores=stores,
            config=load_config(tmp_path),
            progress=progress_msgs.append,
            agents={"builder": FakeParallelBuilder(), "coder": FakeCoder(), "supervisor": FakeSup()},
        )
        res = await engine.build(request=None)

    assert res.status == "completed"
    assert set(seen_tasks) == {"TASK-001", "TASK-002"}
    assert any("Parallel DAG wave" in m for m in progress_msgs)


async def test_repair_arena_selects_and_applies_passing_candidate(tmp_path: Path, monkeypatch):
    _seed_repo(
        tmp_path,
        monkeypatch,
        test_body="from app import add\ndef test_add():\n    assert add(2, 3) == 5\n",
        tasks_data=[{"id": "TASK-001", "description": "fix add", "files": ["app.py"]}],
    )

    class BadCandidateCoder:
        def __init__(self, wt: Path) -> None:
            self.wt = wt

        async def review(self, **kwargs):
            # Leaves bug unfixed
            (self.wt / "app.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
            return ExpertCoderResult(status="completed", summary="tried mul", changed_files=["app.py"])

    class GoodCandidateCoder:
        def __init__(self, wt: Path) -> None:
            self.wt = wt

        async def review(self, **kwargs):
            # Fixes bug!
            (self.wt / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            return ExpertCoderResult(
                status="completed",
                summary="fixed add operator",
                changed_files=["app.py"],
                improvements=["Replaced subtraction with addition in add()"],
            )

    cfg = load_config(tmp_path)
    cfg.permissions.mode = "auto"
    router = ModelRouter(cfg)
    with open_stores(tmp_path) as stores:
        outcome = await run_repair_arena(
            stores=stores,
            config=cfg,
            router=router,
            task=Task(id="REPAIR-001", description="Fix failing test_add"),
            max_candidates=2,
            candidate_factories=[
                ("model_a", "bad-model", lambda wt: BadCandidateCoder(wt)),
                ("model_b", "good-model", lambda wt: GoodCandidateCoder(wt)),
            ],
        )

    assert outcome.winner is not None
    assert outcome.winner.provider == "model_b"
    assert outcome.winner.verification_passed is True
    assert "app.py" in outcome.applied_files
    # Main workspace now has the winning fix!
    assert "return a + b" in (tmp_path / "app.py").read_text(encoding="utf-8")
    # All temporary arena worktrees cleaned up
    wt_dir = tmp_path / ".forgex" / "worktrees"
    assert not wt_dir.exists() or list(wt_dir.iterdir()) == []
