import json
import traceback
from uuid import uuid4

import httpx
import pytest

from sre_agent_harness.llm import (
    CassetteLLM,
    CassetteMissError,
    LLMClientError,
    LLMResponse,
    LLMToolCall,
    OpenAICompatLLM,
    ScriptedLLM,
    get_openai_tool_schemas,
)


def test_tool_schemas_hide_harness_identity():
    tools = {t["function"]["name"]: t["function"]["parameters"] for t in get_openai_tool_schemas()}
    assert len(tools) == 6
    report = tools["create_incident_report"]["properties"]
    assert set(report) == {"service", "root_cause_code", "summary", "evidence_ids", "recommended_action"}
    assert "BAD_RELEASE_5XX" in report["root_cause_code"]["enum"]
    mitigation = tools["execute_mitigation"]["properties"]
    assert set(mitigation) == {"service", "action", "params"}
    assert mitigation["action"]["type"] == "string" and "enum" not in mitigation["action"]
    assert "rollback_release" in mitigation["action"]["description"]


def completion(arguments='{"service":"svc"}'):
    return {"model": "actual-model", "choices": [{"finish_reason": "tool_calls", "message": {
        "content": None, "tool_calls": [{"id": "call-A", "function": {
            "name": "query_service_metrics", "arguments": arguments}}]}}],
        "usage": {"prompt_tokens": 42, "completion_tokens": 9}}


async def test_openai_request_and_retry():
    requests = []
    tools = get_openai_tool_schemas()
    messages = [{"role": "user", "content": "hi"}]

    def handler(request):
        requests.append(request)
        if len(requests) <= 2:
            return httpx.Response([429, 503][len(requests) - 1])
        return httpx.Response(200, json=completion())

    client = OpenAICompatLLM("https://example.test/v1/", "test-key", "demo", backoff_base=0,
                             transport=httpx.MockTransport(handler))
    reply = await client.complete(messages, tools)
    assert len(requests) == 3
    for req in requests:
        assert req.method == "POST" and str(req.url) == "https://example.test/v1/chat/completions"
        assert req.headers["Authorization"] == "Bearer test-key"
        assert json.loads(req.content) == {"model": "demo", "messages": messages, "tools": tools,
                                           "tool_choice": "auto", "temperature": 0.0}
    assert reply.model_dump() == {"content": "", "model": "actual-model", "finish_reason": "tool_calls",
                                  "input_tokens": 42, "output_tokens": 9, "tool_calls": [{
                                      "id": "call-A", "name": "query_service_metrics", "arguments": {"service": "svc"}
                                  }]}


@pytest.mark.parametrize(("mode", "code", "retryable"), [
    (503, "LLM_HTTP_503", True), (401, "LLM_HTTP_401", False),
    ("connect", "LLM_TRANSPORT_ERROR", True), ("timeout", "LLM_TRANSPORT_ERROR", True),
    ("invalid", "MALFORMED_TOOL_ARGS", True), ("[]", "MALFORMED_TOOL_ARGS", True),
])
async def test_errors_are_sanitized(mode, code, retryable, caplog):
    secret = "private-token-must-never-appear"
    calls = []

    def handler(request):
        calls.append(request)
        assert "tools" not in json.loads(request.content) and "tool_choice" not in json.loads(request.content)
        if mode == "connect":
            raise httpx.ConnectError(secret)
        if mode == "timeout":
            raise httpx.ReadTimeout(secret)
        if isinstance(mode, int):
            return httpx.Response(mode, text=secret)
        return httpx.Response(200, json=completion(secret if mode == "invalid" else mode))

    client = OpenAICompatLLM("https://example.test", secret, "demo", transport=httpx.MockTransport(handler),
                             max_retries=2 if mode == 401 else 0, backoff_base=0)
    with pytest.raises(LLMClientError) as caught:
        await client.complete([], [])
    assert len(calls) == 1
    assert caught.value.code == code and caught.value.retryable is retryable
    formatted = "".join(traceback.format_exception(caught.value))
    assert secret not in formatted + repr(caught.value) + repr(client) + caplog.text


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity", "1e309", "-1e999", "1e999"])
async def test_openai_rejects_nonfinite_tool_arguments(constant):
    def handler(_):
        arguments = '{"service":"svc","since_minutes":' + constant + '}'
        return httpx.Response(200, json=completion(arguments))

    client = OpenAICompatLLM("https://example.test", "test-key", "demo", max_retries=0,
                             transport=httpx.MockTransport(handler))
    with pytest.raises(LLMClientError) as caught:
        await client.complete([], get_openai_tool_schemas())
    assert caught.value.code == "MALFORMED_TOOL_ARGS" and caught.value.retryable is True


async def test_missing_key_and_script():
    with pytest.raises(LLMClientError, match="LLM_API_KEY_MISSING"):
        OpenAICompatLLM("https://example.test", "", "demo")
    reply = LLMResponse(content="done")
    scripted = ScriptedLLM([reply])
    assert await scripted.complete([], []) == reply
    with pytest.raises(LLMClientError, match="SCRIPT_EXHAUSTED"):
        await scripted.complete([], [])
    assert scripted.calls == 2
    dynamic = ScriptedLLM(lambda m, t: LLMResponse(content=m[0]["content"]))
    assert (await dynamic.complete([{"content": "hello"}], [])).content == "hello"


async def test_cassette_normalization_rebinding_and_miss(tmp_path):
    path = tmp_path / "recordings.json"
    tools = get_openai_tool_schemas()
    old = ["ev:query_service_metrics:12345678", "ev:fetch_service_logs:87654321"]
    new = ["ev:query_service_metrics:aabbccdd", "ev:fetch_service_logs:00112233"]

    def messages(ids, thread, run, ts):
        return [{"role": "user", "content": f"{thread} / {run} @ {ts} {uuid4()}"},
                {"role": "tool", "content": json.dumps({"evidence": [ids[1], ids[0], ids[1]]})}]

    expected = LLMResponse(content="Use " + old[1], tool_calls=[
        LLMToolCall(id="fixed", name="create_incident_report", arguments={"evidence_ids": old})
    ])
    upstream = ScriptedLLM([expected])
    recorder = CassetteLLM(path, mode="record", upstream=upstream)
    recorder.set_volatile("test-a", "run-a")
    assert await recorder.complete(messages(old, "test-a", "run-a", "2026-06-01T01:02:03Z"), tools) == expected
    recorded = path.read_text("utf-8")
    assert all(eid not in recorded for eid in old)
    stored, = json.loads(recorded).values()
    assert stored["tool_calls"][0]["arguments"]["evidence_ids"] == ["<EVID_1>", "<EVID_0>"]
    replay = CassetteLLM(path, upstream=upstream, volatile_literals=lambda: ["test-b", "run-b"])
    request = messages(new, "test-b", "run-b", "2026-08-09T19:02:04.123456+08:00")
    first = await replay.complete(request, tools)
    assert first.content == "Use " + new[1]
    assert first.tool_calls[0].arguments == {"evidence_ids": new}
    assert first.model_dump_json().encode() == (await replay.complete(request, tools)).model_dump_json().encode()
    with pytest.raises(CassetteMissError) as error:
        await replay.complete(request, [])
    assert error.value.code == "CASSETTE_MISS" and not error.value.retryable
    assert upstream.calls == 1 and path.read_text("utf-8") == recorded
