BEGIN;

TRUNCATE
    ops.change_audit_log,
    ops.approval_requests,
    ops.incidents,
    ops.logs,
    ops.metrics,
    ops.deployments,
    ops.service_configs,
    mem.incident_memory
RESTART IDENTITY CASCADE;

INSERT INTO ops.service_configs (service, tier, pool_size, rate_limit_rps, replicas, mem_limit_mb, freeze_window, rev)
VALUES
    ('order-api',      'tier1', 50,  1000, 4, 1024, FALSE, 1),
    ('payment-svc',    'tier0', 60,  800,  6, 2048, TRUE,  1),
    ('auth-gateway',   'tier0', 100, 2000, 6, 1024, FALSE, 1),
    ('inventory-svc',  'tier1', 40,  1200, 3, 1024, FALSE, 1),
    ('billing-worker', 'tier2', 30,  500,  2, 1024, FALSE, 1);

INSERT INTO ops.deployments (service, version, image, status, is_current, replicas, deployed_at, notes)
VALUES
    ('order-api',      'v2.4.1', 'registry.internal/order-api:v2.4.1',      'healthy',  FALSE, 4, NOW() - INTERVAL '2 days',  'Previous stable release'),
    ('order-api',      'v2.4.2', 'registry.internal/order-api:v2.4.2',      'degraded', TRUE,  4, NOW() - INTERVAL '18 mins', 'Introduced aggressive retry without backoff'),
    ('payment-svc',    'v1.9.0', 'registry.internal/payment-svc:v1.9.0',    'healthy',  TRUE,  6, NOW() - INTERVAL '5 days',  'Stable core payment release'),
    ('auth-gateway',   'v3.1.0', 'registry.internal/auth-gateway:v3.1.0',   'healthy',  TRUE,  6, NOW() - INTERVAL '3 days',  'Stable gateway release'),
    ('inventory-svc',  'v1.4.0', 'registry.internal/inventory-svc:v1.4.0',  'healthy',  TRUE,  3, NOW() - INTERVAL '4 days',  'Stable inventory release'),
    ('billing-worker', 'v2.0.3', 'registry.internal/billing-worker:v2.0.3', 'healthy',  TRUE,  2, NOW() - INTERVAL '1 day',   'Stable billing worker');

INSERT INTO ops.metrics (service, ts, metric_name, value, labels)
VALUES
    ('order-api', NOW() - INTERVAL '10 mins', 'http_5xx_rate',      0.002, '{"env":"prod"}'::jsonb),
    ('order-api', NOW() - INTERVAL '2 mins',  'http_5xx_rate',      0.185, '{"env":"prod"}'::jsonb),
    ('order-api', NOW() - INTERVAL '2 mins',  'p99_latency_ms',     1420,  '{"env":"prod"}'::jsonb),
    ('order-api', NOW() - INTERVAL '2 mins',  'db_pool_utilization', 0.96, '{"env":"prod"}'::jsonb),
    ('payment-svc', NOW() - INTERVAL '2 mins', 'http_5xx_rate',     0.001, '{"env":"prod"}'::jsonb),
    ('auth-gateway', NOW() - INTERVAL '2 mins', 'rps',              1950,  '{"env":"prod"}'::jsonb),
    ('inventory-svc', NOW() - INTERVAL '2 mins', 'cpu_utilization', 0.42,  '{"env":"prod"}'::jsonb),
    ('billing-worker', NOW() - INTERVAL '2 mins', 'queue_lag',      120,   '{"env":"prod"}'::jsonb);

INSERT INTO ops.logs (service, ts, level, message, trace_ref)
VALUES
    ('order-api', NOW() - INTERVAL '3 mins', 'ERROR', 'psycopg.pool.PoolTimeout: connection pool exhausted (50/50 active) after v2.4.2 deploy', 'tr-order-001'),
    ('order-api', NOW() - INTERVAL '2 mins', 'ERROR', 'HTTP 502 upstream timeout calling pg-primary on /api/orders/checkout', 'tr-order-002'),
    ('payment-svc', NOW() - INTERVAL '5 mins', 'INFO', 'healthcheck ok active_workers=6', 'tr-pay-001'),
    ('auth-gateway', NOW() - INTERVAL '4 mins', 'INFO', 'rate limiter active limit_rps=2000', 'tr-auth-001'),
    ('inventory-svc', NOW() - INTERVAL '4 mins', 'INFO', 'cache hit_ratio=0.97', 'tr-inv-001'),
    ('billing-worker', NOW() - INTERVAL '4 mins', 'INFO', 'batch processed count=240', 'tr-bill-001');

INSERT INTO mem.incident_memory (service, symptom_sig, root_cause_code, resolution, preference_note, status)
VALUES
    (
        'auth-gateway',
        'tenant_burst_429_5xx',
        'TENANT_TRAFFIC_BURST',
        'apply_rate_limit to 600 rps for abusive tenant instead of scaling pods blindly',
        'On-call prefers tenant rate limiting first for burst traffic on auth-gateway',
        'active'
    );

COMMIT;
