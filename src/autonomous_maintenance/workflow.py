"""Run one simulated maintenance workflow with explicit human approval gates."""

import asyncio
from collections.abc import Mapping
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime

from autonomous_maintenance.agents import (
    DEVELOPER,
    PLANNER,
    REVIEWER,
    SCANNER,
    SECURITY,
    TESTER,
    AgentDefinition,
    AgentLimits,
)
from autonomous_maintenance.agents.schemas import (
    AgentData,
    CheckResult,
    DeveloperInput,
    PlanInput,
    PlanOutput,
    ReviewerInput,
    ScanInput,
    SecurityInput,
    TesterInput,
)
from autonomous_maintenance.domain import (
    AgentExecution,
    AgentRole,
    Approval,
    ApprovalDecision,
    ApprovalGate,
    ExecutionEvent,
    ExecutionStatus,
    NonEmptyText,
    Repository,
    Task,
    WorkflowRun,
    WorkflowState,
)
from autonomous_maintenance.providers import (
    Completed,
    ExecutionTimeout,
    Progress,
    ProviderError,
)
from autonomous_maintenance.providers.mock import MockProvider

# Only engine-owned actions can advance this table. Agent output is workflow data.
_NEXT: dict[WorkflowState, frozenset[WorkflowState]] = {
    WorkflowState.PENDING: frozenset({WorkflowState.SCANNING}),
    WorkflowState.SCANNING: frozenset({WorkflowState.PLANNING}),
    WorkflowState.PLANNING: frozenset({WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL}),
    WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL: frozenset(
        {WorkflowState.IMPLEMENTING}
    ),
    WorkflowState.IMPLEMENTING: frozenset({WorkflowState.TESTING}),
    WorkflowState.TESTING: frozenset({WorkflowState.REVIEWING}),
    WorkflowState.REVIEWING: frozenset({WorkflowState.AWAITING_APPROVAL}),
    WorkflowState.AWAITING_APPROVAL: frozenset({WorkflowState.COMPLETED}),
}
_GATES = {
    WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL: ApprovalGate.IMPLEMENTATION,
    WorkflowState.AWAITING_APPROVAL: ApprovalGate.FINAL_REVIEW,
}
_TERMINAL = frozenset(
    {WorkflowState.COMPLETED, WorkflowState.FAILED, WorkflowState.CANCELLED}
)
_PAUSABLE = frozenset({WorkflowState.PENDING, *_GATES})


class WorkflowError(RuntimeError):
    """Report a rejected workflow operation or an execution failure."""


@dataclass(frozen=True)
class Transition:
    """Capture a state change in the audit history."""

    previous: WorkflowState
    current: WorkflowState
    occurred_at: datetime


@dataclass(frozen=True)
class Attempt:
    """Capture an execution, its ordered events, and its serialized outcome."""

    execution: AgentExecution
    events: tuple[ExecutionEvent, ...]
    output_json: str | None = None
    error: str | None = None


class Simulation(AgentData):
    """Provide check outcomes and a diff without running commands or editing files."""

    checks: tuple[CheckResult, ...]
    diff: NonEmptyText


