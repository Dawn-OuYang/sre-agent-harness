from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    sre_llm_base_url: str = "https://api.deepseek.com/v1"
    sre_llm_api_key: str = ""
    sre_llm_model: str = "deepseek-chat"
    sre_llm_input_price_per_1m: float = Field(default=2.0, ge=0, allow_inf_nan=False)
    sre_llm_output_price_per_1m: float = Field(default=8.0, ge=0, allow_inf_nan=False)
    sre_live_max_cost_cny: float = Field(default=30.0, ge=0, allow_inf_nan=False)

    policy_backend: Literal["inline", "rag_gate"] = Field(
        default="inline",
        validation_alias="POLICY_BACKEND",
    )
    rag_gate_url: str = Field(
        default="http://127.0.0.1:18001",
        validation_alias="RAG_GATE_URL",
    )

    pg_admin_dsn: str = Field(
        default="postgresql://sre_admin:sre_admin_dev@127.0.0.1:54329/sre_harness",
        validation_alias="PG_ADMIN_DSN",
    )
    pg_mcp_dsn: str = Field(
        default="postgresql://sre_mcp_rw:sre_mcp_dev@127.0.0.1:54329/sre_harness",
        validation_alias="PG_MCP_DSN",
    )
    pg_agent_dsn: str = Field(
        default="postgresql://sre_agent_rw:sre_agent_dev@127.0.0.1:54329/sre_harness",
        validation_alias="PG_AGENT_DSN",
    )
    pg_test_admin_dsn: str = Field(
        default="postgresql://sre_admin:sre_admin_dev@127.0.0.1:54329/sre_harness_test",
        validation_alias="PG_TEST_ADMIN_DSN",
    )
    pg_test_mcp_dsn: str = Field(
        default="postgresql://sre_mcp_rw:sre_mcp_dev@127.0.0.1:54329/sre_harness_test",
        validation_alias="PG_TEST_MCP_DSN",
    )
    pg_test_agent_dsn: str = Field(
        default="postgresql://sre_agent_rw:sre_agent_dev@127.0.0.1:54329/sre_harness_test",
        validation_alias="PG_TEST_AGENT_DSN",
    )

    policy_file: Path = Path("policies/change_guard.yaml")
    runbooks_dir: Path = Path("data/runbooks")
    max_steps: int = 12
    tool_timeout_seconds: float = 10.0
    context_budget_chars: int = 16000
    keep_recent_messages: int = 4
    approval_ttl_seconds: int = 1800
    llm_timeout_seconds: float = 45.0
    llm_temperature: float = 0.0
    llm_max_retries: int = 2


def load_settings() -> Settings:
    return Settings()
