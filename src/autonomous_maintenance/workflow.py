"""Run maintenance workflows with explicit human approval gates."""

import asyncio
from collections.abc import Mapping
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, Self
from uuid import UUID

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
    AgentProvider,
    AuthenticationError,
    Completed,
    ExecutionTimeout,
    Progress,
    ProviderError,
)
from autonomous_maintenance.providers.codex import CodexProvider
from autonomous_maintenance.providers.mock import MockProvider
from autonomous_maintenance.worktrees import ReviewSnapshot, WorktreeError, WorktreeSpec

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


class PersistenceError(WorkflowError):
    """Report a missing, stale, or unavailable checkpoint."""


class RecordNotFound(PersistenceError):
    """Report that a requested run or schedule is absent."""


class CheckpointConflict(PersistenceError):
    """Report that another worker already committed the expected revision."""


class WorkflowSnapshot(AgentData):
    """Serialize enough state to reload a run and review all prior decisions."""

    repository: Repository
    task: Task
    simulation: Simulation
    run: WorkflowRun
    plan: PlanOutput | None
    transitions: tuple[Transition, ...]
    attempts: tuple[Attempt, ...]
    approvals: tuple[Approval, ...]
    resume_state: WorkflowState | None
    active: bool
    limits: AgentLimits
    max_attempts: int
    worktree: WorktreeSpec | None
    review: ReviewSnapshot | None
    live: bool = False
    failure: str | None = None

    @property
    def can_publish(self) -> bool:
        """Require a completed worktree run with approval for this exact diff."""
        return (
            self.run.state == WorkflowState.COMPLETED
            and not self.active
            and self.worktree is not None
            and self.review is not None
            and bool(self.review.diff)
            and any(
                approval.run_id == self.run.id
                and approval.gate == ApprovalGate.FINAL_REVIEW
                and approval.decision == ApprovalDecision.APPROVED
                and approval.review_digest == self.review.digest
                for approval in self.approvals
            )
        )

    def publish(self, *, update_checkout: bool = False) -> str:
        """Publish the approved changes and optionally update the original checkout."""
        if not self.can_publish or self.worktree is None or self.review is None:
            raise WorkflowError("Only approved worktree changes can be published")
        commit = self.worktree.commit_and_push(self.run.id, self.review.digest)
        if update_checkout:
            try:
                self.worktree.update_checkout(commit)
            except WorktreeError as error:
                # The remote push succeeded even if the local branch could not move.
                raise WorkflowError(
                    f"Pushed commit {commit}. Local checkout update stopped. {error}"
                ) from error
        return commit


class WorkflowStore(Protocol):
    """Provide durable compare-and-swap checkpoints to the engine."""

    def create(self, snapshot: WorkflowSnapshot) -> int:
        """Register a new run and return its initial revision."""
        ...

    def load(self, run_id: UUID) -> tuple[WorkflowSnapshot, int]:
        """Read the run and its revision from storage."""
        ...

    def save(self, snapshot: WorkflowSnapshot, revision: int) -> int:
        """Commit a checkpoint only if no other caller has advanced the run."""
        ...


