"""Render local Markdown maintenance reports from saved workflow records."""

import json
import re

from autonomous_maintenance.domain import AgentRole, ExecutionStatus, WorkflowState
from autonomous_maintenance.workflow import WorkflowSnapshot

_SECTIONS = {
    AgentRole.SCANNER: "Findings",
    AgentRole.PLANNER: "Proposed changes",
    AgentRole.DEVELOPER: "Implementation summary",
    AgentRole.TESTER: "Test interpretation",
    AgentRole.REVIEWER: "Review recommendation",
    AgentRole.SECURITY: "Defensive review",
}


def _block(value: str, language: str = "text") -> str:
    """Fence repository or model text so it remains inert Markdown."""
    longest = max((len(run) for run in re.findall(r"`+", value)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{value}\n{fence}"


def render_report(snapshot: WorkflowSnapshot) -> str:
    """Describe the recorded state, decisions, checks, and role outputs."""
    run = snapshot.run
    if snapshot.live:
        mode = "Live Codex run. Approved edits use a detached worktree."
    elif snapshot.worktree is None:
        mode = "Simulation. Role outputs and check results come from fixtures."
    else:
        mode = "Worktree run. Planning and review outputs come from mocks. Git checks are observed."
    lines = [
        "# Maintenance report",
        "",
        f"- Run ID `{run.id}`",
        f"- State `{run.state.value}`",
        f"- Created {run.created_at.isoformat()}",
        f"- {mode}",
        "",
        "## Objective",
        "",
        _block(snapshot.task.objective),
        "",
        "## Approval history",
        "",
    ]
    if snapshot.approvals:
        for approval in snapshot.approvals:
            lines.extend(
                (
                    f"### {approval.gate.value.replace('_', ' ').capitalize()}",
                    "",
                    f"`{approval.decision.value}` at {approval.decided_at.isoformat()}",
                    "",
                    _block(
                        f"Actor: {approval.actor}\nRationale: {approval.rationale or 'None recorded'}"
                    ),
                    "",
                )
            )
            if approval.review_digest:
                lines.extend((f"Accepted diff digest `{approval.review_digest}`.", ""))
    else:
        lines.extend(("No approvals recorded.", ""))

    if run.state in {
        WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL,
        WorkflowState.AWAITING_APPROVAL,
    }:
        lines.extend(("This run is waiting for a maintainer decision.", ""))

    if snapshot.failure:
        lines.extend(("## Run stopped", "", _block(snapshot.failure), ""))
    lines.extend(("## Execution history", ""))
    if not snapshot.attempts:
        lines.extend(("No agent executions recorded.", ""))
    for attempt in snapshot.attempts:
        execution = attempt.execution
        lines.append(
            f"- {execution.role.value.capitalize()} attempt {execution.attempt} "
            f"`{execution.status.value}` with {len(attempt.events)} recorded events."
        )
        if attempt.error:
            # Keep arbitrary diagnostic text from becoming report markup.
            lines.extend(("", _block(attempt.error), ""))
    lines.append("")

    succeeded = {
        attempt.execution.role: attempt
        for attempt in snapshot.attempts
        if attempt.execution.status == ExecutionStatus.SUCCEEDED
        and attempt.output_json is not None
    }
    for role, title in _SECTIONS.items():
        result = succeeded.get(role)
        if result is not None and result.output_json is not None:
            pretty = json.dumps(
                json.loads(result.output_json), indent=2, ensure_ascii=False
            )
            lines.extend((f"## {title}", "", _block(pretty, "json"), ""))

    if snapshot.review is not None:
        lines.extend(
            ("## Reviewed changes", "", f"Diff SHA-256 `{snapshot.review.digest}`.", "")
        )
        checks = snapshot.review.checks
    elif snapshot.worktree is None and AgentRole.TESTER in succeeded:
        checks = snapshot.simulation.checks
    else:
        checks = ()
    if checks:
        lines.extend(("## Recorded checks", ""))
        for check in checks:
            lines.extend(
                ("", _block(f"{check.name} [{check.status.value}]\n{check.output}"), "")
            )
    return "\n".join(lines).rstrip() + "\n"
