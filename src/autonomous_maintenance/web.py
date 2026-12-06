"""Serve the local maintenance API and Jinja dashboard over the same store."""

import os
import secrets
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import Field
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from autonomous_maintenance.domain import (
    Approval,
    ApprovalDecision,
    ApprovalGate,
    NonEmptyText,
    Record,
    ReviewDigest,
    WorkflowRun,
    WorkflowState,
)
from autonomous_maintenance.postgres import PostgresWorkflowStore, RunSummary
from autonomous_maintenance.reporting import render_report
from autonomous_maintenance.scheduling import utc_now
from autonomous_maintenance.workflow import (
    CheckpointConflict,
    PersistenceError,
    RecordNotFound,
    Workflow,
    WorkflowError,
    WorkflowSnapshot,
)
from autonomous_maintenance.worktrees import WorktreeError

_FILES = Path(__file__).parent
_GATES = {
    WorkflowState.AWAITING_IMPLEMENTATION_APPROVAL: ApprovalGate.IMPLEMENTATION,
    WorkflowState.AWAITING_APPROVAL: ApprovalGate.FINAL_REVIEW,
}
_PAGE_SIZE = 25
_bearer = HTTPBearer(auto_error=False)


class Decision(Record):
    """Capture the decision and the displayed record revision."""

    revision: int = Field(ge=0)
    gate: ApprovalGate
    decision: ApprovalDecision
    actor: NonEmptyText
    rationale: NonEmptyText | None = None
    review_digest: ReviewDigest | None = None


class RunDetail(Record):
    """Return one saved run and the revision needed for a decision."""

    snapshot: WorkflowSnapshot
    revision: int


class ScheduleStatus(Record):
    """Expose schedule metadata independently of the mock fixture payload."""

    id: UUID
    name: str
    enabled: bool
    next_due_at: str


class ScheduleChange(Record):
    """Enable or disable future occurrences."""

    enabled: bool = Field(strict=True)


def _matches(candidate: str, expected: str) -> bool:
    """Compare credentials safely even when submitted text contains Unicode."""
    return secrets.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _browser_csrf(request: Request, supplied: str) -> None:
    """Require a signed operator session and its per-session form token."""
    csrf = request.session.get("csrf")
    if not isinstance(csrf, str) or not _matches(supplied, csrf):
        raise HTTPException(403, "Invalid form token")


def _apply_decision(
    store: PostgresWorkflowStore, run_id: UUID, change: Decision
) -> WorkflowRun:
    """Use workflow gates and compare-and-swap rather than editing state in the web layer."""
    workflow = Workflow.load(run_id, None, store, expected_revision=change.revision)
    approval = Approval(
        run_id=run_id,
        gate=change.gate,
        decision=change.decision,
        actor=change.actor,
        rationale=change.rationale,
        review_digest=change.review_digest,
        decided_at=utc_now(),
    )
    return workflow.decide(approval)


