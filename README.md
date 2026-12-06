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
  It starts Codex in read-only mode and expects a local Git repository.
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

The Tester summarizes checks run by the application. The Developer requires
write access and can be exercised through the mock provider. The Codex
adapter currently accepts read-only requests.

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
