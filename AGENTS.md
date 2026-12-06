# Repository instructions

- Use Python 3.13 or newer. Install the project and development dependencies with `python -m pip install -e '.[dev]'` in the project virtual environment.
- Keep application code under `src/autonomous_maintenance/` and tests under `tests/`.
- Keep domain records independent of provider, database, and Git integrations. Application code owns workflow transitions and approval gates.
- Run pytest, Ruff lint and format checks, and mypy as documented in the README. Report which checks actually ran.
- Record architecture decisions in `docs/adr/` and reflect phase progress in `ROADMAP.md`.
- Document new and changed modules, classes, and functions with docstrings. Add inline comments to explain non-obvious decisions, control flow, and safeguards in application code and tests. Explain why the code works this way so a developer learning Python can follow it.
