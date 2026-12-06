# ADR 0004 · Exercise workflow policy with mock providers

## Decision

Use an engine-owned state machine with two explicit human approval gates.
Keep transitions, approval decisions, and execution attempts in memory.
Run with mock providers and give the engine a simulated diff and check results.
Limit each attempt with a timeout and each role with a maximum attempt count.

## Rationale

The mock workflow exercises the same role inputs and outputs used at the
provider boundary. Its state transitions are driven by application code and
human decisions. This makes approval, retry, and cancellation behavior testable
with predictable results.

## Consequences

The engine serializes progression within one workflow instance. Active
cancellation closes the provider stream and records the interrupted attempt.
Each rejected gate ends the run and preserves the human decision in its history.

Run history lasts for the life of the workflow instance. Phase 5 will add
PostgreSQL transactions, restart recovery, rate-limit handling for live runs,
and isolated Git worktrees before enabling real changes.
