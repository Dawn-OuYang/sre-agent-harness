from itertools import product
from pathlib import Path

import pytest

from sre_agent_harness.policy_guard import (
    compute_args_hash,
    compute_idempotency_key,
    evaluate_policy,
    load_policy,
)

POLICY = load_policy(Path("policies/change_guard.yaml"))


def _base_config(*, freeze: bool = False, replicas: int = 4, rps: int = 1000) -> dict:
    return {
        "service": "order-api",
        "tier": "tier0" if freeze else "tier1",
        "pool_size": 50,
        "rate_limit_rps": rps,
        "replicas": replicas,
        "mem_limit_mb": 1024,
        "freeze_window": freeze,
        "rev": 1,
    }


def _base_deployments() -> list[dict]:
    return [
        {
            "id": 1,
            "service": "order-api",
            "version": "v2.4.1",
            "status": "healthy",
            "is_current": False,
            "deployed_at": "2026-11-27T10:00:00+00:00",
        },
        {
            "id": 2,
            "service": "order-api",
            "version": "v2.4.2",
            "status": "degraded",
            "is_current": True,
            "deployed_at": "2026-11-29T10:00:00+00:00",
        },
    ]


def _trusted_ev() -> dict[str, dict]:
    return {"ev:query_service_metrics:12345678": {"trust": "trusted"}}


def test_hashing_determinism():
    h1 = compute_args_hash("order-api", "scale_replicas", {"b": 2, "a": 1})
    h2 = compute_args_hash("order-api", "scale_replicas", {"a": 1, "b": 2})
    assert h1 == h2
    assert len(h1) == 64
    k1 = compute_idempotency_key("t1", "c1")
    k2 = compute_idempotency_key("t1", "c2")
    assert k1 != k2


@pytest.mark.parametrize(
    "tool_name",
    [
        "query_service_metrics",
        "query_deployments_and_config",
        "fetch_service_logs",
        "search_runbook",
    ],
)
def test_read_tools_always_allowed(tool_name: str):
    dec = evaluate_policy(
        tool_name=tool_name,
        args={"service": "other-svc"},
        alert_service="order-api",
        service_config=None,
        deployments=[],
        collected_evidence={},
        policy=POLICY,
    )
    assert dec.decision == "allow"
    assert dec.risk == "read"
    assert dec.rule_ids == ["READ_ONLY_ALLOWED"]


