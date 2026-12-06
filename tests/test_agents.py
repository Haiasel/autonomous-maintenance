"""Exercise the role contracts through the same provider interface used by Codex."""

import asyncio
from contextlib import aclosing
from pathlib import Path
from typing import cast

import pytest
from pydantic import BaseModel, ValidationError

from autonomous_maintenance.agents import (
    DEVELOPER,
    PLANNER,
    REVIEWER,
    SCANNER,
    SECURITY,
    TESTER,
    AgentLimits,
)
from autonomous_maintenance.agents.schemas import (
    CheckResult,
    CheckStatus,
    DeveloperInput,
    PlanInput,
    PlanOutput,
    ReviewerInput,
    ReviewVerdict,
    ScanInput,
    SecurityInput,
)
from autonomous_maintenance.agents.schemas import (
    TesterInput as VerificationInput,
)
from autonomous_maintenance.domain import AgentRole
from autonomous_maintenance.providers import (
    AgentRequest,
    Completed,
    ProviderError,
    WorkspaceAccess,
)
from autonomous_maintenance.providers.codex import CodexProvider
from autonomous_maintenance.providers.mock import MockProvider

OBJECTIVE = "Validate invoice quantities"
DIFF = "+    if quantity < 1:\n+        raise ValueError('Quantity must be positive')"
EVIDENCE_JSON = (
    '{"file":"billing.py","line":12,"observation":"Zero quantity is accepted"}'
)


async def mock_result[Output: BaseModel](
    request: AgentRequest[Output], response: str
) -> Output:
    """Return one completed response while keeping its concrete output type."""
    async with aclosing(MockProvider(response).stream(request)) as events:
        async for event in events:
            if isinstance(event, Completed):
                return event.output
    raise AssertionError("Mock did not return a result")


def test_scan_plan_and_developer_contracts(tmp_path: Path) -> None:
    """Pass the validated scanner output into planning and the plan into development."""
    scan = asyncio.run(
        mock_result(
            SCANNER.request(ScanInput(objective=OBJECTIVE), tmp_path),
            f'{{"findings":[{{"title":"Missing guard","evidence":{EVIDENCE_JSON}}}]}}',
        )
    )
    plan = asyncio.run(
        mock_result(
            PLANNER.request(
                PlanInput(objective=OBJECTIVE, findings=scan.findings), tmp_path
            ),
            '{"summary":"Validate quantity","steps":[{"change":"Reject zero",'
            '"files":["billing.py"],"verification":"Test zero quantity"}]}',
        )
    )
    result = asyncio.run(
        mock_result(
            DEVELOPER.request(DeveloperInput(plan=plan), tmp_path),
            '{"summary":"Added quantity validation","changed_files":["billing.py"]}',
        )
    )
    assert scan.findings[0].evidence.line == 12
    assert plan.steps[0].verification == "Test zero quantity"
    assert result.changed_files == ["billing.py"]


def test_tester_and_reviewer_contracts(tmp_path: Path) -> None:
    """Give each verification role observed results supplied by the application."""
    checks = [CheckResult(name="pytest", status=CheckStatus.PASSED, output="1 passed")]
    tester = asyncio.run(
        mock_result(
            TESTER.request(VerificationInput(checks=checks), tmp_path),
            '{"summary":"The quantity check passed","failures":[]}',
        )
    )
    reviewer = asyncio.run(
        mock_result(
            REVIEWER.request(
                ReviewerInput(objective=OBJECTIVE, diff=DIFF, checks=checks), tmp_path
            ),
            '{"verdict":"acceptable","feedback":[]}',
        )
    )
    assert tester.failures == []
    assert reviewer.verdict is ReviewVerdict.ACCEPTABLE


def test_security_contract(tmp_path: Path) -> None:
    """Require code evidence and a defensive remediation for security findings."""
    result = asyncio.run(
        mock_result(
            SECURITY.request(SecurityInput(objective=OBJECTIVE, diff=DIFF), tmp_path),
            f'{{"findings":[{{"title":"Input validation","evidence":{EVIDENCE_JSON},'
            '"remediation":"Validate quantity at the request boundary"}]}',
        )
    )
    assert result.findings[0].remediation == "Validate quantity at the request boundary"


def test_role_definitions_cover_every_role(tmp_path: Path) -> None:
    """Make role omissions and reused prompts visible during development."""
    definitions = (SCANNER, PLANNER, DEVELOPER, TESTER, REVIEWER, SECURITY)
    assert {definition.role for definition in definitions} == set(AgentRole)
    assert len({definition.instructions for definition in definitions}) == len(
        definitions
    )
    writable = [
        definition.role
        for definition in definitions
        if definition.workspace_access == WorkspaceAccess.WORKSPACE_WRITE
    ]
    assert writable == [AgentRole.DEVELOPER]
    assert SCANNER.request(
        ScanInput(objective=OBJECTIVE), tmp_path
    ).workspace_access == (WorkspaceAccess.READ_ONLY)


def test_rejects_wrong_role_input(tmp_path: Path) -> None:
    """Ensure callers bypassing type checks still hit runtime validation."""
    wrong_input = cast(ScanInput, VerificationInput(checks=[]))
    with pytest.raises(ValidationError):
        SCANNER.request(wrong_input, tmp_path)


def test_request_enforces_utf8_context_limit(tmp_path: Path) -> None:
    """Count encoded bytes so multibyte task data cannot exceed the limit."""
    data = ScanInput(objective="é")
    characters = len(data.model_dump_json())
    with pytest.raises(ValueError, match="byte limit"):
        SCANNER.request(
            data, tmp_path, limits=AgentLimits(max_context_bytes=characters)
        )
    request = SCANNER.request(
        data,
        tmp_path,
        limits=AgentLimits(timeout_seconds=2, max_context_bytes=characters + 1),
    )
    assert request.timeout_seconds == 2
    assert request.prompt.endswith(data.model_dump_json())


@pytest.mark.parametrize(
    "response",
    [
        '{"findings":[{"title":"Missing evidence"}]}',
        '{"findings":[],"unexpected":true}',
        '{"findings":[{"title":"Bad line","evidence":'
        '{"file":"billing.py","line":"12","observation":"quantity"}}]}',
    ],
)
def test_rejects_invalid_role_output(tmp_path: Path, response: str) -> None:
    """Reject missing evidence, unknown fields, and incorrectly typed fields."""
    request = SCANNER.request(ScanInput(objective=OBJECTIVE), tmp_path)
    with pytest.raises(ProviderError, match="output validation"):
        asyncio.run(mock_result(request, response))


def test_codex_refuses_write_request_before_launch(tmp_path: Path) -> None:
    """A missing executable proves the access check runs before spawning Codex."""
    request = DEVELOPER.request(
        DeveloperInput(
            plan=PlanOutput(summary="Test workspace access handling", steps=[])
        ),
        tmp_path,
    )

    async def consume() -> None:
        """Advance the async stream far enough to trigger the access check."""
        provider = CodexProvider(str(tmp_path / "nonexistent-codex"))
        async with aclosing(provider.stream(request)) as events:
            await anext(events)

    with pytest.raises(ProviderError, match="read-only"):
        asyncio.run(consume())
