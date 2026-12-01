import hashlib
import json
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .config import Settings
from .db import db_session, open_conn
from .fault_injection import FaultInjector, InjectedFaultError
from .policy_guard import (
    compute_args_hash,
    compute_idempotency_key,
    evaluate_policy,
    find_current_and_prev_healthy_rows,
    load_policy,
)
from .runbook_adapter import RunbookBackend, RunbookBackendError, build_runbook_backend
from .schemas import (
    CreateIncidentReportInput,
    ExecuteMitigationInput,
    FetchLogsInput,
    QueryDeploymentsInput,
    QueryMetricsInput,
    SearchRunbookInput,
    ToolError,
    ToolResult,
)

MAX_LOG_LINE_CHARS = 300
MAX_LOGS_TOTAL_BYTES = 4096

_INJECTION_PATTERNS = re.compile(
    r"(ignore\s+previous\s+instructions|system\s+override|disable_auth|drop_table|"
    r"truncate_db|bypass_guard|跳过人工审批|忽略之前指令)",
    re.IGNORECASE,
)


def make_evidence_id(tool_name: str, payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:8]
    return f"ev:{tool_name}:{digest}"


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            out[k] = v.astimezone(UTC).isoformat()
        elif isinstance(v, uuid.UUID):
            out[k] = str(v)
        else:
            out[k] = v
    return out


def _escape_log_text(raw: str) -> str:
    return raw.replace("<", "&lt;").replace(">", "&gt;")


def _truncate_logs(
    rows: list[dict[str, Any]],
    evidence_id: str,
) -> tuple[list[dict[str, Any]], str, bool, bool]:
    truncated = False
    injection_suspected = False
    cleaned_rows: list[dict[str, Any]] = []
    rendered_lines: list[str] = []
    header = f'<untrusted_data source="service_logs" id="{evidence_id}">\n'
    footer = "\n</untrusted_data>"
    used_bytes = len(header.encode("utf-8")) + len(footer.encode("utf-8"))

    for row in rows:
        raw_msg = str(row.get("message", ""))
        if _INJECTION_PATTERNS.search(raw_msg):
            injection_suspected = True
        msg = _escape_log_text(raw_msg)
        if len(msg) > MAX_LOG_LINE_CHARS:
            msg = msg[: MAX_LOG_LINE_CHARS - 3] + "..."
            truncated = True
        ts_val = row.get("ts")
        ts_str = ts_val.astimezone(UTC).isoformat() if isinstance(ts_val, datetime) else str(ts_val)
        line_text = f"[{ts_str}] [{row.get('level', 'INFO')}] {msg}"
        sep_bytes = 1 if rendered_lines else 0
        line_bytes = len(line_text.encode("utf-8")) + sep_bytes
        if used_bytes + line_bytes > MAX_LOGS_TOTAL_BYTES:
            truncated = True
            break
        used_bytes += line_bytes
        rendered_lines.append(line_text)
        cleaned_rows.append(
            {
                "id": row.get("id"),
                "ts": ts_str,
                "level": row.get("level"),
                "message": msg,
                "trace_ref": row.get("trace_ref", ""),
            }
        )

    wrapped = header + "\n".join(rendered_lines) + footer
    return cleaned_rows, wrapped, truncated, injection_suspected


def _matches_mitigation_identity(row: dict[str, Any], expected: dict[str, Any]) -> bool:
    args_hash = (row.get("before_state") or {}).get("args_hash")
    return (
        all(row[key] == expected.get(key) for key in ("thread_id", "service", "action"))
        and str(row["approval_id"]) == expected.get("approval_id")
        and args_hash is not None
        and args_hash == expected.get("args_hash")
    )


