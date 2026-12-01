from pathlib import Path

import pytest

from sre_agent_harness.config import load_settings
from sre_agent_harness.db import assert_safe_reset_dsn, open_conn, reset_seed_db


@pytest.fixture(autouse=True)
def test_connections(monkeypatch):
    cfg = load_settings()
    for role in ("admin", "mcp", "agent"):
        dsn = getattr(cfg, f"pg_test_{role}_dsn")
        if assert_safe_reset_dsn(dsn) != "sre_harness_test":
            raise RuntimeError("All tests require sre_harness_test")
        # Existing smoke tests load the normal Settings aliases inside the test process.
        monkeypatch.setenv(f"PG_{role.upper()}_DSN", dsn)


@pytest.fixture
def clean_db(test_connections):
    cfg = load_settings()

    def reset():
        reset_seed_db(cfg.pg_admin_dsn, Path("db/seed.sql"))
        with open_conn(cfg.pg_admin_dsn) as conn:
            conn.execute("DELETE FROM obs.traces WHERE thread_id LIKE 'test-%'")
            conn.execute("DELETE FROM obs.thread_bindings WHERE thread_id LIKE 'test-%'")
            conn.execute("DELETE FROM obs.cost_ledger WHERE thread_id LIKE 'test-%' OR run_id LIKE 'test-%'")

    reset()
    try:
        yield cfg
    finally:
        reset()