def create_app(store: PostgresWorkflowStore, token: str) -> FastAPI:
    """Build the dashboard with a database store and one local operator credential."""
    if (
        len(token) < 32
        or not token.isascii()
        or any(character.isspace() for character in token)
    ):
        raise ValueError(
            "Use an ASCII operator token of at least 32 characters without whitespace"
        )
    app = FastAPI(title="Autonomous Maintenance", docs_url=None, redoc_url=None)
    app.add_middleware(
        SessionMiddleware, secret_key=token, same_site="strict", max_age=4 * 3600
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    app.mount("/static", StaticFiles(directory=_FILES / "static"), name="static")
    templates = Jinja2Templates(directory=_FILES / "templates")

    @app.middleware("http")
    async def local_headers(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        """Prevent framed interactions and caching of reports or login forms."""
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; style-src 'self'; form-action 'self'; "
            "frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    def workflow_error(request: Request, error: Exception) -> Response:
        """Render domain failures for the API or for a user submitting a form."""
        if isinstance(error, RecordNotFound):
            status, message = 404, str(error)
        elif isinstance(error, CheckpointConflict):
            status, message = (
                409,
                "Run changed. Reload the page before recording a decision.",
            )
        elif isinstance(error, PersistenceError):
            status, message = (
                503,
                "PostgreSQL is unavailable or could not complete the request.",
            )
        else:
            status, message = 409, str(error)
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": message}, status_code=status)
        return templates.TemplateResponse(
            request, "error.html", {"message": message}, status_code=status
        )

    app.add_exception_handler(WorkflowError, workflow_error)
    app.add_exception_handler(WorktreeError, workflow_error)

    def require_bearer(
        credential: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> None:
        """Require the operator token for REST calls independently of browser cookies."""
        if credential is None or not _matches(credential.credentials, token):
            raise HTTPException(
                401, "Operator token required", headers={"WWW-Authenticate": "Bearer"}
            )

    api = APIRouter(prefix="/api", dependencies=[Depends(require_bearer)])

    @api.get("/runs")
    def list_runs(
        limit: Annotated[int, Query(ge=1, le=100)] = _PAGE_SIZE,
        offset: Annotated[int, Query(ge=0)] = 0,
    ) -> tuple[RunSummary, ...]:
        """Return one page of recent workflow summaries."""
        return store.list_runs(limit=limit, offset=offset)

    @api.get("/runs/{run_id}")
    def get_run(run_id: UUID) -> RunDetail:
        """Return the saved workflow and version used for decision submission."""
        snapshot, revision = store.load(run_id)
        return RunDetail(snapshot=snapshot, revision=revision)

    @api.get("/runs/{run_id}/report", response_class=PlainTextResponse)
    def get_report(run_id: UUID) -> str:
        """Return the Markdown report with a plain text content type."""
        snapshot, _ = store.load(run_id)
        return render_report(snapshot)

    @api.post("/runs/{run_id}/approvals", status_code=201)
    def decide_run(run_id: UUID, change: Decision) -> WorkflowRun:
        """Record one decision through the existing workflow engine."""
        return _apply_decision(store, run_id, change)

    @api.get("/schedules")
    def list_schedules() -> tuple[ScheduleStatus, ...]:
        """Return schedule status without exposing canned provider payloads."""
        return tuple(
            ScheduleStatus(
                id=schedule.id,
                name=schedule.name,
                enabled=schedule.enabled,
                next_due_at=schedule.next_due_at.isoformat(),
            )
            for schedule in store.list_schedules()
        )

    @api.patch("/schedules/{schedule_id}", status_code=204)
    def change_schedule(schedule_id: UUID, change: ScheduleChange) -> Response:
        """Set the desired enabled state for future claims."""
        store.enable_schedule(schedule_id, change.enabled)
        return Response(status_code=204)

    app.include_router(api)

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> Response:
        """Provide the local token form without loading any run data."""
        if request.session.get("operator") is True:
            return RedirectResponse("/", status_code=303)
        csrf = secrets.token_urlsafe(24)
        request.session["csrf"] = csrf
        return templates.TemplateResponse(request, "login.html", {"csrf": csrf})

    @app.post("/login")
    def sign_in(
        request: Request,
        credential: Annotated[str, Form()],
        csrf: Annotated[str, Form()],
    ) -> Response:
        """Exchange the configured operator token for a signed browser session."""
        _browser_csrf(request, csrf)
        if not _matches(credential, token):
            return templates.TemplateResponse(
                request,
                "login.html",
                {"csrf": csrf, "error": "Operator token is incorrect."},
                status_code=401,
            )
        request.session.clear()
        request.session.update(operator=True, csrf=secrets.token_urlsafe(24))
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    def sign_out(request: Request, csrf: Annotated[str, Form()]) -> Response:
        """End the browser session after verifying its form token."""
        _browser_csrf(request, csrf)
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    @app.get("/", response_class=HTMLResponse)
    def dashboard(
        request: Request, offset: Annotated[int, Query(ge=0)] = 0
    ) -> Response:
        """Display recent runs and the schedule status panel."""
        if request.session.get("operator") is not True:
            return RedirectResponse("/login", status_code=303)
        runs = store.list_runs(limit=_PAGE_SIZE + 1, offset=offset)
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "runs": runs[:_PAGE_SIZE],
                "schedules": store.list_schedules(),
                "offset": offset,
                "page_size": _PAGE_SIZE,
                "has_next": len(runs) > _PAGE_SIZE,
            },
        )

    @app.get("/runs/{run_id}", response_class=HTMLResponse)
    def dashboard_run(request: Request, run_id: UUID) -> Response:
        """Show attempts, the saved report, and controls for the current gate."""
        if request.session.get("operator") is not True:
            return RedirectResponse("/login", status_code=303)
        snapshot, revision = store.load(run_id)
        return templates.TemplateResponse(
            request,
            "run.html",
            {
                "snapshot": snapshot,
                "revision": revision,
                "gate": None if snapshot.active else _GATES.get(snapshot.run.state),
                "report": render_report(snapshot),
            },
        )

    @app.post("/runs/{run_id}/decision")
    def dashboard_decision(
        request: Request,
        run_id: UUID,
        gate: Annotated[ApprovalGate, Form()],
        decision: Annotated[ApprovalDecision, Form()],
        actor: Annotated[NonEmptyText, Form()],
        revision: Annotated[int, Form(ge=0)],
        csrf: Annotated[str, Form()],
        rationale: Annotated[str, Form()] = "",
        review_digest: Annotated[ReviewDigest | None, Form()] = None,
    ) -> Response:
        """Apply a browser decision with the same policy as the REST endpoint."""
        if request.session.get("operator") is not True:
            return RedirectResponse("/login", status_code=303)
        _browser_csrf(request, csrf)
        _apply_decision(
            store,
            run_id,
            Decision(
                revision=revision,
                gate=gate,
                decision=decision,
                actor=actor,
                rationale=rationale.strip() or None,
                review_digest=review_digest,
            ),
        )
        return RedirectResponse(f"/runs/{run_id}", status_code=303)

    @app.post("/schedules/{schedule_id}/status")
    def dashboard_schedule(
        request: Request,
        schedule_id: UUID,
        enabled: Annotated[bool, Form()],
        csrf: Annotated[str, Form()],
    ) -> Response:
        """Update a schedule from the local dashboard."""
        if request.session.get("operator") is not True:
            return RedirectResponse("/login", status_code=303)
        _browser_csrf(request, csrf)
        store.enable_schedule(schedule_id, enabled)
        return RedirectResponse("/#schedules", status_code=303)

    return app


def from_environment() -> FastAPI:
    """Build the app for Uvicorn using local environment configuration."""
    dsn = os.getenv("AUTOMAINTAINER_DSN")
    token = os.getenv("AUTOMAINTAINER_WEB_TOKEN")
    if not dsn or not token:
        raise RuntimeError(
            "Set AUTOMAINTAINER_DSN and AUTOMAINTAINER_WEB_TOKEN before serving"
        )
    return create_app(PostgresWorkflowStore(dsn), token)
