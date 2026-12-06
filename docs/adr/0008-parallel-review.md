# ADR 0008 · Run independent review roles in parallel

## Decision

Use an asyncio task group for Reviewer and Security. Both receive the same
captured diff. Open final approval after the task group finishes successfully.

Each invocation reserves its own attempt slot before reading provider events.
Completion updates that slot even when the other role finishes first or starts
a retry. PostgreSQL checkpoints continue to use revision checks.

## Rationale

These two roles have independent inputs and can overlap safely after testing.
Structured concurrency makes the workflow own their lifetime. An exhausted
failure cancels active sibling work, and the task group waits for cleanup
before recording the workflow outcome.

## Consequences

There are at most two concurrent review roles per run. Retries remain bounded
per role and earlier attempts stay in the audit history. The rest of the
workflow follows its existing order and approval gates. Reviewer and Security
still use their configured mock providers in the current workflow.
