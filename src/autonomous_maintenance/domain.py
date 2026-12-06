"""Validated records owned by the maintenance application."""

from enum import StrEnum
from pathlib import Path
from typing import Annotated, Self
from uuid import UUID, uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    StringConstraints,
    model_validator,
)

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class WorkflowState(StrEnum):
    PENDING = "pending"
    SCANNING = "scanning"
    PLANNING = "planning"
    AWAITING_IMPLEMENTATION_APPROVAL = "awaiting_implementation_approval"
    IMPLEMENTING = "implementing"
    TESTING = "testing"
    REVIEWING = "reviewing"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PAUSED = "paused"


class AgentRole(StrEnum):
    SCANNER = "scanner"
    PLANNER = "planner"
    DEVELOPER = "developer"
    TESTER = "tester"
    REVIEWER = "reviewer"
    SECURITY = "security"


class ExecutionStatus(StrEnum):
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class ApprovalGate(StrEnum):
    IMPLEMENTATION = "implementation"
    FINAL_REVIEW = "final_review"


class ApprovalDecision(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"


class ArtifactKind(StrEnum):
    PLAN = "plan"
    TEST_REPORT = "test_report"
    DIFF = "diff"
    MAINTENANCE_REPORT = "maintenance_report"


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Repository(Record):
    id: UUID = Field(default_factory=uuid4)
    local_path: Path


class Task(Record):
    id: UUID = Field(default_factory=uuid4)
    repository_id: UUID
    objective: NonEmptyText
    created_at: AwareDatetime


class WorkflowRun(Record):
    id: UUID = Field(default_factory=uuid4)
    task_id: UUID
    state: WorkflowState = WorkflowState.PENDING
    created_at: AwareDatetime


class AgentExecution(Record):
    id: UUID = Field(default_factory=uuid4)
    run_id: UUID
    role: AgentRole
    attempt: PositiveInt
    status: ExecutionStatus = ExecutionStatus.RUNNING
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def check_lifecycle(self) -> Self:
        if self.status == ExecutionStatus.RUNNING:
            if self.finished_at is not None:
                raise ValueError("A running execution cannot have a finish time")
        elif self.finished_at is None or self.finished_at < self.started_at:
            raise ValueError(
                "A finished execution requires a finish time at or after its start"
            )
        return self


class Finding(Record):
    id: UUID = Field(default_factory=uuid4)
    execution_id: UUID
    summary: NonEmptyText
    evidence: NonEmptyText
    file: Path | None = None
    line: PositiveInt | None = None

    @model_validator(mode="after")
    def check_location(self) -> Self:
        if self.line is not None and self.file is None:
            raise ValueError("A line number requires a file")
        return self


class Artifact(Record):
    id: UUID = Field(default_factory=uuid4)
    run_id: UUID
    kind: ArtifactKind
    location: NonEmptyText


ReviewDigest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]


class Approval(Record):
    """Record a human decision and optionally identify the reviewed diff."""

    id: UUID = Field(default_factory=uuid4)
    run_id: UUID
    gate: ApprovalGate
    decision: ApprovalDecision
    actor: NonEmptyText
    decided_at: AwareDatetime
    rationale: NonEmptyText | None = None
    review_digest: (
        Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")] | None
    ) = None


class ExecutionEvent(Record):
    execution_id: UUID
    sequence: PositiveInt
    kind: NonEmptyText
    occurred_at: AwareDatetime
