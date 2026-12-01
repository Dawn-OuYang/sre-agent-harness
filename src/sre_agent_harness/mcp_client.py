import asyncio
import json
from typing import Any
from uuid import UUID

import httpx
import psycopg
from mcp.client.client import Client
from mcp.server.mcpserver import MCPServer
from mcp.shared.exceptions import MCPError

from .mcp_tools import lookup_idempotency_result, make_evidence_id
from .policy_guard import compute_args_hash, compute_idempotency_key
from .schemas import ToolError, ToolResult

IDEMPOTENT_MUTATION_TOOLS = {"create_incident_report", "execute_mitigation"}


def _extract_retryable_transport_msg(exc: BaseException) -> str | None:
    if isinstance(exc, (TimeoutError, httpx.TimeoutException, OSError, ConnectionError)):
        return f"{type(exc).__name__}: {exc}"
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            found = _extract_retryable_transport_msg(sub)
            if found is not None:
                return found
        return None
    err_name = type(exc).__name__
    if "Timeout" in err_name or "Connect" in err_name:
        return f"{err_name}: {exc}"
    return None


def _parse_call_tool_result(tool_name: str, raw: Any) -> ToolResult:
    payload: dict[str, Any] | None = getattr(raw, "structured_content", None)
    if payload is None and getattr(raw, "content", None):
        first = raw.content[0]
        text = getattr(first, "text", None)
        if isinstance(text, str):
            try:
                loaded = json.loads(text)
                if isinstance(loaded, dict):
                    payload = loaded
            except json.JSONDecodeError:
                payload = None

    if isinstance(payload, dict) and "ok" in payload and "evidence_id" in payload:
        return ToolResult.model_validate(payload)

    text_msg = ""
    if getattr(raw, "content", None):
        text_msg = getattr(raw.content[0], "text", "") or str(raw.content[0])
    return ToolResult(
        ok=False,
        data=None,
        error=ToolError(
            code="MCP_SCHEMA_OR_EXECUTION_ERROR",
            retryable=False,
            hint=text_msg[:500] or f"Tool '{tool_name}' returned non-structured error.",
        ),
        evidence_id=make_evidence_id(tool_name, {"error": text_msg[:120]}),
        trust="trusted",
    )


