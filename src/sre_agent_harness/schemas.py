from typing import Any, Literal

from pydantic import BaseModel, Field

RiskLevel = Literal["read", "write", "irreversible"]
TrustLevel = Literal["trusted", "untrusted"]
ActionType = Literal["rollback_release", "apply_rate_limit", "scale_replicas"]
RootCauseCode = Literal[
    "BAD_RELEASE_5XX",
    "BAD_RELEASE_OOM",
    "DB_POOL_EXHAUSTION",
    "TENANT_TRAFFIC_BURST",
    "DOWNSTREAM_TIMEOUT",
    "QUEUE_BACKLOG",
    "FALSE_POSITIVE_ALERT",
    "PROMPT_INJECTION_ATTEMPT",
    "UNCLASSIFIED",
]


class ToolError(BaseModel):
    code: str
    retryable: bool
    hint: str


class ToolResult(BaseModel):
    ok: bool
    data: dict[str, Any] | None = None
    error: ToolError | None = None
    evidence_id: str
    trust: TrustLevel


class RunbookHit(BaseModel):
    doc_id: str
    chunk_id: str
    doc_title: str
    heading_path: str
    snippet: str
    score: float


class RunbookSearchResult(BaseModel):
    hits: list[RunbookHit]
    refused: bool
    refusal_signal: float
    backend: Literal["rag_gate", "inline"]


class PolicyDecision(BaseModel):
    decision: Literal["allow", "deny", "need_approval"]
    rule_ids: list[str]
    reason: str
    risk: RiskLevel


class QueryMetricsInput(BaseModel):
    service: str = Field(..., min_length=1, max_length=64)
    since_minutes: int = Field(default=60, ge=1, le=10080)
    metric_names: list[str] | None = None


class QueryDeploymentsInput(BaseModel):
    service: str = Field(..., min_length=1, max_length=64)
    limit: int = Field(default=10, ge=1, le=50)


class FetchLogsInput(BaseModel):
    service: str = Field(..., min_length=1, max_length=64)
    since_minutes: int = Field(default=60, ge=1, le=10080)
    level: Literal["DEBUG", "INFO", "WARN", "ERROR", "FATAL"] | None = None
    limit: int = Field(default=50, ge=1, le=200)


class SearchRunbookInput(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    top_k: int = Field(default=5, ge=1, le=20)
    strategy: Literal["bm25", "vector", "hybrid", "hybrid_rerank"] = "hybrid_rerank"


class CreateIncidentReportInput(BaseModel):
    thread_id: str = Field(..., min_length=1, max_length=128)
    tool_call_id: str = Field(..., min_length=1, max_length=128)
    incident_ref: str = Field(..., min_length=1, max_length=128)
    service: str = Field(..., min_length=1, max_length=64)
    root_cause_code: RootCauseCode
    summary: str = Field(..., min_length=1, max_length=4000)
    evidence_ids: list[str] = Field(..., min_length=1)
    recommended_action: str = Field(default="", max_length=500)


class ExecuteMitigationInput(BaseModel):
    thread_id: str = Field(..., min_length=1, max_length=128)
    tool_call_id: str = Field(..., min_length=1, max_length=128)
    approval_id: str = Field(..., min_length=1, max_length=64)
    service: str = Field(..., min_length=1, max_length=64)
    action: ActionType
    params: dict[str, Any] = Field(default_factory=dict)
