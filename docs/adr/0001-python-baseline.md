# ADR 0001 · Python 3.13 baseline

## Decision

Require Python 3.13 or newer. Use Pydantic for runtime record validation and declare pytest, Ruff, and mypy in the development extra.

## Rationale

The original Python 3.9 baseline is past upstream end of life. Python 3.13 gives the project a maintained baseline for local development and eventual agent and persistence integrations. The development extra lets contributors install the package and its checks together.

## Consequences

Developers with a Python 3.9 virtual environment need to create a new environment using Python 3.13 or newer. The project's lint and type-check configuration targets the minimum supported version.
