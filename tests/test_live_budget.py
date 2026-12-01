import asyncio
import json

import httpx
import pytest

from sre_agent_harness.live_budget import (
    MAX_OUTPUT_TOKENS,
    RESERVATION,
    BudgetedDeepSeekTransport,
    LiveBudget,
)
from sre_agent_harness.llm import LLMClientError, OpenAICompatLLM


def client(transport):
    return OpenAICompatLLM(
        "https://api.deepseek.com/v1", "fixture-key", "deepseek-flash",
        transport=transport, max_retries=0,
    )


async def test_budget_refuses_before_dispatch_across_connections(tmp_path):
    started = asyncio.Event()
    finish = asyncio.Event()

    async def complete(request):
        body = json.loads(request.content)
        assert body["max_tokens"] == MAX_OUTPUT_TOKENS
        assert body["thinking"] == {"type": "disabled"}
        started.set()
        await finish.wait()
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5},
        })

    path = tmp_path / "budget.sqlite3"
    fixture = httpx.MockTransport(complete)
    primary = LiveBudget(path, RESERVATION)
    first = client(BudgetedDeepSeekTransport(primary, fixture))
    task = asyncio.create_task(first.complete([], []))
    await started.wait()
    other = BudgetedDeepSeekTransport(LiveBudget(path, RESERVATION), fixture)
    with pytest.raises(LLMClientError, match="LLM_HTTP_503"):
        await client(other).complete([], [])
    assert other.stop_reason == "budget_limit"
    assert primary.totals() == (1, RESERVATION, RESERVATION)
    finish.set()
    assert (await task).content == "ok"
    assert primary.totals() == (1, 80, 0)


@pytest.mark.parametrize("usage", [None, {"prompt_tokens": 4, "completion_tokens": 999_999}])
async def test_unverified_usage_retains_reservation_and_stops(tmp_path, usage):
    budget = LiveBudget(tmp_path / "budget.sqlite3", RESERVATION * 2)
    network = httpx.MockTransport(lambda _: httpx.Response(200, json={"usage": usage}))
    transport = BudgetedDeepSeekTransport(budget, network)
    llm = client(transport)
    with pytest.raises(LLMClientError, match="LLM_HTTP_502"):
        await llm.complete([], [])
    with pytest.raises(LLMClientError, match="LLM_HTTP_503"):
        await llm.complete([], [])
    assert transport.stop_reason == "usage_unverified"
    assert budget.totals() == (1, RESERVATION, RESERVATION)
