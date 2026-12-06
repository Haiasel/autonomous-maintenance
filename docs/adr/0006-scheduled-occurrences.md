# ADR 0006 · Claim scheduled work in a bounded tick

## Decision

Store fixed intervals with a due-time cursor. In one transaction, lock due
schedules, save each pending run and its occurrence, and advance the cursor past
the current tick while retaining its cadence. The occurrence is unique per
schedule and due time. Run the existing workflow only from a pending state.

Render local Markdown from saved workflow records. Label simulations and keep
repository-derived text within fences.

## Rationale

An external timer can invoke the one-shot command. PostgreSQL row locks and
workflow revisions handle overlapping ticks. A durable occurrence lets a later
tick find pending work after the previous invocation stops. Coalescing missed
intervals keeps the approval queue bounded after downtime.

## Consequences

The application exposes the scheduler command for an operator to configure.
Pending committed runs are processed before new occurrences. Active
interrupted runs retain the existing explicit recovery path. Scheduled mock
runs stop at implementation approval and never reach worktree creation on
their own.
