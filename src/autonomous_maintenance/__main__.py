"""Expose local schedule administration, one scheduler tick, and saved reports."""

import argparse
import asyncio
import os
from datetime import datetime
from pathlib import Path
from uuid import UUID

from autonomous_maintenance.domain import Repository
from autonomous_maintenance.postgres import PostgresWorkflowStore
from autonomous_maintenance.reporting import render_report
from autonomous_maintenance.scheduling import (
    MaintenanceSchedule,
    Scenario,
    run_due,
    utc_now,
)
from autonomous_maintenance.workflow import WorkflowError


def _parser() -> argparse.ArgumentParser:
    """Define the supported local commands and their arguments."""
    parser = argparse.ArgumentParser(prog="python -m autonomous_maintenance")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="Apply PostgreSQL migrations")
    add = commands.add_parser(
        "schedule-add", help="Register a recurring simulated workflow"
    )
    add.add_argument("name")
    add.add_argument("repository", type=Path)
    add.add_argument("--objective", required=True)
    add.add_argument("--interval-seconds", type=int, required=True)
    add.add_argument(
        "--first-due", type=datetime.fromisoformat, help="ISO timestamp with timezone"
    )
    add.add_argument("--scenario", type=Path, help="Optional JSON mock scenario")
    commands.add_parser("schedule-list", help="List registered schedules")
    for action in ("schedule-enable", "schedule-disable"):
        commands.add_parser(action).add_argument("schedule_id", type=UUID)
    due = commands.add_parser("run-due", help="Run one bounded scheduler tick")
    due.add_argument("--limit", type=int, default=10)
    report = commands.add_parser("report", help="Render a saved workflow as Markdown")
    report.add_argument("run_id", type=UUID)
    return parser


def main(argv: list[str] | None = None) -> None:
    """Run one command using database settings from the environment."""
    parser = _parser()
    args = parser.parse_args(argv)
    dsn = os.getenv("AUTOMAINTAINER_DSN")
    if not dsn:
        parser.error("Set AUTOMAINTAINER_DSN to the PostgreSQL connection string")
    store = PostgresWorkflowStore(dsn)

    try:
        match args.command:
            case "migrate":
                store.migrate()
            case "schedule-add":
                scenario = (
                    Scenario.model_validate_json(args.scenario.read_bytes())
                    if args.scenario
                    else Scenario()
                )
                schedule = MaintenanceSchedule(
                    name=args.name,
                    repository=Repository(local_path=args.repository.resolve()),
                    objective=args.objective,
                    interval_seconds=args.interval_seconds,
                    next_due_at=args.first_due or utc_now(),
                    scenario=scenario,
                )
                store.add_schedule(schedule)
                print(schedule.id)
            case "schedule-list":
                for schedule in store.list_schedules():
                    state = "enabled" if schedule.enabled else "disabled"
                    print(
                        f"{schedule.id}  {state}  {schedule.next_due_at.isoformat()}  {schedule.name}"
                    )
            case "schedule-enable" | "schedule-disable":
                store.enable_schedule(
                    args.schedule_id, args.command == "schedule-enable"
                )
            case "run-due":
                for outcome in asyncio.run(run_due(store, limit=args.limit)):
                    print(f"{outcome.occurrence.run_id}  {outcome.state.value}")
            case "report":
                snapshot, _ = store.load(args.run_id)
                print(render_report(snapshot), end="")
    except (ValueError, OSError, WorkflowError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
