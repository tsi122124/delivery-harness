"""Copy each run's records out of workdir/ into the folders the repo commits.

    ledger/<scenario>__<run_id>.csv        every stage run (harness, model, tokens, cost, time, commit)
    ledger/model_calls.jsonl                every model call the gateway made (never the prompt)
    deliveries/<scenario>__<run_id>.csv     every delivery: request_id, version, status, time
    conversations/<scenario>__<run_id>/     the Q&A behind each mold, and the molds themselves
    checks/<scenario>__<run_id>/<version>/  the examiner's checks, its call and the mold hash they came from
    checks/<scenario>__<run_id>/gates/      the gate's record of every attempt

workdir/ holds the live databases and is not committed. These files are plain copies, so every
figure in RESULTS.md and CLAIMS.md can be traced to a row here. Run from the repo root:

    python scripts/export_records.py
"""

import csv
import json
import shutil
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNS = ROOT / "workdir" / "runs"
MOLD_RECORDS = ("conversations.jsonl", "mold-*.json", "questions-*.json", "answers-*.json")
DELIVERY_FIELDS = ["request_id", "version", "status", "state", "created_at", "updated_at", "summary"]


def scenario_of(run: Path) -> str:
    products = [p.name for p in (run / "products").iterdir() if p.is_dir()] if (run / "products").exists() else []
    return products[0] if products else "unknown"


def rows(db: Path, query: str) -> list[dict]:
    connection = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in connection.execute(query)]
    finally:
        connection.close()


def write_csv(path: Path, records: list[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)


def delivery_record(row: dict) -> dict:
    result = json.loads(row["result"]) if row["result"] else {}
    return {"request_id": row["request_id"], "version": result.get("served_by_version", ""),
            "status": result.get("status", ""), "state": row["state"], "created_at": row["created_at"],
            "updated_at": row["updated_at"], "summary": result.get("summary", "")}


def export_run(run: Path) -> str:
    db = run / "harness.db"
    if not db.exists():
        return f"{run.name}: no database, skipped"
    name = f"{scenario_of(run)}__{run.name}"
    ledger = rows(db, "SELECT * FROM ledger ORDER BY id")
    if ledger:
        write_csv(ROOT / "ledger" / f"{name}.csv", ledger, list(ledger[0]))
    deliveries = [delivery_record(row) for row in rows(db, "SELECT * FROM deliveries ORDER BY created_at")]
    write_csv(ROOT / "deliveries" / f"{name}.csv", deliveries, DELIVERY_FIELDS)
    copied = gate_files = 0
    for product in (run / "products").iterdir() if (run / "products").exists() else []:
        for pattern in MOLD_RECORDS:
            for source in product.glob(pattern):
                target = ROOT / "conversations" / name / source.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                copied += 1
        for folder in ("checks", "gates"):
            for source in (product / folder).rglob("*") if (product / folder).exists() else []:
                if source.is_file():
                    target = ROOT / "checks" / name / source.relative_to(product / "checks" if folder == "checks" else product)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
                    gate_files += 1
    return (f"{name}: {len(ledger)} stage runs, {len(deliveries)} deliveries, {copied} discovery files, "
            f"{gate_files} check and gate files")


def main() -> None:
    for run in sorted(p for p in RUNS.iterdir() if p.is_dir()):
        print(export_run(run))
    calls = ROOT / "workdir" / "model_calls.jsonl"
    if calls.exists():
        (ROOT / "ledger").mkdir(exist_ok=True)
        shutil.copyfile(calls, ROOT / "ledger" / "model_calls.jsonl")
        print(f"model calls: {sum(1 for _ in calls.open(encoding='utf-8'))} lines")


if __name__ == "__main__":
    main()
