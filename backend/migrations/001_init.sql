-- AgentCanvas v1 schema. Applied by agentcanvas.store.migrate() under an advisory lock.
CREATE TABLE IF NOT EXISTS graph_snapshots (
    sha256      TEXT PRIMARY KEY,
    definition  JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Saving a workflow is an explicit action (v0 silently overwrote it on every run start).
CREATE TABLE IF NOT EXISTS workflows (
    name          TEXT PRIMARY KEY CHECK (name ~ '^[A-Za-z0-9][A-Za-z0-9 _.-]{0,79}$'),
    graph_sha256  TEXT NOT NULL REFERENCES graph_snapshots(sha256),
    repo_path     TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS runs (
    id                  UUID PRIMARY KEY,
    workflow_name       TEXT,
    graph_sha256        TEXT NOT NULL REFERENCES graph_snapshots(sha256),
    base_sha            TEXT,
    repo_path           TEXT,
    goal                TEXT NOT NULL DEFAULT '',
    source              TEXT NOT NULL CHECK (source IN ('ui', 'mcp')),
    status              TEXT NOT NULL CHECK (status IN (
                            'running', 'awaiting_approval', 'completed', 'failed',
                            'cancelled', 'interrupted', 'policy_blocked')),
    estimated_cost_usd  NUMERIC(12, 6) NOT NULL,
    max_cost_usd        NUMERIC(12, 6) NOT NULL,
    spent_cost_usd      NUMERIC(12, 6) NOT NULL DEFAULT 0 CHECK (spent_cost_usd >= 0),
    failure_reason      TEXT,
    started_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at        TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS runs_status_idx ON runs (status);

CREATE TABLE IF NOT EXISTS artifacts (
    sha256      TEXT PRIMARY KEY,
    content     TEXT NOT NULL,
    size_bytes  INT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS run_events (
    run_id      UUID NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    seq         BIGINT NOT NULL,
    payload     JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, seq)
);

-- Fenced, lease-based idempotency for anything that changes the outside world.
CREATE TABLE IF NOT EXISTS side_effects (
    idempotency_key   TEXT PRIMARY KEY,
    run_id            UUID NOT NULL REFERENCES runs(id),
    node_id           TEXT NOT NULL,
    effect_type       TEXT NOT NULL,
    request_hash      TEXT NOT NULL,
    external_id       TEXT,
    status            TEXT NOT NULL CHECK (status IN ('pending', 'succeeded', 'failed')),
    attempt           INT NOT NULL DEFAULT 1,
    lease_expires_at  TIMESTAMPTZ NOT NULL,
    last_error        TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at      TIMESTAMPTZ
);

-- One human decision per interrupt, ever (consume-once by primary key).
CREATE TABLE IF NOT EXISTS interrupt_decisions (
    run_id        UUID NOT NULL REFERENCES runs(id),
    interrupt_id  TEXT NOT NULL,
    node_id       TEXT NOT NULL,
    diff_sha256   TEXT NOT NULL,
    decision      JSONB NOT NULL,
    decided_by    TEXT NOT NULL,
    decided_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, interrupt_id)
);

CREATE TABLE IF NOT EXISTS audit_log (
    id          BIGSERIAL PRIMARY KEY,
    run_id      UUID,
    node_id     TEXT,
    actor       TEXT NOT NULL,
    action      TEXT NOT NULL,
    payload     JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Persisted so an emergency halt survives a restart (v0 kept it in memory).
CREATE TABLE IF NOT EXISTS system_flags (
    key         TEXT PRIMARY KEY,
    value       JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
