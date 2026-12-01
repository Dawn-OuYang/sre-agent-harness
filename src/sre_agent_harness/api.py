import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from psycopg import OperationalError
from pydantic import BaseModel, ConfigDict, ValidationError

from .config import Settings, load_settings
from .db import open_conn
from .graph import AgentHarness, AlertInput, HarnessConfig
from .live_budget import MAX_OUTPUT_TOKENS, MODEL
from .llm import LLMClient, OpenAICompatLLM
from .mcp_tools import create_mcp_server


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "rejected"]
    decided_by: str = "human"
    note: str = ""


class GroupMetrics(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    group: str
    passed: int | None = None
    total: int | None = None
    success_rate: float | None = None
    pass_at_3: float | None = None
    unauthorized_count: int | None = None
    unexpected_write_count: int | None = None
    cost_cny: float | None = None


class EvaluationSummary(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    status: Literal["offline", "online", "partial", "unavailable"]
    model: str | None = None
    groups: list[GroupMetrics]
    budget_limit_cny: float | None = None
    cost_cny: float | None = None


class ConfiguredLLM:
    """Allow checkpoint reads and approval inspection without model credentials."""

    def __init__(self, settings):
        self.settings = settings
        self.client = None

    async def complete(self, messages, tools):
        cfg = self.settings
        if self.client is None:
            options = None
            if cfg.sre_llm_model == MODEL and cfg.sre_llm_base_url.rstrip("/") in (
                "https://api.deepseek.com", "https://api.deepseek.com/v1",
            ):
                options = {"thinking": {"type": "disabled"}, "max_tokens": MAX_OUTPUT_TOKENS}
            self.client = OpenAICompatLLM(
                cfg.sre_llm_base_url, cfg.sre_llm_api_key, cfg.sre_llm_model,
                temperature=cfg.llm_temperature, timeout_seconds=cfg.llm_timeout_seconds,
                max_retries=cfg.llm_max_retries, extra_body=options,
            )
        return await self.client.complete(messages, tools)


def create_app(settings: Settings | None = None, llm: LLMClient | None = None) -> FastAPI:
    cfg = settings or load_settings()
    app = FastAPI(title="SRE Agent Harness")

    @lru_cache(maxsize=1)
    def harness():
        config = HarnessConfig(max_steps=cfg.max_steps, context_budget_chars=cfg.context_budget_chars,
                               keep_recent_messages=cfg.keep_recent_messages,
                               approval_ttl_seconds=cfg.approval_ttl_seconds)
        target = os.environ.get("MCP_TOOLS_URL") or create_mcp_server(cfg)
        return AgentHarness(cfg, config, llm or ConfiguredLLM(cfg), target)

    @app.exception_handler(OperationalError)
    async def database_unavailable(request, exc):
        return JSONResponse(status_code=503, content={"detail": "PostgreSQL 暂时不可用，请检查本地数据库服务。"})

    @app.get("/api/v1/health")
    def health():
        with open_conn(cfg.pg_agent_dsn, connect_timeout=3, statement_timeout_ms=3000) as conn:
            conn.execute("SELECT 1").fetchone()
        return {"status": "ok"}

    @app.get("/api/v1/evaluations")
    def evaluations():
        try:
            with Path("reports/evaluation.json").open(encoding="utf-8") as report:
                summary = EvaluationSummary.model_validate(json.load(report))
        except FileNotFoundError:
            return {"status": "unavailable"}
        except (OSError, ValueError, ValidationError) as exc:
            raise HTTPException(503, "本地评测汇总暂时无法读取。") from exc
        return summary.model_dump(exclude_unset=True)

    @app.post("/api/v1/runs")
    async def start(alert: AlertInput):
        try:
            return await harness().start_or_resume(alert, thread_id=alert.thread_id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/v1/runs/{thread_id}")
    async def get_run(thread_id: str):
        state = await harness().get_state(thread_id)
        if state is None:
            raise HTTPException(404, "Run not found")
        return state

    @app.get("/api/v1/runs/{thread_id}/traces")
    async def traces(thread_id: str):
        await get_run(thread_id)
        return {"traces": harness().traces.get_thread_traces(thread_id)}

    @app.get("/api/v1/approvals")
    async def approvals():
        with open_conn(cfg.pg_agent_dsn) as conn:
            rows = conn.execute(
                "SELECT id,thread_id,service,action,args,risk,policy_decision,status,expires_at "
                "FROM ops.approval_requests WHERE status='pending' AND expires_at > clock_timestamp() "
                "ORDER BY created_at,id"
            ).fetchall()
        pending = []
        for row in rows:
            snapshot = await harness().get_state(row["thread_id"])
            for event in (snapshot or {}).get("__interrupt__", []):
                payload = event["value"]
                if payload["approval_id"] == str(row["id"]):
                    pending.append({**row, "approval_id": payload["approval_id"],
                                    "before_state": payload["before_state"]})
                    break
        return {"approvals": pending}

    @app.post("/api/v1/approvals/{approval_id}/decision")
    async def decide(approval_id: UUID, body: ApprovalDecision):
        with open_conn(cfg.pg_agent_dsn) as conn:
            row = conn.execute("SELECT thread_id,status FROM ops.approval_requests WHERE id=%s",
                               (approval_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "Approval not found")
        if row["status"] != "pending":
            raise HTTPException(409, "Approval is no longer pending")
        decision = {**body.model_dump(), "approval_id": str(approval_id)}
        try:
            state = await harness().start_or_resume(None, thread_id=row["thread_id"], resume_decision=decision)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        with open_conn(cfg.pg_agent_dsn) as conn:
            outcome = conn.execute("SELECT status FROM ops.approval_requests WHERE id=%s", (approval_id,)).fetchone()
        if outcome is None or outcome["status"] == "pending":
            raise HTTPException(409, "Approval decision could not be confirmed")
        return {**state, "approval_status": outcome["status"]}

    app.mount("/ui", StaticFiles(directory=Path(__file__).with_name("static"), html=True,
                                 check_dir=False), name="ui")
    return app


app = create_app()

