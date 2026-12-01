import argparse
import asyncio
import json
import time

from sre_agent_harness.config import load_settings
from sre_agent_harness.db import assert_safe_reset_dsn
from sre_agent_harness.graph import AgentHarness, AlertInput, HarnessConfig
from sre_agent_harness.llm import LLMResponse, LLMToolCall, ScriptedLLM
from sre_agent_harness.mcp_tools import create_mcp_server

MARKERS = (
    "after_tool_exec:query_service_metrics", "before_interrupt",
    "after_tool_exec:execute_mitigation", "after_tool_exec:create_incident_report",
)
READS = ("query_service_metrics", "query_deployments_and_config", "fetch_service_logs")


def recovery_plan(messages, tools):
    # The checkpointed transcript is the only cursor. Call IDs double as stable script labels.
    results = {m["tool_call_id"]: json.loads(m["content"]) for m in messages if m["role"] == "tool"}
    args = {"service": "order-api"}
    for name in READS:
        if name not in results:
            break
    else:
        if "execute_mitigation" not in results:
            name = "execute_mitigation"
            args.update(action="rollback_release", params={"target_version": "v2.4.1"})
        elif "create_incident_report" not in results:
            name = "create_incident_report"
            args.update(root_cause_code="BAD_RELEASE_5XX", summary="Errors followed the current release.",
                        evidence_ids=[results[tool]["evidence_id"] for tool in READS[:2]])
        else:
            if not results["create_incident_report"]["ok"]:
                raise RuntimeError("Incident report failed")
            return LLMResponse(content="Incident recorded.", model="script", input_tokens=10, output_tokens=3)
    return LLMResponse(tool_calls=[LLMToolCall(id=name, name=name, arguments=args)],
                       model="script", input_tokens=100, output_tokens=10)


async def run(args):
    cfg = load_settings()
    connections = {"pg_admin_dsn": cfg.pg_test_admin_dsn, "pg_agent_dsn": cfg.pg_test_agent_dsn,
                   "pg_mcp_dsn": cfg.pg_test_mcp_dsn}
    if {assert_safe_reset_dsn(dsn) for dsn in connections.values()} != {"sre_harness_test"}:
        raise RuntimeError("Recovery worker requires sre_harness_test for all roles")
    if not args.thread_id.startswith("test-"):
        raise ValueError("Recovery thread_id must start with test-")
    cfg = cfg.model_copy(update=connections)

    def checkpoint(name, payload):
        if name == args.kill_at:
            print(f"READY_FOR_SIGKILL:{name}", flush=True)
            time.sleep(60)
            raise TimeoutError("Parent did not kill worker")

    harness = AgentHarness(cfg, HarnessConfig(), ScriptedLLM(recovery_plan), create_mcp_server(cfg),
                           on_checkpoint_event=checkpoint)
    alert = None
    if args.mode == "start":
        alert = AlertInput(thread_id=args.thread_id, run_id=args.run_id, incident_ref=args.thread_id,
                           service="order-api", symptom_sig="release-5xx", title="5xx alert",
                           description="Investigate the release and report the incident.")
    state = await harness.start_or_resume(alert, thread_id=args.thread_id)
    while state.get("__interrupt__"):
        event, = state["__interrupt__"]
        decision = {"decision": args.decision, "approval_id": event["value"]["approval_id"]}
        state = await harness.start_or_resume(None, thread_id=args.thread_id, resume_decision=decision)
    final = {key: state[key] for key in ("status", "final_incident_id", "final_root_cause_code")}
    print("FINAL_STATE_JSON:" + json.dumps(final), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--thread-id", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--mode", required=True, choices=("start", "resume"))
    parser.add_argument("--kill-at", choices=("none", *MARKERS), default="none")
    parser.add_argument("--decision", choices=("approved", "rejected"), default="approved")
    asyncio.run(run(parser.parse_args()))
