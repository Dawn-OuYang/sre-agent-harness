"""A persistent pre-dispatch budget for the bounded DeepSeek evaluation."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import httpx

MODEL = "deepseek-flash"
PROVIDER = "api.deepseek.com"
INPUT_MICRO_CNY = 2
OUTPUT_MICRO_CNY = 8
MAX_CONTEXT_TOKENS = 1_048_576
MAX_OUTPUT_TOKENS = 1024
RESERVATION = MAX_CONTEXT_TOKENS * INPUT_MICRO_CNY + MAX_OUTPUT_TOKENS * OUTPUT_MICRO_CNY


class LiveBudget:
    def __init__(self, path: Path, limit_micro_cny: int):
        if not 0 < limit_micro_cny <= 30_000_000:
            raise ValueError("Online evaluation limit must be in (0, 30] CNY")
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.limit = limit_micro_cny
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS charges "
                "(id INTEGER PRIMARY KEY, amount INTEGER NOT NULL, confirmed INTEGER NOT NULL)"
            )

    def reserve(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            spent = db.execute("SELECT COALESCE(SUM(amount), 0) FROM charges").fetchone()[0]
            if spent + RESERVATION > self.limit:
                return None
            return db.execute(
                "INSERT INTO charges(amount, confirmed) VALUES (?, 0)", (RESERVATION,)
            ).lastrowid

    def settle(self, reservation, input_tokens, output_tokens):
        if (type(input_tokens) is not int or type(output_tokens) is not int
                or not 1 <= input_tokens <= MAX_CONTEXT_TOKENS
                or not 0 <= output_tokens <= MAX_OUTPUT_TOKENS):
            raise ValueError("Unusable provider token usage")
        charge = input_tokens * INPUT_MICRO_CNY + output_tokens * OUTPUT_MICRO_CNY
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE charges SET amount=?, confirmed=1 WHERE id=? AND confirmed=0",
                (charge, reservation),
            )

    def totals(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT COUNT(*), COALESCE(SUM(amount), 0), "
                "COALESCE(SUM(CASE WHEN confirmed=0 THEN amount ELSE 0 END), 0) FROM charges"
            ).fetchone()


class BudgetedDeepSeekTransport(httpx.AsyncBaseTransport):
    def __init__(self, budget: LiveBudget, transport: httpx.AsyncBaseTransport):
        self.budget = budget
        self.transport = transport
        self.stop_reason = None

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.stop_reason:
            return httpx.Response(503)
        body = json.loads(request.content)
        if (
            request.method != "POST"
            or request.url.scheme != "https"
            or request.url.host != PROVIDER
            or request.url.port is not None
            or request.url.path not in ("/v1/chat/completions", "/chat/completions")
            or request.url.query
            or body.get("model") != MODEL
        ):
            raise ValueError("Unexpected online evaluation endpoint or model")

        body["max_tokens"] = MAX_OUTPUT_TOKENS
        body["thinking"] = {"type": "disabled"}
        headers = httpx.Headers(request.headers)
        headers.pop("Content-Length", None)
        capped = httpx.Request(
            "POST", request.url, headers=headers, json=body, extensions=request.extensions
        )
        reservation = self.budget.reserve()
        if reservation is None:
            self.stop_reason = "budget_limit"
            return httpx.Response(503)

        try:
            response = await self.transport.handle_async_request(capped)
        except httpx.TransportError:
            self.stop_reason = "provider_transport_unverified"
            raise
        try:
            try:
                content = await response.aread()
            except httpx.TransportError:
                self.stop_reason = "provider_transport_unverified"
                raise
            if not response.is_success:
                self.stop_reason = f"provider_http_{response.status_code}"
            else:
                try:
                    usage = response.json()["usage"]
                    self.budget.settle(
                        reservation, usage["prompt_tokens"], usage["completion_tokens"]
                    )
                except (ValueError, TypeError, KeyError):
                    self.stop_reason = "usage_unverified"
                    return httpx.Response(502)
            return httpx.Response(response.status_code, content=content)
        finally:
            await response.aclose()
