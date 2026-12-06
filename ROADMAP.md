# Roadmap

| Phase | Deliverable |
| --- | --- |
| 1 | Complete. Python 3.13 baseline, typed domain records, and development checks |
| 2 | Complete. Read-only Codex CLI provider, ChatGPT authentication validation, and mock provider |
| 3 | Complete. Six role definitions with prompts, validated schemas, workspace access, and execution limits |
| 4 | Complete. In-memory mock workflow with two approval gates, bounded retries, and execution history |
| 5 | PostgreSQL persistence, versioned SQL migrations, and isolated Git worktrees |
| 6 | Scheduled maintenance and reporting |
| 7 | FastAPI API and server-rendered dashboard |
| 8 | Parallel execution, alternative providers, Docker isolation, and MCP |

## PostgreSQL

Phase 5 will use Psycopg and versioned SQL migrations. Foreign keys will connect domain records, and a unique key on execution ID and sequence number will order execution events. Approval and its corresponding state transition will be persisted in one transaction. Phase 5 will also define how to resume interrupted runs and provision local development and test databases.

Real repository edits follow the implementation approval gate and run in an isolated worktree.
