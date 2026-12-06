"""Store workflow checkpoints in PostgreSQL with optimistic concurrency."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from importlib.resources import files
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from autonomous_maintenance.domain import Record, Task, WorkflowRun
from autonomous_maintenance.scheduling import (
    BatchSize,
    MaintenanceSchedule,
    Occurrence,
    following_due_time,
)
from autonomous_maintenance.workflow import (
    CheckpointConflict,
    PersistenceError,
    RecordNotFound,
    Workflow,
    WorkflowSnapshot,
)


class RunSummary(Record):
    """Describe a run without loading its execution history."""

    run: WorkflowRun
    objective: str
    active: bool
    worktree: bool
    live: bool = False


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
            self._insert_workflow(conn, snapshot)
        return 0

    @staticmethod
    def _insert_workflow(
        conn: psycopg.Connection[tuple[object, ...]], snapshot: WorkflowSnapshot
    ) -> None:
        """Insert a pending workflow using the caller's transaction."""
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

    def load(self, run_id: UUID) -> tuple[WorkflowSnapshot, int]:
        """Read a validated checkpoint and its compare-and-swap revision."""
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT snapshot, revision FROM maintenance_runs WHERE id = %s",
                (run_id,),
            ).fetchone()
        if row is None:
            raise RecordNotFound("Workflow run does not exist")
        snapshot, revision = row
        if not isinstance(revision, int):
            raise PersistenceError("Workflow checkpoint has an invalid revision")
        return WorkflowSnapshot.model_validate_json(json.dumps(snapshot)), revision

    def list_runs(self, *, limit: int, offset: int = 0) -> tuple[RunSummary, ...]:
        """Read a recent page without transferring diffs or log payloads."""
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT jsonb_build_object("
                "'run', snapshot->'run', 'objective', snapshot->'task'->'objective', "
                "'active', snapshot->'active', 'worktree', snapshot->'worktree' IS DISTINCT FROM 'null'::jsonb, "
                "'live', COALESCE(snapshot->'live', 'false'::jsonb)) "
                "FROM maintenance_runs "
                "ORDER BY (snapshot->'run'->>'created_at')::timestamptz DESC, id DESC "
                "LIMIT %s OFFSET %s",
                (limit, offset),
            ).fetchall()
        return tuple(RunSummary.model_validate(row[0]) for row in rows)

    def save(self, snapshot: WorkflowSnapshot, revision: int) -> int:
        """Save exactly one revision, rejecting stale decisions and stage claims."""
        with self._transaction() as conn:
            row = conn.execute(
                "UPDATE maintenance_runs SET snapshot = %s, revision = revision + 1 "
                "WHERE id = %s AND revision = %s RETURNING revision",
                (Jsonb(snapshot.model_dump(mode="json")), snapshot.run.id, revision),
            ).fetchone()
            if row is None:
                raise CheckpointConflict(
                    "Workflow checkpoint changed; reload before proceeding"
                )
        saved_revision = row[0]
        if not isinstance(saved_revision, int):
            raise PersistenceError("Workflow checkpoint has an invalid revision")
        return saved_revision

    def add_schedule(self, schedule: MaintenanceSchedule) -> None:
        """Save the schedule configuration and its initial due time."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO maintenance_schedules (id, configuration, next_due_at, enabled) "
                "VALUES (%s, %s, %s, %s)",
                (
                    schedule.id,
                    Jsonb(
                        schedule.model_dump(
                            mode="json", exclude={"next_due_at", "enabled"}
                        )
                    ),
                    schedule.next_due_at,
                    schedule.enabled,
                ),
            )

    def list_schedules(self) -> tuple[MaintenanceSchedule, ...]:
        """Return schedule configurations ordered by next due time."""
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT configuration, next_due_at, enabled FROM maintenance_schedules "
                "ORDER BY next_due_at, id"
            ).fetchall()
        return tuple(self._schedule(row) for row in rows)

    def load_schedule(self, schedule_id: UUID) -> MaintenanceSchedule:
        """Load the configuration needed to run one scheduled occurrence."""
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT configuration, next_due_at, enabled FROM maintenance_schedules WHERE id = %s",
                (schedule_id,),
            ).fetchone()
        if row is None:
            raise RecordNotFound("Maintenance schedule does not exist")
        return self._schedule(row)

    def enable_schedule(self, schedule_id: UUID, enabled: bool) -> None:
        """Enable or disable future claims for a schedule."""
        with self._transaction() as conn:
            cursor = conn.execute(
                "UPDATE maintenance_schedules SET enabled = %s WHERE id = %s",
                (enabled, schedule_id),
            )
            if cursor.rowcount != 1:
                raise RecordNotFound("Maintenance schedule does not exist")

    @staticmethod
    def _schedule(row: tuple[object, ...]) -> MaintenanceSchedule:
        """Combine the fixed schedule configuration with its mutable due cursor."""
        configuration, next_due_at, enabled = row
        if not isinstance(configuration, dict) or not isinstance(next_due_at, datetime):
            raise PersistenceError("Schedule configuration is invalid")
        return MaintenanceSchedule.model_validate_json(
            json.dumps(
                {
                    **configuration,
                    "next_due_at": next_due_at.isoformat(),
                    "enabled": enabled,
                }
            )
        )

    def claim_due(self, now: datetime, limit: BatchSize) -> tuple[Occurrence, ...]:
        """Claim unlocked schedules and atomically create their pending runs."""
        occurrences: list[Occurrence] = []
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT configuration, next_due_at, enabled FROM maintenance_schedules "
                "WHERE enabled AND next_due_at <= %s ORDER BY next_due_at, id "
                "LIMIT %s FOR UPDATE SKIP LOCKED",
                (now, limit),
            ).fetchall()
            for row in rows:
                schedule = self._schedule(row)
                task = Task(
                    repository_id=schedule.repository.id,
                    objective=schedule.objective,
                    created_at=now,
                )
                workflow = Workflow(
                    schedule.repository,
                    task,
                    schedule.scenario.providers(),
                    schedule.scenario.simulation,
                )
                occurrence = Occurrence(
                    schedule.id, schedule.next_due_at, workflow.run.id
                )
                # Record the run, occurrence, and advanced cursor together or roll them all back.
                self._insert_workflow(conn, workflow.snapshot())
                conn.execute(
                    "INSERT INTO maintenance_occurrences (schedule_id, due_at, run_id) VALUES (%s, %s, %s)",
                    (occurrence.schedule_id, occurrence.due_at, occurrence.run_id),
                )
                conn.execute(
                    "UPDATE maintenance_schedules SET next_due_at = %s WHERE id = %s",
                    (
                        following_due_time(
                            schedule.next_due_at, now, schedule.interval_seconds
                        ),
                        schedule.id,
                    ),
                )
                occurrences.append(occurrence)
        return tuple(occurrences)

    def pending_occurrences(self, limit: BatchSize) -> tuple[Occurrence, ...]:
        """Find scheduled runs awaiting a worker claim, including after a restart."""
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT occurrence.schedule_id, occurrence.due_at, occurrence.run_id "
                "FROM maintenance_occurrences AS occurrence "
                "JOIN maintenance_runs AS run ON run.id = occurrence.run_id "
                "WHERE run.snapshot->'run'->>'state' = 'pending' "
                "AND run.snapshot->'active' = 'false'::jsonb "
                "ORDER BY occurrence.due_at, occurrence.run_id LIMIT %s",
                (limit,),
            ).fetchall()
        return tuple(self._occurrence(row) for row in rows)

    @staticmethod
    def _occurrence(row: tuple[object, ...]) -> Occurrence:
        """Convert typed PostgreSQL values to an occurrence record."""
        schedule_id, due_at, run_id = row
        if (
            not isinstance(schedule_id, UUID)
            or not isinstance(due_at, datetime)
            or not isinstance(run_id, UUID)
        ):
            raise PersistenceError("Scheduled occurrence is invalid")
        return Occurrence(schedule_id, due_at, run_id)

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection[tuple[object, ...]]]:
        """Bound database waits and suppress connection details in application errors."""
        try:
            with psycopg.connect(self._dsn, connect_timeout=5) as conn:
                conn.execute("SET LOCAL statement_timeout = '5s'")
                conn.execute("SET LOCAL lock_timeout = '4s'")
                yield conn
        except psycopg.Error as error:
            status = f" ({error.sqlstate})" if error.sqlstate else ""
            raise PersistenceError(
                f"PostgreSQL checkpoint operation failed{status}"
            ) from None
