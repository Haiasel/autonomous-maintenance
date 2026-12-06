"""Define fixed-interval schedules and run a bounded batch of due simulations."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Protocol
from uuid import UUID, uuid4

from pydantic import AwareDatetime, Field

from autonomous_maintenance.agents.schemas import (
    DeveloperOutput,
    PlanOutput,
    ReviewerOutput,
    ReviewVerdict,
    ScanOutput,
    SecurityOutput,
    TesterOutput,
)
from autonomous_maintenance.domain import (
    AgentRole,
    NonEmptyText,
    Record,
    Repository,
    WorkflowState,
)
from autonomous_maintenance.providers.mock import MockProvider
from autonomous_maintenance.workflow import (
    CheckpointConflict,
    PersistenceError,
    Simulation,
    Workflow,
    WorkflowError,
    WorkflowStore,
)

type BatchSize = Annotated[int, Field(strict=True, ge=1, le=100)]


class Scenario(Record):
    """Supply explicitly simulated responses and review material for one schedule."""

    simulation: Simulation = Simulation(
        checks=(), diff="Simulation fixture; no repository diff."
    )
    scanner: ScanOutput = ScanOutput(findings=[])
    planner: PlanOutput = PlanOutput(
        summary="No changes in the default simulation.", steps=[]
    )
    developer: DeveloperOutput = DeveloperOutput(
        summary="No changes in the default simulation.", changed_files=[]
    )
    tester: TesterOutput = TesterOutput(
        summary="No simulated checks supplied.", failures=[]
    )
    reviewer: ReviewerOutput = ReviewerOutput(
        verdict=ReviewVerdict.ACCEPTABLE, feedback=[]
    )
    security: SecurityOutput = SecurityOutput(findings=[])

    def providers(self) -> dict[AgentRole, MockProvider]:
        """Build fresh mock providers from the validated scenario outputs."""
        return {
            AgentRole.SCANNER: MockProvider(self.scanner.model_dump_json()),
            AgentRole.PLANNER: MockProvider(self.planner.model_dump_json()),
            AgentRole.DEVELOPER: MockProvider(self.developer.model_dump_json()),
            AgentRole.TESTER: MockProvider(self.tester.model_dump_json()),
            AgentRole.REVIEWER: MockProvider(self.reviewer.model_dump_json()),
            AgentRole.SECURITY: MockProvider(self.security.model_dump_json()),
        }


class MaintenanceSchedule(Record):
    """Store a UTC due time, interval, and configuration for simulated runs."""

    id: UUID = Field(default_factory=uuid4)
    name: NonEmptyText
    repository: Repository
    objective: NonEmptyText
    interval_seconds: int = Field(strict=True, ge=1, le=31_536_000)
    next_due_at: AwareDatetime
    enabled: bool = True
    scenario: Scenario = Field(default_factory=Scenario)


@dataclass(frozen=True)
class Occurrence:
    """Identify a scheduled interval and its durable run."""

    schedule_id: UUID
    due_at: datetime
    run_id: UUID


@dataclass(frozen=True)
class ScheduledOutcome:
    """Report the saved state of a run processed by this invocation."""

    occurrence: Occurrence
    state: WorkflowState


class ScheduleStore(WorkflowStore, Protocol):
    """Expose the short database operations required by a scheduler tick."""

    def claim_due(self, now: datetime, limit: BatchSize) -> tuple[Occurrence, ...]:
        """Create pending runs for due schedules in a single transaction."""
        ...

    def pending_occurrences(self, limit: BatchSize) -> tuple[Occurrence, ...]:
        """Find scheduled runs committed before a worker began execution."""
        ...

    def load_schedule(self, schedule_id: UUID) -> MaintenanceSchedule:
        """Read a schedule and its saved mock configuration."""
        ...


def utc_now() -> datetime:
    """Provide an aware clock independently of the scheduler's logic."""
    return datetime.now(UTC)


def following_due_time(due: datetime, now: datetime, interval_seconds: int) -> datetime:
    """Return the first scheduled time after now while preserving the original cadence."""
    interval = timedelta(seconds=interval_seconds)
    missed = (now - due) // interval
    return due + (missed + 1) * interval


async def run_due(
    store: ScheduleStore,
    *,
    limit: BatchSize = 10,
    clock: Callable[[], datetime] = utc_now,
) -> tuple[ScheduledOutcome, ...]:
    """Run pending and newly due workflows up to their first human approval."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Batch size must be an integer from 1 to 100")
    now = clock()
    if now.utcoffset() is None:
        raise ValueError("Scheduler clock must return a timezone-aware timestamp")

    # Recover commits left pending between materialization and execution before creating more.
    occurrences = store.pending_occurrences(limit)
    if len(occurrences) < limit:
        occurrences += store.claim_due(now, limit - len(occurrences))

    outcomes: list[ScheduledOutcome] = []
    for occurrence in occurrences:
        schedule = store.load_schedule(occurrence.schedule_id)
        workflow = Workflow.load(
            occurrence.run_id, schedule.scenario.providers(), store
        )
        starting = workflow.snapshot()
        if starting.run.state != WorkflowState.PENDING or starting.active:
            continue
        try:
            # advance() claims the durable revision before calling any provider.
            await workflow.advance()
        except CheckpointConflict:
            continue
        except PersistenceError:
            raise
        except WorkflowError:
            # A failed run still has useful history for the maintenance report.
            if workflow.run.state != WorkflowState.FAILED:
                raise
        outcomes.append(ScheduledOutcome(occurrence, workflow.run.state))
    return tuple(outcomes)
