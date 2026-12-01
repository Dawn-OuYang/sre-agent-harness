"""Serve the order-api simulation on localhost with scripted model replies."""

import argparse
import os

import uvicorn
from kill_recovery_worker import recovery_plan

from sre_agent_harness.api import create_app
from sre_agent_harness.config import load_settings
from sre_agent_harness.db import assert_safe_reset_dsn
from sre_agent_harness.llm import ScriptedLLM


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=18002)
    args = parser.parse_args()
    cfg = load_settings()
    target = cfg.pg_test_agent_dsn
    tools = target if os.environ.get("MCP_TOOLS_URL") else cfg.pg_test_mcp_dsn
    for dsn in (target, tools):
        if assert_safe_reset_dsn(dsn) != "sre_harness_test":
            raise ValueError("The demo requires the simulator test database")
    cfg = cfg.model_copy(update={"pg_agent_dsn": target, "pg_mcp_dsn": tools})
    uvicorn.run(create_app(settings=cfg, llm=ScriptedLLM(recovery_plan)),
                host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
