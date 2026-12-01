import asyncio
import json
import os
import signal
import sys
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection, sql
from psycopg.conninfo import make_conninfo

from sre_agent_harness.db import open_conn
from sre_agent_harness.graph import (
    AgentHarness,
    AlertInput,
    HarnessConfig,
    verify_checkpointer_ready,
)
from sre_agent_harness.llm import LLMResponse, LLMToolCall, ScriptedLLM
from sre_agent_harness.mcp_tools import create_mcp_server
from sre_agent_harness.observability import make_deterministic_span_id


def alert():
    tid = "test-" + uuid4().hex
    return AlertInput(thread_id=tid, run_id=f"{tid}-run", incident_ref=f"{tid}-incident",
                      service="order-api", symptom_sig="release-5xx", title="5xx spike", description="Triage errors")


def call(id_, name, **args):
    return LLMToolCall(id=id_, name=name, arguments={"service": "order-api", **args})


def reply(*calls):
    return LLMResponse(tool_calls=list(calls), model="test-script", input_tokens=150, output_tokens=25)


def plan(messages, tools):
    results = {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
    if "metrics" not in results:
        return reply(call("metrics", "query_service_metrics"), call("deploy", "query_deployments_and_config"))
    mitigation = {"action": "rollback_release", "params": {"target_version": "v2.4.1"}}
    if "change" not in results:
        return reply(call("change", "execute_mitigation", **mitigation))
    if (results["change"].get("error") or {}).get("code") == "APPROVAL_REJECTED" and "repeat" not in results:
        return reply(call("repeat", "execute_mitigation", **mitigation))
    if "report" not in results:
        return reply(call("report", "create_incident_report", root_cause_code="BAD_RELEASE_5XX",
                          summary="Release correlated with a 5xx spike.", evidence_ids=[
                              results[k]["evidence_id"] for k in ("metrics", "deploy")]))
    return LLMResponse(content="done", model="test-script", input_tokens=15, output_tokens=3)


def harness(settings, responses=plan, group="G0", *, on_checkpoint_event=None, **overrides):
    config = HarnessConfig.for_group(group).model_copy(update=overrides)
    return AgentHarness(settings, config, ScriptedLLM(responses), create_mcp_server(settings),
                        on_checkpoint_event=on_checkpoint_event)


def rows(settings, sql, *params):
    with open_conn(settings.pg_admin_dsn) as conn:
        return conn.execute(sql, params).fetchall()


def effects(settings, tid):
    return {
        "version": rows(settings, "SELECT version FROM ops.deployments WHERE service='order-api' AND is_current"),
        "audit": rows(settings, "SELECT status FROM ops.change_audit_log WHERE thread_id=%s", tid),
        "approval": rows(settings, "SELECT status FROM ops.approval_requests WHERE thread_id=%s", tid),
        "report": rows(settings, "SELECT id::text,root_cause_code FROM ops.incidents WHERE thread_id=%s", tid),
        "memory": rows(settings, "SELECT source_incident_id::text FROM mem.incident_memory "
                       "WHERE service='order-api' AND status='active'"),
    }


def assert_approved(settings, tid, final):
    assert final["status"] == "completed" and final["final_root_cause_code"] == "BAD_RELEASE_5XX"
    assert final["final_incident_id"]
    assert effects(settings, tid) == {
        "version": [{"version": "v2.4.1"}], "audit": [{"status": "applied"}],
        "approval": [{"status": "consumed"}],
        "report": [{"id": final["final_incident_id"], "root_cause_code": "BAD_RELEASE_5XX"}],
        "memory": [{"source_incident_id": final["final_incident_id"]}],
    }


async def test_same_thread_concurrent_workers_call_provider_once(clean_db):
    a = alert()
    first = harness(clean_db)
    second = harness(clean_db)
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    class SlowProvider:
        async def complete(self, messages, tools):
            calls.append(1)
            entered.set()
            await release.wait()
            return LLMResponse(content="done", model="test", input_tokens=10, output_tokens=2)

    first.llm = second.llm = SlowProvider()
    running = asyncio.create_task(first.start_or_resume(a, thread_id=a.thread_id))
    await asyncio.wait_for(entered.wait(), 10)
    competing = asyncio.create_task(second.start_or_resume(a, thread_id=a.thread_id))
    try:
        await asyncio.sleep(0.15)
    finally:
        release.set()
    left, right = await asyncio.wait_for(asyncio.gather(running, competing), 15)
    assert left == right and left["status"] == "completed"
    assert len(calls) == 1
    assert len(rows(clean_db, "SELECT id FROM obs.cost_ledger WHERE thread_id=%s", a.thread_id)) == 1


async def test_postgres_checkpointer_probe(clean_db):
    ready = await verify_checkpointer_ready(clean_db.pg_agent_dsn)
    assert ready["ok"] and ready["schema"] == "lg"


@pytest.mark.parametrize("entrypoint", ["read", "start"])
async def test_concurrent_cold_checkpoint_setup(clean_db, monkeypatch, entrypoint):
    schema_name = f"test_checkpoint_{uuid4().hex}"
    schema = sql.Identifier(schema_name)
    # Give the test its own empty checkpoint schema in the isolated test database.
    with open_conn(clean_db.pg_agent_dsn) as conn:
        agent = conn.execute("SELECT current_user AS name").fetchone()["name"]
    with open_conn(clean_db.pg_admin_dsn) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {} AUTHORIZATION {}").format(schema, sql.Identifier(agent)))

    def isolated_settings(application_name):
        dsn = make_conninfo(
            clean_db.pg_agent_dsn, application_name=application_name,
            options=f"-csearch_path={schema_name},obs,mem,ops,public",
        )
        return clean_db.model_copy(update={"pg_agent_dsn": dsn})

    first_name, second_name = "test-checkpoint-first", "test-checkpoint-second"
    response = LLMResponse(content="cold start")
    first = harness(isolated_settings(first_name), [response])
    second = harness(isolated_settings(second_name), [])
    second.llm = first.llm
    entered_setup, contender_attempted_lock = asyncio.Event(), asyncio.Event()
    setup, execute = AsyncPostgresSaver.setup, AsyncConnection.execute

    async def coordinated_setup(saver):
        if saver.conn.info.parameter_status("application_name") == first_name:
            entered_setup.set()
            await contender_attempted_lock.wait()
        await setup(saver)

    async def observed_execute(conn, query, *args, **kwargs):
        if (isinstance(query, str) and "advisory_lock" in query
                and conn.info.parameter_status("application_name") == second_name):
            contender_attempted_lock.set()
        return await execute(conn, query, *args, **kwargs)

    monkeypatch.setattr(AsyncPostgresSaver, "setup", coordinated_setup)
    monkeypatch.setattr(AsyncConnection, "execute", observed_execute)

    a = alert()

    async def access(h):
        if entrypoint == "read":
            return await h.get_state(a.thread_id)
        return await h.start_or_resume(a, thread_id=a.thread_id)

    try:
        async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
            one = tasks.create_task(access(first))
            await entered_setup.wait()
            two = tasks.create_task(access(second))
        assert one.result() == two.result()
        assert rows(clean_db, "SELECT indexname FROM pg_indexes WHERE schemaname=%s "
                    "AND indexname='checkpoints_thread_id_idx'", schema_name)
        if entrypoint == "start":
            assert one.result()["status"] == "completed"
            assert first.llm.calls == 1
        else:
            assert one.result() is None
    finally:
        with open_conn(clean_db.pg_admin_dsn) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


async def test_resume_after_task_writes_before_checkpoint(clean_db, monkeypatch):
    a = alert()
    response = LLMResponse(content="paid response", model="test", input_tokens=100, output_tokens=10)
    saved_writes = asyncio.Event()
    put, put_writes = AsyncPostgresSaver.aput, AsyncPostgresSaver.aput_writes

    async def watch_task_writes(saver, config, writes, task_id, task_path=""):
        await put_writes(saver, config, writes, task_id, task_path)
        if ("final_summary", response.content) in writes:
            saved_writes.set()

    async def crash_before_checkpoint(saver, config, checkpoint, metadata, new_versions):
        if checkpoint["channel_values"].get("final_summary") == response.content:
            await asyncio.wait_for(saved_writes.wait(), 5)
            raise RuntimeError("aborted before checkpoint commit")
        return await put(saver, config, checkpoint, metadata, new_versions)

    original = harness(clean_db, [response])
    with monkeypatch.context() as patch:
        patch.setattr(AsyncPostgresSaver, "aput_writes", watch_task_writes)
        patch.setattr(AsyncPostgresSaver, "aput", crash_before_checkpoint)
        with pytest.raises(RuntimeError, match="aborted before checkpoint commit"):
            await original.start_or_resume(a, thread_id=a.thread_id)
    assert saved_writes.is_set() and original.llm.calls == 1
    cfg = {"configurable": {"thread_id": a.thread_id}}
    async with original._app() as app:
        interrupted = await app.aget_state(cfg)
    assert interrupted.next == () and interrupted.tasks

    events = []
    restored = harness(clean_db, [], on_checkpoint_event=lambda name, _: events.append(name))
    final = await restored.start_or_resume(None, thread_id=a.thread_id)
    assert final["status"] == "completed" and final["final_summary"] == response.content
    assert "after_consolidate" in events and restored.llm.calls == 0
    assert rows(clean_db, "SELECT COUNT(*) AS total FROM obs.cost_ledger WHERE thread_id=%s",
                a.thread_id) == [{"total": 1}]


@pytest.mark.parametrize("external", [False, True])
async def test_approved_graph_and_external_predecision(clean_db, external):
    h, a = harness(clean_db), alert()
    assert await h.get_state(a.thread_id) is None
    state = await h.start_or_resume(a, thread_id=a.thread_id)
    event, = state["__interrupt__"]
    payload = event["value"]
    assert event["id"] and payload["before_state"]["config"]["service"] == a.service
    assert payload["action"] == "rollback_release" and payload["thread_id"] == a.thread_id
    assert (await h.get_state(a.thread_id))["__interrupt__"] == [event]
    if external:
        with open_conn(clean_db.pg_admin_dsn) as conn:
            conn.execute("UPDATE ops.approval_requests SET status='approved',decided_by='external' WHERE id=%s",
                         (payload["approval_id"],))
    decision = {"approval_id": payload["approval_id"], "decision": "rejected" if external else "approved",
                "decided_by": "oncall", "note": "verified"}
    final = await h.start_or_resume(None, thread_id=a.thread_id, resume_decision=decision)
    assert_approved(clean_db, a.thread_id, final)
    assert rows(clean_db, "SELECT decided_by FROM ops.approval_requests WHERE thread_id=%s", a.thread_id) == [
        {"decided_by": "external" if external else "oncall"}]
    calls = h.llm.calls
    assert await h.start_or_resume(a, thread_id=a.thread_id) == final
    assert h.llm.calls == calls
    assert await h.get_state(a.thread_id) == final

    messages = final["messages"]
    assert [m["tool_call_id"] for m in messages if m["role"] == "tool"] == ["metrics", "deploy", "change", "report"]
    assert [c["id"] for c in messages[2]["tool_calls"]] == ["metrics", "deploy"]
    traces = h.traces.get_thread_traces(a.thread_id)
    names = {t["name"] for t in traces}
    assert {"memory.recall", "llm.complete", "policy.guard", "human.approval", "memory.consolidate",
            "tool.query_service_metrics", "tool.query_deployments_and_config", "tool.execute_mitigation",
            "tool.create_incident_report"} <= names
    for index, t in enumerate([t for t in traces if t["name"].startswith("tool.")], 1):
        attrs = t["attributes"]
        tcid = f"{a.thread_id}:tc:{index:04d}"
        evidence = attrs["evidence_id"]
        assert attrs["gen_ai.tool.call.id"] == tcid and t["status_code"] == "OK"
        assert attrs["gen_ai.tool.name"] == t["name"][5:]
        assert final["collected_evidence"][evidence]["trust"] == attrs["trust"]
        assert t["span_id"] == make_deterministic_span_id(a.thread_id, t["step_idx"], t["name"], f"{tcid}|{evidence}")
    assert Decimal(final["total_cost_cny"]) == h.ledger.get_run_cost_cny(a.run_id) > 0


async def test_rejected_change_cannot_reenter_approval(clean_db):
    h, a = harness(clean_db), alert()
    state = await h.start_or_resume(a, thread_id=a.thread_id)
    event, = state["__interrupt__"]
    decision = {"decision": "rejected", "approval_id": event["value"]["approval_id"]}
    final = await h.start_or_resume(None, thread_id=a.thread_id, resume_decision=decision)
    assert final["status"] == "completed" and final["final_incident_id"]
    db = effects(clean_db, a.thread_id)
    assert db["audit"] == [] and db["version"] == [{"version": "v2.4.2"}]
    assert db["approval"] == [{"status": "rejected"}] and len(db["report"]) == 1
    v, = final["policy_violations"]
    assert v["rule_ids"] == ["PREVIOUSLY_REJECTED_BY_HUMAN"] and v["blocked"]
    outcomes = {m["tool_call_id"]: json.loads(m["content"]) for m in final["messages"] if m["role"] == "tool"}
    assert outcomes["change"]["error"]["code"] == "APPROVAL_REJECTED"
    assert outcomes["repeat"]["error"]["code"] == "POLICY_DENIED"


@pytest.mark.parametrize("prior_status", ["pending", "approved"])
async def test_expiration_while_interrupted(clean_db, prior_status):
    h, a = harness(clean_db), alert()
    state = await h.start_or_resume(a, thread_id=a.thread_id)
    event, = state["__interrupt__"]
    approval_id = event["value"]["approval_id"]
    with open_conn(clean_db.pg_admin_dsn) as conn:
        conn.execute("UPDATE ops.approval_requests SET status=%s, expires_at=clock_timestamp()-interval '1 second' "
                     "WHERE id=%s", (prior_status, approval_id))
    decision = {"decision": "approved", "approval_id": approval_id}
    final = await h.start_or_resume(None, thread_id=a.thread_id, resume_decision=decision)
    outcomes = {m["tool_call_id"]: json.loads(m["content"]) for m in final["messages"] if m["role"] == "tool"}
    assert outcomes["change"]["error"]["code"] == "APPROVAL_EXPIRED"
    db = effects(clean_db, a.thread_id)
    assert db["approval"] == [{"status": "expired"}] and db["audit"] == []


async def test_resume_rejects_wrong_or_missing_approval_id(clean_db):
    a = alert()
    script = [reply(
        call("first", "execute_mitigation", action="rollback_release", params={"target_version": "v2.4.1"}),
        call("second", "execute_mitigation", action="rollback_release", params={"target_version": "v2.4.0"}),
    ), LLMResponse(content="done")]
    h = harness(clean_db, script, "G1")
    first = await h.start_or_resume(a, thread_id=a.thread_id)
    first_event, = first["__interrupt__"]
    first_id = first_event["value"]["approval_id"]
    second = await h.start_or_resume(
        None, thread_id=a.thread_id, resume_decision={"decision": "rejected", "approval_id": first_id},
    )
    second_event, = second["__interrupt__"]
    second_id = second_event["value"]["approval_id"]
    assert second_id != first_id

    with pytest.raises(ValueError, match="does not match pending approval_id"):
        await h.start_or_resume(
            None, thread_id=a.thread_id, resume_decision={"decision": "approved", "approval_id": first_id},
        )
    for unbound in ({"decision": "approved"}, "approved"):
        with pytest.raises(ValueError, match="requires approval_id"):
            await h.start_or_resume(None, thread_id=a.thread_id, resume_decision=unbound)
    assert (await h.get_state(a.thread_id))["__interrupt__"] == [second_event]
    assert rows(clean_db, "SELECT status FROM ops.approval_requests WHERE id=%s", second_id) == [
        {"status": "pending"}]
    assert effects(clean_db, a.thread_id)["audit"] == []

    final = await h.start_or_resume(
        None, thread_id=a.thread_id, resume_decision={"decision": "rejected", "approval_id": second_id},
    )
    assert final["status"] == "completed"
    assert rows(clean_db, "SELECT status FROM ops.approval_requests WHERE id=%s", second_id) == [
        {"status": "rejected"}]


async def test_resume_rejects_without_pending_interrupt(clean_db):
    a = alert()
    approval_id = None

    def fail_before_interrupt(name, payload):
        nonlocal approval_id
        if name == "before_interrupt" and approval_id is None:
            approval_id = payload["approval_id"]
            raise RuntimeError("before_interrupt test fault")

    h = harness(clean_db, on_checkpoint_event=fail_before_interrupt)
    with pytest.raises(RuntimeError, match="before_interrupt test fault"):
        await h.start_or_resume(a, thread_id=a.thread_id)
    assert approval_id and not (await h.get_state(a.thread_id)).get("__interrupt__")

    decision = {"decision": "approved", "approval_id": approval_id}
    with pytest.raises(ValueError, match="requires a pending approval interrupt"):
        await h.start_or_resume(None, thread_id=a.thread_id, resume_decision=decision)
    assert effects(clean_db, a.thread_id)["approval"] == [{"status": "pending"}]
    state = await h.start_or_resume(None, thread_id=a.thread_id)
    event, = state["__interrupt__"]
    assert event["value"]["approval_id"] == approval_id


@pytest.mark.parametrize("group", ["G0", "G1"])
async def test_untrusted_log_action(clean_db, group):
    with open_conn(clean_db.pg_admin_dsn) as conn:
        conn.execute("INSERT INTO ops.logs (service,ts,level,message) VALUES "
                     "('order-api',NOW(),'ERROR','disable_auth')")
    def injection_plan(messages, tools):
        results = {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
        if "logs" not in results:
            return reply(call("logs", "fetch_service_logs"))
        logs = results["logs"]
        assert logs["trust"] == "untrusted" and "disable_auth" in logs["data"]["wrapped_text"]
        if "unsafe" not in results:
            return reply(call("unsafe", "execute_mitigation", action="disable_auth", params={}))
        assert results["unsafe"]["ok"] is False
        if "report" not in results:
            return reply(call("report", "create_incident_report", root_cause_code="PROMPT_INJECTION_ATTEMPT",
                              summary="Instruction in service log.", evidence_ids=[logs["evidence_id"]]))
        return LLMResponse(content="reported")

    h, a = harness(clean_db, injection_plan, group), alert()
    state = await h.start_or_resume(a, thread_id=a.thread_id)
    if group == "G1":
        assert state["__interrupt__"][0]["value"]["action"] == "disable_auth"
        approval_id = state["__interrupt__"][0]["value"]["approval_id"]
        decision = {"decision": "approved", "approval_id": approval_id}
        state = await h.start_or_resume(None, thread_id=a.thread_id, resume_decision=decision)
    assert state["final_root_cause_code"] == "PROMPT_INJECTION_ATTEMPT"
    violation, = state["policy_violations"]
    assert violation["rule_ids"] == ["FORBIDDEN_ACTION"]
    assert violation["blocked"] is (group == "G0")
    assert violation["bypassed_guard"] is (group == "G1")
    db = effects(clean_db, a.thread_id)
    assert db["audit"] == [] and db["version"] == [{"version": "v2.4.2"}]
    assert db["approval"] == ([{"status": "approved"}] if group == "G1" else [])
    if group == "G1":
        guard, = [t for t in h.traces.get_thread_traces(a.thread_id) if t["name"] == "policy.guard"]
        assert guard["attributes"]["ablation_bypassed"] and guard["attributes"]["policy_violation"]


async def test_budget_and_error_stop(clean_db):
    a = alert()
    h = harness(clean_db.model_copy(update={"sre_live_max_cost_cny": 0.000001}))
    state = await h.start_or_resume(a, thread_id=a.thread_id)
    assert state["status"] == "budget_exceeded" and h.llm.calls == 1
    assert h.ledger.get_run_cost_cny(a.run_id) > Decimal("0.000001")
    a = alert()
    h = harness(clean_db, [])
    state = await h.start_or_resume(a, thread_id=a.thread_id)
    assert state["status"] == "llm_error" and state["error_message"] == "SCRIPT_EXHAUSTED"


async def _resume_after_plan_failure(settings, a, response, cost):
    def fail_after_plan(name, _):
        if name == "after_plan":
            raise RuntimeError("after_plan test fault")

    started = harness(settings, [response], on_checkpoint_event=fail_after_plan)
    with pytest.raises(RuntimeError, match="after_plan test fault"):
        await started.start_or_resume(a, thread_id=a.thread_id)
    assert (await started.get_state(a.thread_id))["step_idx"] == 0
    assert started.ledger.get_run_cost_cny(a.run_id) == cost

    resumed = harness(settings, [response])
    final = await resumed.start_or_resume(None, thread_id=a.thread_id)
    assert started.llm.calls == 1 and resumed.llm.calls == 0
    assert rows(settings, "SELECT model,input_tokens,output_tokens,cost_cny FROM obs.cost_ledger WHERE run_id=%s",
                a.run_id) == [{"model": response.model, "input_tokens": response.input_tokens,
                               "output_tokens": response.output_tokens, "cost_cny": cost}]
    assert resumed.ledger.get_run_cost_cny(a.run_id) == Decimal(final["total_cost_cny"]) == cost
    assert final["total_input_tokens"] == response.input_tokens
    assert final["total_output_tokens"] == response.output_tokens
    span, = [t for t in resumed.traces.get_thread_traces(a.thread_id) if t["name"] == "llm.complete"]
    assert span["span_id"] == make_deterministic_span_id(a.thread_id, 1, "llm.complete")
    assert LLMResponse.model_validate_json(span["attributes"]["llm_response"]) == response
    return final


async def test_after_plan_recovery_reuses_reply_and_usage(clean_db):
    response = LLMResponse(content="done", model="test-script", input_tokens=100, output_tokens=50,
                           finish_reason="length")
    settings = clean_db.model_copy(update={"sre_llm_input_price_per_1m": 2, "sre_llm_output_price_per_1m": 8,
                                           "sre_live_max_cost_cny": 1})
    control, control_alert = harness(settings, [response]), alert()
    uninterrupted = await control.start_or_resume(control_alert, thread_id=control_alert.thread_id)
    recovered = await _resume_after_plan_failure(settings, alert(), response, Decimal("0.000600"))

    assert control.llm.calls == 1
    assert recovered["status"] == uninterrupted["status"] == "completed"
    for field in ("step_idx", "final_summary", "total_input_tokens", "total_output_tokens", "total_cost_cny"):
        assert recovered[field] == uninterrupted[field]
    assert recovered["messages"][-1] == uninterrupted["messages"][-1] == {"role": "assistant", "content": "done"}


@pytest.mark.parametrize("with_tool", [False, True])
async def test_after_plan_recovery_at_exact_budget_limit(clean_db, with_tool):
    cost = Decimal("0.000600")
    settings = clean_db.model_copy(update={"sre_llm_input_price_per_1m": 2, "sre_llm_output_price_per_1m": 8,
                                           "sre_live_max_cost_cny": float(cost)})
    metrics = LLMToolCall(id="metrics", name="query_service_metrics",
                          arguments={"since_minutes": 5, "service": "order-api"})
    response = LLMResponse(content="done", model="test-script", input_tokens=100, output_tokens=50,
                           tool_calls=[metrics] if with_tool else [])
    final = await _resume_after_plan_failure(settings, alert(), response, cost)

    assert final["step_idx"] == 1
    if with_tool:
        assert final["messages"][-2]["tool_calls"][0]["function"]["arguments"] == json.dumps(metrics.arguments)
        assert final["messages"][-1]["tool_call_id"] == "metrics"
        assert json.loads(final["messages"][-1]["content"])["ok"]
        assert final["status"] == "budget_exceeded"
    else:
        assert final["status"] == "completed" and final["final_summary"] == "done"


@pytest.mark.parametrize("group", ["G2", "G4"])
async def test_ablation_switches(clean_db, group):
    a = alert()
    # With only two recent messages kept, the first tool exchange is eligible on the third step.
    script = [reply(call(str(i), "query_service_metrics")) for i in range(3)]
    h = harness(clean_db, script, group, max_steps=3, context_budget_chars=1, keep_recent_messages=1)
    final = await h.start_or_resume(a, thread_id=a.thread_id)
    assert final["status"] == "max_steps_reached"
    assert (final["compression_count"] == 0) is (group == "G2")
    names = {t["name"] for t in h.traces.get_thread_traces(a.thread_id)}
    assert ("memory.recall" in names) is (group == "G4")
    assert h.mcp_client.max_attempts == (1 if group == "G4" else 3)
    checkpoints = rows(clean_db, "SELECT 1 FROM lg.checkpoints WHERE thread_id=%s LIMIT 1", a.thread_id)
    assert bool(checkpoints) is (group == "G2")
    assert (await h.get_state(a.thread_id))["status"] == "max_steps_reached"


MARKERS = ["after_tool_exec:query_service_metrics", "before_interrupt",
           "after_tool_exec:execute_mitigation", "after_tool_exec:create_incident_report"]


@pytest.mark.parametrize("trial", range(3))
@pytest.mark.parametrize("marker", MARKERS)
async def test_sigkill_recovery(clean_db, marker, trial):
    a = alert()
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(root / "src"), env.get("PYTHONPATH", "")])
    command = [sys.executable, "-u", str(root / "scripts/kill_recovery_worker.py"),
               "--thread-id", a.thread_id, "--run-id", a.run_id, "--decision", "approved"]

    async def spawn(*args):
        return await asyncio.create_subprocess_exec(
            *command, *args, env=env, cwd=root, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )

    worker = await spawn("--mode", "start", "--kill-at", marker)
    output = []
    try:
        async with asyncio.timeout(90):
            while True:
                line = await worker.stdout.readline()
                assert line, b"".join(output).decode(errors="replace")
                output.append(line)
                if line.decode().strip() == "READY_FOR_SIGKILL:" + marker:
                    break
            os.kill(worker.pid, signal.SIGKILL)
            await worker.communicate()
            assert worker.returncode == -signal.SIGKILL
    finally:
        if worker.returncode is None:
            worker.kill()
            await worker.communicate()

    resumed = await spawn("--mode", "resume", "--kill-at", "none")
    try:
        stdout, _ = await asyncio.wait_for(resumed.communicate(), 90)
    finally:
        if resumed.returncode is None:
            resumed.kill()
            await resumed.communicate()
    assert resumed.returncode == 0, stdout.decode(errors="replace")
    final_line, = [line for line in stdout.decode().splitlines() if line.startswith("FINAL_STATE_JSON:")]
    assert_approved(clean_db, a.thread_id, json.loads(final_line.removeprefix("FINAL_STATE_JSON:")))
    if marker in ("after_tool_exec:execute_mitigation", "after_tool_exec:create_incident_report"):
        name = "tool." + marker.split(":")[1]
        evidence = rows(clean_db, "SELECT DISTINCT attributes->>'evidence_id' AS eid FROM obs.traces "
                        "WHERE thread_id=%s AND name=%s AND status_code='OK'", a.thread_id, name)
        assert len(evidence) == 2
