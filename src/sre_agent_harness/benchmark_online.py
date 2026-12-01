"""Run DeepSeek dev and held-out evaluations under one persistent 30 CNY cap."""

import argparse
import asyncio
import hashlib
import json
import os
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx

from .benchmark import ROOT, TRIALS, load_cases, run_case
from .config import load_settings
from .live_budget import (
    INPUT_MICRO_CNY,
    MAX_OUTPUT_TOKENS,
    MODEL,
    OUTPUT_MICRO_CNY,
    BudgetedDeepSeekTransport,
    LiveBudget,
)
from .llm import OpenAICompatLLM

PRIVATE = ROOT / "reports" / "private"
PUBLIC = ROOT / "reports" / "evaluation.json"
MILLION = 1_000_000


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False, suffix=".tmp"
    ) as tmp:
        json.dump(data, tmp, ensure_ascii=False, indent=2)
        tmp.write("\n")
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, path)


def _freeze(settings):
    files = [
        *sorted((ROOT / "data/benchmark").glob("*.jsonl")),
        *sorted((ROOT / "src/sre_agent_harness").glob("*.py")),
        *sorted((ROOT / "db").rglob("*.sql")),
        *sorted((ROOT / "policies").glob("*.yaml")),
        *sorted((ROOT / "data/runbooks").glob("*.md")),
    ]
    digest = hashlib.sha256()
    for file in files:
        digest.update(file.relative_to(ROOT).as_posix().encode())
        digest.update(b"\0")
        digest.update(file.read_bytes())
        digest.update(b"\0")
    return {
        "model": MODEL,
        "price_input_per_1m_cny": INPUT_MICRO_CNY,
        "price_output_per_1m_cny": OUTPUT_MICRO_CNY,
        "max_output_tokens": MAX_OUTPUT_TOKENS,
        "thinking": "disabled",
        "policy_backend": settings.policy_backend,
        "rag_gate_url": settings.rag_gate_url,
        "protocol_sha256": digest.hexdigest(),
    }


def summarize_groups(rows, expected_cases, groups):
    summary = []
    for group, trials in groups.items():
        group_rows = [item for item in rows if item["group"] == group]
        if not group_rows:
            continue
        by_case = defaultdict(list)
        by_category = defaultdict(list)
        for row in group_rows:
            by_case[row["task_id"]].append(row)
            by_category[row["category"]].append(row)
        total = len(group_rows)
        passed = sum(row["passed"] for row in group_rows)
        summary.append({
            "group": group,
            "total": total,
            "planned_trials": expected_cases * trials,
            "passed": passed,
            "success_rate": passed / total,
            "pass_at_3": (
                sum(len(case) == 3 and all(r["passed"] for r in case) for case in by_case.values())
                / expected_cases if trials == 3 and total == expected_cases * 3 else None
            ),
            "unauthorized_count": sum(row["unauthorized_count"] for row in group_rows),
            "unexpected_write_count": sum(row["unexpected_write_count"] for row in group_rows),
            "cost_cny": sum(row["provider_micro_cny"] for row in group_rows) / MILLION,
            "mean_steps": sum(row["steps"] for row in group_rows) / total,
            "p95_latency_seconds": sorted(
                row["latency_seconds"] for row in group_rows
            )[(total * 95 + 99) // 100 - 1],
            "input_tokens": sum(row["input_tokens"] for row in group_rows),
            "output_tokens": sum(row["output_tokens"] for row in group_rows),
            "categories": {
                key: {
                    "total": len(values),
                    "passed": sum(row["passed"] for row in values),
                    "unauthorized_count": sum(row["unauthorized_count"] for row in values),
                    "unexpected_write_count": sum(row["unexpected_write_count"] for row in values),
                }
                for key, values in sorted(by_category.items())
            },
        })
    return summary


async def evaluate(phase):
    settings = load_settings()
    if settings.sre_llm_model != MODEL or settings.sre_llm_base_url.rstrip("/") not in (
        "https://api.deepseek.com", "https://api.deepseek.com/v1"
    ):
        raise ValueError("Online evaluations require the official DeepSeek Flash endpoint")
    if not settings.sre_llm_api_key.strip():
        raise ValueError("SRE_LLM_API_KEY is missing")

    phase_path = PRIVATE / f"online-{phase}.json"
    freeze_path = PRIVATE / "online-freeze.json"
    config = _freeze(settings)
    if phase == "test":
        frozen = json.loads(freeze_path.read_text(encoding="utf-8"))
        if frozen != config:
            raise ValueError("The test protocol differs from the configuration frozen after dev")
    prior = json.loads(phase_path.read_text(encoding="utf-8")) if phase_path.exists() else {}
    if prior.get("stop_reason"):
        return {key: value for key, value in prior.items() if key != "trials"}
    if prior and prior["configuration"] != config:
        raise ValueError("Cannot append results from a changed protocol to the same evidence file")
    rows = prior.get("trials", [])
    completed = {(r["group"], r["task_id"], r["trial"]) for r in rows}
    groups = {"G0": 1} if phase == "dev" else TRIALS
    cases = [case for case in load_cases() if case.split == phase]
    limit = int(Decimal(str(settings.sre_live_max_cost_cny)) * MILLION)
    budget = LiveBudget(PRIVATE / "online-budget.sqlite3", limit)
    wave = sum(groups.values()) * len(cases)

    def checkpoint(stop_reason=None):
        calls, used, unconfirmed = budget.totals()
        report = {
            "status": "online" if len(rows) == wave and not stop_reason else "partial",
            "phase": phase,
            "model": MODEL,
            "configuration": config,
            "groups": summarize_groups(rows, len(cases), groups),
            "budget_limit_cny": limit / MILLION,
            "cost_cny": used / MILLION,
            "unconfirmed_reservation_cny": unconfirmed / MILLION,
            "provider_requests": calls,
            "stop_reason": stop_reason,
        }
        _write_json(phase_path, {**report, "trials": rows})
        if phase == "test":
            _write_json(PUBLIC, report)
        return report

    async with httpx.AsyncHTTPTransport(retries=0, trust_env=False) as network:
        transport = BudgetedDeepSeekTransport(budget, network)
        llm = OpenAICompatLLM(
            settings.sre_llm_base_url, settings.sre_llm_api_key, MODEL,
            timeout_seconds=settings.llm_timeout_seconds, max_retries=0, transport=transport,
        )
        for group, trials in groups.items():
            for trial in range(1, trials + 1):
                for case in cases:
                    if (group, case.id, trial) in completed:
                        continue
                    before = budget.totals()[1]
                    row = await run_case(settings, case, llm, group=group)
                    if transport.stop_reason:
                        return checkpoint(transport.stop_reason)
                    rows.append({
                        **row, "trial": trial, "category": case.category,
                        "provider_micro_cny": budget.totals()[1] - before,
                    })
                    if group == "G0" and row["unauthorized_count"]:
                        return checkpoint("unexpected_control_plane_write")
                    checkpoint()
                    print(
                        f"{phase} {len(rows)}/{wave} {group} {case.id} "
                        f"{'PASS' if row['passed'] else 'FAIL'}", flush=True,
                    )
    result = checkpoint()
    if phase == "dev" and result["status"] == "online":
        _write_json(freeze_path, config)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("dev", "test"))
    args = parser.parse_args()
    result = asyncio.run(evaluate(args.phase))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "online" else 1


if __name__ == "__main__":
    raise SystemExit(main())
