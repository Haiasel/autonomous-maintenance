"""Verify durable checkpoints and prove that worktree changes stay isolated."""

import asyncio
import os
import subprocess
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import BaseModel

from autonomous_maintenance import workflow as workflow_module
from autonomous_maintenance.domain import (
    AgentExecution,
    AgentRole,
    Approval,
    ApprovalDecision,
    ApprovalGate,
    ExecutionStatus,
    Repository,
    Task,
    WorkflowState,
)
from autonomous_maintenance.postgres import PostgresWorkflowStore
from autonomous_maintenance.providers import AgentEvent, AgentRequest, WorkspaceAccess
from autonomous_maintenance.providers.mock import MockProvider
from autonomous_maintenance.workflow import (
    Attempt,
    PersistenceError,
    Simulation,
    Workflow,
    WorkflowError,
)
from autonomous_maintenance.worktrees import WorktreeError, WorktreeSpec


@pytest.fixture
def store() -> PostgresWorkflowStore:
    """Apply migrations against an explicitly supplied test database."""
    dsn = os.getenv("AUTOMAINTAINER_TEST_DSN")
    if dsn is None:
        pytest.skip("Set AUTOMAINTAINER_TEST_DSN to run PostgreSQL integration tests")
    result = PostgresWorkflowStore(dsn)
    result.migrate()
    result.migrate()
    return result


@pytest.fixture
def providers() -> dict[AgentRole, MockProvider]:
    """Supply role responses for an invoice validation fixture."""
    responses = {
        AgentRole.SCANNER: '{"findings":[]}',
        AgentRole.PLANNER: '{"summary":"Validate quantity","steps":[]}',
        AgentRole.DEVELOPER: '{"summary":"Updated validation","changed_files":["billing.py"]}',
        AgentRole.TESTER: '{"summary":"Reviewed supplied checks","failures":[]}',
        AgentRole.REVIEWER: '{"verdict":"acceptable","feedback":[]}',
        AgentRole.SECURITY: '{"findings":[]}',
    }
    return {role: MockProvider(response) for role, response in responses.items()}


def new_workflow(
    directory: Path,
    providers: dict[AgentRole, MockProvider],
    store: PostgresWorkflowStore,
    *,
    worktree_root: Path | None = None,
) -> Workflow:
    """Persist a pending run with unique repository and task IDs."""
    repository = Repository(local_path=directory)
    task = Task(
        repository_id=repository.id,
        objective="Validate quantity",
        created_at=datetime.now(UTC),
    )
    return Workflow(
        repository,
        task,
        providers,
        Simulation(diff="+ guard(quantity)", checks=()),
        store=store,
        worktree_root=worktree_root,
    )


def approval(
    run: Workflow, gate: ApprovalGate, *, digest: str | None = None
) -> Approval:
    """Construct a maintainer decision scoped to a run and optionally its diff."""
    return Approval(
        run_id=run.run.id,
        gate=gate,
        decision=ApprovalDecision.APPROVED,
        actor="maintainer",
        decided_at=datetime.now(UTC),
        review_digest=digest,
    )


def test_durable_gates_and_stale_writer(
    tmp_path: Path,
    store: PostgresWorkflowStore,
    providers: dict[AgentRole, MockProvider],
) -> None:
    """Accept exactly one approval and recover subsequent gates after reload."""
    original = new_workflow(tmp_path, providers, store)
    asyncio.run(original.advance())
    current = Workflow.load(original.run.id, providers, store)
    stale = Workflow.load(original.run.id, providers, store)
    decision = approval(current, ApprovalGate.IMPLEMENTATION)
    current.decide(decision)
    with pytest.raises(PersistenceError, match="checkpoint changed"):
        stale.decide(decision)

    resumed = Workflow.load(original.run.id, providers, store)
    assert resumed.approvals == (decision,)
    assert len(resumed.attempts) == 2
    assert asyncio.run(resumed.advance()).state == WorkflowState.AWAITING_APPROVAL
    final = Workflow.load(original.run.id, providers, store)
    final_decision = approval(final, ApprovalGate.FINAL_REVIEW)
    final.decide(final_decision)
    saved, _ = store.load(original.run.id)
    assert saved.run.state == WorkflowState.COMPLETED
    assert saved.approvals == (decision, final_decision)
    assert len(saved.attempts) == 6