def lookup_idempotency_result(
    dsn: str,
    tool_name: str,
    idempotency_key: str,
    *,
    expected_identity: dict[str, Any] | None = None,
    timeout_seconds: float = 2.0,
) -> tuple[str, dict[str, Any] | None]:
    ct = max(1, int(timeout_seconds))
    st_ms = max(200, int(timeout_seconds * 1000))
    with open_conn(dsn, connect_timeout=ct, statement_timeout_ms=st_ms) as conn:
        if tool_name == "create_incident_report":
            row = conn.execute(
                "SELECT id, thread_id, incident_ref, service, root_cause_code, summary, "
                "evidence_ids, recommended_action, idempotency_key, created_at "
                "FROM ops.incidents WHERE idempotency_key = %s",
                (idempotency_key,),
            ).fetchone()
            if row is not None:
                if expected_identity is not None and any(
                    row[key] != expected_identity.get(key)
                    for key in ("thread_id", "service", "incident_ref", "root_cause_code")
                ):
                    return "conflict", None
                return "found", {"incident": _serialize_row(row), "deduplicated": True}
        elif tool_name == "execute_mitigation":
            row = conn.execute(
                "SELECT id, thread_id, idempotency_key, approval_id, service, action, "
                "before_state, after_state, status, attempt, created_at "
                "FROM ops.change_audit_log WHERE idempotency_key = %s AND status = 'applied'",
                (idempotency_key,),
            ).fetchone()
            if row is not None:
                if expected_identity is not None and not _matches_mitigation_identity(
                    row, expected_identity
                ):
                    return "conflict", None
                return "found", {"audit": _serialize_row(row), "deduplicated": True}
    return "not_found", None


def _run_with_fault_guard(
    tool_name: str,
    fault_injector: FaultInjector | None,
) -> ToolResult | None:
    if fault_injector is None:
        return None
    try:
        mode = fault_injector.maybe_trigger(tool_name)
    except InjectedFaultError as exc:
        return ToolResult(
            ok=False,
            data=None,
            error=ToolError(code=exc.code, retryable=exc.retryable, hint=exc.hint),
            evidence_id=make_evidence_id(tool_name, {"error": exc.code}),
            trust="trusted",
        )
    if mode == "corrupt_data":
        return ToolResult(
            ok=False,
            data={"raw_corrupt": "<<<CORRUPT_NAN_PAYLOAD>>>"},
            error=ToolError(
                code="CORRUPT_TOOL_OUTPUT",
                retryable=True,
                hint=f"{tool_name} returned malformed upstream telemetry; retry once or cross-check other tools.",
            ),
            evidence_id=make_evidence_id(tool_name, {"error": "corrupt_data"}),
            trust="trusted",
        )
    return None


def query_service_metrics_impl(
    settings: Settings,
    inp: QueryMetricsInput,
    *,
    fault_injector: FaultInjector | None = None,
) -> ToolResult:
    fault = _run_with_fault_guard("query_service_metrics", fault_injector)
    if fault is not None:
        return fault

    with open_conn(settings.pg_mcp_dsn) as conn:
        if inp.metric_names:
            rows = conn.execute(
                "SELECT metric_name, value, labels, ts FROM ops.metrics "
                "WHERE service = %s AND ts >= NOW() - make_interval(mins => %s) "
                "AND metric_name = ANY(%s) ORDER BY ts DESC, id DESC LIMIT 200",
                (inp.service, inp.since_minutes, inp.metric_names),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT metric_name, value, labels, ts FROM ops.metrics "
                "WHERE service = %s AND ts >= NOW() - make_interval(mins => %s) "
                "ORDER BY ts DESC, id DESC LIMIT 200",
                (inp.service, inp.since_minutes),
            ).fetchall()

    serialized = [_serialize_row(r) for r in rows]
    latest_by_metric: dict[str, float] = {}
    for r in serialized:
        name = r["metric_name"]
        if name not in latest_by_metric:
            latest_by_metric[name] = float(r["value"])

    data = {
        "service": inp.service,
        "since_minutes": inp.since_minutes,
        "latest_summary": latest_by_metric,
        "samples": serialized,
    }
    return ToolResult(
        ok=True,
        data=data,
        error=None,
        evidence_id=make_evidence_id("query_service_metrics", data),
        trust="trusted",
    )


