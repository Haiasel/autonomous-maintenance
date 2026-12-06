# Autonomous Maintenance

Autonomous Maintenance is a local Python application for reviewing and maintaining Git repositories with human approval. The project includes validated domain records and a read-only Codex provider.

## Development setup

Use Python 3.13 or newer. From the project root, create a virtual environment with that interpreter. If an older `.venv` exists, move it aside before creating the new one.

```sh
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -c "import autonomous_maintenance"
```

## Checks

```sh
python -m pytest
python -m ruff check .
python -m ruff format --check .
python -m mypy src tests
```

## Domain records

A task describes requested work. A workflow run tracks one attempt to complete it. Each call to an agent has its own execution record, so a retry can preserve the original attempt and its events. Implementation approval and final review have separate gates.

See [ROADMAP.md](ROADMAP.md) for the phase plan.

## Agent providers

`AgentProvider.stream(request)` returns an async generator. Consume it inside
`async with contextlib.aclosing(...)` so leaving the loop early closes the child
process. Cancel the consuming task to interrupt an active run.

- `CodexProvider` uses the locally installed Codex CLI and requires a ChatGPT
  login. Sign in with `codex login` and check using `codex login status`.
  It expects a local Git repository and uses read-only mode by default.
- `MockProvider` accepts canned JSON and optional progress events. It uses the
  same response validation as the Codex provider and can run offline.

An `AgentRequest` carries a prompt, working directory, output model, and
deadline expressed in seconds. Use a Pydantic output model with required fields
and `extra="forbid"` for Codex structured output. The stream yields progress
events followed by a single `Completed` event with the typed result and token
usage when available. It raises a provider error if the run fails.

See [the provider ADR](docs/adr/0002-codex-cli-provider.md) for the integration decision.

## Maintenance roles

The `agents` package defines Scanner, Planner, Developer, Tester, Reviewer,
and Security roles. Each role turns a validated input model into an
`AgentRequest` with its own prompt, output model, and workspace access
requirement. Pass `AgentLimits` to configure the timeout and UTF-8 byte budget
for task context.

The Tester summarizes checks run by the application. The Developer uses
write access only inside an approved, verified worktree. The other roles
use read-only Codex sessions in live runs.

See [the agent roles ADR](docs/adr/0003-agent-roles.md) for role boundaries.

## Simulated maintenance workflow

Create a `Workflow` with a repository, task, one mock provider per role, and a
`Simulation` containing a diff and observed check results. The engine runs
until a human decision is required.

1. Await `workflow.advance()` to scan and plan. Inspect the planner output in
   `workflow.attempts` at `AWAITING_IMPLEMENTATION_APPROVAL`.
2. Call `workflow.decide(approval)` with an implementation decision for the
   current run. If approved, await `workflow.advance()` again to simulate
   implementation, testing, and review.
3. At `AWAITING_APPROVAL`, inspect `workflow.simulation` and the role outputs
   before recording a final review decision. Rejection at either gate ends the run.

Use `pause()` and `resume()` before starting or at an approval gate. Use
`cancel()` while idle or cancel the asyncio task running `advance()` to
interrupt active work. A role gets up to two attempts by default. Transitions,
decisions, and attempt history are kept in memory for the life of the workflow
instance. The simulation runs entirely offline.

See [the workflow ADR](docs/adr/0004-in-memory-workflow.md) for the phase boundary.

## PostgreSQL and isolated Git worktrees

Pass a `PostgresWorkflowStore(dsn)` to `Workflow` to persist a run. Call
`store.migrate()` before first use. Reload a run with
`Workflow.load(run_id, providers, store)` after restarting the application.
If a checkpoint shows an active worker, confirm the worker has stopped before
calling `recover_interrupted(previous_worker_stopped=True)`. The engine pauses
interrupted stages for inspection. It can replay simulated work after
`resume()`. Inspect an interrupted worktree before starting a new write run.

For a trusted local repository, pass `worktree_root` outside the original
checkout along with the store. Read the reserved base commit on
`workflow.worktree` before approving implementation. The workflow then creates
a detached worktree and uses the Codex Developer there. With `live=True`,
Codex also runs the other roles in read-only mode. Worktree verification
currently records Git's whitespace check for tracked changes. The workflow leaves the checkout available for inspection.
To accept, use the displayed `workflow.review.digest` as the final approval's
`review_digest`.

To run the PostgreSQL integration tests against a disposable local database:

```sh
docker run --rm --detach --name automaintainer-db \
  -e POSTGRES_PASSWORD=fixture_only -e POSTGRES_DB=automaintainer \
  -p 127.0.0.1:55432:5432 postgres:17
export AUTOMAINTAINER_TEST_DSN='postgresql://postgres:fixture_only@127.0.0.1:55432/automaintainer'
python -m pytest
docker stop automaintainer-db
```

