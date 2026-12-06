# ADR 0005 · Durable checkpoints and isolated worktrees

## Decision

Store repository and task identities relationally and keep each run's
in-memory state and audit history together in a JSONB checkpoint. Compare
and increment the revision in the same SQL update that saves the checkpoint.
The approval record and its transition share that update.

Reserve the worktree path and base before implementation approval. Create
the detached worktree after approval, and verify an existing checkout before
reusing it. The final decision names the digest of the captured diff.

## Rationale

A checkpoint makes the workflow and its audit history recoverable with one
read and keeps approval updates atomic. Revision checks reject stale stage
claims and approval attempts without holding a database transaction open
during an agent call.

Git operations happen outside the SQL transaction. A stable path lets the
workflow discover a worktree after an interrupted creation. An interrupted
developer attempt can leave edits on disk, so the operator inspects it before
starting a new run.

## Consequences

The checkpoint is rewritten as the run grows. Per-event SQL queries and
automatic worker leases can be added if scheduling calls for them. Recovery
currently requires an operator to confirm that the previous worker stopped.

The original checkout stays separate from the worktree. Codex sandbox
settings restrict workspace writes. Final acceptance records the reviewed
diff and leaves its worktree available for inspection. The live Developer write
mode is exercised with a substitute editor in tests, and the worktree-backed
run uses mock planning and review with an application-run Git whitespace check.