class Workflow:
    """Own progression and history for one in-memory run."""

    def __init__(
        self,
        repository: Repository,
        task: Task,
        providers: Mapping[AgentRole, MockProvider],
        simulation: Simulation,
        *,
        max_attempts: int = 2,
        limits: AgentLimits = AgentLimits(),
    ) -> None:
        """Create a run with explicit mock providers and a bounded retry policy."""
        if task.repository_id != repository.id:
            raise ValueError("Task belongs to a different repository")
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        if providers.keys() != set(AgentRole) or not all(
            isinstance(provider, MockProvider) for provider in providers.values()
        ):
            raise ValueError(
                "Simulation requires one mock provider for each agent role"
            )
        self._repository = repository
        self._task = task
        self._providers = dict(providers)
        self._simulation = simulation
        self._max_attempts = max_attempts
        self._limits = limits
        self._run = WorkflowRun(task_id=task.id, created_at=datetime.now(UTC))
        self._plan: PlanOutput | None = None
        self._active = False
        self._resume_state: WorkflowState | None = None
        self._transitions: list[Transition] = []
        self._attempts: list[Attempt] = []
        self._approvals: list[Approval] = []

    @property
    def run(self) -> WorkflowRun:
        """Expose the current immutable run record."""
        return self._run

    @property
    def transitions(self) -> tuple[Transition, ...]:
        """Expose an ordered snapshot of state changes."""
        return tuple(self._transitions)

    @property
    def attempts(self) -> tuple[Attempt, ...]:
        """Expose completed attempt records, including failed retries."""
        return tuple(self._attempts)

    @property
    def approvals(self) -> tuple[Approval, ...]:
        """Expose recorded human decisions for this run."""
        return tuple(self._approvals)

    @property
    def simulation(self) -> Simulation:
        """Expose the simulated diff and checks available for human review."""
        return self._simulation

    async def advance(self) -> WorkflowRun:
        """Run one stage until it reaches its next human decision."""
        self._require_idle()
        state = self.run.state
        if state not in {WorkflowState.PENDING, WorkflowState.IMPLEMENTING}:
            raise WorkflowError(f"Cannot advance from {state.value}")

        # Claim this run before the first await so concurrent callers cannot duplicate a stage.
        self._active = True
        try:
            if state == WorkflowState.PENDING:
                await self._scan_and_plan()
            else:
                await self._implement_and_review()
        except asyncio.CancelledError:
            self._transition(WorkflowState.CANCELLED)
            raise
        except Exception as error:
            self._transition(WorkflowState.FAILED)
            if isinstance(error, (ProviderError, ValueError)):
                raise WorkflowError(
                    f"Workflow stopped during {self.transitions[-1].previous.value}"
                ) from error
            raise
        finally:
            self._active = False
        return self.run

    def decide(self, approval: Approval) -> WorkflowRun:
        """Apply one human decision to the current gate on this run."""
        self._require_idle()
        state = self.run.state
        if approval.run_id != self.run.id or _GATES.get(state) != approval.gate:
            raise WorkflowError(
                "Decision does not match the current approval gate and run"
            )

        if approval.decision == ApprovalDecision.REJECTED:
            target = WorkflowState.CANCELLED
        elif approval.gate == ApprovalGate.IMPLEMENTATION:
            target = WorkflowState.IMPLEMENTING
        else:
            target = WorkflowState.COMPLETED
        # The state and decision change together without yielding to another caller.
        self._transition(target)
        self._approvals.append(approval)
        return self.run

    def pause(self) -> WorkflowRun:
        """Pause before starting work or while waiting for a human decision."""
        self._require_idle()
        if self.run.state not in _PAUSABLE:
            raise WorkflowError(f"Cannot pause from {self.run.state.value}")
        self._resume_state = self.run.state
        self._transition(WorkflowState.PAUSED)
        return self.run

    def resume(self) -> WorkflowRun:
        """Restore the exact checkpoint from which this run was paused."""
        self._require_idle()
        if self.run.state != WorkflowState.PAUSED or self._resume_state is None:
            raise WorkflowError("Run is not paused")
        self._transition(self._resume_state)
        self._resume_state = None
        return self.run

    def cancel(self) -> WorkflowRun:
        """Cancel idle work. Cancel the asyncio task to interrupt active work."""
        self._require_idle()
        self._transition(WorkflowState.CANCELLED)
        return self.run

    def _require_idle(self) -> None:
        """Reject conflicting operations on a run that is already progressing."""
        if self._active:
            raise WorkflowError("Workflow is already advancing")

    def _transition(self, target: WorkflowState) -> None:
        """Validate an edge before recording the new state."""
        current = self.run.state
        allowed = (
            target in _NEXT.get(current, ())
            or (
                current not in _TERMINAL
                and target in {WorkflowState.FAILED, WorkflowState.CANCELLED}
            )
            or (current in _PAUSABLE and target == WorkflowState.PAUSED)
            or (current == WorkflowState.PAUSED and target == self._resume_state)
        )
        if not allowed:
            raise WorkflowError(
                f"Invalid transition from {current.value} to {target.value}"
            )
        self._run = self.run.model_copy(update={"state": target})
        self._transitions.append(Transition(current, target, datetime.now(UTC)))

    async def _scan_and_plan(self) -> None:
        """Carry the scan evidence into planning and stop at the first gate."""
        self._transition(WorkflowState.SCANNING)
        scan = await self._execute(SCANNER, ScanInput(objective=self._task.objective))
        self._transition(WorkflowState.PLANNING)
        self._plan = await self._execute(
            PLANNER, PlanInput(objective=self._task.objective, findings=scan.findings)
        )
        self._transition(WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL)

    async def _implement_and_review(self) -> None:
        """Exercise implementation and review with simulated changes and checks."""
        assert self._plan is not None
        await self._execute(DEVELOPER, DeveloperInput(plan=self._plan))
        checks = list(self._simulation.checks)
        self._transition(WorkflowState.TESTING)
        await self._execute(TESTER, TesterInput(checks=checks))
        self._transition(WorkflowState.REVIEWING)
        await self._execute(
            REVIEWER,
            ReviewerInput(
                objective=self._task.objective,
                diff=self._simulation.diff,
                checks=checks,
            ),
        )
        await self._execute(
            SECURITY,
            SecurityInput(objective=self._task.objective, diff=self._simulation.diff),
        )
        self._transition(WorkflowState.AWAITING_APPROVAL)

    async def _execute[Input: AgentData, Output: AgentData](
        self, definition: AgentDefinition[Input, Output], data: Input
    ) -> Output:
        """Run a role, preserving the history of each bounded attempt."""
        request = definition.request(
            data, self._repository.local_path, limits=self._limits
        )
        provider = self._providers[definition.role]
        for number in range(1, self._max_attempts + 1):
            attempt = AgentExecution(
                run_id=self.run.id,
                role=definition.role,
                attempt=number,
                started_at=datetime.now(UTC),
            )
            events: list[ExecutionEvent] = []
            status = ExecutionStatus.FAILED
            output_json = None
            error = None
            try:
                output = None
                # Bound the whole stream even when the provider ignores its request deadline.
                async with asyncio.timeout(request.timeout_seconds):
                    async with aclosing(provider.stream(request)) as stream:
                        async for event in stream:
                            if output is not None:
                                raise ProviderError(
                                    "Provider emitted an event after completion"
                                )
                            if isinstance(event, Completed):
                                output = event.output
                            elif isinstance(event, Progress):
                                events.append(
                                    ExecutionEvent(
                                        execution_id=attempt.id,
                                        sequence=len(events) + 1,
                                        kind=event.kind,
                                        occurred_at=datetime.now(UTC),
                                    )
                                )
                if output is None:
                    raise ProviderError("Provider ended without a result")
                output_json = output.model_dump_json()
                status = ExecutionStatus.SUCCEEDED
                return output
            except asyncio.CancelledError:
                status = ExecutionStatus.CANCELLED
                raise
            except (TimeoutError, ExecutionTimeout):
                status = ExecutionStatus.TIMED_OUT
                error = "Agent execution timed out"
                if number == self._max_attempts:
                    raise ExecutionTimeout(error) from None
            except ProviderError:
                error = "Provider failed to return a result"
                if number == self._max_attempts:
                    raise ProviderError(error) from None
            finally:
                # The attempt is finalized on every exit, including task cancellation.
                ended = max(datetime.now(UTC), attempt.started_at)
                completed = attempt.model_copy(
                    update={"status": status, "finished_at": ended}
                )
                self._attempts.append(
                    Attempt(completed, tuple(events), output_json, error)
                )
        raise AssertionError("Attempt counter exhausted without a return or error")
