"""Exercise the local API and dashboard over real workflow checkpoints."""

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from autonomous_maintenance.domain import ApprovalGate, Repository, WorkflowState
from autonomous_maintenance.postgres import PostgresWorkflowStore
from autonomous_maintenance.scheduling import MaintenanceSchedule, run_due
from autonomous_maintenance.web import create_app
from autonomous_maintenance.workflow import Workflow

_TOKEN = "test-only-local-operator-token-012345"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}
_NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)


@pytest.fixture
def anyio_backend() -> str:
    """Use the asyncio backend that the workflow and scheduler run on."""
    return "asyncio"


def csrf_value(page: str) -> str:
    """Extract the URL-safe form token emitted by the browser templates."""
    match = re.search(r'name="csrf" value="([A-Za-z0-9_-]+)"', page)
    assert match is not None
    return match[1]


async def login(browser: AsyncClient) -> None:
    """Sign in using the same two requests as the local operator form."""
    page = await browser.get("/login")
    csrf = csrf_value(page.text)
    response = await browser.post("/login", data={"credential": _TOKEN, "csrf": csrf})
    assert response.status_code == 303


@pytest.mark.anyio
async def test_local_access_and_auth() -> None:
    """Check that auth and host validation happen before any PostgreSQL access."""
    store = PostgresWorkflowStore("postgresql://unused@127.0.0.1:1/unused")
    async with AsyncClient(
        transport=ASGITransport(app=create_app(store, _TOKEN)),
        base_url="http://localhost",
        follow_redirects=False,
    ) as browser:
        assert (await browser.get("/")).headers["location"] == "/login"
        assert (await browser.get("/api/runs")).status_code == 401
        assert (
            await browser.get("/api/runs", headers={"Host": "unexpected.example"})
        ).status_code == 400
        assert (await browser.get("/static/dashboard.css")).status_code == 200
        page = await browser.get("/login")
        csrf = csrf_value(page.text)
        assert page.headers["cache-control"] == "no-store"
        invalid = await browser.post(
            "/login", data={"credential": _TOKEN, "csrf": "invalid"}
        )
        assert invalid.status_code == 403
        wrong = await browser.post("/login", data={"credential": "wrong", "csrf": csrf})
        assert wrong.status_code == 401
        await login(browser)
        # A browser cookie is intentionally insufficient for REST authentication.
        assert (await browser.get("/api/schedules")).status_code == 401
        page = await browser.post("/logout", data={"csrf": "invalid"})
        assert page.status_code == 403


@pytest.mark.anyio
async def test_scheduled_run_is_listed_and_approval_is_recorded_once(
    database: tuple[str, PostgresWorkflowStore], tmp_path: Path
) -> None:
    """Approve a scheduled run in the dashboard and reject replay through the API."""
    _, store = database
    schedule = MaintenanceSchedule(
        name="Invoice maintenance",
        repository=Repository(local_path=tmp_path),
        objective="Review invoice quantities <script>untrusted</script>",
        interval_seconds=60,
        next_due_at=_NOW - timedelta(seconds=5),
    )
    store.add_schedule(schedule)
    (outcome,) = await run_due(store, clock=lambda: _NOW)
    run_id = outcome.occurrence.run_id

    async with AsyncClient(
        transport=ASGITransport(app=create_app(store, _TOKEN)),
        base_url="http://localhost",
        follow_redirects=False,
    ) as browser:
        await login(browser)
        dashboard = await browser.get("/")
        assert "Invoice maintenance" in dashboard.text and str(run_id) in dashboard.text
        assert "<script>untrusted</script>" not in dashboard.text
        assert "&lt;script&gt;untrusted&lt;/script&gt;" in dashboard.text
        assert (await browser.get("/api/runs?limit=1", headers=_HEADERS)).json()[0][
            "run"
        ]["id"] == str(run_id)

        page = await browser.get(f"/runs/{run_id}")
        assert (
            "Implementation approval" in page.text and "Execution attempts" in page.text
        )
        assert "No changes in the default simulation." in page.text
        detail = (await browser.get(f"/api/runs/{run_id}", headers=_HEADERS)).json()
        form = {
            "csrf": csrf_value(page.text),
            "revision": str(detail["revision"]),
            "gate": "implementation",
            "decision": "approved",
            "actor": "Maintainer",
        }
        invalid = await browser.post(
            f"/runs/{run_id}/decision", data=form | {"csrf": "invalid"}
        )
        assert invalid.status_code == 403
        assert (
            await browser.post(f"/runs/{run_id}/decision", data=form)
        ).status_code == 303
        replay = await browser.post(
            f"/api/runs/{run_id}/approvals",
            headers=_HEADERS,
            json={
                "revision": detail["revision"],
                "gate": "implementation",
                "decision": "approved",
                "actor": "Maintainer",
            },
        )
        assert replay.status_code == 409
        saved, _ = store.load(run_id)
        assert (
            saved.run.state == WorkflowState.IMPLEMENTING and len(saved.approvals) == 1
        )
        assert saved.approvals[0].gate == ApprovalGate.IMPLEMENTATION
        assert len(saved.attempts) == 2

        report = await browser.get(f"/api/runs/{run_id}/report", headers=_HEADERS)
        assert report.headers["content-type"].startswith("text/plain")
        assert "Maintainer" in report.text and "implementing" in report.text
        assert (
            await browser.get(f"/api/runs/{uuid4()}", headers=_HEADERS)
        ).status_code == 404

        # The existing workflow API still owns execution after approval.
        workflow = Workflow.load(run_id, schedule.scenario.providers(), store)
        await workflow.advance()
        _, revision = store.load(run_id)
        wrong_gate = await browser.post(
            f"/api/runs/{run_id}/approvals",
            headers=_HEADERS,
            json={
                "revision": revision,
                "gate": "implementation",
                "decision": "approved",
                "actor": "Maintainer",
            },
        )
        assert wrong_gate.status_code == 409
        final = await browser.post(
            f"/api/runs/{run_id}/approvals",
            headers=_HEADERS,
            json={
                "revision": revision,
                "gate": "final_review",
                "decision": "approved",
                "actor": "Maintainer",
            },
        )
        assert final.status_code == 201
        assert final.json()["state"] == "completed"

        disable = await browser.post(
            f"/schedules/{schedule.id}/status",
            data={"csrf": csrf_value(dashboard.text), "enabled": "false"},
        )
        assert (
            disable.status_code == 303 and not store.load_schedule(schedule.id).enabled
        )
        enable = await browser.patch(
            f"/api/schedules/{schedule.id}", headers=_HEADERS, json={"enabled": True}
        )
        assert enable.status_code == 204 and store.load_schedule(schedule.id).enabled
