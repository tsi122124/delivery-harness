"""Print the figures RESULTS.md quotes, from the committed records only.

    python scripts/summarize_results.py

Reads ledger/*.csv (one row per stage run), ledger/model_calls.jsonl (one row per model call)
and deliveries/*.csv. Nothing is estimated: every number is a sum or a count of those rows.

Cost comes from model_calls.jsonl, which holds the provider's charge for each call. The ledger's
cost_usd on a build row is the builder's running total when it handed that attempt over, so it is
never summed; the reconciliation table sets its highest value beside the booked calls.
"""

import csv
import json
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def read_calls() -> list[dict]:
    lines = (ROOT / "ledger" / "model_calls.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def stage_table() -> None:
    print("## Stage runs per run (ledger/<scenario>__<run>.csv)")
    print("run | stage | runs | seconds | outcomes")
    for path in sorted((ROOT / "ledger").glob("*__*.csv")):
        totals = defaultdict(lambda: [0, 0.0, []])
        for row in csv.DictReader(path.open(encoding="utf-8")):
            entry = totals[row["stage"]]
            entry[0] += 1
            entry[1] += float(row["seconds"])
            entry[2].append(row["outcome"])
        for stage, (count, seconds, outcomes) in totals.items():
            print(f"{path.stem} | {stage} | {count} | {seconds:.1f} | {','.join(outcomes)}")


def reconcile() -> None:
    print("\n## Builder cost per run: booked calls against the ledger")
    print("run | booked calls | booked_usd | ledger highest build row usd | difference usd")
    booked = defaultdict(lambda: [0, 0.0])
    for call in read_calls():
        booked[call.get("run") or "-"][0] += 1
        booked[call.get("run") or "-"][1] += call["cost_usd"]
    for path in sorted((ROOT / "ledger").glob("*__*.csv")):
        run = path.stem.split("__", 1)[1]
        builds = [float(row["cost_usd"]) for row in csv.DictReader(path.open(encoding="utf-8"))
                  if row["stage"] == "build"]
        if not builds and run not in booked:
            continue
        count, cost = booked.get(run, [0, 0.0])
        highest = max(builds, default=0.0)
        print(f"{path.stem} | {count} | {cost:.6f} | {highest:.6f} | {cost - highest:.6f}")


def model_calls() -> None:
    print("\n## Model calls per run and stage (ledger/model_calls.jsonl)")
    print("run | stage | model | status | calls | seconds | cost_usd | source")
    groups = defaultdict(lambda: [0, 0.0, 0.0])
    total = 0.0
    for call in read_calls():
        # Lines written before the gateway booked provider charges have no cost_source.
        key = (call.get("run") or "-", call["stage"], call["model"], call["status"],
               call.get("cost_source", "price_list"))
        groups[key][0] += 1
        groups[key][1] += call["seconds"]
        groups[key][2] += call["cost_usd"]
        total += call["cost_usd"]
    for (run, stage, model, status, source), (count, seconds, cost) in groups.items():
        print(f"{run} | {stage} | {model} | {status} | {count} | {seconds:.1f} | {cost:.6f} | {source}")
    print(f"total booked: ${total:.6f}")


def deliveries() -> None:
    print("\n## Deliveries per run (deliveries/<scenario>__<run>.csv)")
    print("run | deliveries | by status | by version | first | last")
    for path in sorted((ROOT / "deliveries").glob("*.csv")):
        rows = list(csv.DictReader(path.open(encoding="utf-8")))
        if not rows:
            print(f"{path.stem} | 0 | - | - | - | -")
            continue
        status, version = defaultdict(int), defaultdict(int)
        for row in rows:
            status[row["status"] or row["state"]] += 1
            version[row["version"] or "none"] += 1
        times = sorted(row["created_at"] for row in rows)
        print(f"{path.stem} | {len(rows)} | {dict(status)} | {dict(version)} | {times[0]} | {times[-1]}")


if __name__ == "__main__":
    stage_table()
    model_calls()
    reconcile()
    deliveries()
