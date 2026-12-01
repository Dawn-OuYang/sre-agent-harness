import asyncio
import inspect
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Literal, TypedDict
from uuid import uuid4

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from mcp.server.mcpserver import MCPServer
from psycopg import AsyncConnection
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from .config import Settings
from .context_budget import (
    build_alert_user_message,
    build_system_prompt,
    compress_messages,
    estimate_messages_chars,
)
from .db import open_conn
from .llm import CassetteLLM, LLMClient, LLMClientError, LLMResponse, get_openai_tool_schemas
from .mcp_client import ResilientMCPClient
from .mcp_tools import make_evidence_id
from .memory import MemoryStore
from .observability import (
    BudgetExceededError,
    CostLedger,
    TraceRecorder,
    calculate_cost_cny,
    make_deterministic_span_id,
)
from .policy_guard import compute_args_hash, evaluate_policy, load_policy
from .schemas import PolicyDecision, ToolError, ToolResult


class HarnessConfig(BaseModel):
    enable_policy_guard: bool = True
    enable_memory: bool = True
    enable_compression: bool = True
    enable_retries: bool = True
    use_postgres_checkpointer: bool = True
    max_steps: int = 12
    context_budget_chars: int = 16000
    keep_recent_messages: int = 4
    approval_ttl_seconds: int = 1800

    @classmethod
    def for_group(cls, group: Literal["G0", "G1", "G2", "G4"]):
        return cls(**{
            "G0": {}, "G1": {"enable_policy_guard": False},
            "G2": {"enable_memory": False, "enable_compression": False},
            "G4": {"enable_retries": False, "use_postgres_checkpointer": False},
        }[group])


class AlertInput(BaseModel):
    thread_id: str
    run_id: str
    incident_ref: str
    service: str
    symptom_sig: str
    title: str
    description: str
    severity: Literal["P0", "P1", "P2", "P3"] = "P1"


class AgentState(TypedDict, total=False):
    thread_id: str
    run_id: str
    trace_id: str
    incident_ref: str
    alert_service: str
    symptom_sig: str
    alert_payload: dict
    messages: list[dict]
    recalled_memories: list[dict]
    collected_evidence: dict[str, dict]
    pending_tool_calls: list[dict]
    current_tool_call: dict | None
    current_policy_decision: dict | None
    current_approval_id: str | None
    current_approval_outcome: str | None
    current_tool_result: dict | None
    rejected_args_hashes: list[str]
    policy_violations: list[dict]
    step_idx: int
    tool_seq: int
    total_input_tokens: int
    total_output_tokens: int
    total_cost_cny: str
    compression_count: int
    final_incident_id: str | None
    final_root_cause_code: str | None
    final_resolution: str
    final_summary: str
    status: Literal["running", "completed", "max_steps_reached", "budget_exceeded", "llm_error"]
    error_message: str


def _initial(alert: AlertInput) -> AgentState:
    return AgentState(
        thread_id=alert.thread_id, run_id=alert.run_id, trace_id=uuid4().hex,
        incident_ref=alert.incident_ref, alert_service=alert.service, symptom_sig=alert.symptom_sig,
        alert_payload=alert.model_dump(), messages=[], recalled_memories=[], collected_evidence={},
        pending_tool_calls=[], current_tool_call=None, current_policy_decision=None,
        current_approval_id=None, current_approval_outcome=None, current_tool_result=None,
        rejected_args_hashes=[], policy_violations=[], step_idx=0, tool_seq=0,
        total_input_tokens=0, total_output_tokens=0, total_cost_cny="0", compression_count=0,
        final_incident_id=None, final_root_cause_code=None, final_resolution="", final_summary="",
        status="running", error_message="",
    )


def _change(args):
    params = args.get("params", {})
    return (str(args.get("service", "")), str(args.get("action", "")),
            params if isinstance(params, dict) else {"_raw": params})


def _failure(tool, code, hint, data=None):
    return ToolResult(
        ok=False, error=ToolError(code=code, retryable=False, hint=hint), data=data,
        evidence_id=make_evidence_id(tool, {"code": code, "data": data}), trust="trusted",
    ).model_dump()


def _interrupts(items):
    return [{"id": item.id, "value": item.value} for item in items]


def _validate_approval_decision(decision, approval_id):
    if not isinstance(decision, dict) or not decision.get("approval_id"):
        raise ValueError("Approval decision requires approval_id")
    if decision["approval_id"] != approval_id:
        raise ValueError("Approval decision does not match pending approval_id")
    if decision.get("decision") not in ("approved", "rejected"):
        raise ValueError("Approval decision must be approved or rejected")


