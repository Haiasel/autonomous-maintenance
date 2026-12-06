"""Exercise the local API and dashboard over real workflow checkpoints."""

import re
import subprocess
from collections.abc import AsyncGenerator
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from autonomous_maintenance import workflow as workflow_module
from autonomous_maintenance.domain import ApprovalGate, Repository, WorkflowState
from autonomous_maintenance.postgres import PostgresWorkflowStore
from autonomous_maintenance.providers import AgentEvent, AgentRequest, WorkspaceAccess
from autonomous_maintenance.providers.mock import MockProvider
from autonomous_maintenance.scheduling import MaintenanceSchedule, run_due
from autonomous_maintenance.web import create_app
from autonomous_maintenance.workflow import Workflow
from autonomous_maintenance.worktrees import WorktreeSpec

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


@pytest.mark.anyio
async def test_starts_one_off_run_without_creating_a_schedule(
    database: tuple[str, PostgresWorkflowStore], tmp_path: Path
) -> None:
    """Start a simulated run from the browser and verify the first gate is durable."""
    _, store = database
    async with AsyncClient(
        transport=ASGITransport(app=create_app(store, _TOKEN)),
        base_url="http://localhost",
        follow_redirects=False,
    ) as browser:
        assert (await browser.get("/runs/new")).headers["location"] == "/login"
        await login(browser)
        dashboard = await browser.get("/")
        assert 'href="/runs/new"' in dashboard.text
        page = await browser.get("/runs/new")
        payload = {
            "csrf": csrf_value(page.text),
            "repository_path": str(tmp_path),
            "objective": "Review invoice quantity",
        }
        invalid = await browser.post("/runs/new", data=payload | {"csrf": "incorrect"})
        assert invalid.status_code == 403
        missing = await browser.post(
            "/runs/new", data=payload | {"repository_path": str(tmp_path / "missing")}
        )
        assert missing.status_code == 422 and "existing local folder" in missing.text
        assert store.list_runs(limit=10) == ()

        created = await browser.post("/runs/new", data=payload)
        assert created.status_code == 303
        run_page = await browser.get(created.headers["location"])
        assert (
            "Review invoice quantity" in run_page.text
            and "Implementation approval" in run_page.text
        )
        detail = await browser.get(
            f"/api{created.headers['location']}", headers=_HEADERS
        )
        snapshot = detail.json()["snapshot"]
        assert snapshot["run"]["state"] == "awaiting_implementation_approval"
        assert [item["execution"]["role"] for item in snapshot["attempts"]] == [
            "scanner",
            "planner",
        ]
        assert snapshot["repository"]["local_path"] == str(tmp_path.resolve())
        assert snapshot["worktree"] is None and store.list_schedules() == ()
        assert list(tmp_path.iterdir()) == []


class FixtureCodex:
    """Stand in for Codex while exercising the dashboard and real Git worktrees."""

    def __init__(self, *, worktree: WorktreeSpec | None = None) -> None:
        """Track the write scope granted by the workflow."""
        self.worktree = worktree

    async def stream[Output: BaseModel](
        self, request: AgentRequest[Output]
    ) -> AsyncGenerator[AgentEvent[Output], None]:
        """Validate role input and make the requested edit only with a write grant."""
        role = request.output_model.__name__
        if role in {"ScanOutput", "PlanOutput"}:
            assert request.workspace_access == WorkspaceAccess.READ_ONLY
            assert "Inspect committed content at Git revision" in request.prompt
        if role == "DeveloperOutput":
            assert self.worktree is not None
            self.worktree.verify()
            assert request.working_directory == self.worktree.path
            assert request.workspace_access == WorkspaceAccess.WORKSPACE_WRITE
            assert "Change the greeting to hello." in request.prompt
            (self.worktree.path / "message.txt").write_text("hello\n")
            (self.worktree.path / "notes.txt").write_text("Reviewed greeting\n")
        else:
            assert (
                self.worktree is None
                and request.workspace_access == WorkspaceAccess.READ_ONLY
            )

        responses = {
            "ScanOutput": '{"findings":[]}',
            "PlanOutput": '{"summary":"Update the greeting","steps":[{"change":"Write hello",'
            '"files":["message.txt"],"verification":"Inspect the resulting greeting"}]}',
            "DeveloperOutput": '{"summary":"Updated the greeting","changed_files":["message.txt"]}',
            "TesterOutput": '{"summary":"The recorded Git check passed","failures":[]}',
            "ReviewerOutput": '{"verdict":"acceptable","feedback":[]}',
            "SecurityOutput": '{"findings":[]}',
        }
        async with aclosing(MockProvider(responses[role]).stream(request)) as events:
            async for event in events:
                yield event