class Workflow:
    """Own progression and history for one live or simulated run."""

    def __init__(
        self,
        repository: Repository,
        task: Task,
        providers: Mapping[AgentRole, MockProvider] | None,
        simulation: Simulation,
        *,
        max_attempts: int = 2,
        limits: AgentLimits = AgentLimits(),
        store: WorkflowStore | None = None,
        worktree_root: Path | None = None,
        live: bool = False,
    ) -> None:
        """Create a run with an explicit execution mode and a bounded retry policy."""
        if task.repository_id != repository.id:
            raise ValueError("Task belongs to a different repository")
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer")
        if live and (store is None or worktree_root is None):
            raise ValueError("Live runs require durable storage and a worktree root")
        if providers is None and store is not None and not live:
            raise ValueError("New durable workflows require execution providers")
        if providers is not None and (
            providers.keys() != set(AgentRole)
            or not all(
                isinstance(provider, MockProvider) for provider in providers.values()
            )
        ):
            raise ValueError(
                "Simulation requires one mock provider for each agent role"
            )
        self._repository = repository
        self._task = task
        self._providers = dict(providers) if providers is not None else {}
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
        if worktree_root is not None and store is None:
            raise ValueError("Worktree runs require a durable checkpoint store")
        self._worktree = (
            WorktreeSpec.reserve(repository.local_path, worktree_root, self._run.id)
            if worktree_root is not None
            else None
        )
        self._review: ReviewSnapshot | None = None
        self._live = live
        self._failure: str | None = None
        self._store = store
        self._interrupted = False
        self._stale = False
        self._revision = store.create(self.snapshot()) if store is not None else 0

    @classmethod
    def load(
        cls,
        run_id: UUID,
        providers: Mapping[AgentRole, MockProvider] | None,
        store: WorkflowStore,
        *,
        expected_revision: int | None = None,
    ) -> Self:
        """Restore a run for execution or pass no providers for decision-only access."""
        snapshot, revision = store.load(run_id)
        if expected_revision is not None and revision != expected_revision:
            raise CheckpointConflict(
                "Workflow changed since it was displayed; reload before deciding"
            )
        workflow = cls(
            snapshot.repository,
            snapshot.task,
            providers,
            snapshot.simulation,
            limits=snapshot.limits,
            max_attempts=snapshot.max_attempts,
        )
        workflow._worktree = snapshot.worktree
        workflow._review = snapshot.review
        workflow._live = snapshot.live
        workflow._failure = snapshot.failure
        workflow._run = snapshot.run
        workflow._plan = snapshot.plan
        workflow._transitions = list(snapshot.transitions)
        workflow._attempts = list(snapshot.attempts)
        workflow._approvals = list(snapshot.approvals)
        workflow._resume_state = snapshot.resume_state
        workflow._store = store
        workflow._revision = revision
        workflow._interrupted = snapshot.active
        return workflow

    def snapshot(self) -> WorkflowSnapshot:
        """Capture a consistent checkpoint, including whether a worker claimed it."""
        return WorkflowSnapshot(
            repository=self._repository,
            task=self._task,
            simulation=self._simulation,
            run=self._run,
            plan=self._plan,
            transitions=self.transitions,
            attempts=self.attempts,
            approvals=self.approvals,
            resume_state=self._resume_state,
            active=self._active or self._interrupted,
            limits=self._limits,
            max_attempts=self._max_attempts,
            worktree=self._worktree,
            review=self._review,
            live=self._live,
            failure=self._failure,
        )

    def _checkpoint(self) -> None:
        """Prevent further work on this instance if its write cannot be confirmed."""
        if self._stale:
            raise CheckpointConflict("Reload the workflow before proceeding")
        if self._store is not None:
            try:
                self._revision = self._store.save(self.snapshot(), self._revision)
            except Exception:
                self._stale = True
                raise

    def recover_interrupted(self, *, previous_worker_stopped: bool) -> WorkflowRun:
        """Reconcile a claimed run after an operator confirms the worker stopped."""
        if (
            self._active
            or self._stale
            or not self._interrupted
            or not previous_worker_stopped
        ):
            raise WorkflowError("Recovery requires a reloaded run and a stopped worker")

        state = self.run.state
        if state in {WorkflowState.SCANNING, WorkflowState.PLANNING}:
            self._resume_state = WorkflowState.PENDING
        elif state in {
            WorkflowState.IMPLEMENTING,
            WorkflowState.TESTING,
            WorkflowState.REVIEWING,
        }:
            self._resume_state = WorkflowState.IMPLEMENTING

        for index, attempt in enumerate(self._attempts):
            if attempt.execution.status == ExecutionStatus.RUNNING:
                ended = max(datetime.now(UTC), attempt.execution.started_at)
                execution = attempt.execution.model_copy(
                    update={"status": ExecutionStatus.CANCELLED, "finished_at": ended}
                )
                self._attempts[index] = Attempt(
                    execution, attempt.events, error="Worker stopped during execution"
                )

        # A recovered active stage pauses even when restarting the simulation is safe.
        if self._resume_state is not None and state != WorkflowState.PAUSED:
            self._transition(WorkflowState.PAUSED, checkpoint=False)
        self._interrupted = False
        self._checkpoint()
        return self.run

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

    @property
    def live(self) -> bool:
        """Indicate whether the run uses Codex for its real repository stages."""
        return self._live

    @property
    def worktree(self) -> WorktreeSpec | None:
        """Show the reserved checkout and base before implementation approval."""
        return self._worktree

    @property
    def review(self) -> ReviewSnapshot | None:
        """Show the captured diff and the digest needed for final approval."""
        return self._review

    async def advance(self) -> WorkflowRun:
        """Run one stage until it reaches its next human decision."""
        self._require_idle()
        if not self._providers and not self._live:
            raise WorkflowError(
                "Execution providers are required to advance the workflow"
            )
        state = self.run.state
        if state not in {WorkflowState.PENDING, WorkflowState.IMPLEMENTING}:
            raise WorkflowError(f"Cannot advance from {state.value}")

        # Claim this run before the first await so concurrent callers cannot duplicate a stage.
        self._active = True
        try:
            self._checkpoint()
            if state == WorkflowState.PENDING:
                await self._scan_and_plan()
            else:
                await self._implement_and_review()
        except asyncio.CancelledError:
            if not self._stale:
                self._transition(WorkflowState.CANCELLED)
            raise
        except Exception as error:
            if self._stale:
                raise
            stage = self.run.state.value
            self._failure = (
                str(error)
                if isinstance(error, (WorkflowError, WorktreeError))
                else f"Execution stopped during {stage}. Inspect the attempt history."
            )
            self._transition(WorkflowState.FAILED)
            if isinstance(error, (ProviderError, ValueError, WorktreeError)):
                raise WorkflowError(
                    f"Workflow stopped during {self.transitions[-1].previous.value}"
                ) from error
            raise
        finally:
            self._active = False
            if not self._stale:
                self._checkpoint()
        return self.run

    def decide(self, approval: Approval) -> WorkflowRun:
        """Apply one human decision to the current gate on this run."""
        self._require_idle()
        state = self.run.state
        if approval.run_id != self.run.id or _GATES.get(state) != approval.gate:
            raise WorkflowError(
                "Decision does not match the current approval gate and run"
            )

        if (
            approval.decision == ApprovalDecision.APPROVED
            and approval.gate == ApprovalGate.FINAL_REVIEW
            and self._worktree is not None
        ):
            if self._review is None or approval.review_digest != self._review.digest:
                raise WorkflowError("Final approval must identify the reviewed diff")
            if self._worktree.snapshot().digest != self._review.digest:
                raise WorkflowError("Worktree changed after review")

        if approval.decision == ApprovalDecision.REJECTED:
            target = WorkflowState.CANCELLED
        elif approval.gate == ApprovalGate.IMPLEMENTATION:
            target = WorkflowState.IMPLEMENTING
        else:
            target = WorkflowState.COMPLETED
        # The state and decision change together without yielding to another caller.
        self._transition(target, checkpoint=False)
        self._approvals.append(approval)
        self._checkpoint()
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
        if (
            self._worktree is not None
            and self._resume_state == WorkflowState.IMPLEMENTING
            and any(
                item.execution.role == AgentRole.DEVELOPER for item in self._attempts
            )
        ):
            raise WorkflowError(
                "Inspect the interrupted worktree before starting a new run"
            )
        self._transition(self._resume_state, checkpoint=False)
        self._resume_state = None
        self._checkpoint()
        return self.run

    def cancel(self) -> WorkflowRun:
        """Cancel idle work. Cancel the asyncio task to interrupt active work."""
        self._require_idle()
        self._transition(WorkflowState.CANCELLED)
        return self.run

    def _require_idle(self) -> None:
        """Reject conflicting operations on a run that is already progressing."""
        if self._stale:
            raise PersistenceError("Reload the workflow before proceeding")
        if self._interrupted:
            raise WorkflowError("Recover the interrupted workflow before proceeding")
        if self._active:
            raise WorkflowError("Workflow is already advancing")

    def _transition(self, target: WorkflowState, *, checkpoint: bool = True) -> None:
        """Validate an edge before recording the new state."""
        current = self.run.state
        allowed = (
            target in _NEXT.get(current, ())
            or (
                current not in _TERMINAL
                and target in {WorkflowState.FAILED, WorkflowState.CANCELLED}
            )
            or (
                (current in _PAUSABLE or self._interrupted)
                and target == WorkflowState.PAUSED
            )
            or (current == WorkflowState.PAUSED and target == self._resume_state)
        )
        if not allowed:
            raise WorkflowError(
                f"Invalid transition from {current.value} to {target.value}"
            )
        self._run = self.run.model_copy(update={"state": target})
        self._transitions.append(Transition(current, target, datetime.now(UTC)))
        if checkpoint:
            self._checkpoint()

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
        """Run a mock or worktree implementation and capture its review inputs."""
        assert self._plan is not None
        developer_input = DeveloperInput(
            plan=self._plan, objective=self._task.objective
        )
        if self._worktree is None:
            await self._execute(DEVELOPER, developer_input)
            diff = self._simulation.diff
            checks = list(self._simulation.checks)
        else:
            workspace = self._worktree.prepare()
            # A pre-existing dirty worktree requires inspection before any agent can write.
            if self._worktree.snapshot().diff:
                raise WorkflowError("Existing worktree changes require inspection")
            await self._execute(
                DEVELOPER,
                developer_input,
                provider_override=CodexProvider(worktree=self._worktree),
                working_directory=workspace,
            )
            self._review = self._worktree.snapshot()
            if not self._review.diff:
                raise WorkflowError("Developer produced no reviewable changes")
            diff = self._review.diff
            checks = list(self._review.checks)
        self._transition(WorkflowState.TESTING)
        await self._execute(TESTER, TesterInput(checks=checks))
        self._transition(WorkflowState.REVIEWING)
        await self._review_changes(diff, checks)
        self._transition(WorkflowState.AWAITING_APPROVAL)

    async def _review_changes(self, diff: str, checks: list[CheckResult]) -> None:
        """Review one captured diff in parallel and join both results before approval."""
        objective = self._task.objective
        try:
            # The group owns both streams and cancels the surviving role on failure.
            async with asyncio.TaskGroup() as reviews:
                reviews.create_task(
                    self._execute(
                        REVIEWER,
                        ReviewerInput(objective=objective, diff=diff, checks=checks),
                    )
                )
                reviews.create_task(
                    self._execute(
                        SECURITY, SecurityInput(objective=objective, diff=diff)
                    )
                )
        except* (ProviderError, ValueError) as failures:
            raise WorkflowError("Workflow stopped during reviewing") from failures

    async def _execute[Input: AgentData, Output: AgentData](
        self,
        definition: AgentDefinition[Input, Output],
        data: Input,
        *,
        provider_override: AgentProvider | None = None,
        working_directory: Path | None = None,
    ) -> Output:
        """Run a role, preserving the history of each bounded attempt."""
        checkout = working_directory or self._repository.local_path
        if self._live:
            assert self._worktree is not None
            if definition.role in {AgentRole.SCANNER, AgentRole.PLANNER}:
                checkout = self._worktree.repository
            else:
                checkout = self._worktree.path
        request = definition.request(data, checkout, limits=self._limits)
        if self._live and definition.role in {AgentRole.SCANNER, AgentRole.PLANNER}:
            # Keep the read-only plan tied to the commit that the writer will receive.
            assert self._worktree is not None
            request = request.model_copy(
                update={
                    "prompt": (
                        f"{request.prompt}\n\nInspect committed content at Git revision "
                        f"{self._worktree.base_commit}. Use that revision when reading files "
                        "and exclude any local uncommitted changes."
                    )
                }
            )
        if provider_override is not None:
            provider = provider_override
        elif self._live:
            provider = CodexProvider()
        else:
            provider = self._providers[definition.role]
        # A live writer may already have changed files when an error is returned.
        max_attempts = 1 if provider_override is not None else self._max_attempts
        previous = sum(
            item.execution.role == definition.role for item in self._attempts
        )
        for number in range(1, max_attempts + 1):
            attempt = AgentExecution(
                run_id=self.run.id,
                role=definition.role,
                attempt=previous + number,
                started_at=datetime.now(UTC),
            )
            # Reserve the slot before yielding. The other role may finish or start a retry first.
            position = len(self._attempts)
            self._attempts.append(Attempt(attempt, ()))
            self._checkpoint()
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
                if number == max_attempts:
                    raise ExecutionTimeout(error) from None
            except AuthenticationError:
                error = "Sign in with ChatGPT using codex login, then start a new run."
                raise
            except ProviderError:
                error = "Provider failed to return a result"
                if number == max_attempts:
                    raise ProviderError(error) from None
            finally:
                # The attempt is finalized on every exit, including task cancellation.
                ended = max(datetime.now(UTC), attempt.started_at)
                completed = attempt.model_copy(
                    update={"status": status, "finished_at": ended}
                )
                self._attempts[position] = Attempt(
                    completed, tuple(events), output_json, error
                )
                # A sibling with a rejected checkpoint has already invalidated this worker.
                if not self._stale:
                    self._checkpoint()
        raise AssertionError("Attempt counter exhausted without a return or error")
