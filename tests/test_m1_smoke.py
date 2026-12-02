from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
import yaml

from sre_agent_harness.config import load_settings
from sre_agent_harness.db import assert_safe_reset_dsn, migrate_pg, open_conn


def test_settings_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("POLICY_BACKEND", "SRE_LIVE_MAX_COST_CNY", "SRE_LLM_MODEL", "SRE_LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    cfg = load_settings()
    assert cfg.policy_backend == "inline"
    assert cfg.sre_live_max_cost_cny == 30.0
    assert cfg.sre_llm_model == "deepseek-chat"
    assert cfg.sre_llm_base_url == "https://api.deepseek.com/v1"


def test_project_env_can_select_current_model(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SRE_LLM_MODEL", raising=False)
    (tmp_path / ".env").write_text("SRE_LLM_MODEL=deepseek-flash\n", encoding="utf-8")
    assert load_settings().sre_llm_model == "deepseek-flash"


def test_runbooks_count_and_non_empty():
    files = sorted(Path("data/runbooks").glob("*.md"))
    assert len(files) == 15
    for f in files:
        content = f.read_text(encoding="utf-8").strip()
        assert content.startswith("# ")
        assert len(content) >= 200


def test_policy_yaml_contract():
    data = yaml.safe_load(Path("policies/change_guard.yaml").read_text(encoding="utf-8"))
    assert set(data["allowed_actions"]) == {
        "rollback_release",
        "apply_rate_limit",
        "scale_replicas",
    }
    assert {"disable_auth", "drop_table", "truncate_db", "delete_service"}.issubset(
        set(data["forbidden_actions"])
    )
    assert data["evidence_requirements"]["min_trusted_evidence_count"] >= 1
    assert data["scale_replicas"]["max_scale_up_factor"] == 2.0
    assert data["apply_rate_limit"]["min_ratio_of_baseline"] == 0.2


def test_pg_schemas_tables_and_seed():
    cfg = load_settings()
    expected = {
        ("ops", "deployments"),
        ("ops", "service_configs"),
        ("ops", "metrics"),
        ("ops", "logs"),
        ("ops", "incidents"),
        ("ops", "approval_requests"),
        ("ops", "change_audit_log"),
        ("obs", "traces"),
        ("obs", "thread_bindings"),
        ("obs", "cost_ledger"),
        ("mem", "incident_memory"),
    }
    with open_conn(cfg.pg_admin_dsn) as conn:
        schemas = {
            r["schema_name"]
            for r in conn.execute(
                "SELECT schema_name FROM information_schema.schemata"
            ).fetchall()
        }
        assert {"ops", "lg", "obs", "mem"}.issubset(schemas)

        tables = {
            (r["table_schema"], r["table_name"])
            for r in conn.execute(
                "SELECT table_schema, table_name FROM information_schema.tables "
                "WHERE table_schema IN ('ops', 'obs', 'mem')"
            ).fetchall()
        }
        assert expected.issubset(tables)

        svc_count = conn.execute("SELECT COUNT(*) AS c FROM ops.service_configs").fetchone()["c"]
        assert svc_count == 5


def test_safe_reset_dsn_guard():
    with pytest.raises(RuntimeError):
        assert_safe_reset_dsn("postgresql://sre_admin:sre_admin_dev@127.0.0.1:54329/sre_harness")
    assert assert_safe_reset_dsn("postgresql://u:p@localhost:5432/ci_test") == "ci_test"
    with pytest.raises(RuntimeError):
        assert_safe_reset_dsn("postgresql://u:p@prod-db.internal:5432/sre_harness")
    with pytest.raises(RuntimeError):
        assert_safe_reset_dsn("postgresql://u:p@127.0.0.1:5432/production")
    with pytest.raises(RuntimeError):
        assert_safe_reset_dsn("postgresql://u:p@prod-db.internal:5432/ci_test")
    with pytest.raises(RuntimeError):
        assert_safe_reset_dsn("postgresql://u:p@localhost/ci_test?dbname=sre_harness")


def test_migrations_preserve_binding_and_privileges():
    dsn = load_settings().pg_test_admin_dsn
    assert_safe_reset_dsn(dsn)
    tid = f"test-migrate-{uuid4().hex}"
    with open_conn(dsn, autocommit=True) as conn:
        before = conn.execute(
            "INSERT INTO obs.thread_bindings (thread_id, alert_service, incident_ref) "
            "VALUES (%s, 'order-api', 'INC-UPGRADE') RETURNING *", (tid,),
        ).fetchone()
        try:
            for _ in range(2):
                migrate_pg(dsn)
            after = conn.execute(
                "SELECT * FROM obs.thread_bindings WHERE thread_id = %s", (tid,),
            ).fetchone()
            assert after == before
            for role, allowed in (
                ("sre_agent_rw", {"SELECT", "INSERT"}), ("sre_mcp_rw", {"SELECT"}),
            ):
                rows = conn.execute(
                    "SELECT privilege FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE',"
                    "'TRUNCATE','REFERENCES','TRIGGER']) AS p(privilege) "
                    "WHERE has_table_privilege(%s, 'obs.thread_bindings', privilege)",
                    (role,),
                ).fetchall()
                assert {row["privilege"] for row in rows} == allowed
        finally:
            conn.execute("DELETE FROM obs.thread_bindings WHERE thread_id = %s", (tid,))


def test_agent_role_least_privilege_guard():
    cfg = load_settings()
    tid = "smoke-bind-guard"
    with open_conn(cfg.pg_agent_dsn) as conn:
        rows = conn.execute("SELECT service, status FROM ops.deployments").fetchall()
        assert len(rows) >= 5

        try:
            conn.execute("UPDATE ops.deployments SET replicas = 99 WHERE service = 'order-api'")
            raise AssertionError("sre_agent_rw must not update ops.deployments")
        except psycopg.errors.InsufficientPrivilege:
            conn.rollback()

        try:
            conn.execute(
                "INSERT INTO ops.incidents "
                "(thread_id, incident_ref, service, root_cause_code, summary, evidence_ids, idempotency_key) "
                "VALUES ('t1', 'inc1', 'order-api', 'UNCLASSIFIED', 'x', ARRAY['ev:1'], 'k1')"
            )
            raise AssertionError("sre_agent_rw must not insert into ops.incidents")
        except psycopg.errors.InsufficientPrivilege:
            conn.rollback()

        conn.execute(
            "INSERT INTO obs.thread_bindings (thread_id, alert_service, incident_ref) "
            "VALUES (%s, 'order-api', 'INC-SMOKE') ON CONFLICT (thread_id) DO NOTHING",
            (tid,),
        )
        conn.commit()
        try:
            conn.execute(
                "UPDATE obs.thread_bindings SET alert_service = 'payment-svc' WHERE thread_id = %s",
                (tid,),
            )
            raise AssertionError("sre_agent_rw must not update obs.thread_bindings")
        except psycopg.errors.InsufficientPrivilege:
            conn.rollback()
        try:
            conn.execute("DELETE FROM obs.thread_bindings WHERE thread_id = %s", (tid,))
            raise AssertionError("sre_agent_rw must not delete obs.thread_bindings")
        except psycopg.errors.InsufficientPrivilege:
            conn.rollback()

    with open_conn(cfg.pg_admin_dsn, autocommit=True) as admin_conn:
        admin_conn.execute("DELETE FROM obs.thread_bindings WHERE thread_id = %s", (tid,))


def test_memory_partial_unique_and_supersede():
    cfg = load_settings()
    svc = "smoke-test-svc"
    sig = "smoke_oom_sig"
    with open_conn(cfg.pg_admin_dsn) as conn:
        try:
            first_id = conn.execute(
                "INSERT INTO mem.incident_memory (service, symptom_sig, root_cause_code, resolution, status) "
                "VALUES (%s, %s, 'BAD_RELEASE_OOM', 'rollback v1', 'active') RETURNING id",
                (svc, sig),
            ).fetchone()["id"]
            conn.commit()

            try:
                conn.execute(
                    "INSERT INTO mem.incident_memory (service, symptom_sig, root_cause_code, resolution, status) "
                    "VALUES (%s, %s, 'BAD_RELEASE_OOM', 'scale x2', 'active')",
                    (svc, sig),
                )
                raise AssertionError("duplicate active memory row must fail unique index")
            except psycopg.errors.UniqueViolation:
                conn.rollback()

            second_id = conn.execute(
                "INSERT INTO mem.incident_memory (service, symptom_sig, root_cause_code, resolution, status) "
                "VALUES (%s, %s, 'BAD_RELEASE_OOM', 'rollback v2', 'superseded') RETURNING id",
                (svc, sig),
            ).fetchone()["id"]
            conn.execute(
                "UPDATE mem.incident_memory SET status = 'superseded', superseded_by = %s WHERE id = %s",
                (second_id, first_id),
            )
            conn.execute(
                "UPDATE mem.incident_memory SET status = 'active' WHERE id = %s",
                (second_id,),
            )
            conn.commit()

            active_rows = conn.execute(
                "SELECT id, resolution FROM mem.incident_memory WHERE service = %s AND symptom_sig = %s AND status = 'active'",
                (svc, sig),
            ).fetchall()
            assert len(active_rows) == 1
            assert active_rows[0]["id"] == second_id
        finally:
            conn.execute("DELETE FROM mem.incident_memory WHERE service = %s", (svc,))
            conn.commit()


def test_live_rag_gate_contract():
    cfg = load_settings()
    with httpx.Client(base_url=cfg.rag_gate_url, timeout=30.0) as client:
        health = client.get("/api/v1/health")
        assert health.status_code == 200
        hdata = health.json()
        assert hdata["status"] == "ok"
        assert hdata["index_loaded"] is True
        assert hdata["chunk_count"] >= 50

        res = client.post(
            "/api/v1/search",
            json={
                "query": "order-api 连接池打满 排查步骤",
                "strategy": "hybrid_rerank",
                "top_k": 5,
            },
        )
        assert res.status_code == 200
        payload = res.json()
        assert payload["refused"] is False
        assert len(payload["hits"]) >= 1
        for hit in payload["hits"]:
            for key in ("doc_id", "chunk_id", "doc_title", "heading_path", "snippet", "score"):
                assert key in hit


def test_public_docs_and_static_ui_hygiene_guard():
    root = Path(__file__).resolve().parents[1]
    docs_html = (root / "docs" / "index.html").read_text(encoding="utf-8")
    for forbidden in ('id="code-analysis-info"', 'id="code-analysis-dialog"', "架构诊断"):
        assert forbidden not in docs_html, (
            f"Public showcase docs/index.html must not expose diagnosis entry {forbidden!r}; "
            "strip the Archify code-analysis button/dialog before publishing."
        )
    for forbidden_dir in ("diagnosis", "analysis", ".archify"):
        assert not (root / forbidden_dir).exists(), (
            f"Repository root must not contain diagnosis/scratch directory {forbidden_dir!r}."
        )
    assert not (root / "docs" / "repo.analysis.html").exists()

    css = (root / "src" / "sre_agent_harness" / "static" / "console.css").read_text(
        encoding="utf-8"
    )
    assert "lining-nums tabular-nums" in css, "Static console CSS must enforce lining-nums tabular-nums."
    assert "[hidden] { display: none !important; }" in css, "Static console CSS must preserve [hidden]."
    for oldstyle_font in ("Georgia", "Constantia", "Palatino", "Hoefler Text"):
        assert oldstyle_font not in css, f"Disallowed oldstyle-figure font found in console.css: {oldstyle_font}"
    assert "rotate(" not in css, "Decorative rotate() is disallowed in console.css."

    js = (root / "src" / "sre_agent_harness" / "static" / "console.js").read_text(encoding="utf-8")
    for unsafe_dom in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert unsafe_dom not in js, f"Unsafe DOM API {unsafe_dom!r} is disallowed in console.js."