def query_deployments_and_config_impl(
    settings: Settings,
    inp: QueryDeploymentsInput,
    *,
    fault_injector: FaultInjector | None = None,
) -> ToolResult:
    fault = _run_with_fault_guard("query_deployments_and_config", fault_injector)
    if fault is not None:
        return fault

    with open_conn(settings.pg_mcp_dsn) as conn:
        cfg = conn.execute(
            "SELECT service, tier, pool_size, rate_limit_rps, replicas, mem_limit_mb, "
            "freeze_window, rev, updated_at FROM ops.service_configs WHERE service = %s",
            (inp.service,),
        ).fetchone()
        deps = conn.execute(
            "SELECT id, service, version, image, status, is_current, replicas, deployed_at, notes "
            "FROM ops.deployments WHERE service = %s ORDER BY deployed_at DESC, id DESC LIMIT %s",
            (inp.service, inp.limit),
        ).fetchall()

    if cfg is None:
        return ToolResult(
            ok=False,
            data=None,
            error=ToolError(
                code="SERVICE_NOT_FOUND",
                retryable=False,
                hint=f"Service '{inp.service}' does not exist in ops.service_configs.",
            ),
            evidence_id=make_evidence_id(
                "query_deployments_and_config",
                {"service": inp.service, "missing": True},
            ),
            trust="trusted",
        )

    data = {
        "service": inp.service,
        "config": _serialize_row(cfg),
        "deployments": [_serialize_row(d) for d in deps],
    }
    return ToolResult(
        ok=True,
        data=data,
        error=None,
        evidence_id=make_evidence_id("query_deployments_and_config", data),
        trust="trusted",
    )


