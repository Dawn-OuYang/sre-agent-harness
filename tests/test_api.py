import json
from uuid import uuid4

import httpx
import pytest
from psycopg import OperationalError

from sre_agent_harness.api import create_app
from sre_agent_harness.db import open_conn
from sre_agent_harness.llm import LLMResponse, LLMToolCall, ScriptedLLM


async def test_evaluation_exposes_only_aggregate_fields(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test") as client:
        url = "/api/v1/evaluations"
        assert (await client.get(url)).json() == {"status": "unavailable"}
        report = tmp_path / "reports" / "evaluation.json"
        report.parent.mkdir()
        report.write_text(json.dumps({"status": "offline", "raw_cases": ["secret"], "groups": [
            {"group": "G0", "total": 50, "raw_cases": ["secret"]}]}), encoding="utf-8")
        assert (await client.get(url)).json() == {"status": "offline", "groups": [{"group": "G0", "total": 50}]}
        report.write_text("broken json", encoding="utf-8")
        assert (await client.get(url)).status_code == 503


async def test_health_reports_unavailable_database(monkeypatch):
    def offline(*args, **kwargs):
        raise OperationalError("database offline")

    monkeypatch.setattr("sre_agent_harness.api.open_conn", offline)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test") as client:
        response = await client.get("/api/v1/health")
        assert response.status_code == 503 and response.json()["detail"]


async def test_configured_remote_mcp_target(monkeypatch):
    remote = "http://mcp-tools:8000/mcp"
    monkeypatch.setenv("MCP_TOOLS_URL", remote)
    targets = []

    class Probe:
        def __init__(self, cfg, config, llm, target):
            targets.append(target)

        async def get_state(self, thread_id):
            return {"thread_id": thread_id}

    monkeypatch.setattr("sre_agent_harness.api.AgentHarness", Probe)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://test") as client:
        assert (await client.get("/api/v1/runs/thread")).status_code == 200
    assert targets == [remote]


def alert():
    tid = "test-" + uuid4().hex
    return {"thread_id": tid, "run_id": tid + "-run", "incident_ref": tid, "service": "order-api",
            "symptom_sig": "release-5xx", "title": "5xx spike", "description": "Investigate errors"}


def planned_call(name, **args):
    return LLMToolCall(id=name, name=name, arguments={"service": "order-api", **args})


@pytest.mark.parametrize("decision,final_status", [
    ("approved", "consumed"), ("rejected", "rejected"), ("approved", "expired")
])
async def test_api_approval_roundtrip(clean_db, decision, final_status):
    llm = ScriptedLLM([
        LLMResponse(tool_calls=[planned_call("query_service_metrics"), planned_call("query_deployments_and_config")]),
        LLMResponse(tool_calls=[planned_call("execute_mitigation", action="rollback_release",
                                             params={"target_version": "v2.4.1"})]),
        LLMResponse(content="done"),
    ])
    app = create_app(settings=clean_db, llm=llm)
    data = alert()
    url = "/api/v1/runs/" + data["thread_id"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/v1/health")).json()["status"] == "ok"
        assert (await client.get(url)).status_code == 404
        assert (await client.get(url + "/traces")).status_code == 404
        assert (await client.post("/api/v1/runs", json={})).status_code == 422
        start = await client.post("/api/v1/runs", json=data)
        assert start.status_code == 200, start.text
        event, = start.json()["__interrupt__"]
        approval_id = event["value"]["approval_id"]
        repeated = await client.post("/api/v1/runs", json=data)
        assert repeated.json()["__interrupt__"] == [event]
        conflict = await client.post("/api/v1/runs", json={**data, "run_id": "other"})
        assert conflict.status_code == 409
        assert (await client.get(url)).json()["__interrupt__"] == [event]
        with open_conn(clean_db.pg_agent_dsn) as conn:
            stale = conn.execute(
                "INSERT INTO ops.approval_requests(thread_id,service,action,args,args_hash,risk,policy_decision,expires_at) "
                "SELECT thread_id,service,action,args,'stale',risk,policy_decision,expires_at FROM ops.approval_requests "
                "WHERE id=%s RETURNING id", (approval_id,)
            ).fetchone()
        pending = (await client.get("/api/v1/approvals")).json()["approvals"]
        assert all(p["id"] != str(stale["id"]) for p in pending)
        item, = [p for p in pending if p["approval_id"] == approval_id]
        assert item["thread_id"] == data["thread_id"]
        assert item["before_state"] == event["value"]["before_state"]
        assert item["args"] == event["value"]["params"]
        assert item["policy_decision"] == event["value"]["policy_decision"]
        if final_status == "expired":
            with open_conn(clean_db.pg_agent_dsn) as conn:
                conn.execute("UPDATE ops.approval_requests SET expires_at=clock_timestamp() WHERE id=%s", (approval_id,))
            assert all(p["id"] != approval_id for p in (await client.get("/api/v1/approvals")).json()["approvals"])
        path = f"/api/v1/approvals/{approval_id}/decision"
        body = {"decision": decision, "decided_by": "oncall", "note": "reviewed"}
        assert (await client.post(path, json={**body, "approval_id": str(uuid4())})).status_code == 422
        assert (await client.post(f"/api/v1/approvals/{uuid4()}/decision", json=body)).status_code == 404
        final = await client.post(path, json=body)
        assert final.status_code == 200, final.text
        assert final.json()["status"] == "completed"
        result = final.json()
        assert result.pop("approval_status") == final_status
        assert (await client.get(url)).json() == result
        assert (await client.post(path, json=body)).status_code == 409
        assert all(p["approval_id"] != approval_id for p in (await client.get("/api/v1/approvals")).json()["approvals"])
        spans = (await client.get(url + "/traces")).json()["traces"]
        assert any(s["name"] == "human.approval" and s["thread_id"] == data["thread_id"] for s in spans)
    with open_conn(clean_db.pg_agent_dsn) as conn:
        row = conn.execute("SELECT status,decided_by,decision_note FROM ops.approval_requests WHERE id=%s",
                           (approval_id,)).fetchone()
    if final_status == "expired":
        assert row == {"status": "expired", "decided_by": None, "decision_note": ""}
    else:
        assert row == {"status": final_status, "decided_by": "oncall", "decision_note": "reviewed"}