def git(cwd: Path, *args: str) -> str:
    """Run Git with test-only inputs and return the output for assertions."""
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.mark.anyio
async def test_live_run_edits_after_dashboard_approval(
    database: tuple[str, PostgresWorkflowStore],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run through both approvals and publish the reviewed changes to a local remote."""
    _, store = database
    monkeypatch.setattr(workflow_module, "CodexProvider", FixtureCodex)
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-b", "main")
    greeting = source / "message.txt"
    greeting.write_text("goodbye\n")
    git(source, "add", "message.txt")
    git(
        source,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-m",
        "Fixture",
    )
    base = git(source, "rev-parse", "HEAD")

    async with AsyncClient(
        transport=ASGITransport(
            app=create_app(store, _TOKEN, worktree_root=tmp_path / "worktrees")
        ),
        base_url="http://localhost",
        follow_redirects=False,
    ) as browser:
        await login(browser)
        form = await browser.get("/runs/new")
        payload = {
            "csrf": csrf_value(form.text),
            "repository_path": str(source),
            "objective": "Change the greeting to hello.",
            "mode": "live",
        }
        invalid = await browser.post(
            "/runs/new", data=payload | {"repository_path": str(tmp_path)}
        )
        assert invalid.status_code == 422 and store.list_runs(limit=10) == ()
        created = await browser.post("/runs/new", data=payload)
        assert created.status_code == 303
        url = created.headers["location"].partition("?")[0]
        page = await browser.get(url)
        assert (
            "Approve and start editing" in page.text
            and "Update the greeting" in page.text
        )
        run_id = UUID(url.rsplit("/", 1)[1])
        snapshot, revision = store.load(run_id)
        workspace = snapshot.worktree
        assert snapshot.live and workspace is not None and not workspace.path.exists()
        assert snapshot.run.state == WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL
        assert workspace.base_commit == base

        approved = await browser.post(
            f"{url}/decision",
            data={
                "csrf": csrf_value(page.text),
                "revision": str(revision),
                "gate": "implementation",
                "decision": "approved",
                "actor": "Maintainer",
            },
        )
        assert approved.status_code == 303
        result, revision = store.load(run_id)
        assert result.run.state == WorkflowState.AWAITING_APPROVAL
        assert result.review is not None and "+hello" in result.review.diff
        assert (workspace.path / "message.txt").read_text() == "hello\n"
        assert (
            greeting.read_text() == "goodbye\n"
            and git(source, "status", "--porcelain") == ""
        )
        assert git(source, "rev-parse", "HEAD") == base
        assert len(result.approvals) == 1 and len(result.attempts) == 6
        review = await browser.get(url)
        assert "Reviewed diff" in review.text and result.review.digest in review.text
        assert str(workspace.path) in review.text

        csrf = csrf_value(review.text)
        assert "Commit and push" not in review.text
        blocked = await browser.post(f"{url}/publish", data={"csrf": csrf})
        assert blocked.status_code == 409
        final = await browser.post(
            f"{url}/decision",
            data={
                "csrf": csrf,
                "revision": str(revision),
                "gate": "final_review",
                "decision": "approved",
                "actor": "Maintainer",
                "review_digest": result.review.digest,
            },
        )
        assert final.status_code == 303
        assert "Commit and push" in (await browser.get(url)).text

        remote = tmp_path / "remote.git"
        git(tmp_path, "init", "--bare", str(remote))
        git(source, "remote", "add", "origin", str(remote))
        git(source, "config", "user.name", "Fixture")
        git(source, "config", "user.email", "fixture@example.invalid")
        invalid_token = await browser.post(f"{url}/publish", data={"csrf": "wrong"})
        assert invalid_token.status_code == 403

        # A file changed after final approval must never get into the new commit.
        notes = workspace.path / "notes.txt"
        notes.write_text("A later edit\n")
        changed = await browser.post(f"{url}/publish", data={"csrf": csrf})
        assert changed.status_code == 409 and "changed after approval" in changed.text
        assert git(remote, "for-each-ref", "refs/heads") == ""
        notes.write_text("Reviewed greeting\n")

        branch = f"refs/heads/autonomous-maintenance/{run_id}"
        published = await browser.post(f"{url}/publish", data={"csrf": csrf})
        assert published.status_code == 303
        commit = git(remote, "rev-parse", branch)
        assert f"Pushed commit <code>{commit}" in (await browser.get(url)).text
        assert git(remote, "show", f"{branch}:message.txt") == "hello"
        assert git(remote, "show", f"{branch}:notes.txt") == "Reviewed greeting"
        assert git(remote, "rev-parse", f"{branch}^") == base
        assert git(source, "rev-parse", "HEAD") == base

        # A second request after a lost response must reuse the existing commit.
        retry = await browser.post(f"{url}/publish", data={"csrf": csrf})
        assert retry.status_code == 303
        assert git(remote, "rev-parse", branch) == commit

        # Leave a local edit in place and verify that the publish result reports
        # the successful push separately from the blocked checkout update.
        greeting.write_text("local edit\n")
        update = {"csrf": csrf, "update_checkout": "true"}
        dirty = await browser.post(f"{url}/publish", data=update)
        assert dirty.status_code == 409
        assert "Pushed commit" in dirty.text and "uncommitted changes" in dirty.text
        assert greeting.read_text() == "local edit\n"
        assert git(source, "rev-parse", "HEAD") == base
        greeting.write_text("goodbye\n")

        synced = await browser.post(f"{url}/publish", data=update)
        assert synced.status_code == 303
        assert "Updated the original checkout" in (await browser.get(url)).text
        assert git(source, "branch", "--show-current") == "main"
        assert git(source, "rev-parse", "HEAD") == commit
        assert greeting.read_text() == "hello\n"
        assert (source / "notes.txt").read_text() == "Reviewed greeting\n"
        assert git(source, "status", "--porcelain") == ""
        assert (await browser.post(f"{url}/publish", data=update)).status_code == 303
