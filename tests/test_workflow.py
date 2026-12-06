"""Prove the mock workflow respects human decisions and stops on failures."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import BaseModel

from autonomous_maintenance.agents import AgentLimits
from autonomous_maintenance.agents.schemas import CheckResult, CheckStatus, PlanOutput
from autonomous_maintenance.domain import (
    AgentRole,
    Approval,
    ApprovalDecision,
    ApprovalGate,
    ExecutionStatus,
    Repository,
    Task,
    WorkflowState,
)
from autonomous_maintenance.providers import (
    AgentEvent,
    AgentRequest,
    Progress,
    ProviderError,
)
from autonomous_maintenance.providers.mock import MockProvider
from autonomous_maintenance.workflow import Simulation, Workflow, WorkflowError

_RESPONSES = {
    AgentRole.SCANNER: '{"findings":[]}',
    AgentRole.PLANNER: '{"summary":"Validate quantity","steps":[]}',
    AgentRole.DEVELOPER: '{"summary":"Simulated change","changed_files":["billing.py"]}',
    AgentRole.TESTER: '{"summary":"Check passed","failures":[]}',
    AgentRole.REVIEWER: '{"verdict":"acceptable","feedback":[]}',
    AgentRole.SECURITY: '{"findings":[]}',
}


def make_workflow(
    directory: Path,
    *,
    scanner: MockProvider | None = None,
    limits: AgentLimits = AgentLimits(),
) -> Workflow:
    """Supply local, deterministic responses so tests require no model or Git checkout."""
    repository = Repository(local_path=directory)
    task = Task(
        repository_id=repository.id,
        objective="Check invoice quantity",
        created_at=datetime.now(UTC),
    )
    providers = {
        role: MockProvider(response, (Progress("turn.started"),))
        for role, response in _RESPONSES.items()
    }
    if scanner is not None:
        providers[AgentRole.SCANNER] = scanner
    simulation = Simulation(
        checks=(
            CheckResult(name="pytest", status=CheckStatus.PASSED, output="1 passed"),
        ),
        diff="+    validate(quantity)",
    )
    return Workflow(repository, task, providers, simulation, limits=limits)


def decision(
    workflow: Workflow,
    gate: ApprovalGate,
    verdict: ApprovalDecision = ApprovalDecision.APPROVED,
) -> Approval:
    """Create an explicit human decision tied to the current run."""
    return Approval(
        run_id=workflow.run.id,
        gate=gate,
        decision=verdict,
        actor="maintainer",
        decided_at=datetime.now(UTC),
    )


def test_stops_at_both_approval_gates(tmp_path: Path) -> None:
    """Check progression, recorded outputs, and the absence of real file changes."""
    workflow = make_workflow(tmp_path)
    assert (
        asyncio.run(workflow.advance()).state
        is WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL
    )
    assert [attempt.execution.role for attempt in workflow.attempts] == [
        AgentRole.SCANNER,
        AgentRole.PLANNER,
    ]
    proposal = workflow.attempts[-1].output_json
    assert (
        proposal is not None
        and PlanOutput.model_validate_json(proposal).summary == "Validate quantity"
    )
    with pytest.raises(WorkflowError, match="Cannot advance"):
        asyncio.run(workflow.advance())
    with pytest.raises(WorkflowError, match="approval gate"):
        workflow.decide(decision(workflow, ApprovalGate.FINAL_REVIEW))
    with pytest.raises(WorkflowError, match="approval gate"):
        workflow.decide(
            decision(workflow, ApprovalGate.IMPLEMENTATION).model_copy(
                update={"run_id": uuid4()}
            )
        )

    implementation = decision(workflow, ApprovalGate.IMPLEMENTATION)
    workflow.decide(implementation)
    with pytest.raises(WorkflowError, match="approval gate"):
        workflow.decide(implementation)
    assert asyncio.run(workflow.advance()).state is WorkflowState.AWAITING_APPROVAL
    assert [attempt.execution.role for attempt in workflow.attempts] == list(AgentRole)
    assert all(
        attempt.execution.status is ExecutionStatus.SUCCEEDED
        for attempt in workflow.attempts
    )
    assert all(
        attempt.events[0].execution_id == attempt.execution.id
        and attempt.events[0].sequence == 1
        for attempt in workflow.attempts
    )
    assert list(tmp_path.iterdir()) == []

    final = decision(workflow, ApprovalGate.FINAL_REVIEW)
    assert workflow.decide(final).state is WorkflowState.COMPLETED
    assert workflow.approvals == (implementation, final)
    assert [transition.current for transition in workflow.transitions] == [
        WorkflowState.SCANNING,
        WorkflowState.PLANNING,
        WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL,
        WorkflowState.IMPLEMENTING,
        WorkflowState.TESTING,
        WorkflowState.REVIEWING,
        WorkflowState.AWAITING_APPROVAL,
        WorkflowState.COMPLETED,
    ]
    with pytest.raises(WorkflowError, match="Invalid transition"):
        workflow.cancel()


@pytest.mark.parametrize("gate", list(ApprovalGate))
def test_rejection_ends_run(tmp_path: Path, gate: ApprovalGate) -> None:
    """Keep the rejection in history and make it impossible to continue."""
    workflow = make_workflow(tmp_path)
    asyncio.run(workflow.advance())
    if gate == ApprovalGate.FINAL_REVIEW:
        workflow.decide(decision(workflow, ApprovalGate.IMPLEMENTATION))
        asyncio.run(workflow.advance())
    rejection = decision(workflow, gate, ApprovalDecision.REJECTED)
    assert workflow.decide(rejection).state is WorkflowState.CANCELLED
    assert workflow.approvals[-1] == rejection
    with pytest.raises(WorkflowError, match="Cannot advance"):
        asyncio.run(workflow.advance())


def test_pause_restores_same_gate(tmp_path: Path) -> None:
    """Pause preserves the pending human decision and its attempt history."""
    workflow = make_workflow(tmp_path)
    asyncio.run(workflow.advance())
    before = workflow.attempts
    assert workflow.pause().state is WorkflowState.PAUSED
    with pytest.raises(WorkflowError, match="approval gate"):
        workflow.decide(decision(workflow, ApprovalGate.IMPLEMENTATION))
    assert workflow.resume().state is WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL
    assert workflow.attempts == before
    assert workflow.cancel().state is WorkflowState.CANCELLED


class FailsOnce(MockProvider):
    """Simulate a provider that succeeds on its next attempt."""

    def __init__(self) -> None:
        """Configure the response used after the first invocation."""
        super().__init__('{"findings":[]}')
        self.calls = 0

    async def stream[Output: BaseModel](
        self, request: AgentRequest[Output]
    ) -> AsyncGenerator[AgentEvent[Output], None]:
        """Fail once and then delegate schema validation to the mock provider."""
        self.calls += 1
        if self.calls == 1:
            raise ProviderError("temporary failure")
        async with aclosing(super().stream(request)) as events:
            async for event in events:
                yield event


def test_retries_preserve_failed_attempt(tmp_path: Path) -> None:
    """Record both attempts and advance only after the scanner succeeds."""
    workflow = make_workflow(tmp_path, scanner=FailsOnce())
    asyncio.run(workflow.advance())
    scan_attempts = [
        attempt
        for attempt in workflow.attempts
        if attempt.execution.role is AgentRole.SCANNER
    ]
    assert [attempt.execution.attempt for attempt in scan_attempts] == [1, 2]
    assert [attempt.execution.status for attempt in scan_attempts] == [
        ExecutionStatus.FAILED,
        ExecutionStatus.SUCCEEDED,
    ]
    assert scan_attempts[0].error is not None
    assert scan_attempts[1].error is None


def test_retries_stop_at_limit(tmp_path: Path) -> None:
    """Stop repeated failures before invoking downstream roles."""
    workflow = make_workflow(tmp_path, scanner=MockProvider("{}"))
    with pytest.raises(WorkflowError, match="scanning"):
        asyncio.run(workflow.advance())
    assert workflow.run.state is WorkflowState.FAILED
    assert len(workflow.attempts) == 2
    assert all(
        attempt.execution.role is AgentRole.SCANNER for attempt in workflow.attempts
    )


class BlockingMock(MockProvider):
    """Wait for cancellation or timeout and report that cleanup ran."""

    def __init__(self) -> None:
        """Expose a synchronization point so tests can cancel active work."""
        super().__init__('{"findings":[]}')
        self.started = asyncio.Event()
        self.closed = 0

    async def stream[Output: BaseModel](
        self, request: AgentRequest[Output]
    ) -> AsyncGenerator[AgentEvent[Output], None]:
        """Emit progress before blocking to exercise cancellation during consumption."""
        try:
            yield Progress("turn.started")
            self.started.set()
            await asyncio.Future[None]()
        finally:
            self.closed += 1


def test_active_cancel_closes_stream(tmp_path: Path) -> None:
    """Interrupt active work, close the stream, and retain the cancelled attempt."""

    async def run() -> None:
        """Coordinate cancellation and a competing advance on a single event loop."""
        provider = BlockingMock()
        workflow = make_workflow(tmp_path, scanner=provider)
        active = asyncio.create_task(workflow.advance())
        await provider.started.wait()
        with pytest.raises(WorkflowError, match="already advancing"):
            await workflow.advance()
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert provider.closed == 1
        assert workflow.run.state is WorkflowState.CANCELLED
        assert workflow.attempts[0].execution.status is ExecutionStatus.CANCELLED
        assert workflow.attempts[0].events[0].kind == "turn.started"

    asyncio.run(run())


def test_timeout_closes_each_attempt(tmp_path: Path) -> None:
    """Enforce the workflow deadline even for a mock that ignores its request timeout."""
    provider = BlockingMock()
    workflow = make_workflow(
        tmp_path, scanner=provider, limits=AgentLimits(timeout_seconds=0.01)
    )
    with pytest.raises(WorkflowError, match="scanning"):
        asyncio.run(workflow.advance())
    assert workflow.run.state is WorkflowState.FAILED
    assert provider.closed == 2
    assert [attempt.execution.status for attempt in workflow.attempts] == [
        ExecutionStatus.TIMED_OUT,
        ExecutionStatus.TIMED_OUT,
    ]
