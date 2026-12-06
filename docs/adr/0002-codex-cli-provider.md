# ADR 0002 · Use the Codex CLI for the first provider

## Decision

Wrap the local Codex CLI behind a typed async generator. Stream progress from
JSONL and validate the final output file with the request's Pydantic model. Use
read-only sandboxing, disable web search, and require an existing ChatGPT login.
Pass a limited environment to the subprocess and keep raw CLI output out of
application logs and provider errors.

## Rationale

The CLI provides an explicit schema flag and uses the existing local login.
The adapter gives application code a stable interface and keeps Codex-specific
events and process management at the boundary. The mock provider exercises
that same interface with deterministic responses.

## Consequences

The application owns the execution deadline and closes the stream when it
stops consuming events. On POSIX systems, the adapter can kill the child process
group during cleanup. The CLI's sandbox governs repository access.

The official Python Codex SDK remains an alternative. An SDK adapter would
need to demonstrate the same authentication, structured output, streaming, and
cancellation behavior before replacing this adapter.

The live check used Codex CLI 0.174.0 on macOS and validated a structured result
and token usage with the existing ChatGPT login.
