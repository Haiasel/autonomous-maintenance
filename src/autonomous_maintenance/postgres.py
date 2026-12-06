"""Store workflow checkpoints in PostgreSQL with optimistic concurrency."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from autonomous_maintenance.workflow import PersistenceError, WorkflowSnapshot


class PostgresWorkflowStore:
    """Atomically read and replace one run and its decision history."""

    def __init__(self, dsn: str) -> None:
        """Keep connection settings private and reconnect for each short transaction."""
        self._dsn = dsn

    def migrate(self) -> None:
        """Apply SQL files in version order, serializing concurrent migrators."""
        migrations = files("autonomous_maintenance").joinpath("migrations")
        with self._transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(1362611085)")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS maintenance_migrations (name text PRIMARY KEY)"
            )
            for migration in sorted(migrations.iterdir(), key=lambda entry: entry.name):
                if not migration.name.endswith(".sql"):
                    continue
                applied = conn.execute(
                    "SELECT 1 FROM maintenance_migrations WHERE name = %s",
                    (migration.name,),
                ).fetchone()
                if applied is None:
                    conn.execute(migration.read_text(encoding="utf-8"))
                    conn.execute(
                        "INSERT INTO maintenance_migrations (name) VALUES (%s)",
                        (migration.name,),
                    )

    def create(self, snapshot: WorkflowSnapshot) -> int:
        """Register repository, task, and pending run in one transaction."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO maintenance_repositories (id, data) VALUES (%s, %s) "
                "ON CONFLICT DO NOTHING",
                (
                    snapshot.repository.id,
                    Jsonb(snapshot.repository.model_dump(mode="json")),
                ),
            )
            conn.execute(
                "INSERT INTO maintenance_tasks (id, repository_id, data) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (
                    snapshot.task.id,
                    snapshot.repository.id,
                    Jsonb(snapshot.task.model_dump(mode="json")),
                ),
            )
            conn.execute(
                "INSERT INTO maintenance_runs (id, task_id, revision, snapshot) VALUES (%s, %s, 0, %s)",
                (
                    snapshot.run.id,
                    snapshot.task.id,
                    Jsonb(snapshot.model_dump(mode="json")),
                ),
            )
        return 0

    def load(self, run_id: UUID) -> tuple[WorkflowSnapshot, int]:
        """Read a validated checkpoint and its compare-and-swap revision."""
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT snapshot, revision FROM maintenance_runs WHERE id = %s",
                (run_id,),
            ).fetchone()
        if row is None:
            raise PersistenceError("Workflow run does not exist")
        snapshot, revision = row
        if not isinstance(revision, int):
            raise PersistenceError("Workflow checkpoint has an invalid revision")
        return WorkflowSnapshot.model_validate_json(json.dumps(snapshot)), revision

    def save(self, snapshot: WorkflowSnapshot, revision: int) -> int:
        """Save exactly one revision, rejecting stale decisions and stage claims."""
        with self._transaction() as conn:
            row = conn.execute(
                "UPDATE maintenance_runs SET snapshot = %s, revision = revision + 1 "
                "WHERE id = %s AND revision = %s RETURNING revision",
                (Jsonb(snapshot.model_dump(mode="json")), snapshot.run.id, revision),
            ).fetchone()
            if row is None:
                raise PersistenceError(
                    "Workflow checkpoint changed; reload before proceeding"
                )
        saved_revision = row[0]
        if not isinstance(saved_revision, int):
            raise PersistenceError("Workflow checkpoint has an invalid revision")
        return saved_revision

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection[tuple[object, ...]]]:
        """Bound database waits and suppress connection details in application errors."""
        try:
            with psycopg.connect(
                self._dsn,
                connect_timeout=5,
                options="-c statement_timeout=5000 -c lock_timeout=4000",
            ) as conn:
                yield conn
        except psycopg.Error as error:
            status = f" ({error.sqlstate})" if error.sqlstate else ""
            raise PersistenceError(
                f"PostgreSQL checkpoint operation failed{status}"
            ) from None
