# ADR 0007 · Serve the existing workflow to a local operator

## Decision

Use FastAPI for authenticated REST endpoints and Jinja for server-rendered
dashboard pages. Bind the documented server to loopback. Authenticate browser
operators with a signed session and require a form token for browser writes.
REST calls use the configured local operator token as a bearer credential.

Every approval names the revision visible to the operator. Load that revision
into the workflow and use its existing gate checks, diff verification, and
transactional compare-and-swap to save the decision.

## Rationale

The web handlers reuse PostgreSQL and the workflow engine, so a browser
decision follows the same rule as an API decision. A revision detects stale
pages as well as concurrent submissions. Jinja renders the interface without
a separate frontend runtime, and its escaping keeps saved report text inert.

## Consequences

The service is a local, single-operator interface. The displayed actor is
entered by the operator. The existing CLI continues to run scheduled jobs.
Approval requests update workflow state before starting any approved live
implementation in the background. Browser sessions last up to four hours.

## Live one-off runs

The dashboard can start a live run against a trusted local Git checkout. It
records the selected commit and lets Codex inspect it read-only before asking
for implementation approval. After approval, the background stage creates
a detached worktree and gives the Developer write access there. Read-only
reviews use the captured diff and the Git check results. Final approval
records acceptance of that diff. The worktree remains available for review.

The browser redirects to the durable run immediately while Codex works. A
checkpoint revision prevents two submissions from claiming the same stage.
The unclaimed stage can be continued from the run page. An interrupted worker
that already claimed a stage follows the existing recovery process.
