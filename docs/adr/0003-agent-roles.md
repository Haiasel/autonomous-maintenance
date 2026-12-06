# ADR 0003 · Define typed maintenance roles

## Decision

Bind each role to its prompt, input model, output model, and workspace access
requirement. Validate input and bound the serialized task context when building
a provider request. Validate the response at the provider boundary. Tests use
the mock provider to exercise all six role contracts.

## Rationale

A role produces evidence or a recommendation that application code can inspect.
The Scanner's findings can become input to the Planner without passing along
an unstructured conversation. The Tester receives actual check results from
the application, which provides the source of truth for verification.

## Consequences

Prompts describe responsibilities. Provider access checks control which
workspace permissions a request can use. The Codex adapter rejects write
requests before launching a process. Phase 4 will own transition and approval
logic, and Phase 5 will supply persistent execution history and isolated
workspaces before enabling real changes.
