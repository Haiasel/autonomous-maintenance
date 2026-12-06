"""Share an isolated PostgreSQL schema across the scheduler and dashboard tests."""

import os
from collections.abc import Iterator
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from autonomous_maintenance.postgres import PostgresWorkflowStore


@pytest.fixture
def database() -> Iterator[tuple[str, PostgresWorkflowStore]]:
    """Isolate competing scheduler tests from every other schedule and run."""
    dsn = os.getenv("AUTOMAINTAINER_TEST_DSN")
    if dsn is None:
        pytest.skip("Set AUTOMAINTAINER_TEST_DSN to run PostgreSQL integration tests")
    schema = f"scheduler_test_{uuid4().hex}"
    identifier = sql.Identifier(schema)
    with psycopg.connect(dsn) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(identifier))
    try:
        isolated_dsn = make_conninfo(dsn, options=f"-c search_path={schema}")
        store = PostgresWorkflowStore(isolated_dsn)
        store.migrate()
        yield isolated_dsn, store
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(identifier))
