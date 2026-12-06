-- Keep repository and task identities relational. Checkpoint the whole run atomically.
CREATE TABLE maintenance_repositories (
    id uuid PRIMARY KEY,
    data jsonb NOT NULL
);

CREATE TABLE maintenance_tasks (
    id uuid PRIMARY KEY,
    repository_id uuid NOT NULL REFERENCES maintenance_repositories(id),
    data jsonb NOT NULL
);

CREATE TABLE maintenance_runs (
    id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES maintenance_tasks(id),
    revision bigint NOT NULL CHECK (revision >= 0),
    snapshot jsonb NOT NULL
);
