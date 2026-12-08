-- Initial schema (H-03).
--
-- Each table stores the full model as JSON in `data`, plus copies of the fields used for
-- keys, constraints, filtering and ordering. The repository writes both from the same model,
-- so they can't disagree. Timestamp columns use a fixed-width UTC format so they sort
-- chronologically as text: YYYY-MM-DDTHH:MM:SS.ffffffZ.

CREATE TABLE agents (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL,
    data        TEXT NOT NULL
) STRICT;

CREATE TABLE runs (
    id          TEXT PRIMARY KEY,
    agent_id    TEXT NOT NULL REFERENCES agents(id),
    state       TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    data        TEXT NOT NULL
) STRICT;
CREATE INDEX runs_by_agent ON runs(agent_id, created_at);
CREATE INDEX runs_by_state ON runs(state, created_at);

CREATE TABLE budgets (
    run_id      TEXT PRIMARY KEY REFERENCES runs(id),
    data        TEXT NOT NULL
) STRICT;

CREATE TABLE action_definitions (
    name        TEXT NOT NULL,
    version     INTEGER NOT NULL,
    data        TEXT NOT NULL,
    PRIMARY KEY (name, version)
) STRICT;

CREATE TABLE action_executions (
    id              TEXT PRIMARY KEY,
    run_id          TEXT NOT NULL REFERENCES runs(id),
    action_name     TEXT NOT NULL,
    state           TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    data            TEXT NOT NULL,
    UNIQUE (action_name, idempotency_key)
) STRICT;
CREATE INDEX action_executions_by_run ON action_executions(run_id, created_at);
CREATE INDEX action_executions_by_state ON action_executions(state, created_at);

-- Plain arguments (ADR-05). Readable only through approver paths.
CREATE TABLE sensitive_arguments (
    action_execution_id TEXT PRIMARY KEY REFERENCES action_executions(id),
    created_at          TEXT NOT NULL,
    data                TEXT NOT NULL
) STRICT;

CREATE TABLE policies (
    name        TEXT NOT NULL,
    version     INTEGER NOT NULL,
    data        TEXT NOT NULL,
    PRIMARY KEY (name, version)
) STRICT;

CREATE TABLE policy_decisions (
    id                  TEXT PRIMARY KEY,
    action_execution_id TEXT NOT NULL REFERENCES action_executions(id),
    decided_at          TEXT NOT NULL,
    data                TEXT NOT NULL
) STRICT;
CREATE INDEX policy_decisions_by_execution ON policy_decisions(action_execution_id);

CREATE TABLE approvals (
    id                  TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL REFERENCES runs(id),
    action_execution_id TEXT NOT NULL REFERENCES action_executions(id),
    status              TEXT NOT NULL,
    expires_at          TEXT NOT NULL,
    data                TEXT NOT NULL
) STRICT;
CREATE INDEX approvals_by_status ON approvals(status, expires_at);
CREATE INDEX approvals_by_run ON approvals(run_id);

CREATE TABLE commands (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL REFERENCES runs(id),
    type        TEXT NOT NULL,
    status      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    data        TEXT NOT NULL
) STRICT;
CREATE INDEX commands_by_run_status ON commands(run_id, status, created_at);

CREATE TABLE events (
    event_id            TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL REFERENCES runs(id),
    seq                 INTEGER NOT NULL,
    type                TEXT NOT NULL,
    action_execution_id TEXT,
    timestamp           TEXT NOT NULL,
    data                TEXT NOT NULL,
    UNIQUE (run_id, seq)
) STRICT;
CREATE INDEX events_by_type ON events(type, timestamp);
CREATE INDEX events_by_execution ON events(action_execution_id);

CREATE TABLE verifications (
    id                  TEXT PRIMARY KEY,
    action_execution_id TEXT NOT NULL REFERENCES action_executions(id),
    checked_at          TEXT NOT NULL,
    data                TEXT NOT NULL
) STRICT;
CREATE INDEX verifications_by_execution ON verifications(action_execution_id, checked_at);
