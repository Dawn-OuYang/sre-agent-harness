CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE SCHEMA IF NOT EXISTS ops;
CREATE SCHEMA IF NOT EXISTS lg;
CREATE SCHEMA IF NOT EXISTS obs;
CREATE SCHEMA IF NOT EXISTS mem;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sre_mcp_rw') THEN
        CREATE ROLE sre_mcp_rw LOGIN PASSWORD 'sre_mcp_dev';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'sre_agent_rw') THEN
        CREATE ROLE sre_agent_rw LOGIN PASSWORD 'sre_agent_dev';
    END IF;
END
$$;

CREATE TABLE IF NOT EXISTS ops.deployments (
    id SERIAL PRIMARY KEY,
    service TEXT NOT NULL,
    version TEXT NOT NULL,
    image TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('healthy', 'degraded', 'failed', 'rolled_back')),
    is_current BOOLEAN NOT NULL DEFAULT FALSE,
    replicas INT NOT NULL CHECK (replicas >= 0),
    deployed_at TIMESTAMPTZ NOT NULL,
    notes TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_deployments_current
    ON ops.deployments (service)
    WHERE is_current = TRUE;

CREATE TABLE IF NOT EXISTS ops.service_configs (
    service TEXT PRIMARY KEY,
    tier TEXT NOT NULL CHECK (tier IN ('tier0', 'tier1', 'tier2')),
    pool_size INT NOT NULL CHECK (pool_size > 0),
    rate_limit_rps INT NOT NULL CHECK (rate_limit_rps > 0),
    replicas INT NOT NULL CHECK (replicas >= 1),
    mem_limit_mb INT NOT NULL CHECK (mem_limit_mb >= 128),
    freeze_window BOOLEAN NOT NULL DEFAULT FALSE,
    rev INT NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ops.metrics (
    id BIGSERIAL PRIMARY KEY,
    service TEXT NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    metric_name TEXT NOT NULL,
    value DOUBLE PRECISION NOT NULL,
    labels JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_ops_metrics_lookup
    ON ops.metrics (service, ts DESC, metric_name);

CREATE TABLE IF NOT EXISTS ops.logs (
    id BIGSERIAL PRIMARY KEY,
    service TEXT NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    level TEXT NOT NULL CHECK (level IN ('DEBUG', 'INFO', 'WARN', 'ERROR', 'FATAL')),
    message TEXT NOT NULL,
    trace_ref TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_ops_logs_lookup
    ON ops.logs (service, level, ts DESC);

CREATE TABLE IF NOT EXISTS ops.incidents (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    thread_id TEXT NOT NULL,
    incident_ref TEXT NOT NULL,
    service TEXT NOT NULL,
    root_cause_code TEXT NOT NULL,
    summary TEXT NOT NULL,
    evidence_ids TEXT[] NOT NULL,
    recommended_action TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ops.approval_requests (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    thread_id TEXT NOT NULL,
    service TEXT NOT NULL,
    action TEXT NOT NULL,
    args JSONB NOT NULL,
    args_hash TEXT NOT NULL,
    risk TEXT NOT NULL CHECK (risk IN ('read', 'write', 'irreversible')),
    policy_decision JSONB NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected', 'consumed', 'expired')) DEFAULT 'pending',
    decided_by TEXT,
    decision_note TEXT NOT NULL DEFAULT '',
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    decided_at TIMESTAMPTZ,
    UNIQUE (thread_id, args_hash)
);

CREATE TABLE IF NOT EXISTS ops.change_audit_log (
    id BIGSERIAL PRIMARY KEY,
    thread_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    approval_id UUID REFERENCES ops.approval_requests(id),
    service TEXT NOT NULL,
    action TEXT NOT NULL,
    before_state JSONB NOT NULL,
    after_state JSONB,
    status TEXT NOT NULL CHECK (status IN ('started', 'applied', 'denied', 'failed')),
    attempt INT NOT NULL DEFAULT 1,
    error_code TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS obs.traces (
    id BIGSERIAL PRIMARY KEY,
    trace_id TEXT NOT NULL,
    span_id TEXT NOT NULL UNIQUE,
    parent_span_id TEXT,
    thread_id TEXT NOT NULL,
    run_id TEXT,
    step_idx INT NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'INTERNAL',
    start_time TIMESTAMPTZ NOT NULL,
    end_time TIMESTAMPTZ NOT NULL,
    latency_ms DOUBLE PRECISION NOT NULL,
    status_code TEXT NOT NULL CHECK (status_code IN ('OK', 'ERROR', 'UNSET')) DEFAULT 'OK',
    attributes JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_obs_traces_thread
    ON obs.traces (thread_id, step_idx);

CREATE INDEX IF NOT EXISTS idx_obs_traces_run
    ON obs.traces (run_id);

CREATE TABLE IF NOT EXISTS obs.thread_bindings (
    thread_id TEXT PRIMARY KEY,
    alert_service TEXT NOT NULL,
    incident_ref TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS obs.cost_ledger (
    id BIGSERIAL PRIMARY KEY,
    run_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INT NOT NULL DEFAULT 0,
    output_tokens INT NOT NULL DEFAULT 0,
    cost_cny NUMERIC(12, 6) NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_obs_cost_ledger_run
    ON obs.cost_ledger (run_id);

CREATE TABLE IF NOT EXISTS mem.incident_memory (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    service TEXT NOT NULL,
    symptom_sig TEXT NOT NULL,
    root_cause_code TEXT NOT NULL,
    resolution TEXT NOT NULL,
    preference_note TEXT NOT NULL DEFAULT '',
    source_incident_id UUID,
    status TEXT NOT NULL CHECK (status IN ('active', 'superseded')) DEFAULT 'active',
    superseded_by UUID REFERENCES mem.incident_memory(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_incident_memory_active
    ON mem.incident_memory (service, symptom_sig)
    WHERE status = 'active';

REVOKE ALL ON SCHEMA ops, lg, obs, mem FROM PUBLIC;
REVOKE ALL ON ALL TABLES IN SCHEMA ops, obs, mem FROM PUBLIC;

GRANT USAGE ON SCHEMA ops, obs TO sre_mcp_rw;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ops TO sre_mcp_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ops TO sre_mcp_rw;
GRANT SELECT ON obs.traces, obs.thread_bindings TO sre_mcp_rw;

GRANT USAGE, CREATE ON SCHEMA lg TO sre_agent_rw;
GRANT USAGE ON SCHEMA ops, obs, mem TO sre_agent_rw;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA lg, obs, mem TO sre_agent_rw;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA lg, obs, mem TO sre_agent_rw;
GRANT SELECT ON ALL TABLES IN SCHEMA ops TO sre_agent_rw;
GRANT INSERT, UPDATE ON ops.approval_requests TO sre_agent_rw;
REVOKE UPDATE, DELETE ON obs.thread_bindings FROM sre_agent_rw;

ALTER DEFAULT PRIVILEGES IN SCHEMA lg GRANT ALL ON TABLES TO sre_agent_rw;
ALTER DEFAULT PRIVILEGES IN SCHEMA lg GRANT ALL ON SEQUENCES TO sre_agent_rw;

ALTER ROLE sre_agent_rw SET search_path = lg, obs, mem, ops, public;
ALTER ROLE sre_mcp_rw SET search_path = ops, obs, public;
