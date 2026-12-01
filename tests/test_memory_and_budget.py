import json
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from sre_agent_harness.context_budget import compress_messages, estimate_messages_chars
from sre_agent_harness.db import open_conn
from sre_agent_harness.llm import LLMResponse
from sre_agent_harness.memory import MemoryStore
from sre_agent_harness.observability import (
    BudgetExceededError,
    CostLedger,
    TraceRecorder,
    calculate_cost_cny,
    make_deterministic_span_id,
)


def test_memory_override_and_recall(clean_db):
    store = MemoryStore(clean_db.pg_agent_dsn)
    svc = "test-service"
    source = str(uuid4())
    args = {"service": svc, "symptom_sig": "errors", "root_cause_code": "BAD_RELEASE_5XX",
            "resolution": "rollback", "source_incident_id": source}
    first, replaced = store.upsert_with_override(**args)
    assert replaced == [] and first.status == "active" and first.source_incident_id == source
    assert store.upsert_with_override(**{**args, "resolution": "changed on replay"}) == (first, [])
    assert store.upsert_with_override(**{**args, "source_incident_id": None}) == (first, [])
    changed, replaced = store.upsert_with_override(**{**args, "source_incident_id": str(uuid4()),
                                                      "preference_note": "new preference"})
    assert replaced == [first.id] and first.id != changed.id
    other, _ = store.upsert_with_override(**{**args, "symptom_sig": "queue"})
    store.upsert_with_override(**{**args, "service": "test-other"})
    assert store.recall(svc, "errors") == [changed, other]
    assert store.recall(svc, limit=1) == [other]
    with open_conn(clean_db.pg_admin_dsn) as conn:
        prior = conn.execute("SELECT status,superseded_by FROM mem.incident_memory WHERE id=%s",
                             (first.id,)).fetchone()
    assert prior["status"] == "superseded" and str(prior["superseded_by"]) == changed.id
    assert changed.status == "active" and changed.superseded_by is None


def test_decimal_cost_and_budget(clean_db):
    assert calculate_cost_cny(1, 0, 0.5, 0) == Decimal("0.000001")
    assert calculate_cost_cny(1, 0, 0.49, 0) == Decimal("0.000000")
    price = calculate_cost_cny(125_000, 250_000, 2, 8.0)
    assert price == Decimal("2.250000")
    ledger = CostLedger(clean_db.pg_agent_dsn)
    run_id = "test-" + uuid4().hex
    assert ledger.assert_within_budget(run_id, price) == Decimal(0)
    with pytest.raises(BudgetExceededError):
        ledger.assert_within_budget(run_id, 0)
    usage = {"thread_id": run_id, "run_id": run_id, "model": "demo", "input_tokens": 125_000,
                 "output_tokens": 250_000, "cost_cny": price}
    assert ledger.record_usage(**usage) == price
    with pytest.raises(BudgetExceededError) as error:
        ledger.assert_within_budget(run_id, price)
    assert (error.value.run_id, error.value.spent_cny, error.value.limit_cny) == (run_id, price, price)
    assert ledger.record_usage(**usage) == ledger.get_run_cost_cny(run_id) == price * 2


def test_rejects_negative_usage_and_prices(clean_db):
    for field in ("input_tokens", "output_tokens"):
        with pytest.raises(ValidationError, match=field):
            LLMResponse(**{field: -1})
    for index in range(4):
        args = [1, 1, 2, 8]
        args[index] = -1
        with pytest.raises(ValueError, match="nonnegative"):
            calculate_cost_cny(*args)

    ledger = CostLedger(clean_db.pg_agent_dsn)
    run_id = "test-" + uuid4().hex
    usage = {"thread_id": run_id, "run_id": run_id, "model": "demo", "input_tokens": 1,
             "output_tokens": 1, "cost_cny": Decimal("0.000010")}
    for field in ("input_tokens", "output_tokens", "cost_cny"):
        with pytest.raises(ValueError, match="nonnegative"):
            ledger.record_usage(**{**usage, field: -usage[field]})
    assert ledger.get_run_cost_cny(run_id) == Decimal(0)


def test_settings_reject_negative_or_nonfinite_prices():
    from sre_agent_harness.config import Settings

    for field in ("sre_llm_input_price_per_1m", "sre_llm_output_price_per_1m", "sre_live_max_cost_cny"):
        with pytest.raises(ValidationError):
            Settings(**{field: -1})
        with pytest.raises(ValidationError):
            Settings(**{field: float("inf")})


def test_trace_span_identity_and_order(clean_db):
    recorder = TraceRecorder(clean_db.pg_agent_dsn)
    tid = "test-" + uuid4().hex
    for step, eid in [(2, "ev:tool:aaaaaaaa"), (1, "ev:tool:bbbbbbbb"), (1, "ev:tool:cccccccc")]:
        span_id = make_deterministic_span_id(tid, step, "tool.test", f"call|{eid}")
        assert len(span_id) == 16 and int(span_id, 16) >= 0
        for _ in range(2):
            recorder.record_span(thread_id=tid, trace_id="trace", step_idx=step, run_id=tid,
                                 name="tool.test", span_id=span_id, attributes={"evidence_id": eid})
    traces = recorder.get_thread_traces(tid)
    assert [(t["step_idx"], t["attributes"]["evidence_id"]) for t in traces] == [
        (1, "ev:tool:bbbbbbbb"), (1, "ev:tool:cccccccc"), (2, "ev:tool:aaaaaaaa")]


def test_compression_preserves_pairs_and_evidence():
    def assistant(*ids):
        return {"role": "assistant", "tool_calls": [
            {"id": i, "type": "function", "function": {"name": "mitigate", "arguments": "{}"}} for i in ids]}

    def tool(call):
        return {"role": "tool", "tool_call_id": call, "content": json.dumps({
            "evidence_id": "ev:mitigate:12345678", "trust": "trusted", "approval_outcome": "rejected",
            "error": {"code": "POLICY_DENIED"}, "data": {"rule_ids": ["BLOCKED"], "bulk": "a" * 900}
        })}

    initial = [{"role": "system", "content": "rules"}, {"role": "user", "content": "alert"}]
    recent = [assistant("b", "c"), tool("b"), tool("c")]
    history = initial + [assistant("a"), tool("a")] + recent
    assert estimate_messages_chars(history) == sum(len(json.dumps(m, ensure_ascii=False)) for m in history)
    assert compress_messages(history, max_chars=99999, keep_recent=1) == (history, False)
    assert compress_messages(initial + recent, max_chars=1, keep_recent=3) == (initial + recent, False)
    limit = estimate_messages_chars(initial + recent) + 300
    compressed, changed = compress_messages(history, max_chars=limit, keep_recent=1)
    assert changed and compressed[:2] == initial and compressed[-3:] == recent
    assert estimate_messages_chars(compressed) <= limit
    summary = compressed[2]
    assert summary["role"] == "user" and summary["content"].startswith("[COMPRESSED_HISTORY]")
    for field in ("ev:mitigate:12345678", "trusted", "mitigate", "POLICY_DENIED", "BLOCKED", "rejected"):
        assert field in summary["content"]
    shortest, changed = compress_messages(history, max_chars=1, keep_recent=1)
    assert changed and shortest[2]["content"] == "[COMPRESSED_HISTORY] ev:mitigate:12345678"
