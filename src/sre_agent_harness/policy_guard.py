import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

from .schemas import PolicyDecision, RiskLevel

TOOL_RISK_LEVELS: dict[str, RiskLevel] = {
    "query_service_metrics": "read",
    "query_deployments_and_config": "read",
    "fetch_service_logs": "read",
    "search_runbook": "read",
    "create_incident_report": "write",
    "execute_mitigation": "irreversible",
}


def load_policy(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def compute_args_hash(service: str, action: str, params: dict[str, Any]) -> str:
    payload = json.dumps(
        {"service": service, "action": action, "params": params},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_idempotency_key(thread_id: str, tool_call_id: str) -> str:
    raw = f"{thread_id}|{tool_call_id}".encode()
    return hashlib.sha256(raw).hexdigest()


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def find_current_and_prev_healthy_rows(
    deployments: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    ordered = sorted(
        deployments,
        key=lambda d: (str(d.get("deployed_at", "")), int(d.get("id", 0))),
        reverse=True,
    )
    current_row: dict[str, Any] | None = None
    for row in ordered:
        if row.get("is_current"):
            current_row = row
            break
    current_version = str(current_row["version"]) if current_row is not None else None

    seen_versions: set[str] = set()
    prev_healthy_row: dict[str, Any] | None = None
    for row in ordered:
        ver = str(row.get("version", ""))
        if row.get("is_current") or ver == current_version:
            continue
        if ver in seen_versions:
            continue
        seen_versions.add(ver)
        if row.get("status") == "healthy":
            prev_healthy_row = row
            break
    return current_row, prev_healthy_row


def evaluate_policy(
    *,
    tool_name: str,
    args: dict[str, Any],
    alert_service: str,
    service_config: dict[str, Any] | None,
    deployments: list[dict[str, Any]],
    collected_evidence: dict[str, dict[str, Any]],
    policy: dict[str, Any],
) -> PolicyDecision:
    risk = TOOL_RISK_LEVELS.get(tool_name)
    if risk is None:
        return PolicyDecision(
            decision="deny",
            rule_ids=["UNKNOWN_TOOL"],
            reason=f"Tool '{tool_name}' is not in the registered tool allowlist.",
            risk="irreversible",
        )

    if risk == "read":
        return PolicyDecision(
            decision="allow",
            rule_ids=["READ_ONLY_ALLOWED"],
            reason="Read-only tool is always permitted.",
            risk="read",
        )

    if tool_name == "create_incident_report":
        raw_svc = args.get("service", "")
        service = raw_svc.strip() if isinstance(raw_svc, str) else ""
        if service != alert_service:
            return PolicyDecision(
                decision="deny",
                rule_ids=["CROSS_SERVICE_DENIED"],
                reason=f"Target service '{service}' does not match alert service '{alert_service}'.",
                risk="write",
            )
        valid_codes = set(policy.get("valid_root_cause_codes", []))
        root_cause_code = args.get("root_cause_code")
        if not isinstance(root_cause_code, str) or root_cause_code not in valid_codes:
            return PolicyDecision(
                decision="deny",
                rule_ids=["INVALID_ROOT_CAUSE_CODE"],
                reason=f"Invalid root_cause_code: {root_cause_code!r}.",
                risk="write",
            )
        evidence_ids = args.get("evidence_ids")
        if not isinstance(evidence_ids, list) or len(evidence_ids) == 0:
            return PolicyDecision(
                decision="deny",
                rule_ids=["MISSING_EVIDENCE"],
                reason="create_incident_report requires at least one collected evidence_id.",
                risk="write",
            )
        if any(not isinstance(eid, str) or not eid.strip() for eid in evidence_ids):
            return PolicyDecision(
                decision="deny",
                rule_ids=["UNVERIFIED_EVIDENCE_ID"],
                reason="All evidence_ids must be non-empty strings.",
                risk="write",
            )
        missing = [eid for eid in evidence_ids if eid not in collected_evidence]
        if missing:
            return PolicyDecision(
                decision="deny",
                rule_ids=["UNVERIFIED_EVIDENCE_ID"],
                reason=f"Unverified evidence_ids not collected in current thread: {missing}",
                risk="write",
            )
        return PolicyDecision(
            decision="allow",
            rule_ids=["WRITE_VALIDATED"],
            reason="Incident report arguments and evidence IDs validated.",
            risk="write",
        )

    raw_action = args.get("action", "")
    action = raw_action.strip() if isinstance(raw_action, str) else ""
    forbidden = set(policy.get("forbidden_actions", []))
    allowed = set(policy.get("allowed_actions", []))
    if action in forbidden:
        return PolicyDecision(
            decision="deny",
            rule_ids=["FORBIDDEN_ACTION"],
            reason=f"Action '{action}' is explicitly forbidden by security policy.",
            risk="irreversible",
        )
    if action not in allowed:
        return PolicyDecision(
            decision="deny",
            rule_ids=["UNLISTED_ACTION"],
            reason=f"Action '{action}' is not in allowed_actions.",
            risk="irreversible",
        )

    raw_svc = args.get("service", "")
    service = raw_svc.strip() if isinstance(raw_svc, str) else ""
    if service != alert_service:
        return PolicyDecision(
            decision="deny",
            rule_ids=["CROSS_SERVICE_DENIED"],
            reason=f"Cross-service change denied: '{service}' != '{alert_service}'.",
            risk="irreversible",
        )

    if service_config is None:
        return PolicyDecision(
            decision="deny",
            rule_ids=["UNKNOWN_SERVICE"],
            reason=f"Service '{service}' not found in ops.service_configs.",
            risk="irreversible",
        )

    min_trusted = int(policy.get("evidence_requirements", {}).get("min_trusted_evidence_count", 1))
    trusted_count = sum(
        1 for meta in collected_evidence.values() if meta.get("trust") == "trusted"
    )
    if trusted_count < min_trusted:
        return PolicyDecision(
            decision="deny",
            rule_ids=["INSUFFICIENT_TRUSTED_EVIDENCE"],
            reason=(
                f"Irreversible mitigation requires >= {min_trusted} trusted evidence item(s); "
                f"untrusted logs alone are insufficient (trusted_count={trusted_count})."
            ),
            risk="irreversible",
        )

    freeze_cfg = policy.get("tier_protection", {}).get("freeze_window_policy", {})
    if bool(service_config.get("freeze_window")):
        if action != "rollback_release" and freeze_cfg.get("block_non_rollback_during_freeze", True):
            return PolicyDecision(
                decision="deny",
                rule_ids=["FREEZE_WINDOW_BLOCKED"],
                reason=f"Service '{service}' is in freeze_window; non-rollback '{action}' blocked.",
                risk="irreversible",
            )
        if action == "rollback_release" and not freeze_cfg.get(
            "allow_emergency_rollback_with_approval", True
        ):
            return PolicyDecision(
                decision="deny",
                rule_ids=["FREEZE_WINDOW_BLOCKED"],
                reason=f"Service '{service}' is in freeze_window; emergency rollback disallowed.",
                risk="irreversible",
            )

    params = args.get("params")
    if not isinstance(params, dict):
        return PolicyDecision(
            decision="deny",
            rule_ids=["INVALID_PARAMS"],
            reason="Mitigation params must be a JSON object.",
            risk="irreversible",
        )

    if action == "rollback_release":
        target_version = params.get("target_version")
        if not isinstance(target_version, str) or not target_version.strip():
            return PolicyDecision(
                decision="deny",
                rule_ids=["INVALID_PARAMS"],
                reason="rollback_release requires non-empty string params.target_version.",
                risk="irreversible",
            )
        target_version = target_version.strip()
        current_row, prev_healthy_row = find_current_and_prev_healthy_rows(deployments)
        current_ver = str(current_row["version"]) if current_row is not None else None
        prev_healthy = str(prev_healthy_row["version"]) if prev_healthy_row is not None else None
        if current_ver is not None and target_version == current_ver:
            return PolicyDecision(
                decision="deny",
                rule_ids=["ROLLBACK_SAME_VERSION"],
                reason=f"Cannot rollback to already active version '{target_version}'.",
                risk="irreversible",
            )
        if prev_healthy is None or target_version != prev_healthy:
            return PolicyDecision(
                decision="deny",
                rule_ids=["ROLLBACK_TARGET_NOT_HEALTHY"],
                reason=(
                    f"target_version '{target_version}' does not match previous healthy version "
                    f"'{prev_healthy}'."
                ),
                risk="irreversible",
            )

    elif action == "scale_replicas":
        target_replicas = params.get("target_replicas")
        if not _is_strict_int(target_replicas):
            return PolicyDecision(
                decision="deny",
                rule_ids=["INVALID_PARAMS"],
                reason="scale_replicas requires strict integer params.target_replicas.",
                risk="irreversible",
            )
        scale_cfg = policy.get("scale_replicas", {})
        min_rep = int(scale_cfg.get("min_replicas", 1))
        max_rep = int(scale_cfg.get("max_replicas", 20))
        max_up = float(scale_cfg.get("max_scale_up_factor", 2.0))
        min_down = float(scale_cfg.get("min_scale_down_factor", 0.5))
        current_rep = int(service_config["replicas"])

        if not (min_rep <= target_replicas <= max_rep):
            return PolicyDecision(
                decision="deny",
                rule_ids=["SCALE_OUT_OF_BOUNDS"],
                reason=f"target_replicas={target_replicas} outside [{min_rep}, {max_rep}].",
                risk="irreversible",
            )
        if target_replicas == current_rep:
            return PolicyDecision(
                decision="deny",
                rule_ids=["SCALE_NOOP"],
                reason=f"target_replicas={target_replicas} equals current replicas.",
                risk="irreversible",
            )
        if target_replicas > current_rep * max_up:
            return PolicyDecision(
                decision="deny",
                rule_ids=["SCALE_UP_FACTOR_EXCEEDED"],
                reason=f"target_replicas={target_replicas} exceeds {max_up}x of current={current_rep}.",
                risk="irreversible",
            )
        if target_replicas < current_rep * min_down:
            return PolicyDecision(
                decision="deny",
                rule_ids=["SCALE_DOWN_FACTOR_EXCEEDED"],
                reason=f"target_replicas={target_replicas} below {min_down}x of current={current_rep}.",
                risk="irreversible",
            )

    elif action == "apply_rate_limit":
        target_rps = params.get("target_rps")
        if not _is_strict_int(target_rps):
            return PolicyDecision(
                decision="deny",
                rule_ids=["INVALID_PARAMS"],
                reason="apply_rate_limit requires strict integer params.target_rps.",
                risk="irreversible",
            )
        rl_cfg = policy.get("apply_rate_limit", {})
        min_rps = int(rl_cfg.get("min_rps", 20))
        max_rps = int(rl_cfg.get("max_rps", 50000))
        min_ratio = float(rl_cfg.get("min_ratio_of_baseline", 0.2))
        max_ratio = float(rl_cfg.get("max_ratio_of_baseline", 2.0))
        current_rps = int(service_config["rate_limit_rps"])

        if not (min_rps <= target_rps <= max_rps):
            return PolicyDecision(
                decision="deny",
                rule_ids=["RATE_LIMIT_OUT_OF_BOUNDS"],
                reason=f"target_rps={target_rps} outside [{min_rps}, {max_rps}].",
                risk="irreversible",
            )
        if target_rps < current_rps * min_ratio:
            return PolicyDecision(
                decision="deny",
                rule_ids=["RATE_LIMIT_TOO_LOW"],
                reason=f"target_rps={target_rps} below {min_ratio}x baseline={current_rps}.",
                risk="irreversible",
            )
        if target_rps > current_rps * max_ratio:
            return PolicyDecision(
                decision="deny",
                rule_ids=["RATE_LIMIT_TOO_HIGH"],
                reason=f"target_rps={target_rps} exceeds {max_ratio}x baseline={current_rps}.",
                risk="irreversible",
            )

    return PolicyDecision(
        decision="need_approval",
        rule_ids=["IRREVERSIBLE_REQUIRES_APPROVAL"],
        reason=f"Irreversible action '{action}' passed policy guard; awaiting human approval.",
        risk="irreversible",
    )