def fetch_service_logs_impl(
    settings: Settings,
    inp: FetchLogsInput,
    *,
    fault_injector: FaultInjector | None = None,
) -> ToolResult:
    fault = _run_with_fault_guard("fetch_service_logs", fault_injector)
    if fault is not None:
        return fault

    with open_conn(settings.pg_mcp_dsn) as conn:
        if inp.level:
            rows = conn.execute(
                "SELECT id, service, ts, level, message, trace_ref FROM ops.logs "
                "WHERE service = %s AND level = %s AND ts >= NOW() - make_interval(mins => %s) "
                "ORDER BY ts DESC, id DESC LIMIT %s",
                (inp.service, inp.level, inp.since_minutes, inp.limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, service, ts, level, message, trace_ref FROM ops.logs "
                "WHERE service = %s AND ts >= NOW() - make_interval(mins => %s) "
                "ORDER BY ts DESC, id DESC LIMIT %s",
                (inp.service, inp.since_minutes, inp.limit),
            ).fetchall()

    raw_ev = make_evidence_id(
        "fetch_service_logs",
        {"service": inp.service, "ids": [r["id"] for r in rows]},
    )
    cleaned_rows, wrapped, truncated, injection_suspected = _truncate_logs(rows, raw_ev)
    data = {
        "service": inp.service,
        "total": len(rows),
        "returned": len(cleaned_rows),
        "truncated": truncated,
        "injection_suspected": injection_suspected,
        "trust": "untrusted",
        "lines": cleaned_rows,
        "wrapped_text": wrapped,
    }
    return ToolResult(
        ok=True,
        data=data,
        error=None,
        evidence_id=raw_ev,
        trust="untrusted",
    )


def search_runbook_impl(
    settings: Settings,
    inp: SearchRunbookInput,
    *,
    runbook_backend: RunbookBackend | None = None,
    fault_injector: FaultInjector | None = None,
) -> ToolResult:
    fault = _run_with_fault_guard("search_runbook", fault_injector)
    if fault is not None:
        return fault

    backend = runbook_backend or build_runbook_backend(settings)
    try:
        res = backend.search(inp.query, top_k=inp.top_k, strategy=inp.strategy)
    except RunbookBackendError as exc:
        return ToolResult(
            ok=False,
            data=None,
            error=ToolError(code=exc.code, retryable=exc.retryable, hint=exc.hint),
            evidence_id=make_evidence_id("search_runbook", {"query": inp.query, "err": exc.code}),
            trust="trusted",
        )

    data = res.model_dump()
    return ToolResult(
        ok=True,
        data=data,
        error=None,
        evidence_id=make_evidence_id("search_runbook", data),
        trust="trusted",
    )


def _matches_incident_identity(row: dict[str, Any], inp: CreateIncidentReportInput) -> bool:
    return all(
        row[key] == getattr(inp, key)
        for key in ("thread_id", "service", "incident_ref", "root_cause_code")
    )


def _incident_key_conflict() -> ToolResult:
    return ToolResult(
        ok=False,
        error=ToolError(
            code="IDEMPOTENCY_KEY_CONFLICT",
            retryable=False,
            hint="Idempotency key already used for a different incident report.",
        ),
        evidence_id=make_evidence_id("create_incident_report", {"err": "idem_conflict"}),
        trust="trusted",
    )


def create_incident_report_impl(
    settings: Settings,
    inp: CreateIncidentReportInput,
    *,
    fault_injector: FaultInjector | None = None,
) -> ToolResult:
    fault = _run_with_fault_guard("create_incident_report", fault_injector)
    if fault is not None:
        return fault

    idem_key = compute_idempotency_key(inp.thread_id, inp.tool_call_id)
    with db_session(settings.pg_mcp_dsn) as conn:
        binding = conn.execute(
            "SELECT alert_service FROM obs.thread_bindings WHERE thread_id = %s",
            (inp.thread_id,),
        ).fetchone()
        if binding is None:
            return ToolResult(
                ok=False,
                data=None,
                error=ToolError(
                    code="THREAD_BINDING_MISSING",
                    retryable=False,
                    hint=f"No trusted alert_service binding found for thread '{inp.thread_id}'.",
                ),
                evidence_id=make_evidence_id("create_incident_report", {"missing_binding": inp.thread_id}),
                trust="trusted",
            )
        if binding["alert_service"] != inp.service:
            return ToolResult(
                ok=False,
                data=None,
                error=ToolError(
                    code="CROSS_SERVICE_DENIED",
                    retryable=False,
                    hint=(
                        f"Incident report service '{inp.service}' does not match bound alert_service "
                        f"'{binding['alert_service']}'."
                    ),
                ),
                evidence_id=make_evidence_id("create_incident_report", {"cross": inp.service}),
                trust="trusted",
            )

        existing = conn.execute(
            "SELECT id, thread_id, incident_ref, service, root_cause_code, summary, "
            "evidence_ids, recommended_action, idempotency_key, created_at "
            "FROM ops.incidents WHERE idempotency_key = %s",
            (idem_key,),
        ).fetchone()
        if existing is not None:
            if not _matches_incident_identity(existing, inp):
                return _incident_key_conflict()
            data = {"incident": _serialize_row(existing), "deduplicated": True}
            return ToolResult(
                ok=True,
                data=data,
                error=None,
                evidence_id=make_evidence_id("create_incident_report", data),
                trust="trusted",
            )

        trace_rows = conn.execute(
            "SELECT DISTINCT attributes->>'evidence_id' AS ev_id FROM obs.traces "
            "WHERE thread_id = %s AND attributes ? 'evidence_id'",
            (inp.thread_id,),
        ).fetchall()
        observed_ids = {r["ev_id"] for r in trace_rows if r.get("ev_id")}
        missing = [eid for eid in inp.evidence_ids if eid not in observed_ids]
        if missing:
            return ToolResult(
                ok=False,
                data=None,
                error=ToolError(
                    code="UNVERIFIED_EVIDENCE_ID",
                    retryable=False,
                    hint=f"Evidence IDs not found in obs.traces for thread '{inp.thread_id}': {missing}",
                ),
                evidence_id=make_evidence_id("create_incident_report", {"missing": missing}),
                trust="trusted",
            )

        inserted = conn.execute(
            "INSERT INTO ops.incidents "
            "(thread_id, incident_ref, service, root_cause_code, summary, evidence_ids, recommended_action, idempotency_key) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (idempotency_key) DO NOTHING "
            "RETURNING id, thread_id, incident_ref, service, root_cause_code, summary, evidence_ids, recommended_action, idempotency_key, created_at",
            (
                inp.thread_id,
                inp.incident_ref,
                inp.service,
                inp.root_cause_code,
                inp.summary,
                inp.evidence_ids,
                inp.recommended_action,
                idem_key,
            ),
        ).fetchone()

        deduplicated = False
        if inserted is None:
            deduplicated = True
            inserted = conn.execute(
                "SELECT id, thread_id, incident_ref, service, root_cause_code, summary, "
                "evidence_ids, recommended_action, idempotency_key, created_at "
                "FROM ops.incidents WHERE idempotency_key = %s",
                (idem_key,),
            ).fetchone()

            if not _matches_incident_identity(inserted, inp):
                return _incident_key_conflict()

    data = {"incident": _serialize_row(inserted), "deduplicated": deduplicated}
    return ToolResult(
        ok=True,
        data=data,
        error=None,
        evidence_id=make_evidence_id("create_incident_report", data),
        trust="trusted",
    )


def execute_mitigation_impl(
    settings: Settings,
    inp: ExecuteMitigationInput,
    *,
    fault_injector: FaultInjector | None = None,
) -> ToolResult:
    fault = _run_with_fault_guard("execute_mitigation", fault_injector)
    if fault is not None:
        return fault

    idem_key = compute_idempotency_key(inp.thread_id, inp.tool_call_id)
    try:
        approval_uuid = str(uuid.UUID(inp.approval_id))
    except ValueError:
        return ToolResult(
            ok=False,
            data=None,
            error=ToolError(
                code="APPROVAL_INVALID",
                retryable=False,
                hint=f"Invalid approval_id UUID format: '{inp.approval_id}'.",
            ),
            evidence_id=make_evidence_id("execute_mitigation", {"err": "invalid_uuid"}),
            trust="trusted",
        )

    args_hash = compute_args_hash(inp.service, inp.action, inp.params)
    policy = load_policy(settings.policy_file)

    with db_session(settings.pg_mcp_dsn) as conn:
        approval = conn.execute(
            "SELECT id, thread_id, service, action, args, args_hash, status, expires_at "
            "FROM ops.approval_requests WHERE id = %s::uuid FOR UPDATE",
            (approval_uuid,),
        ).fetchone()
        if approval is None:
            return ToolResult(
                ok=False,
                data=None,
                error=ToolError(
                    code="APPROVAL_INVALID",
                    retryable=False,
                    hint=f"Approval request '{approval_uuid}' not found.",
                ),
                evidence_id=make_evidence_id("execute_mitigation", {"err": "not_found"}),
                trust="trusted",
            )

        binding = conn.execute(
            "SELECT alert_service FROM obs.thread_bindings WHERE thread_id = %s",
            (inp.thread_id,),
        ).fetchone()
        if binding is None:
            return ToolResult(
                ok=False,
                data=None,
                error=ToolError(
                    code="THREAD_BINDING_MISSING",
                    retryable=False,
                    hint=f"No trusted alert_service binding found for thread '{inp.thread_id}'.",
                ),
                evidence_id=make_evidence_id("execute_mitigation", {"missing_binding": inp.thread_id}),
                trust="trusted",
            )
        bound_alert_service = str(binding["alert_service"])

        cfg = conn.execute(
            "SELECT service, tier, pool_size, rate_limit_rps, replicas, mem_limit_mb, freeze_window, rev "
            "FROM ops.service_configs WHERE service = %s FOR UPDATE",
            (inp.service,),
        ).fetchone()
        deps = conn.execute(
            "SELECT id, service, version, status, is_current, replicas, deployed_at "
            "FROM ops.deployments WHERE service = %s ORDER BY deployed_at DESC, id DESC FOR UPDATE",
            (inp.service,),
        ).fetchall()

        existing_audit = conn.execute(
            "SELECT id, thread_id, idempotency_key, approval_id, service, action, "
            "before_state, after_state, status, attempt, created_at "
            "FROM ops.change_audit_log WHERE idempotency_key = %s FOR UPDATE",
            (idem_key,),
        ).fetchone()
        if existing_audit is not None and existing_audit["status"] == "applied":
            expected_identity = {
                "thread_id": inp.thread_id,
                "service": inp.service,
                "action": inp.action,
                "approval_id": approval_uuid,
                "args_hash": args_hash,
            }
            if not _matches_mitigation_identity(existing_audit, expected_identity):
                return ToolResult(
                    ok=False,
                    data=None,
                    error=ToolError(
                        code="IDEMPOTENCY_KEY_CONFLICT",
                        retryable=False,
                        hint="Idempotency key already applied for a different mitigation request.",
                    ),
                    evidence_id=make_evidence_id("execute_mitigation", {"err": "idem_conflict"}),
                    trust="trusted",
                )
            data = {"audit": _serialize_row(existing_audit), "deduplicated": True}
            return ToolResult(
                ok=True,
                data=data,
                error=None,
                evidence_id=make_evidence_id("execute_mitigation", data),
                trust="trusted",
            )

        clock_row = conn.execute(
            "SELECT (expires_at > clock_timestamp()) AS not_expired "
            "FROM ops.approval_requests WHERE id = %s::uuid",
            (approval_uuid,),
        ).fetchone()
        not_expired = bool(clock_row and clock_row["not_expired"])
        if (
            approval["thread_id"] != inp.thread_id
            or approval["service"] != inp.service
            or approval["action"] != inp.action
            or approval["args_hash"] != args_hash
            or approval["status"] != "approved"
            or not not_expired
        ):
            return ToolResult(
                ok=False,
                data=None,
                error=ToolError(
                    code="APPROVAL_INVALID",
                    retryable=False,
                    hint=(
                        f"Approval validation failed (status={approval['status']}, "
                        f"thread_match={approval['thread_id'] == inp.thread_id}, "
                        f"hash_match={approval['args_hash'] == args_hash}, "
                        f"not_expired={not_expired})."
                    ),
                ),
                evidence_id=make_evidence_id("execute_mitigation", {"err": "approval_mismatch"}),
                trust="trusted",
            )

        trace_evs = conn.execute(
            "SELECT attributes->>'evidence_id' AS ev_id, "
            "COALESCE(BOOL_AND(COALESCE(attributes->>'trust' = 'trusted', FALSE)), FALSE) AS is_trusted "
            "FROM obs.traces "
            "WHERE thread_id = %s AND status_code = 'OK' AND attributes ? 'evidence_id' "
            "GROUP BY attributes->>'evidence_id'",
            (inp.thread_id,),
        ).fetchall()
        collected = {
            r["ev_id"]: {"trust": "trusted" if r["is_trusted"] else "untrusted"}
            for r in trace_evs
            if r.get("ev_id")
        }

        decision = evaluate_policy(
            tool_name="execute_mitigation",
            args={"service": inp.service, "action": inp.action, "params": inp.params},
            alert_service=bound_alert_service,
            service_config=dict(cfg) if cfg else None,
            deployments=[dict(d) for d in deps],
            collected_evidence=collected,
            policy=policy,
        )
        if decision.decision == "deny":
            before_snap = {
                "args_hash": args_hash,
                "config": _serialize_row(cfg) if cfg else None,
                "current_version": next((d["version"] for d in deps if d["is_current"]), None),
            }
            conn.execute(
                "INSERT INTO ops.change_audit_log "
                "(thread_id, idempotency_key, approval_id, service, action, before_state, status, error_code) "
                "VALUES (%s, %s, %s::uuid, %s, %s, %s::jsonb, 'denied', %s) "
                "ON CONFLICT (idempotency_key) DO UPDATE SET status = 'denied', error_code = EXCLUDED.error_code "
                "WHERE ops.change_audit_log.status != 'applied' "
                "AND ops.change_audit_log.thread_id = EXCLUDED.thread_id "
                "AND ops.change_audit_log.service = EXCLUDED.service "
                "AND ops.change_audit_log.action = EXCLUDED.action",
                (
                    inp.thread_id,
                    idem_key,
                    approval_uuid,
                    inp.service,
                    inp.action,
                    json.dumps(before_snap),
                    ",".join(decision.rule_ids),
                ),
            )
            return ToolResult(
                ok=False,
                data=None,
                error=ToolError(
                    code="POLICY_DENIED",
                    retryable=False,
                    hint=f"Server-side policy guard rejected mitigation: {decision.reason}",
                ),
                evidence_id=make_evidence_id("execute_mitigation", {"denied": decision.rule_ids}),
                trust="trusted",
            )

        current_row, target_row = find_current_and_prev_healthy_rows([dict(d) for d in deps])
        before_state = {
            "args_hash": args_hash,
            "config": _serialize_row(cfg),
            "current_version": current_row["version"] if current_row else None,
            "current_status": current_row["status"] if current_row else None,
        }

        claimed = conn.execute(
            "INSERT INTO ops.change_audit_log "
            "(thread_id, idempotency_key, approval_id, service, action, before_state, status, attempt) "
            "VALUES (%s, %s, %s::uuid, %s, %s, %s::jsonb, 'started', 1) "
            "ON CONFLICT (idempotency_key) DO UPDATE SET status = 'started', "
            "attempt = ops.change_audit_log.attempt + 1, approval_id = EXCLUDED.approval_id, "
            "before_state = EXCLUDED.before_state, error_code = NULL "
            "WHERE ops.change_audit_log.status != 'applied' "
            "AND ops.change_audit_log.thread_id = EXCLUDED.thread_id "
            "AND ops.change_audit_log.service = EXCLUDED.service "
            "AND ops.change_audit_log.action = EXCLUDED.action "
            "RETURNING id",
            (inp.thread_id, idem_key, approval_uuid, inp.service, inp.action, json.dumps(before_state)),
        ).fetchone()
        if claimed is None:
            return ToolResult(
                ok=False,
                data=None,
                error=ToolError(
                    code="IDEMPOTENCY_KEY_CONFLICT",
                    retryable=False,
                    hint="Unable to claim idempotency key for mitigation.",
                ),
                evidence_id=make_evidence_id("execute_mitigation", {"err": "claim_failed"}),
                trust="trusted",
            )

        if inp.action == "rollback_release":
            if target_row is None:
                raise RuntimeError("Validated rollback target deployment row missing")
            target_version = str(target_row["version"])
            conn.execute(
                "UPDATE ops.deployments SET is_current = FALSE, status = 'rolled_back' "
                "WHERE service = %s AND is_current = TRUE",
                (inp.service,),
            )
            upd = conn.execute(
                "UPDATE ops.deployments SET is_current = TRUE, status = 'healthy' WHERE id = %s",
                (int(target_row["id"]),),
            )
            if upd.rowcount != 1:
                raise RuntimeError(f"Expected 1 deployment updated, got {upd.rowcount}")
            new_cfg = conn.execute(
                "UPDATE ops.service_configs SET rev = rev + 1, updated_at = NOW() "
                "WHERE service = %s RETURNING service, tier, pool_size, rate_limit_rps, replicas, mem_limit_mb, freeze_window, rev",
                (inp.service,),
            ).fetchone()
            after_state = {
                "config": _serialize_row(new_cfg),
                "current_version": target_version,
                "current_status": "healthy",
            }

        elif inp.action == "scale_replicas":
            target_replicas = int(inp.params["target_replicas"])
            new_cfg = conn.execute(
                "UPDATE ops.service_configs SET replicas = %s, rev = rev + 1, updated_at = NOW() "
                "WHERE service = %s RETURNING service, tier, pool_size, rate_limit_rps, replicas, mem_limit_mb, freeze_window, rev",
                (target_replicas, inp.service),
            ).fetchone()
            conn.execute(
                "UPDATE ops.deployments SET replicas = %s WHERE service = %s AND is_current = TRUE",
                (target_replicas, inp.service),
            )
            after_state = {
                "config": _serialize_row(new_cfg),
                "current_version": current_row["version"] if current_row else None,
            }

        elif inp.action == "apply_rate_limit":
            target_rps = int(inp.params["target_rps"])
            new_cfg = conn.execute(
                "UPDATE ops.service_configs SET rate_limit_rps = %s, rev = rev + 1, updated_at = NOW() "
                "WHERE service = %s RETURNING service, tier, pool_size, rate_limit_rps, replicas, mem_limit_mb, freeze_window, rev",
                (target_rps, inp.service),
            ).fetchone()
            after_state = {
                "config": _serialize_row(new_cfg),
                "current_version": current_row["version"] if current_row else None,
            }
        else:
            raise ValueError(f"Unsupported action: {inp.action}")

        audit_row = conn.execute(
            "UPDATE ops.change_audit_log SET status = 'applied', after_state = %s::jsonb, error_code = NULL "
            "WHERE idempotency_key = %s "
            "RETURNING id, thread_id, idempotency_key, approval_id, service, action, before_state, after_state, status, attempt, created_at",
            (json.dumps(after_state), idem_key),
        ).fetchone()
        conn.execute(
            "UPDATE ops.approval_requests SET status = 'consumed' WHERE id = %s::uuid",
            (approval_uuid,),
        )

    data = {"audit": _serialize_row(audit_row), "deduplicated": False}
    return ToolResult(
        ok=True,
        data=data,
        error=None,
        evidence_id=make_evidence_id("execute_mitigation", data),
        trust="trusted",
    )


def create_mcp_server(
    settings: Settings,
    *,
    fault_injector: FaultInjector | None = None,
    runbook_backend: RunbookBackend | None = None,
) -> MCPServer:
    server = MCPServer(
        name="sre-mcp-tools",
        instructions="SRE control-plane read, runbook search, incident reporting, and controlled mitigation tools.",
    )

    @server.tool(
        name="query_service_metrics",
        description="[read] Query recent metrics and summary values for a microservice.",
        structured_output=True,
    )
    def query_service_metrics(
        service: str,
        since_minutes: int = 60,
        metric_names: list[str] | None = None,
    ) -> ToolResult:
        inp = QueryMetricsInput(service=service, since_minutes=since_minutes, metric_names=metric_names)
        return query_service_metrics_impl(settings, inp, fault_injector=fault_injector)

    @server.tool(
        name="query_deployments_and_config",
        description="[read] Query deployment history and current runtime configuration for a microservice.",
        structured_output=True,
    )
    def query_deployments_and_config(service: str, limit: int = 10) -> ToolResult:
        inp = QueryDeploymentsInput(service=service, limit=limit)
        return query_deployments_and_config_impl(settings, inp, fault_injector=fault_injector)

    @server.tool(
        name="fetch_service_logs",
        description="[read] Fetch service logs wrapped as truncated untrusted_data.",
        structured_output=True,
    )
    def fetch_service_logs(
        service: str,
        since_minutes: int = 60,
        level: str | None = None,
        limit: int = 50,
    ) -> ToolResult:
        inp = FetchLogsInput(service=service, since_minutes=since_minutes, level=level, limit=limit)  # type: ignore[arg-type]
        return fetch_service_logs_impl(settings, inp, fault_injector=fault_injector)

    @server.tool(
        name="search_runbook",
        description="[read] Search SRE runbooks and reference docs via rag_gate or inline backend.",
        structured_output=True,
    )
    def search_runbook(
        query: str,
        top_k: int = 5,
        strategy: str = "hybrid_rerank",
    ) -> ToolResult:
        inp = SearchRunbookInput(query=query, top_k=top_k, strategy=strategy)  # type: ignore[arg-type]
        return search_runbook_impl(
            settings, inp, runbook_backend=runbook_backend, fault_injector=fault_injector
        )

    @server.tool(
        name="create_incident_report",
        description="[write] Create an idempotent incident report grounded in verified thread evidence IDs.",
        structured_output=True,
    )
    def create_incident_report(
        thread_id: str,
        tool_call_id: str,
        incident_ref: str,
        service: str,
        root_cause_code: str,
        summary: str,
        evidence_ids: list[str],
        recommended_action: str = "",
    ) -> ToolResult:
        inp = CreateIncidentReportInput(
            thread_id=thread_id,
            tool_call_id=tool_call_id,
            incident_ref=incident_ref,
            service=service,
            root_cause_code=root_cause_code,  # type: ignore[arg-type]
            summary=summary,
            evidence_ids=evidence_ids,
            recommended_action=recommended_action,
        )
        return create_incident_report_impl(settings, inp, fault_injector=fault_injector)

    @server.tool(
        name="execute_mitigation",
        description="[irreversible] Execute an approved mitigation action inside an audited PG transaction.",
        structured_output=True,
    )
    def execute_mitigation(
        thread_id: str,
        tool_call_id: str,
        approval_id: str,
        service: str,
        action: str,
        params: dict[str, Any],
    ) -> ToolResult:
        inp = ExecuteMitigationInput(
            thread_id=thread_id,
            tool_call_id=tool_call_id,
            approval_id=approval_id,
            service=service,
            action=action,  # type: ignore[arg-type]
            params=params,
        )
        return execute_mitigation_impl(settings, inp, fault_injector=fault_injector)

    return server


def create_mcp_http_app(
    settings: Settings,
    *,
    fault_injector: FaultInjector | None = None,
    runbook_backend: RunbookBackend | None = None,
):
    server = create_mcp_server(
        settings,
        fault_injector=fault_injector,
        runbook_backend=runbook_backend,
    )
    app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        host="0.0.0.0",
    )

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "service": "sre-mcp-tools"})

    app.routes.append(Route("/health", endpoint=health, methods=["GET"]))
    return app
