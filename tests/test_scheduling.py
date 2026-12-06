"""Verify fixed-interval scheduling and reports with a disposable PostgreSQL schema."""

import asyncio
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from autonomous_maintenance.__main__ import main
from autonomous_maintenance.agents.schemas import (
    CheckResult,
    CheckStatus,
    Evidence,
    PlanOutput,
    PlanStep,
    ReportedFinding,
    ScanOutput,
)
from autonomous_maintenance.domain import (
    AgentRole,
    Approval,
    ApprovalDecision,
    ApprovalGate,
    Repository,
    WorkflowState,
)
from autonomous_maintenance.postgres import PostgresWorkflowStore
from autonomous_maintenance.reporting import render_report
from autonomous_maintenance.scheduling import (
    MaintenanceSchedule,
    Scenario,
    ScheduledOutcome,
    following_due_time,
    run_due,
)
from autonomous_maintenance.workflow import Simulation, Workflow

NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)


@pytest.fixture
def database() -> Iterator[tuple[str, PostgresWorkflowStore]]:
    """Isolate competing scheduler tests from every other schedule and run."""
    dsn = os.getenv("AUTOMAINTAINER_TEST_DSN")
    if dsn is None:
        pytest.skip("Set AUTOMAINTAINER_TEST_DSN to run PostgreSQL integration tests")
    schema = f"scheduler_test_{uuid4().hex}"
    identifier = sql.Identifier(schema)
    with psycopg.connect(dsn) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
    try:
        isolated_dsn = make_conninfo(dsn, options=f"-c search_path={schema}")
        store = PostgresWorkflowStore(isolated_dsn)
        store.migrate()
        yield isolated_dsn, store
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))


def add_schedule(
    store: PostgresWorkflowStore, path: Path, *, due: datetime = NOW
) -> MaintenanceSchedule:
    """Register a simulated maintenance plan with a known schedule and output."""
    schedule = MaintenanceSchedule(
        name="Invoice maintenance",
        repository=Repository(local_path=path),
        objective="Review invoice quantities",
        next_due_at=due,
        interval_seconds=60,
        scenario=Scenario(
            scanner=ScanOutput(
                findings=[
                    ReportedFinding(
                        title="Missing quantity check",
                        evidence=Evidence(
                            file="billing.py",
                            line=4,
                            observation="Zero quantity was accepted",
                        ),
                    )
                ]
            ),
            planner=PlanOutput(
                summary="Add a quantity guard",
                steps=[
                    PlanStep(
                        change="Reject zero quantity",
                        files=["billing.py"],
                        verification="Test zero quantity",
                    )
                ],
            ),
            simulation=Simulation(
                diff="+    validate(quantity)",
                checks=(
                    CheckResult(
                        name="pytest", status=CheckStatus.PASSED, output="1 passed"
                    ),
                ),
            ),
        ),
    )
    store.add_schedule(schedule)
    return schedule


def test_following_due_preserves_cadence() -> None:
    """Coalesce elapsed intervals without shifting the original cadence."""
    now = NOW + timedelta(minutes=3, seconds=17)
    assert following_due_time(NOW, now, 60) == NOW + timedelta(minutes=4)
    assert following_due_time(NOW, NOW, 60) == NOW + timedelta(minutes=1)


def test_coalesces_intervals_and_stops_at_gate(
    database: tuple[str, PostgresWorkflowStore], tmp_path: Path
) -> None:
    """Process one missed occurrence without advancing into implementation."""
    _, store = database
    schedule = add_schedule(store, tmp_path, due=NOW - timedelta(minutes=5, seconds=20))
    (outcome,) = asyncio.run(run_due(store, clock=lambda: NOW))
    assert outcome.occurrence.due_at == schedule.next_due_at
    assert outcome.state == WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL
    assert store.load_schedule(schedule.id).next_due_at == NOW + timedelta(seconds=40)
    assert asyncio.run(run_due(store, clock=lambda: NOW)) == ()
    snapshot, _ = store.load(outcome.occurrence.run_id)
    assert [attempt.execution.role for attempt in snapshot.attempts] == [
        AgentRole.SCANNER,
        AgentRole.PLANNER,
    ]
    assert snapshot.approvals == ()
    assert list(tmp_path.iterdir()) == []


def test_overlapping_ticks_do_not_duplicate_runs(
    database: tuple[str, PostgresWorkflowStore], tmp_path: Path
) -> None:
    """Start separate ticks at once and verify only one can claim the interval."""
    _, store = database
    schedule = add_schedule(store, tmp_path)
    barrier = Barrier(2, timeout=5)

    def tick() -> tuple[ScheduledOutcome, ...]:
        """Run this worker's own event loop after both workers are ready."""
        barrier.wait()
        return asyncio.run(run_due(store, clock=lambda: NOW))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = [pool.submit(tick) for _ in range(2)]
        (outcome,) = first.result() + second.result()
    assert outcome.occurrence.schedule_id == schedule.id
    assert store.load_schedule(schedule.id).next_due_at == NOW + timedelta(seconds=60)


def test_recovers_materialized_run_and_honors_batch_size(
    database: tuple[str, PostgresWorkflowStore], tmp_path: Path
) -> None:
    """Resume a pending occurrence after the worker exits and defer the next schedule."""
    dsn, store = database
    first = add_schedule(store, tmp_path, due=NOW - timedelta(seconds=1))
    (pending,) = store.claim_due(NOW, 1)
    assert pending.schedule_id == first.id
    second = add_schedule(store, tmp_path)
    store.enable_schedule(second.id, False)
    fresh = PostgresWorkflowStore(dsn)
    (outcome,) = asyncio.run(run_due(fresh, clock=lambda: NOW, limit=1))
    assert outcome.occurrence == pending
    assert asyncio.run(run_due(fresh, clock=lambda: NOW, limit=1)) == ()
    fresh.enable_schedule(second.id, True)
    (new,) = asyncio.run(run_due(fresh, clock=lambda: NOW, limit=1))
    assert new.occurrence.schedule_id == second.id


def test_cli_and_report(
    database: tuple[str, PostgresWorkflowStore],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Render a saved plan through the CLI and show only recorded checks."""
    dsn, store = database
    schedule = add_schedule(store, tmp_path, due=NOW - timedelta(days=1))
    monkeypatch.setenv("AUTOMAINTAINER_DSN", dsn)
    main(["run-due", "--limit", "1"])
    run_id = capsys.readouterr().out.split()[0]
    main(["report", run_id])
    report = capsys.readouterr().out
    assert "Simulation" in report and "awaiting_implementation_approval" in report
    assert "Missing quantity check" in report and "Add a quantity guard" in report
    assert "Recorded checks" not in report

    occurrence = store.load_schedule(schedule.id)

    workflow = Workflow.load(UUID(run_id), occurrence.scenario.providers(), store)
    workflow.decide(
        Approval(
            run_id=workflow.run.id,
            gate=ApprovalGate.IMPLEMENTATION,
            decision=ApprovalDecision.APPROVED,
            actor="Maintainer",
            rationale="Review evidence\n````\n<script>untrusted</script>",
            decided_at=NOW,
        )
    )
    asyncio.run(workflow.advance())
    snapshot, _ = store.load(workflow.run.id)
    review = render_report(snapshot)
    assert "pytest [passed]" in review and "Maintainer" in review
    assert "`````text\nActor: Maintainer" in review
