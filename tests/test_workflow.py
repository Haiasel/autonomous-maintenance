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
from autonomous_maintenance.postgres import PostgresWorkflowStore
from autonomous_maintenance.providers import (
    AgentEvent,
    AgentRequest,
    Progress,
    ProviderError,
)
from autonomous_maintenance.providers.mock import MockProvider
from autonomous_maintenance.workflow import (
    Simulation,
    Workflow,
    WorkflowError,
    WorkflowStore,
)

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
    reviews: tuple[MockProvider, MockProvider] | None = None,
    store: WorkflowStore | None = None,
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
    if reviews is not None:
        providers[AgentRole.REVIEWER], providers[AgentRole.SECURITY] = reviews
    simulation = Simulation(
        checks=(
            CheckResult(name="pytest", status=CheckStatus.PASSED, output="1 passed"),
        ),
        diff="+    validate(quantity)",
    )
    return Workflow(repository, task, providers, simulation, limits=limits, store=store)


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


class ControlledReview(MockProvider):
    """Expose when a review streams, pauses, and closes without sleeping in tests."""

    def __init__(self, role: AgentRole, *, fail: bool = False) -> None:
        """Select the canned result and a distinct progress event for the role."""
        super().__init__(_RESPONSES[role])
        self.kind = f"{role.value}.progress"
        self.fail = fail
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.finished = asyncio.Event()
        self.closed = 0

    async def stream[Output: BaseModel](
        self, request: AgentRequest[Output]
    ) -> AsyncGenerator[AgentEvent[Output], None]:
        """Hold completion until the test permits this role to finish."""
        assert "+    validate(quantity)" in request.prompt
        try:
            yield Progress(self.kind)
            self.started.set()
            await self.release.wait()
            if self.fail:
                raise ProviderError("review provider unavailable")
            async with aclosing(super().stream(request)) as events:
                async for event in events:
                    yield event
        finally:
            self.closed += 1
            self.finished.set()


async def wait_for_reviews(
    reviewer: ControlledReview, security: ControlledReview
) -> None:
    """Establish that both streams started before either can finish."""
    async with asyncio.timeout(3):
        await reviewer.started.wait()
        await security.started.wait()


def test_parallel_reviews_join_before_approval(tmp_path: Path) -> None:
    """Complete Security first and verify each output stays on its own attempt."""

    async def run() -> None:
        """Control completion order explicitly instead of relying on task timing."""
        reviewer = ControlledReview(AgentRole.REVIEWER)
        security = ControlledReview(AgentRole.SECURITY)
        workflow = make_workflow(tmp_path, reviews=(reviewer, security))
        await workflow.advance()
        workflow.decide(decision(workflow, ApprovalGate.IMPLEMENTATION))
        active = asyncio.create_task(workflow.advance())
        await wait_for_reviews(reviewer, security)
        assert [attempt.execution.status for attempt in workflow.attempts[-2:]] == [
            ExecutionStatus.RUNNING,
            ExecutionStatus.RUNNING,
        ]

        security.release.set()
        await asyncio.wait_for(security.finished.wait(), timeout=3)
        assert workflow.snapshot().run.state == WorkflowState.REVIEWING
        with pytest.raises(WorkflowError, match="already advancing"):
            workflow.decide(decision(workflow, ApprovalGate.FINAL_REVIEW))

        reviewer.release.set()
        assert (
            await asyncio.wait_for(active, timeout=3)
        ).state == WorkflowState.AWAITING_APPROVAL
        for attempt in workflow.attempts[-2:]:
            role = attempt.execution.role
            assert attempt.execution.status is ExecutionStatus.SUCCEEDED
            assert attempt.output_json == _RESPONSES[role]
            (event,) = attempt.events
            assert event.execution_id == attempt.execution.id
            assert event.kind == f"{role.value}.progress"

    asyncio.run(run())


