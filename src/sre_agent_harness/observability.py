import hashlib
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from psycopg.types.json import Jsonb

from .db import open_conn


class BudgetExceededError(RuntimeError):
    def __init__(self, run_id: str, spent_cny: Decimal, limit_cny: Decimal):
        self.run_id = run_id
        self.spent_cny = spent_cny
        self.limit_cny = limit_cny
        super().__init__(f"Run {run_id} spent {spent_cny} CNY with limit {limit_cny}")


def calculate_cost_cny(input_tokens, output_tokens, input_price_per_1m, output_price_per_1m) -> Decimal:
    input_price = Decimal(str(input_price_per_1m))
    output_price = Decimal(str(output_price_per_1m))
    _require_nonnegative(input_tokens, output_tokens, input_price, output_price)
    total = Decimal(input_tokens) * input_price + Decimal(output_tokens) * output_price
    return (total / Decimal(1_000_000)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def _require_nonnegative(*values):
    if any(not value.is_finite() or value < 0 for value in map(Decimal, values)):
        raise ValueError("Token counts, prices and costs must be finite and nonnegative")


def make_deterministic_span_id(thread_id, step_idx, scope, discriminator="") -> str:
    key = json.dumps([thread_id, step_idx, scope, discriminator], separators=(",", ":"))
    return hashlib.sha256(key.encode()).hexdigest()[:16]


class TraceRecorder:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def record_span(
        self, *, trace_id: str, span_id: str, thread_id: str, step_idx: int, name: str,
        run_id: str | None = None, parent_span_id: str | None = None, kind: str = "INTERNAL",
        status_code: str = "OK", attributes: dict | None = None,
        start_time: datetime | None = None, end_time: datetime | None = None, conn=None,
    ) -> bool:
        end = end_time or datetime.now(UTC)
        start = start_time or end
        with (open_conn(self.dsn) if conn is None else nullcontext(conn)) as connection:
            inserted = connection.execute(
                "INSERT INTO obs.traces (trace_id,span_id,parent_span_id,thread_id,run_id,step_idx,"
                "name,kind,start_time,end_time,latency_ms,status_code,attributes) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                "ON CONFLICT (span_id) DO NOTHING RETURNING span_id",
                (trace_id, span_id, parent_span_id, thread_id, run_id, step_idx, name, kind,
                 start, end, (end - start).total_seconds() * 1000, status_code, Jsonb(attributes or {})),
            ).fetchone()
            return inserted is not None

    @staticmethod
    def _get_llm_step(conn, span_id, *, thread_id, run_id):
        row = conn.execute(
            "SELECT attributes FROM obs.traces WHERE span_id=%s AND thread_id=%s AND run_id=%s "
            "AND name='llm.complete'", (span_id, thread_id, run_id),
        ).fetchone()
        return row["attributes"] if row else None

    def get_llm_step(self, span_id: str, *, thread_id: str, run_id: str) -> dict | None:
        with open_conn(self.dsn) as conn:
            return self._get_llm_step(conn, span_id, thread_id=thread_id, run_id=run_id)

    def record_llm_step(
        self, *, trace_id: str, span_id: str, thread_id: str, run_id: str, step_idx: int,
        attributes: dict, start_time: datetime, usage: dict | None,
    ) -> dict:
        with open_conn(self.dsn) as conn:
            inserted = self.record_span(
                trace_id=trace_id, span_id=span_id, thread_id=thread_id, run_id=run_id,
                step_idx=step_idx, name="llm.complete", kind="CLIENT",
                status_code="OK" if usage is not None else "ERROR", attributes=attributes,
                start_time=start_time, conn=conn,
            )
            if inserted:
                if usage is not None:
                    CostLedger._insert_usage(conn, run_id=run_id, thread_id=thread_id, **usage)
                return attributes
            committed = self._get_llm_step(conn, span_id, thread_id=thread_id, run_id=run_id)
            if committed is None:
                raise RuntimeError("LLM span ID belongs to a different step")
            return committed

    def get_thread_traces(self, thread_id: str) -> list[dict]:
        with open_conn(self.dsn) as conn:
            return conn.execute(
                "SELECT * FROM obs.traces WHERE thread_id=%s ORDER BY step_idx, id", (thread_id,)
            ).fetchall()


class CostLedger:
    def __init__(self, dsn: str):
        self.dsn = dsn

    @staticmethod
    def _total(conn, run_id):
        return conn.execute(
            "SELECT COALESCE(SUM(cost_cny), 0) AS total FROM obs.cost_ledger WHERE run_id=%s",
            (run_id,),
        ).fetchone()["total"]

    def get_run_cost_cny(self, run_id: str) -> Decimal:
        with open_conn(self.dsn) as conn:
            return self._total(conn, run_id)

    def assert_within_budget(self, run_id: str, limit_cny) -> Decimal:
        limit = Decimal(str(limit_cny))
        spent = self.get_run_cost_cny(run_id)
        if limit <= 0 or spent >= limit:
            raise BudgetExceededError(run_id, spent, limit)
        return spent

    def record_usage(
        self, *, run_id: str, thread_id: str, model: str, input_tokens: int,
        output_tokens: int, cost_cny: Decimal,
    ) -> Decimal:
        with open_conn(self.dsn) as conn:
            self._insert_usage(conn, run_id=run_id, thread_id=thread_id, model=model,
                               input_tokens=input_tokens, output_tokens=output_tokens, cost_cny=cost_cny)
            return self._total(conn, run_id)

    @staticmethod
    def _insert_usage(conn, *, run_id, thread_id, model, input_tokens, output_tokens, cost_cny):
        _require_nonnegative(input_tokens, output_tokens, cost_cny)
        conn.execute(
            "INSERT INTO obs.cost_ledger (run_id,thread_id,model,input_tokens,output_tokens,"
            "cost_cny) VALUES (%s,%s,%s,%s,%s,%s)",
            (run_id, thread_id, model, input_tokens, output_tokens, cost_cny),
        )
