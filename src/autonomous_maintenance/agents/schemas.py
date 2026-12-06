"""Input and output contracts for each maintenance role."""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, PositiveInt

from autonomous_maintenance.domain import NonEmptyText


class AgentData(BaseModel):
    """Validate role data and reject keys outside the declared contract."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Evidence(AgentData):
    """Identify a repository location and the observation it supports."""

    file: NonEmptyText
    line: PositiveInt
    observation: NonEmptyText


class ReportedFinding(AgentData):
    """Describe a finding with evidence a maintainer can inspect."""

    title: NonEmptyText
    evidence: Evidence


class ScanInput(AgentData):
    """Describe what to look for within the repository."""

    objective: NonEmptyText


class ScanOutput(AgentData):
    """Return observed findings, including an empty list when appropriate."""

    findings: list[ReportedFinding]


class PlanInput(AgentData):
    """Give the planner the objective and observations from scanning."""

    objective: NonEmptyText
    findings: list[ReportedFinding]


class PlanStep(AgentData):
    """Describe one proposed change and how to verify it."""

    change: NonEmptyText
    files: list[NonEmptyText]
    verification: NonEmptyText


class PlanOutput(AgentData):
    """Present a plan for human review."""

    summary: NonEmptyText
    steps: list[PlanStep]


class DeveloperInput(AgentData):
    """Carry the plan selected by the application for implementation."""

    plan: PlanOutput
    objective: NonEmptyText | None = None


class DeveloperOutput(AgentData):
    """Report the changes made in the supplied workspace."""

    summary: NonEmptyText
    changed_files: list[NonEmptyText]


class CheckStatus(StrEnum):
    """Record the status of an application-run check."""

    PASSED = "passed"
    FAILED = "failed"
    SKIPPED = "skipped"


class CheckResult(AgentData):
    """Carry the observed outcome of an application-run check."""

    name: NonEmptyText
    status: CheckStatus
    output: str


class TesterInput(AgentData):
    """Supply observed test and type-check results for interpretation."""

    checks: list[CheckResult]


class TesterOutput(AgentData):
    """Summarize verification and give follow-up items for the maintainer."""

    summary: NonEmptyText
    failures: list[NonEmptyText]


class ReviewerInput(AgentData):
    """Give the reviewer the objective, proposed diff, and observed checks."""

    objective: NonEmptyText
    diff: NonEmptyText
    checks: list[CheckResult]


class ReviewVerdict(StrEnum):
    """Express a review recommendation for the human decision maker."""

    ACCEPTABLE = "acceptable"
    CHANGES_REQUESTED = "changes_requested"


class ReviewerOutput(AgentData):
    """Report a review recommendation and code-level feedback."""

    verdict: ReviewVerdict
    feedback: list[ReportedFinding]


class SecurityInput(AgentData):
    """Scope a defensive review to the supplied code changes."""

    objective: NonEmptyText
    diff: NonEmptyText


class SecurityFinding(ReportedFinding):
    """Pair a code-level observation with a defensive remediation."""

    remediation: NonEmptyText


class SecurityOutput(AgentData):
    """Return defensive findings for the maintainer to evaluate."""

    findings: list[SecurityFinding]
