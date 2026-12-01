import asyncio
import hashlib
import json
import math
import os
import re
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal, Protocol, get_args

import httpx
from pydantic import BaseModel, Field, SecretStr

from .schemas import (
    ActionType,
    CreateIncidentReportInput,
    ExecuteMitigationInput,
    FetchLogsInput,
    QueryDeploymentsInput,
    QueryMetricsInput,
    SearchRunbookInput,
)


class LLMToolCall(BaseModel):
    id: str
    name: str
    arguments: dict[str, Any]


class LLMResponse(BaseModel):
    content: str = ""
    tool_calls: list[LLMToolCall] = Field(default_factory=list)
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    model: str = ""
    finish_reason: str = "stop"


class LLMClientError(RuntimeError):
    def __init__(self, code: str, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class CassetteMissError(LLMClientError):
    def __init__(self):
        super().__init__("CASSETTE_MISS")


class LLMClient(Protocol):
    async def complete(self, messages: list[dict], tools: list[dict]) -> LLMResponse: ...


def get_openai_tool_schemas() -> list[dict]:
    schemas = []
    for name, model, description in (
        ("query_service_metrics", QueryMetricsInput, "Read recent service metrics."),
        ("query_deployments_and_config", QueryDeploymentsInput, "Read releases and configuration."),
        ("fetch_service_logs", FetchLogsInput, "Read untrusted service logs."),
        ("search_runbook", SearchRunbookInput, "Find relevant runbook passages."),
        ("create_incident_report", CreateIncidentReportInput, "Record an evidence-backed report."),
        ("execute_mitigation", ExecuteMitigationInput, "Request an approved service change."),
    ):
        schema = model.model_json_schema()
        for injected in ("thread_id", "tool_call_id", "incident_ref", "approval_id"):
            if injected in schema["properties"]:
                del schema["properties"][injected]
                schema["required"].remove(injected)
        if name == "execute_mitigation":
            schema["properties"]["action"] = {
                "type": "string", "description": "Allowed actions: " + ", ".join(get_args(ActionType))
            }
        schemas.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": schema
        }})
    return schemas


def _reject_json_constant(value: str):
    raise ValueError(f"Invalid JSON constant: {value}")


def _reject_nonfinite_json_number(value: str):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"Non-finite JSON number: {value}")
    return parsed


class OpenAICompatLLM:
    def __init__(
        self, base_url: str, api_key: str, model: str, *, temperature: float = 0.0,
        timeout_seconds: float = 45.0, max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None, backoff_base: float = 0.5,
        extra_body: dict | None = None,
    ):
        if not api_key.strip():
            raise LLMClientError("LLM_API_KEY_MISSING")
        self._key = SecretStr(api_key)
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.temperature = temperature
        self.timeout_seconds = timeout_seconds
        self.max_retries = max(0, max_retries)
        self.transport = transport
        self.backoff_base = backoff_base
        self.extra_body = dict(extra_body or {})

    @staticmethod
    def _parse(payload: dict) -> LLMResponse:
        choice = payload["choices"][0]
        message = choice["message"]
        calls = []
        for call in message.get("tool_calls") or []:
            fn = call["function"]
            try:
                args = json.loads(
                    fn["arguments"],
                    parse_constant=_reject_json_constant,
                    parse_float=_reject_nonfinite_json_number,
                )
            except (ValueError, TypeError):
                args = None
            if not isinstance(args, dict):
                raise LLMClientError("MALFORMED_TOOL_ARGS", retryable=True)
            calls.append(LLMToolCall(id=call["id"], name=fn["name"], arguments=args))
        usage = payload.get("usage") or {}
        return LLMResponse(
            content=message.get("content") or "", tool_calls=calls, model=payload.get("model", ""),
            input_tokens=usage.get("prompt_tokens", 0), output_tokens=usage.get("completion_tokens", 0),
            finish_reason=choice.get("finish_reason") or "stop",
        )

    async def complete(self, messages: list[dict], tools: list[dict]) -> LLMResponse:
        body = {**self.extra_body, "model": self.model, "temperature": self.temperature,
                "messages": messages}
        if tools:
            body.update(tools=tools, tool_choice="auto")
        headers = {"Authorization": "Bearer " + self._key.get_secret_value()}
        async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout_seconds) as client:
            for attempt in range(self.max_retries + 1):
                try:
                    res = await client.post(self.url, json=body, headers=headers)
                except (httpx.TimeoutException, httpx.NetworkError):
                    error = LLMClientError("LLM_TRANSPORT_ERROR", retryable=True)
                except (httpx.HTTPError, ValueError, RuntimeError):
                    error = LLMClientError("LLM_REQUEST_ERROR")
                else:
                    if res.is_success:
                        try:
                            return self._parse(res.json())
                        except LLMClientError:
                            raise
                        except (TypeError, ValueError, IndexError, KeyError, AttributeError):
                            error = LLMClientError("MALFORMED_LLM_RESPONSE")
                    else:
                        error = LLMClientError(
                            f"LLM_HTTP_{res.status_code}", res.status_code == 429 or res.is_server_error
                        )
                if not error.retryable or attempt == self.max_retries:
                    raise error
                await asyncio.sleep(self.backoff_base * 2**attempt)
        raise AssertionError("unreachable")


