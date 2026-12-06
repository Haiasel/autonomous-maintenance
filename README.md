# Autonomous Maintenance

Autonomous Maintenance is a local Python application for reviewing and maintaining Git repositories with human approval. Phase 1 establishes the domain records and development checks.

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