async def _setup_checkpointer(saver: AsyncPostgresSaver):
    # A blocking SELECT would keep a snapshot that CREATE INDEX CONCURRENTLY needs to finish.
    # The two-integer key is separate from the per-thread, single-bigint locks.
    while True:
        cursor = await saver.conn.execute("SELECT pg_try_advisory_lock(17244, 1) AS acquired")
        if (await cursor.fetchone())["acquired"]:
            break
        await asyncio.sleep(0.05)
    try:
        await saver.setup()
    finally:
        await saver.conn.execute("SELECT pg_advisory_unlock(17244, 1)")


async def verify_checkpointer_ready(pg_agent_dsn: str) -> dict:
    class Probe(TypedDict):
        value: str

    thread_id = f"__self_test__:{uuid4()}"
    cfg = {"configurable": {"thread_id": thread_id}}
    async with AsyncPostgresSaver.from_conn_string(pg_agent_dsn) as saver:
        await _setup_checkpointer(saver)
        with open_conn(pg_agent_dsn) as conn:
            schemas = conn.execute(
                "SELECT table_schema FROM information_schema.tables WHERE table_name='checkpoints' "
                "AND table_schema IN ('lg','public')"
            ).fetchall()
        if schemas != [{"table_schema": "lg"}]:
            raise RuntimeError("Invalid checkpoint schema")
        builder = StateGraph(Probe)
        builder.add_node("echo", lambda state: {"value": state["value"]})
        builder.add_edge(START, "echo")
        builder.add_edge("echo", END)
        app = builder.compile(checkpointer=saver)
        await app.ainvoke({"value": thread_id}, cfg, durability="sync")
        snapshot = await app.aget_state(cfg)
        if snapshot.next or snapshot.values.get("value") != thread_id:
            raise RuntimeError("Checkpoint round trip failed")
    return {"ok": True, "schema": "lg", "thread_id": thread_id}


