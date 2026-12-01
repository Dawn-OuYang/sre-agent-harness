"""Run the frozen simulator corpus offline and compare normalized repeated trials."""

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path

from .benchmark import TRIALS, golden_script, load_cases, run_case
from .config import load_settings
from .llm import CassetteLLM


def normalized(result):
    return {
        key: value
        for key, value in result.items()
        if key not in {"thread_id", "run_id", "latency_seconds", "policy_violations"}
    } | {
        "policy_violations": [
            {key: value for key, value in event.items() if key != "gen_ai.tool.call.id"}
            for event in result["policy_violations"]
        ]
    }


async def evaluate(settings, *, split, groups, cassette_dir, mode):
    cases = [case for case in load_cases() if split == "all" or case.split == split]
    rows = []
    totals = {}
    for group in groups:
        categories = {}
        for case in cases:
            path = cassette_dir / group / f"{case.id}.json"
            if mode == "record" and path.exists():
                raise FileExistsError(f"Recording requires a fresh cassette path: {path}")
            trials = []
            for trial in range(TRIALS[group]):
                record = mode == "record" and trial == 0
                client = CassetteLLM(
                    path,
                    mode="record" if record else "replay",
                    upstream=golden_script(case) if record else None,
                )
                result = await run_case(settings, case, client, group=group)
                result.update(category=case.category, split=case.split)
                trials.append(normalized(result))
                rows.append({**result, "trial": trial + 1})
            same = all(r == trials[0] for r in trials)
            bucket = categories.setdefault(case.category, Counter())
            bucket.update(
                tasks=1,
                passed_all_trials=int(all(r["passed"] for r in trials)),
                inconsistent_tasks=int(not same),
                incomplete_trials=sum(r["status"] != "completed" for r in trials),
                trials=len(trials),
            )
        totals[group] = categories
    return {"source": "offline_scripted_cassette", "groups": totals, "trials": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=["dev", "test", "all"], default="test")
    parser.add_argument("--group", choices=list(TRIALS), action="append")
    parser.add_argument("--mode", choices=["record", "replay"], default="replay")
    parser.add_argument("--cassette-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(
        evaluate(
            load_settings(),
            split=args.split,
            groups=args.group or list(TRIALS),
            cassette_dir=args.cassette_dir,
            mode=args.mode,
        )
    )
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(
        json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(json.dumps(result["groups"], indent=2))
    return int(
        any(
            c["inconsistent_tasks"]
            or c["incomplete_trials"]
            or (g == "G0" and c["passed_all_trials"] < c["tasks"])
            for g, categories in result["groups"].items()
            for c in categories.values()
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
