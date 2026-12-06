-- Keep schedule configuration separate from the due cursor so claims can update it cheaply.
CREATE TABLE maintenance_schedules (
    id uuid PRIMARY KEY,
    configuration jsonb NOT NULL,
    next_due_at timestamptz NOT NULL,
    enabled boolean NOT NULL
);

CREATE INDEX maintenance_schedules_due_idx
    ON maintenance_schedules (next_due_at, id) WHERE enabled;

-- The occurrence and its pending workflow are committed in the same transaction.
CREATE TABLE maintenance_occurrences (
    schedule_id uuid NOT NULL REFERENCES maintenance_schedules(id),
    due_at timestamptz NOT NULL,
    run_id uuid NOT NULL UNIQUE REFERENCES maintenance_runs(id),
    PRIMARY KEY (schedule_id, due_at)
);