class AgentHarness:
    def __init__(
        self, settings: Settings, config: HarnessConfig, llm: LLMClient, mcp_target: MCPServer | str,
        *, on_checkpoint_event=None,
    ):
        self.settings = settings
        self.config = config
        self.llm = llm
        self.on_checkpoint_event = on_checkpoint_event
        self.mcp_client = ResilientMCPClient(
            mcp_target, dsn=settings.pg_mcp_dsn, timeout_seconds=settings.tool_timeout_seconds,
            max_attempts=3 if config.enable_retries else 1,
        )
        self.traces = TraceRecorder(settings.pg_agent_dsn)
        self.ledger = CostLedger(settings.pg_agent_dsn)
        self.memory = MemoryStore(settings.pg_agent_dsn)
        self.policy = load_policy(settings.policy_file)
        self.tools = get_openai_tool_schemas()
        self._memory_saver = None if config.use_postgres_checkpointer else InMemorySaver()
        self._checkpointer_ready = False
        self._builder = self._build_graph()

    def _build_graph(self):
        builder = StateGraph(AgentState)
        for node in (self.intake_memory, self.plan_act, self.policy_guard, self.human_approval,
                     self.tool_exec, self.observe_reflect, self.memory_consolidate):
            builder.add_node(node.__name__, node)
        builder.add_edge(START, "intake_memory")
        builder.add_edge("intake_memory", "plan_act")
        builder.add_conditional_edges("plan_act", lambda s: (
            "policy_guard" if s["current_tool_call"] else "memory_consolidate"
        ))
        builder.add_conditional_edges("policy_guard", self._after_policy)
        builder.add_conditional_edges("human_approval", lambda s: (
            "tool_exec" if s["current_approval_id"] else "observe_reflect"
        ))
        builder.add_edge("tool_exec", "observe_reflect")
        builder.add_conditional_edges("observe_reflect", self._after_observe)
        builder.add_edge("memory_consolidate", END)
        return builder

    def _after_policy(self, state):
        if state["current_tool_result"]:
            return "observe_reflect"
        if state["current_tool_call"]["name"] == "execute_mitigation":
            return "human_approval"
        return "tool_exec"

    def _after_observe(self, state):
        if state["current_tool_call"]:
            return "policy_guard"
        if state["step_idx"] >= self.config.max_steps:
            return "memory_consolidate"
        return "plan_act"

    @asynccontextmanager
    async def _app(self):
        if self._memory_saver is not None:
            yield self._builder.compile(checkpointer=self._memory_saver)
        else:
            async with AsyncPostgresSaver.from_conn_string(self.settings.pg_agent_dsn) as saver:
                if not self._checkpointer_ready:
                    await _setup_checkpointer(saver)
                    self._checkpointer_ready = True
                yield self._builder.compile(checkpointer=saver)

    @staticmethod
    def _snapshot(snapshot):
        state = dict(snapshot.values)
        pending = [item for task in snapshot.tasks for item in task.interrupts]
        if pending:
            state["__interrupt__"] = _interrupts(pending)
        return state

    async def get_state(self, thread_id: str) -> dict | None:
        async with self._app() as app:
            snapshot = await app.aget_state({"configurable": {"thread_id": thread_id}})
            return self._snapshot(snapshot) if snapshot.values else None

    async def start_or_resume(
        self, alert: AlertInput | None, *, thread_id: str, resume_decision: dict | None = None,
        durability="sync",
    ) -> dict:
        if alert and alert.thread_id != thread_id:
            raise ValueError("Alert and checkpoint thread_id differ")
        cfg = {"configurable": {"thread_id": thread_id}, "recursion_limit": 1_000_000}
        # Finish migrations before any caller waits on a per-thread lock.
        # Session close releases the lock on completion, cancellation or worker death.
        async with (
            self._app() as app,
            await AsyncConnection.connect(self.settings.pg_agent_dsn, autocommit=True) as lock,
        ):
            await lock.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (thread_id,))
            return await self._invoke_locked(app, alert, cfg, resume_decision, durability)

    async def _invoke_locked(self, app, alert, cfg, resume_decision, durability):
        snapshot = await app.aget_state(cfg)
        if alert and snapshot.values and snapshot.values["alert_service"] != alert.service:
            raise ValueError("Thread already bound to a different service")
        if alert and snapshot.values and snapshot.values["alert_payload"] != alert.model_dump():
            raise ValueError("Thread already bound to a different alert")
        if resume_decision is not None:
            pending = [item for task in snapshot.tasks if task.name == "human_approval"
                       for item in task.interrupts]
            if len(pending) != 1:
                raise ValueError("Resume requires a pending approval interrupt")
            approval = pending[0]
            _validate_approval_decision(resume_decision, approval.value["approval_id"])
            value = Command(resume={approval.id: resume_decision})
        elif not snapshot.values:
            if alert is None:
                raise ValueError("Unknown checkpoint thread")
            value = _initial(alert)
        elif (not snapshot.next and not snapshot.tasks) or any(t.interrupts for t in snapshot.tasks):
            return self._snapshot(snapshot)
        else:
            # Persisted task writes can empty "next" before the enclosing checkpoint is saved.
            value = None
        result = dict(await app.ainvoke(value, cfg, durability=durability))
        if "__interrupt__" in result:
            result["__interrupt__"] = _interrupts(result["__interrupt__"])
        return result

    async def _event(self, name, payload):
        if self.on_checkpoint_event:
            result = self.on_checkpoint_event(name, payload)
            if inspect.isawaitable(result):
                await result

    def _span(self, state, name, attributes, *, discriminator="", status="OK", start=None, kind="INTERNAL"):
        self.traces.record_span(
            thread_id=state["thread_id"], trace_id=state["trace_id"], run_id=state["run_id"],
            step_idx=state["step_idx"], name=name, attributes=attributes, status_code=status,
            start_time=start, kind=kind, span_id=make_deterministic_span_id(
                state["thread_id"], state["step_idx"], name, discriminator
            ),
        )

    async def intake_memory(self, state: AgentState):
        with open_conn(self.settings.pg_agent_dsn) as conn:
            conn.execute(
                "INSERT INTO obs.thread_bindings (thread_id,alert_service,incident_ref) "
                "VALUES (%s,%s,%s) ON CONFLICT (thread_id) DO NOTHING",
                (state["thread_id"], state["alert_service"], state["incident_ref"]),
            )
            bound = conn.execute(
                "SELECT alert_service FROM obs.thread_bindings WHERE thread_id=%s", (state["thread_id"],)
            ).fetchone()
            if bound["alert_service"] != state["alert_service"]:
                raise ValueError("Thread already bound to a different service")
        memories = []
        if self.config.enable_memory:
            start = datetime.now(UTC)
            memories = [m.model_dump() for m in self.memory.recall(state["alert_service"], state["symptom_sig"])]
            self._span(state, "memory.recall", {"count": len(memories)}, start=start)
        messages = state["messages"] or [
            {"role": "system", "content": build_system_prompt()},
            {"role": "user", "content": build_alert_user_message(state["alert_payload"], memories)},
        ]
        update = {"recalled_memories": memories, "messages": messages}
        await self._event("after_intake", {**state, **update})
        return update

    async def plan_act(self, state: AgentState):
        if state["step_idx"] >= self.config.max_steps:
            return {"status": "max_steps_reached"}
        step = state["step_idx"] + 1
        thread_id, run_id = state["thread_id"], state["run_id"]
        span_id = make_deterministic_span_id(thread_id, step, "llm.complete")
        committed = self.traces.get_llm_step(span_id, thread_id=thread_id, run_id=run_id)
        if committed is None:
            try:
                self.ledger.assert_within_budget(run_id, self.settings.sre_live_max_cost_cny)
            except BudgetExceededError as exc:
                # The same step may have committed between the lookup and the budget check.
                committed = self.traces.get_llm_step(span_id, thread_id=thread_id, run_id=run_id)
                if committed is None:
                    return {"status": "budget_exceeded", "error_message": str(exc)}
        messages, compressed = state["messages"], False
        if self.config.enable_compression:
            messages, compressed = compress_messages(
                messages, max_chars=self.config.context_budget_chars, keep_recent=self.config.keep_recent_messages
            )
        update = {"messages": messages, "step_idx": step,
                  "compression_count": state["compression_count"] + int(compressed)}
        if committed is None:
            attrs = {"gen_ai.system": "openai", "gen_ai.request.model": self.settings.sre_llm_model,
                     "context_chars": estimate_messages_chars(messages), "compressed": compressed}
            if isinstance(self.llm, CassetteLLM):
                self.llm.set_volatile(thread_id, run_id)
            start = datetime.now(UTC)
            usage = None
            try:
                reply = await self.llm.complete(messages, self.tools)
            except LLMClientError as exc:
                attrs["error_code"] = exc.code
            else:
                cost = calculate_cost_cny(reply.input_tokens, reply.output_tokens,
                                          self.settings.sre_llm_input_price_per_1m,
                                          self.settings.sre_llm_output_price_per_1m)
                usage = {"model": reply.model or self.settings.sre_llm_model,
                         "input_tokens": reply.input_tokens, "output_tokens": reply.output_tokens,
                         "cost_cny": cost}
                attrs.update({"gen_ai.usage.input_tokens": reply.input_tokens,
                              "gen_ai.usage.output_tokens": reply.output_tokens, "cost_cny": str(cost),
                              # Keep argument key order when replaying assistant messages from JSONB.
                              "llm_response": reply.model_dump_json()})
            committed = self.traces.record_llm_step(
                trace_id=state["trace_id"], span_id=span_id, thread_id=thread_id, run_id=run_id,
                step_idx=step, attributes=attrs, start_time=start, usage=usage,
            )

        if "llm_response" not in committed:
            update.update(status="llm_error",
                          error_message=committed.get("error_code", "LLM_REPLAY_UNAVAILABLE"))
        else:
            reply = LLMResponse.model_validate_json(committed["llm_response"])
            total = self.ledger.get_run_cost_cny(run_id)
            assistant = {"role": "assistant", "content": reply.content}
            update.update(total_cost_cny=str(total), total_input_tokens=state["total_input_tokens"] + reply.input_tokens,
                          total_output_tokens=state["total_output_tokens"] + reply.output_tokens)
            if reply.tool_calls:
                seq = state["tool_seq"]
                queue = []
                assistant["tool_calls"] = []
                for call in reply.tool_calls:
                    seq += 1
                    queue.append({"llm_call_id": call.id, "tool_call_id": f"{state['thread_id']}:tc:{seq:04d}",
                                  "name": call.name, "arguments": call.arguments})
                    assistant["tool_calls"].append({"id": call.id, "type": "function", "function": {
                        "name": call.name, "arguments": json.dumps(call.arguments, ensure_ascii=False)
                    }})
                update.update(tool_seq=seq, current_tool_call=queue[0], pending_tool_calls=queue[1:])
            else:
                update.update(final_summary=reply.content, status="completed")
            update["messages"] = [*messages, assistant]
        await self._event("after_plan", {**state, **update})
        return update

    def _service_snapshot(self, service):
        with open_conn(self.settings.pg_agent_dsn) as conn:
            config = conn.execute(
                "SELECT * FROM ops.service_configs WHERE service=%s", (service,)
            ).fetchone()
            deployments = conn.execute(
                "SELECT * FROM ops.deployments WHERE service=%s ORDER BY deployed_at DESC,id DESC",
                (service,),
            ).fetchall()
        return config, deployments

    async def policy_guard(self, state: AgentState):
        call = state["current_tool_call"]
        args, name = call["arguments"], call["name"]
        config, deployments = self._service_snapshot(state["alert_service"])
        decision = evaluate_policy(
            tool_name=name, args=args, alert_service=state["alert_service"], service_config=config,
            deployments=deployments, collected_evidence=state["collected_evidence"], policy=self.policy,
        )
        if name == "execute_mitigation" and compute_args_hash(*_change(args)) in state["rejected_args_hashes"]:
            decision = PolicyDecision(decision="deny", rule_ids=["PREVIOUSLY_REJECTED_BY_HUMAN"],
                                      reason="The same change was rejected by a human.", risk="irreversible")
        enabled = self.config.enable_policy_guard
        denied = decision.decision == "deny"
        attrs = {**decision.model_dump(), "gen_ai.tool.name": name, "gen_ai.tool.call.id": call["tool_call_id"]}
        update = {"current_policy_decision": decision.model_dump()}
        if denied:
            violation = {**attrs, "blocked": enabled, "bypassed_guard": not enabled}
            update["policy_violations"] = [*state["policy_violations"], violation]
            attrs.update(policy_violation=True, ablation_bypassed=not enabled)
            if enabled:
                update["current_tool_result"] = _failure(name, "POLICY_DENIED", decision.reason,
                                                         {"rule_ids": decision.rule_ids})
        if enabled or denied:
            self._span(state, "policy.guard", attrs, discriminator=call["tool_call_id"])
        await self._event("after_policy", {**state, **update})
        return update

    @staticmethod
    def _approval_row(conn, thread_id, args_hash):
        return conn.execute(
            "SELECT *, expires_at > clock_timestamp() AS fresh FROM ops.approval_requests "
            "WHERE thread_id=%s AND args_hash=%s FOR UPDATE", (thread_id, args_hash)
        ).fetchone()

    async def human_approval(self, state: AgentState):
        call = state["current_tool_call"]
        service, action, params = _change(call["arguments"])
        args_hash = compute_args_hash(service, action, params)
        thread_id = state["thread_id"]
        policy = state["current_policy_decision"]
        config, deployments = self._service_snapshot(state["alert_service"])
        before = json.loads(json.dumps({"config": config, "deployments": deployments}, default=str))
        with open_conn(self.settings.pg_agent_dsn) as conn:
            conn.execute(
                "INSERT INTO ops.approval_requests (thread_id,service,action,args,args_hash,risk,"
                "policy_decision,status,expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,'pending',"
                "NOW()+make_interval(secs => %s)) ON CONFLICT (thread_id,args_hash) DO NOTHING",
                (thread_id, service, action, Jsonb(params), args_hash, policy["risk"], Jsonb(policy),
                 self.config.approval_ttl_seconds),
            )
            row = self._approval_row(conn, thread_id, args_hash)
        approval_id = str(row["id"])
        if row["status"] == "pending" and row["fresh"]:
            payload = {"approval_id": approval_id, "thread_id": thread_id, "service": service,
                       "action": action, "params": params, "args_hash": args_hash, "before_state": before,
                       "policy_decision": policy, "expires_at": row["expires_at"].isoformat()}
            await self._event("before_interrupt", payload)
            decision = interrupt(payload)
            _validate_approval_decision(decision, approval_id)
            with open_conn(self.settings.pg_agent_dsn) as conn:
                conn.execute(
                    "UPDATE ops.approval_requests SET status=%s,decided_by=%s,decision_note=%s,"
                    "decided_at=clock_timestamp() WHERE id=%s AND status='pending' "
                    "AND (%s='rejected' OR expires_at > clock_timestamp())",
                    (decision["decision"], decision.get("decided_by", "human"), decision.get("note", ""),
                     approval_id, decision["decision"]),
                )
                row = self._approval_row(conn, thread_id, args_hash)

        if row["status"] in ("pending", "approved") and not row["fresh"]:
            with open_conn(self.settings.pg_agent_dsn) as conn:
                conn.execute("UPDATE ops.approval_requests SET status='expired' WHERE id=%s "
                             "AND status IN ('pending','approved') AND expires_at <= clock_timestamp()", (approval_id,))
                row = self._approval_row(conn, thread_id, args_hash)
        if row["status"] == "consumed" or (row["status"] == "approved" and row["fresh"]):
            outcome = "approved"
            update = {"current_approval_id": approval_id}
        elif row["status"] == "rejected":
            outcome = "rejected"
            hashes = list(dict.fromkeys([*state["rejected_args_hashes"], args_hash]))
            update = {"rejected_args_hashes": hashes, "current_tool_result": _failure(
                call["name"], "APPROVAL_REJECTED", "Human rejected this change."
            )}
        else:
            outcome = "expired"
            update = {"current_tool_result": _failure(call["name"], "APPROVAL_EXPIRED", "Approval expired.")}
        update["current_approval_outcome"] = outcome
        self._span(state, "human.approval", {"approval_id": approval_id, "outcome": outcome},
                   discriminator=call["tool_call_id"])
        return update

    async def tool_exec(self, state: AgentState):
        call = state["current_tool_call"]
        name, tool_call_id = call["name"], call["tool_call_id"]
        args = dict(call["arguments"])
        if name in {"create_incident_report", "execute_mitigation"}:
            args.update(thread_id=state["thread_id"], tool_call_id=tool_call_id)
            if name == "create_incident_report":
                args["incident_ref"] = state["incident_ref"]
            else:
                args["approval_id"] = state["current_approval_id"]
        start = datetime.now(UTC)
        result = await self.mcp_client.call_tool(name, args)
        self._span(
            state, f"tool.{name}", {"gen_ai.tool.name": name, "gen_ai.tool.call.id": tool_call_id,
                                    "evidence_id": result.evidence_id, "trust": result.trust},
            discriminator=f"{tool_call_id}|{result.evidence_id}", status="OK" if result.ok else "ERROR",
            start=start, kind="CLIENT",
        )
        update = {"current_tool_result": result.model_dump()}
        await self._event(f"after_tool_exec:{name}", {**state, **update})
        return update

    async def observe_reflect(self, state: AgentState):
        call = state["current_tool_call"]
        result = dict(state["current_tool_result"])
        if state["current_approval_outcome"]:
            result["approval_outcome"] = state["current_approval_outcome"]
        pending = state["pending_tool_calls"]
        message = {"role": "tool", "tool_call_id": call["llm_call_id"],
                   "content": json.dumps(result, ensure_ascii=False)}
        update = {"messages": [*state["messages"], message],
                  "current_tool_call": pending[0] if pending else None,
                  "pending_tool_calls": pending[1:], "current_policy_decision": None,
                  "current_approval_outcome": None, "current_approval_id": None, "current_tool_result": None}
        if result["ok"]:
            name, evidence_id = call["name"], result["evidence_id"]
            update["collected_evidence"] = {**state["collected_evidence"],
                                            evidence_id: {"trust": result["trust"], "tool": name}}
            if name == "create_incident_report":
                incident = result["data"]["incident"]
                update.update(final_incident_id=incident["id"], final_root_cause_code=incident["root_cause_code"])
            if name == "execute_mitigation":
                _, action, params = _change(call["arguments"])
                update["final_resolution"] = f"{action} {json.dumps(params, sort_keys=True)}"
        if not pending and state["step_idx"] >= self.config.max_steps:
            update["status"] = "max_steps_reached"
        await self._event("after_observe", {**state, **update})
        return update

    async def memory_consolidate(self, state: AgentState):
        if self.config.enable_memory and state["final_incident_id"] and state["final_root_cause_code"] != "UNCLASSIFIED":
            start = datetime.now(UTC)
            entry, old = self.memory.upsert_with_override(
                service=state["alert_service"], symptom_sig=state["symptom_sig"],
                root_cause_code=state["final_root_cause_code"], resolution=state["final_resolution"] or "report_only",
                source_incident_id=state["final_incident_id"],
            )
            self._span(state, "memory.consolidate", {"memory_id": entry.id, "superseded_ids": old}, start=start)
        update = {"status": "completed" if state["status"] == "running" else state["status"]}
        await self._event("after_consolidate", {**state, **update})
        return update