def test_parallel_review_failure_cancels_sibling(tmp_path: Path) -> None:
    """Cancel the other review after bounded retries and retain all three attempts."""

    async def run() -> None:
        """Hold Security open while Reviewer exhausts both attempts."""
        reviewer = ControlledReview(AgentRole.REVIEWER, fail=True)
        security = ControlledReview(AgentRole.SECURITY)
        workflow = make_workflow(tmp_path, reviews=(reviewer, security))
        await workflow.advance()
        workflow.decide(decision(workflow, ApprovalGate.IMPLEMENTATION))
        active = asyncio.create_task(workflow.advance())
        await wait_for_reviews(reviewer, security)
        reviewer.release.set()
        with pytest.raises(WorkflowError, match="reviewing"):
            await asyncio.wait_for(active, timeout=3)
        assert workflow.run.state == WorkflowState.FAILED
        assert reviewer.closed == 2 and security.closed == 1
        attempts = workflow.attempts[-3:]
        assert [
            (item.execution.role, item.execution.attempt, item.execution.status)
            for item in attempts
        ] == [
            (AgentRole.REVIEWER, 1, ExecutionStatus.FAILED),
            (AgentRole.SECURITY, 1, ExecutionStatus.CANCELLED),
            (AgentRole.REVIEWER, 2, ExecutionStatus.FAILED),
        ]
        assert all(
            item.events[0].execution_id == item.execution.id for item in attempts
        )
        assert all(
            item.current != WorkflowState.AWAITING_APPROVAL
            for item in workflow.transitions
        )

    asyncio.run(run())


def test_cancel_active_reviews_closes_both_streams(tmp_path: Path) -> None:
    """Propagate operator cancellation and finish both attempt records."""

    async def run() -> None:
        """Cancel the parent task while both review roles are blocked."""
        reviewer = ControlledReview(AgentRole.REVIEWER)
        security = ControlledReview(AgentRole.SECURITY)
        workflow = make_workflow(tmp_path, reviews=(reviewer, security))
        await workflow.advance()
        workflow.decide(decision(workflow, ApprovalGate.IMPLEMENTATION))
        active = asyncio.create_task(workflow.advance())
        await wait_for_reviews(reviewer, security)
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(active, timeout=3)
        assert reviewer.closed == security.closed == 1
        assert workflow.run.state == WorkflowState.CANCELLED
        assert all(
            item.execution.status == ExecutionStatus.CANCELLED
            for item in workflow.attempts[-2:]
        )

    asyncio.run(run())


def test_postgres_preserves_both_active_review_attempts(
    database: tuple[str, PostgresWorkflowStore], tmp_path: Path
) -> None:
    """Verify interleaved attempts and their final outcomes survive durable reloads."""
    _, store = database

    async def run() -> None:
        """Read a checkpoint while the tasks are active and another after they join."""
        reviewer = ControlledReview(AgentRole.REVIEWER)
        security = ControlledReview(AgentRole.SECURITY)
        workflow = make_workflow(tmp_path, reviews=(reviewer, security), store=store)
        await workflow.advance()
        workflow.decide(decision(workflow, ApprovalGate.IMPLEMENTATION))
        active = asyncio.create_task(workflow.advance())
        await wait_for_reviews(reviewer, security)
        snapshot, _ = store.load(workflow.run.id)
        attempts = snapshot.attempts[-2:]
        assert snapshot.active
        assert all(
            item.execution.status == ExecutionStatus.RUNNING for item in attempts
        )
        security.release.set()
        await asyncio.wait_for(security.finished.wait(), timeout=3)
        partial, _ = store.load(workflow.run.id)
        assert [item.execution.status for item in partial.attempts[-2:]] == [
            ExecutionStatus.RUNNING,
            ExecutionStatus.SUCCEEDED,
        ]
        reviewer.release.set()
        await asyncio.wait_for(active, timeout=3)
        final, _ = store.load(workflow.run.id)
        assert not final.active and final.run.state == WorkflowState.AWAITING_APPROVAL
        assert [item.execution.id for item in final.attempts[-2:]] == [
            item.execution.id for item in attempts
        ]
        assert all(
            item.execution.status == ExecutionStatus.SUCCEEDED
            for item in final.attempts[-2:]
        )

    asyncio.run(run())
