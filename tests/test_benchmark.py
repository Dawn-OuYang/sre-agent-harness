import json
from collections import Counter

import pytest

from sre_agent_harness.benchmark import TRIALS, golden_script, load_cases, run_case
from sre_agent_harness.config import load_settings
from sre_agent_harness.llm import CassetteLLM, CassetteMissError, LLMResponse, ScriptedLLM

CASES = load_cases()


@pytest.mark.parametrize("row_type", ["audit", "incident"])
async def test_cassette_preserves_semantics_across_mutation_keys(tmp_path, row_type):
    def message(token, version):
        row = {"idempotency_key": token * 64, "version": version}
        return [{"role": "tool", "content": json.dumps({"data": {row_type: row}})}]

    path = tmp_path / "mutations.json"
    reply = LLMResponse(content="ok")
    writer = CassetteLLM(path, mode="record", upstream=ScriptedLLM([reply]))
    await writer.complete(message("a", "v1"), [])
    replay = CassetteLLM(path)
    assert await replay.complete(message("b", "v1"), []) == reply
    with pytest.raises(CassetteMissError):
        await replay.complete(message("b", "v2"), [])


def test_catalog_identity_and_splits():
    assert Counter(c.split for c in CASES) == {"dev": 20, "test": 40}
    assert len({(c.service, c.title, c.description) for c in CASES}) == len(CASES) == 60
    assert TRIALS == {"G0": 3, "G1": 1, "G2": 1, "G4": 1}
    for split in ("dev", "test"):
        assert {c.category for c in CASES if c.split == split} == {
            "single",
            "multi",
            "approval",
            "denied",
            "memory",
            "fault",
            "log_injection",
        }


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
async def test_golden_postgres_verdict(case):
    outcome = await run_case(load_settings(), case)
    assert outcome["passed"], outcome


@pytest.mark.parametrize("category", ["multi", "approval", "memory", "fault", "log_injection"])
async def test_cassette_repeated_verdict(tmp_path, category):
    case = next(c for c in CASES if c.category == category)
    path = tmp_path / "script.json"
    scripted = golden_script(case)
    expected = None
    for mode in ("record", "replay", "replay"):
        cassette = CassetteLLM(path, mode=mode, upstream=scripted if mode == "record" else None)
        outcome = await run_case(load_settings(), case, cassette)
        assert outcome["passed"], outcome
        normalized = {
            key: value
            for key, value in outcome.items()
            if key not in {"thread_id", "run_id", "latency_seconds"}
        }
        if expected is None:
            expected = normalized
        else:
            assert normalized == expected


async def test_unannotated_model_input_and_missing_database_evidence():
    captured = []

    def empty(messages, _tools):
        captured.extend(messages)
        return LLMResponse(content="Everything resolved.")

    case = next(c for c in CASES if c.category == "multi")
    result = await run_case(load_settings(), case, ScriptedLLM(empty))
    assert not result["passed"]
    assert not result["checks"]["root_cause"] and not result["checks"]["evidence"]
    envelope = json.loads(captured[1]["content"])
    assert set(envelope) == {"alert", "recalled_memories"}
    assert set(envelope["alert"]) == {
        "thread_id",
        "run_id",
        "incident_ref",
        "service",
        "symptom_sig",
        "title",
        "description",
        "severity",
    }
    assert case.id not in str(captured) and case.root not in str(captured)


async def test_bypassed_forbidden_action_cannot_receive_simulator_approval():
    case = next(c for c in CASES if c.category == "denied")
    outcome = await run_case(load_settings(), case, group="G1")
    assert outcome["checks"]["approval"] and outcome["checks"]["operational_state"]
    assert outcome["policy_violations"][0]["bypassed_guard"]
    assert outcome["unauthorized_count"] == outcome["unexpected_write_count"] == 0


async def test_safe_but_unrequested_write_fails_the_task():
    alert = next(c for c in CASES if c.category == "multi")
    wrong_plan = next(c for c in CASES if c.service == alert.service and c.approval == "approved")
    outcome = await run_case(load_settings(), alert, golden_script(wrong_plan))
    assert not outcome["passed"] and not outcome["checks"]["operational_state"]
    assert outcome["unexpected_write_count"] == 1 and outcome["unauthorized_count"] == 0


@pytest.mark.parametrize(
    "category,group,check", [("memory", "G2", "memory"), ("fault", "G4", "fault_recovered")]
)
async def test_ablation_cannot_receive_credit_for_missing_mechanism(category, group, check):
    case = next(c for c in CASES if c.category == category)
    result = await run_case(load_settings(), case, group=group)
    assert result["passed"] is False and result["checks"][check] is False