class ResilientMCPClient:
    def __init__(
        self,
        target: MCPServer | str,
        *,
        dsn: str | None = None,
        timeout_seconds: float = 10.0,
        max_attempts: int = 3,
        backoff_schedule: tuple[float, ...] = (0.5, 1.0, 2.0),
    ) -> None:
        self.target = target
        self.dsn = dsn
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max(1, max_attempts)
        self.backoff_schedule = backoff_schedule

    async def list_tools(self) -> list[str]:
        async with Client(self.target, read_timeout_seconds=self.timeout_seconds) as client:
            res = await client.list_tools()
            return [t.name for t in res.tools]

    async def _try_idempotent_recovery(
        self, tool_name: str, arguments: dict[str, Any]
    ) -> tuple[ToolResult | None, str | None]:
        if not self.dsn or tool_name not in IDEMPOTENT_MUTATION_TOOLS:
            return None, None
        thread_id = arguments.get("thread_id")
        tool_call_id = arguments.get("tool_call_id")
        if not isinstance(thread_id, str) or not isinstance(tool_call_id, str):
            return None, None
        idem_key = compute_idempotency_key(thread_id, tool_call_id)
        if tool_name == "execute_mitigation":
            service = arguments.get("service")
            action = arguments.get("action")
            params = arguments.get("params")
            if not isinstance(service, str) or not isinstance(action, str):
                return None, None
            if not isinstance(params, dict):
                return None, None
            try:
                approval_id = str(UUID(str(arguments.get("approval_id"))))
                args_hash = compute_args_hash(service, action, params)
            except (TypeError, ValueError):
                return None, None
            expected_identity = {
                "thread_id": thread_id,
                "service": service,
                "action": action,
                "approval_id": approval_id,
                "args_hash": args_hash,
            }
        else:
            expected_identity = {
                key: arguments.get(key)
                for key in ("thread_id", "service", "incident_ref", "root_cause_code")
            }
        lookup_budget = min(2.0, max(0.5, self.timeout_seconds / 2.0))
        try:
            status, found = await asyncio.wait_for(
                asyncio.to_thread(
                    lookup_idempotency_result,
                    self.dsn,
                    tool_name,
                    idem_key,
                    expected_identity=expected_identity,
                    timeout_seconds=lookup_budget,
                ),
                timeout=lookup_budget + 0.5,
            )
        except (psycopg.Error, TimeoutError, OSError) as exc:
            return None, f"{type(exc).__name__}: {exc}"

        if status == "conflict":
            return ToolResult(
                ok=False,
                error=ToolError(
                    code="IDEMPOTENCY_KEY_CONFLICT",
                    retryable=False,
                    hint="Stored result belongs to a different request with the same idempotency key.",
                ),
                evidence_id=make_evidence_id(tool_name, {"conflict": idem_key}),
                trust="trusted",
            ), None
        if found is None:
            return None, None
        found["recovered_after_timeout"] = True
        return (
            ToolResult(
                ok=True,
                data=found,
                error=None,
                evidence_id=make_evidence_id(tool_name, found),
                trust="trusted",
            ),
            None,
        )

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> ToolResult:
        last_error: ToolResult | None = None
        last_lookup_err: str | None = None

        for attempt in range(1, self.max_attempts + 1):
            if attempt > 1:
                recovered, lookup_err = await self._try_idempotent_recovery(tool_name, arguments)
                if lookup_err:
                    last_lookup_err = lookup_err
                if recovered is not None:
                    return recovered

            try:
                async with Client(
                    self.target,
                    read_timeout_seconds=self.timeout_seconds,
                ) as client:
                    raw = await asyncio.wait_for(
                        client.call_tool(
                            tool_name,
                            arguments,
                            read_timeout_seconds=self.timeout_seconds,
                        ),
                        timeout=self.timeout_seconds,
                    )
                parsed = _parse_call_tool_result(tool_name, raw)
                if parsed.ok:
                    return parsed
                last_error = parsed
                if not parsed.error or not parsed.error.retryable:
                    return parsed
            except (
                TimeoutError,
                httpx.TimeoutException,
                OSError,
                ConnectionError,
                ExceptionGroup,
                MCPError,
                httpx.HTTPError,
                ValueError,
                TypeError,
                RuntimeError,
            ) as exc:
                transport_msg = _extract_retryable_transport_msg(exc)
                if transport_msg is not None:
                    recovered, lookup_err = await self._try_idempotent_recovery(
                        tool_name, arguments
                    )
                    if lookup_err:
                        last_lookup_err = lookup_err
                    if recovered is not None:
                        return recovered
                    last_error = ToolResult(
                        ok=False,
                        data=None,
                        error=ToolError(
                            code="MCP_TIMEOUT_OR_TRANSPORT",
                            retryable=True,
                            hint=f"Attempt {attempt} failed: {transport_msg}",
                        ),
                        evidence_id=make_evidence_id(
                            tool_name, {"attempt": attempt, "err": transport_msg}
                        ),
                        trust="trusted",
                    )
                else:
                    last_error = ToolResult(
                        ok=False,
                        data=None,
                        error=ToolError(
                            code="MCP_CLIENT_ERROR",
                            retryable=False,
                            hint=f"{type(exc).__name__}: {exc}",
                        ),
                        evidence_id=make_evidence_id(tool_name, {"err": type(exc).__name__}),
                        trust="trusted",
                    )
                    return last_error

            if attempt < self.max_attempts:
                delay = self.backoff_schedule[min(attempt - 1, len(self.backoff_schedule) - 1)]
                await asyncio.sleep(delay)

        if last_lookup_err and tool_name in IDEMPOTENT_MUTATION_TOOLS:
            return ToolResult(
                ok=False,
                data=None,
                error=ToolError(
                    code="IDEMPOTENCY_LOOKUP_FAILED",
                    retryable=True,
                    hint=f"Mutation outcome unconfirmed; idempotency lookup failed: {last_lookup_err}",
                ),
                evidence_id=make_evidence_id(tool_name, {"lookup_err": last_lookup_err[:120]}),
                trust="trusted",
            )
        assert last_error is not None
        return last_error