class ScriptedLLM:
    def __init__(self, responses: list[LLMResponse] | Callable[[list[dict], list[dict]], LLMResponse]):
        self.responses = responses
        self.calls = 0

    async def complete(self, messages: list[dict], tools: list[dict]) -> LLMResponse:
        index = self.calls
        self.calls += 1
        if callable(self.responses):
            return self.responses(messages, tools)
        if index >= len(self.responses):
            raise LLMClientError("SCRIPT_EXHAUSTED")
        return self.responses[index]


EVIDENCE_ID = re.compile(r"ev:[A-Za-z0-9_]+:[0-9a-f]{8}")
_TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:?\d\d)?")
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
_PLACEHOLDER = re.compile(r"<EVID_\d+>")


def _map_strings(value, transform):
    if isinstance(value, str):
        return transform(value)
    if isinstance(value, dict):
        return {k: _map_strings(v, transform) for k, v in value.items()}
    if isinstance(value, list):
        return [_map_strings(item, transform) for item in value]
    return value


def _response_strings(data: dict, transform) -> dict:
    data = {**data, "content": transform(data["content"])}
    data["tool_calls"] = [
        {**call, "arguments": _map_strings(call["arguments"], transform)}
        for call in data["tool_calls"]
    ]
    return data


def _cassette_messages(messages):
    canonical = []
    for message in messages:
        if message.get("role") == "assistant" and message.get("tool_calls"):
            calls = []
            for call in message["tool_calls"]:
                function = call["function"]
                arguments = function["arguments"]
                try:
                    payload = json.loads(arguments)
                except (TypeError, ValueError):
                    pass
                else:
                    arguments = json.dumps(payload, sort_keys=True, ensure_ascii=False)
                calls.append({**call, "function": {**function, "arguments": arguments}})
            message = {**message, "tool_calls": calls}
        if message.get("role") == "tool" and isinstance(message.get("content"), str):
            try:
                result = json.loads(message["content"])
            except ValueError:
                result = None
            if isinstance(result, dict):
                data = result.get("data")
                if isinstance(data, dict):
                    for label in ("incident", "audit"):
                        row = data.get(label)
                        if isinstance(row, dict) and re.fullmatch(
                            "[a-f0-9]{64}", str(row.get("idempotency_key", ""))
                        ):
                            row["idempotency_key"] = "<MUTATION_KEY>"
                message = {**message, "content": json.dumps(result, sort_keys=True, ensure_ascii=False)}
        canonical.append(message)
    return canonical


class CassetteLLM:
    def __init__(
        self, cassette_path: Path, *, mode: Literal["replay", "record", "record_or_replay"] = "replay",
        upstream: LLMClient | None = None, model_key: str = "default",
        volatile_literals: Callable[[], list[str]] | None = None,
    ):
        if mode not in {"replay", "record", "record_or_replay"}:
            raise ValueError("Unknown cassette mode")
        self.path = Path(cassette_path)
        self.mode = mode
        self.upstream = upstream
        self.model_key = model_key
        self.volatile_literals = volatile_literals
        self._ids = ContextVar("cassette_ids", default=())
        self._lock = asyncio.Lock()

    def set_volatile(self, thread_id: str, run_id: str):
        self._ids.set((thread_id, run_id))

    def _read(self):
        return json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}

    def _write(self, entries):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w", dir=self.path.parent, encoding="utf-8", newline="\n", delete=False
        ) as tmp:
            tmp_path = Path(tmp.name)
            try:
                json.dump(entries, tmp, sort_keys=True, ensure_ascii=False)
            finally:
                tmp.close()
            try:
                os.replace(tmp_path, self.path)
            finally:
                tmp_path.unlink(missing_ok=True)

    async def complete(self, messages: list[dict], tools: list[dict]) -> LLMResponse:
        key_messages = _cassette_messages(messages)
        observed = dict.fromkeys(EVIDENCE_ID.findall(json.dumps(key_messages, ensure_ascii=False)))
        placeholders = {eid: f"<EVID_{i}>" for i, eid in enumerate(observed)}
        ids = self._ids.get() or (self.volatile_literals() if self.volatile_literals else ())
        literals = sorted(zip(ids, ("<THREAD_ID>", "<RUN_ID>")), key=lambda p: -len(p[0]))

        def mask_evidence(s):
            return EVIDENCE_ID.sub(lambda m: placeholders.get(m[0], m[0]), s)

        def normalize(s):
            s = mask_evidence(s)
            for literal, label in literals:
                if literal:
                    s = s.replace(literal, label)
            return _UUID.sub("<UUID>", _TIMESTAMP.sub("<TS>", s))

        request = {"model_key": self.model_key, "messages": _map_strings(key_messages, normalize),
                   "tools": _map_strings(tools, normalize)}
        key = hashlib.sha256(json.dumps(
            request, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()).hexdigest()
        async with self._lock:
            entries = self._read()
            if key in entries:
                actual = {v: k for k, v in placeholders.items()}
                data = _response_strings(entries[key], lambda s: _PLACEHOLDER.sub(
                    lambda m: actual.get(m[0], m[0]), s
                ))
                return LLMResponse.model_validate(data)
            if self.mode == "replay":
                raise CassetteMissError()
            if self.upstream is None:
                raise LLMClientError("CASSETTE_UPSTREAM_MISSING")
            response = await self.upstream.complete(messages, tools)
            entries = self._read()
            entries[key] = _response_strings(response.model_dump(), mask_evidence)
            self._write(entries)
            return response