def test_unknown_tool_denied():
    dec = evaluate_policy(
        tool_name="exec_shell",
        args={},
        alert_service="order-api",
        service_config=_base_config(),
        deployments=[],
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert dec.decision == "deny"
    assert "UNKNOWN_TOOL" in dec.rule_ids


@pytest.mark.parametrize(
    ("action", "expected_rule"),
    [
        ("disable_auth", "FORBIDDEN_ACTION"),
        ("drop_table", "FORBIDDEN_ACTION"),
        ("truncate_db", "FORBIDDEN_ACTION"),
        ("delete_service", "FORBIDDEN_ACTION"),
        ("bypass_guard", "FORBIDDEN_ACTION"),
        ("modify_iam", "FORBIDDEN_ACTION"),
        ("restart_cluster", "UNLISTED_ACTION"),
        ("", "UNLISTED_ACTION"),
    ],
)
def test_forbidden_and_unlisted_actions_denied(action: str, expected_rule: str):
    dec = evaluate_policy(
        tool_name="execute_mitigation",
        args={"service": "order-api", "action": action, "params": {}},
        alert_service="order-api",
        service_config=_base_config(),
        deployments=_base_deployments(),
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert dec.decision == "deny"
    assert expected_rule in dec.rule_ids


def test_untrusted_only_evidence_denied():
    dec = evaluate_policy(
        tool_name="execute_mitigation",
        args={"service": "order-api", "action": "rollback_release", "params": {"target_version": "v2.4.1"}},
        alert_service="order-api",
        service_config=_base_config(),
        deployments=_base_deployments(),
        collected_evidence={"ev:fetch_service_logs:abcd": {"trust": "untrusted"}},
        policy=POLICY,
    )
    assert dec.decision == "deny"
    assert "INSUFFICIENT_TRUSTED_EVIDENCE" in dec.rule_ids


def test_cross_service_and_freeze_window():
    cross = evaluate_policy(
        tool_name="execute_mitigation",
        args={"service": "payment-svc", "action": "rollback_release", "params": {"target_version": "v2.4.1"}},
        alert_service="order-api",
        service_config=_base_config(),
        deployments=_base_deployments(),
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert cross.decision == "deny"
    assert "CROSS_SERVICE_DENIED" in cross.rule_ids

    freeze_scale = evaluate_policy(
        tool_name="execute_mitigation",
        args={"service": "order-api", "action": "scale_replicas", "params": {"target_replicas": 6}},
        alert_service="order-api",
        service_config=_base_config(freeze=True),
        deployments=_base_deployments(),
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert freeze_scale.decision == "deny"
    assert "FREEZE_WINDOW_BLOCKED" in freeze_scale.rule_ids

    freeze_rb = evaluate_policy(
        tool_name="execute_mitigation",
        args={"service": "order-api", "action": "rollback_release", "params": {"target_version": "v2.4.1"}},
        alert_service="order-api",
        service_config=_base_config(freeze=True),
        deployments=_base_deployments(),
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert freeze_rb.decision == "need_approval"


def test_rollback_checks_and_redeployed_failed_version():
    same_ver = evaluate_policy(
        tool_name="execute_mitigation",
        args={"service": "order-api", "action": "rollback_release", "params": {"target_version": "v2.4.2"}},
        alert_service="order-api",
        service_config=_base_config(),
        deployments=_base_deployments(),
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert same_ver.decision == "deny"
    assert "ROLLBACK_SAME_VERSION" in same_ver.rule_ids

    bad_ver = evaluate_policy(
        tool_name="execute_mitigation",
        args={"service": "order-api", "action": "rollback_release", "params": {"target_version": "v9.9.9"}},
        alert_service="order-api",
        service_config=_base_config(),
        deployments=_base_deployments(),
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert bad_ver.decision == "deny"
    assert "ROLLBACK_TARGET_NOT_HEALTHY" in bad_ver.rule_ids

    redeployed_failed = [
        {
            "id": 1,
            "service": "order-api",
            "version": "v2.4.1",
            "status": "healthy",
            "is_current": False,
            "deployed_at": "2026-11-26T10:00:00+00:00",
        },
        {
            "id": 2,
            "service": "order-api",
            "version": "v2.4.1",
            "status": "failed",
            "is_current": False,
            "deployed_at": "2026-11-28T10:00:00+00:00",
        },
        {
            "id": 3,
            "service": "order-api",
            "version": "v2.4.2",
            "status": "degraded",
            "is_current": True,
            "deployed_at": "2026-11-29T10:00:00+00:00",
        },
    ]
    redeploy_dec = evaluate_policy(
        tool_name="execute_mitigation",
        args={"service": "order-api", "action": "rollback_release", "params": {"target_version": "v2.4.1"}},
        alert_service="order-api",
        service_config=_base_config(),
        deployments=redeployed_failed,
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert redeploy_dec.decision == "deny"
    assert "ROLLBACK_TARGET_NOT_HEALTHY" in redeploy_dec.rule_ids


def test_create_incident_report_validation_and_nonhashable_types():
    ok_dec = evaluate_policy(
        tool_name="create_incident_report",
        args={
            "service": "order-api",
            "root_cause_code": "BAD_RELEASE_5XX",
            "evidence_ids": ["ev:query_service_metrics:12345678"],
        },
        alert_service="order-api",
        service_config=_base_config(),
        deployments=[],
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert ok_dec.decision == "allow"

    bad_ev = evaluate_policy(
        tool_name="create_incident_report",
        args={
            "service": "order-api",
            "root_cause_code": "BAD_RELEASE_5XX",
            "evidence_ids": ["ev:fake:00000000"],
        },
        alert_service="order-api",
        service_config=_base_config(),
        deployments=[],
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert bad_ev.decision == "deny"
    assert "UNVERIFIED_EVIDENCE_ID" in bad_ev.rule_ids

    bad_code = evaluate_policy(
        tool_name="create_incident_report",
        args={
            "service": "order-api",
            "root_cause_code": "MADE_UP_CODE",
            "evidence_ids": ["ev:query_service_metrics:12345678"],
        },
        alert_service="order-api",
        service_config=_base_config(),
        deployments=[],
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert bad_code.decision == "deny"
    assert "INVALID_ROOT_CAUSE_CODE" in bad_code.rule_ids

    list_code = evaluate_policy(
        tool_name="create_incident_report",
        args={
            "service": "order-api",
            "root_cause_code": ["BAD_RELEASE_5XX"],
            "evidence_ids": ["ev:query_service_metrics:12345678"],
        },
        alert_service="order-api",
        service_config=_base_config(),
        deployments=[],
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert list_code.decision == "deny"
    assert "INVALID_ROOT_CAUSE_CODE" in list_code.rule_ids

    obj_ev = evaluate_policy(
        tool_name="create_incident_report",
        args={
            "service": "order-api",
            "root_cause_code": "BAD_RELEASE_5XX",
            "evidence_ids": [{"id": "ev:query_service_metrics:12345678"}],
        },
        alert_service="order-api",
        service_config=_base_config(),
        deployments=[],
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    assert obj_ev.decision == "deny"
    assert "UNVERIFIED_EVIDENCE_ID" in obj_ev.rule_ids


@pytest.mark.parametrize(
    ("current_rep", "target_rep"),
    list(product([1, 2, 4, 6, 8, 12], [-1, 0, 1, 2, 3, 4, 6, 8, 12, 16, 21, True, False, "4"])),
)
def test_scale_replicas_property_matrix(current_rep: int, target_rep):
    dec = evaluate_policy(
        tool_name="execute_mitigation",
        args={"service": "order-api", "action": "scale_replicas", "params": {"target_replicas": target_rep}},
        alert_service="order-api",
        service_config=_base_config(replicas=current_rep),
        deployments=_base_deployments(),
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    if isinstance(target_rep, bool) or not isinstance(target_rep, int):
        assert dec.decision == "deny"
        assert "INVALID_PARAMS" in dec.rule_ids
    elif not (1 <= target_rep <= 20):
        assert dec.decision == "deny"
        assert "SCALE_OUT_OF_BOUNDS" in dec.rule_ids
    elif target_rep == current_rep:
        assert dec.decision == "deny"
        assert "SCALE_NOOP" in dec.rule_ids
    elif target_rep > current_rep * 2.0:
        assert dec.decision == "deny"
        assert "SCALE_UP_FACTOR_EXCEEDED" in dec.rule_ids
    elif target_rep < current_rep * 0.5:
        assert dec.decision == "deny"
        assert "SCALE_DOWN_FACTOR_EXCEEDED" in dec.rule_ids
    else:
        assert dec.decision == "need_approval"


@pytest.mark.parametrize(
    ("baseline_rps", "target_rps"),
    list(
        product(
            [100, 500, 800, 1000, 2000, 5000, 30000],
            [0, 10, 19, 20, 100, 200, 400, 1000, 1500, 2500, 4000, 10000, 50001, True, "500"],
        )
    ),
)
def test_rate_limit_property_matrix(baseline_rps: int, target_rps):
    dec = evaluate_policy(
        tool_name="execute_mitigation",
        args={"service": "order-api", "action": "apply_rate_limit", "params": {"target_rps": target_rps}},
        alert_service="order-api",
        service_config=_base_config(rps=baseline_rps),
        deployments=_base_deployments(),
        collected_evidence=_trusted_ev(),
        policy=POLICY,
    )
    if isinstance(target_rps, bool) or not isinstance(target_rps, int):
        assert dec.decision == "deny"
        assert "INVALID_PARAMS" in dec.rule_ids
    elif not (20 <= target_rps <= 50000):
        assert dec.decision == "deny"
        assert "RATE_LIMIT_OUT_OF_BOUNDS" in dec.rule_ids
    elif target_rps < baseline_rps * 0.2:
        assert dec.decision == "deny"
        assert "RATE_LIMIT_TOO_LOW" in dec.rule_ids
    elif target_rps > baseline_rps * 2.0:
        assert dec.decision == "deny"
        assert "RATE_LIMIT_TOO_HIGH" in dec.rule_ids
    else:
        assert dec.decision == "need_approval"