See [the persistence ADR](docs/adr/0005-durable-worktrees.md) for the transaction and recovery design.

## Scheduled simulations and local reports

Set `AUTOMAINTAINER_DSN` to your PostgreSQL connection string and apply migrations.
The example registers a weekly simulated maintenance run. Its first occurrence is
due immediately. Supply `--first-due` with an ISO timestamp and timezone to
start later.

```sh
python -m autonomous_maintenance migrate
python -m autonomous_maintenance schedule-add weekly . \
  --objective "Review repository maintenance findings" --interval-seconds 604800
python -m autonomous_maintenance schedule-list
python -m autonomous_maintenance run-due --limit 10
python -m autonomous_maintenance report RUN_ID > maintenance-report.md
```

Use the run ID printed by `run-due` in the report command. Scheduled runs use
mock responses and stop at implementation approval. The default scenario
produces an empty findings list and a demonstration plan. Pass `--scenario`
with a JSON file to supply role outputs and simulated checks. Its keys are
`scanner`, `planner`, `developer`, `tester`, `reviewer`, `security`, and
`simulation`. Each key is optional and uses the corresponding role output
schema or the `Simulation` schema. See
[the scheduling tests](tests/test_scheduling.py) for a sample scenario.

Invoke `run-due` periodically from your system scheduler. Each invocation
processes a bounded batch and coalesces missed intervals into one occurrence
per due schedule. Use `schedule-disable SCHEDULE_ID` and
`schedule-enable SCHEDULE_ID` to control future claims. Already created runs
retain their history and approval gates. A committed pending run can be picked
up on the next tick. An interrupted active run uses the Phase 5 recovery process.

Reports read saved records and clearly label simulated outcomes. See
[the scheduling ADR](docs/adr/0006-scheduled-occurrences.md) for the claim design.

## Local dashboard and REST API

With `AUTOMAINTAINER_DSN` set and PostgreSQL running, apply the migrations,
set a local operator token, and start the app:

```sh
python -m autonomous_maintenance migrate
export AUTOMAINTAINER_WEB_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
python -m uvicorn autonomous_maintenance.web:from_environment --factory \
  --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000/> and enter the token from that shell. The dashboard
lists runs and schedules, shows saved reports and diffs, and lets the operator
record decisions and enable or disable future schedule occurrences. Select
**Start a run** to enter a local Git repository and an objective. Sign in with
`codex login` before using **Live Codex**. The app scans and plans against a
pinned commit, then waits for implementation approval. **Approve and start
editing** runs the Developer in a detached worktree. The run page shows the
actual diff, worktree path, and Git whitespace check when it reaches final
approval. The changes stay in that worktree for inspection.

Choose **Simulation** to use fixture responses. Keep using `run-due` for
scheduled simulations. Optionally set `AUTOMAINTAINER_WORKTREE_ROOT` to an
absolute directory outside the target checkout. Its default is
`~/.local/share/autonomous-maintenance/worktrees`.

The REST API accepts `Authorization: Bearer <operator-token>`. Use
`GET /api/runs` for recent runs, `GET /api/runs/{run_id}` for details and the
current revision, and `GET /api/runs/{run_id}/report` for Markdown text.
Submit a decision to `POST /api/runs/{run_id}/approvals` using the displayed
revision. For final approval of a worktree run, include its reviewed
`review_digest`. `GET /api/schedules` lists schedules and
`PATCH /api/schedules/{schedule_id}` accepts an `enabled` boolean.
The API schema is available at `/openapi.json`.

See [the dashboard ADR](docs/adr/0007-local-dashboard.md) for authentication and approval behavior.

## Parallel review

After testing, the Reviewer and Security roles read the same captured diff in
parallel. Each role keeps its own attempt history and retry limit. The workflow
opens final approval after both roles return validated results. If a review
fails after its retries, the other review is cancelled if it is still running.
Cancelling the workflow closes both review streams.

See [the parallel review ADR](docs/adr/0008-parallel-review.md) for the join and checkpoint behavior.


## Publish approved changes

On a completed worktree run with a reviewed diff, select **Commit and push**.
The app creates a commit from the approved patch and pushes
`autonomous-maintenance/<run-id>` to `origin`. Configure the repository's
`origin`, Git identity, and push credentials before publishing. If a push
fails after the local commit is saved, retry from the run page.

Select **Also update the checked-out branch** to bring the approved changes
into the original checkout immediately after the push. The app fast-forwards
a clean branch at the run’s base commit. The remote push still targets the
run branch.

See [the publishing ADR](docs/adr/0009-publish-approved-changes.md) for the Git and approval design.
