from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from autonomous_maintenance.domain import (
    AgentExecution,
    AgentRole,
    Approval,
    ApprovalDecision,
    ApprovalGate,
    Artifact,
    ArtifactKind,
    ExecutionEvent,
    ExecutionStatus,
    Finding,
    Repository,
    Task,
    WorkflowRun,
    WorkflowState,
)

NOW = datetime(2026, 12, 6, tzinfo=UTC)


@pytest.fixture
def repository(tmp_path: Path) -> Repository:
    return Repository(local_path=tmp_path)


@pytest.fixture
def run(repository: Repository) -> WorkflowRun:
    task = Task(repository_id=repository.id, objective="Check rounding", created_at=NOW)
    return WorkflowRun(task_id=task.id, created_at=NOW)


def test_task_round_trip(repository: Repository) -> None:
    task = Task(
        repository_id=repository.id, objective="  Check rounding  ", created_at=NOW
    )
    assert task.objective == "Check rounding"
    assert Task.model_validate_json(task.model_dump_json()) == task


def test_rejects_empty_objective(repository: Repository) -> None:
    with pytest.raises(ValidationError, match="objective"):
        Task(repository_id=repository.id, objective="  ", created_at=NOW)


def test_rejects_naive_timestamp(repository: Repository) -> None:
    with pytest.raises(ValidationError, match="timezone"):
        Task(
            repository_id=repository.id,
            objective="Check rounding",
            created_at=datetime(2026, 1, 1),
        )


def test_run_starts_pending(run: WorkflowRun) -> None:
    assert run.state is WorkflowState.PENDING


def test_rejects_zero_attempt(run: WorkflowRun) -> None:
    with pytest.raises(ValidationError, match="attempt"):
        AgentExecution(run_id=run.id, role=AgentRole.SCANNER, attempt=0, started_at=NOW)


@pytest.mark.parametrize(
    ("status", "finished_at"),
    [
        (ExecutionStatus.RUNNING, NOW),
        (ExecutionStatus.SUCCEEDED, None),
        (ExecutionStatus.FAILED, NOW - timedelta(seconds=1)),
    ],
)
def test_rejects_inconsistent_execution_times(
    run: WorkflowRun, status: ExecutionStatus, finished_at: datetime | None
) -> None:
    with pytest.raises(ValidationError, match="finish time"):
        AgentExecution(
            run_id=run.id,
            role=AgentRole.SCANNER,
            attempt=1,
            status=status,
            started_at=NOW,
            finished_at=finished_at,
        )


@pytest.mark.parametrize("gate", list(ApprovalGate))
def test_approval_preserves_gate(run: WorkflowRun, gate: ApprovalGate) -> None:
    approval = Approval(
        run_id=run.id,
        gate=gate,
        decision=ApprovalDecision.APPROVED,
        actor="maintainer",
        decided_at=NOW,
    )
    restored = Approval.model_validate_json(approval.model_dump_json())
    assert restored.gate is gate


def test_run_outputs_reference_their_owners(run: WorkflowRun) -> None:
    execution = AgentExecution(
        run_id=run.id, role=AgentRole.SCANNER, attempt=1, started_at=NOW
    )
    event = ExecutionEvent(
        execution_id=execution.id, sequence=1, kind="started", occurred_at=NOW
    )
    finding = Finding(
        execution_id=execution.id,
        summary="Incorrect rounding",
        evidence="Fractional cents are rounded twice.",
        file=Path("billing.py"),
        line=12,
    )
    artifact = Artifact(run_id=run.id, kind=ArtifactKind.PLAN, location="plan.md")
    assert event.execution_id == finding.execution_id == execution.id
    assert artifact.run_id == execution.run_id == run.id


def test_rejects_finding_line_without_file(run: WorkflowRun) -> None:
    execution = AgentExecution(
        run_id=run.id, role=AgentRole.SCANNER, attempt=1, started_at=NOW
    )
    with pytest.raises(ValidationError, match="requires a file"):
        Finding(execution_id=execution.id, summary="Issue", evidence="Evidence", line=1)
