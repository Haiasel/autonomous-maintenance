# Roadmap

| Phase | Deliverable |
| --- | --- |
| 1 | Complete. Python 3.13 baseline, typed domain records, and development checks |
| 2 | Complete. Read-only Codex CLI provider, ChatGPT authentication validation, and mock provider |
| 3 | Complete. Six role definitions with prompts, validated schemas, workspace access, and execution limits |
| 4 | Complete. In-memory mock workflow with two approval gates, bounded retries, and execution history |
| 5 | Complete. PostgreSQL checkpoints, interrupted-run recovery, and isolated Git worktrees |
| 6 | Complete. Fixed-interval scheduling, atomic occurrence claims, and local Markdown reports |
| 7 | Complete. Local FastAPI API, Jinja dashboard, and versioned operator approvals |
| 8 | Parallel review complete. Alternative providers, Docker isolation, and MCP pending |
| 9 | Dashboard commit and push for approved worktree runs with optional local fast-forward |

## PostgreSQL

Phase 5 uses Psycopg and versioned SQL migrations. Foreign keys connect
repositories, tasks, and runs. An atomic, revisioned JSONB checkpoint records
run state and audit history. Execution events are ordered by sequence number
within each attempt. A restarted operator can recover interrupted simulation
work; interrupted worktree edits require inspection before a new run.

Real repository edits follow the implementation approval gate and run in an isolated worktree.