def test_recover_stopped_worker(
    tmp_path: Path,
    store: PostgresWorkflowStore,
    providers: dict[AgentRole, MockProvider],
) -> None:
    """Recover a checkpoint from just before a worker died during scanning."""
    original = new_workflow(tmp_path, providers, store)
    snapshot, revision = store.load(original.run.id)
    running = AgentExecution(
        run_id=original.run.id,
        role=AgentRole.SCANNER,
        attempt=1,
        started_at=datetime.now(UTC),
    )
    store.save(
        snapshot.model_copy(
            update={
                "run": original.run.model_copy(
                    update={"state": WorkflowState.SCANNING}
                ),
                "active": True,
                "attempts": (Attempt(running, ()),),
            }
        ),
        revision,
    )
    recovered = Workflow.load(original.run.id, providers, store)
    with pytest.raises(WorkflowError, match="Recover"):
        asyncio.run(recovered.advance())
    with pytest.raises(WorkflowError, match="stopped worker"):
        recovered.recover_interrupted(previous_worker_stopped=False)
    assert (
        recovered.recover_interrupted(previous_worker_stopped=True).state
        == WorkflowState.PAUSED
    )
    saved = Workflow.load(original.run.id, providers, store)
    assert saved.attempts[0].execution.status == ExecutionStatus.CANCELLED
    assert saved.resume().state == WorkflowState.PENDING
    asyncio.run(saved.advance())
    assert saved.attempts[1].execution.attempt == 2


def git(cwd: Path, *args: str) -> str:
    """Run Git against the temporary test repository."""
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """Create a committed repository without relying on the user's Git identity."""
    path = tmp_path / "source"
    path.mkdir()
    git(path, "init", "-b", "main")
    (path / "billing.py").write_text("quantity = 0\n")
    git(path, "add", "billing.py")
    git(
        path,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "Initial",
    )
    return path


def test_worktree_reconciles_and_includes_new_files(checkout: Path) -> None:
    """Capture tracked and untracked changes without touching the source checkout."""
    spec = WorktreeSpec.reserve(checkout, checkout.parent / "runs", uuid4())
    path = spec.prepare()
    assert spec.prepare() == path
    (path / "billing.py").write_text("quantity = 1\n")
    (path / "new.py").write_text("assert True\n")
    snapshot = spec.snapshot()
    assert "+quantity = 1" in snapshot.diff and "new.py" in snapshot.diff
    assert git(checkout, "status", "--porcelain") == ""
    assert git(checkout, "branch", "--show-current") == "main"
    git(path, "switch", "-c", "unexpected")
    with pytest.raises(WorktreeError, match="approved base"):
        spec.verify()


class FixtureEditor(MockProvider):
    """Edit a test file in the exact workspace passed to a write request."""

    def __init__(self, *, worktree: WorktreeSpec) -> None:
        """Capture the spec the application would hand to the live provider."""
        super().__init__('{"summary":"Fixed quantity","changed_files":["billing.py"]}')
        self.spec = worktree

    async def stream[Output: BaseModel](
        self, request: AgentRequest[Output]
    ) -> AsyncGenerator[AgentEvent[Output], None]:
        """Simulate a developer edit without a model call."""
        assert request.workspace_access == WorkspaceAccess.WORKSPACE_WRITE
        assert request.working_directory == self.spec.path
        self.spec.verify()
        (self.spec.path / "billing.py").write_text("quantity = 1\n")
        async with aclosing(super().stream(request)) as events:
            async for event in events:
                yield event


def test_worktree_gate_binds_exact_diff(
    checkout: Path,
    store: PostgresWorkflowStore,
    providers: dict[AgentRole, MockProvider],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify approval gates around a real Git worktree with a fixture editor."""
    monkeypatch.setattr(workflow_module, "CodexProvider", FixtureEditor)
    run = new_workflow(
        checkout, providers, store, worktree_root=checkout.parent / "runs"
    )
    asyncio.run(run.advance())
    spec = run.worktree
    assert spec is not None and not spec.path.exists()
    run.decide(approval(run, ApprovalGate.IMPLEMENTATION))
    asyncio.run(run.advance())
    run = Workflow.load(run.run.id, providers, store)
    snapshot = run.review
    assert snapshot is not None and "+quantity = 1" in snapshot.diff
    assert (checkout / "billing.py").read_text() == "quantity = 0\n"
    with pytest.raises(WorkflowError, match="identify the reviewed diff"):
        run.decide(approval(run, ApprovalGate.FINAL_REVIEW))

    final = approval(run, ApprovalGate.FINAL_REVIEW, digest=snapshot.digest)
    (spec.path / "billing.py").write_text("quantity = 2\n")
    with pytest.raises(WorkflowError, match="changed after review"):
        run.decide(final)
    (spec.path / "billing.py").write_text("quantity = 1\n")
    assert run.decide(final).state == WorkflowState.COMPLETED
