"""Measure the contribution of semantic and value evidence to retrieval."""
import argparse
import asyncio
import json
from pathlib import Path
import re
from statistics import mean
import sys
import time

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.catalog.retrieval import retrieve_schema
from app.core.config import settings
from app.core.db import close_pool


async def main(args):
    if not re.fullmatch(r"rasayu_nlq_eval_[a-f0-9]{8}", args.database):
        raise ValueError("An isolated synthetic database is required.")
    settings.db_name = args.database
    ids = {row["id"] for row in json.loads(args.cases.read_text(encoding="utf-8"))["cases"]}
    corpus = yaml.safe_load(args.golden.read_text(encoding="utf-8"))
    modes = (("hybrid", True, True), ("without_schema_vectors", False, True), ("without_value_search", True, False))
    results = {name: [] for name, _, _ in modes}
    try:
        for index, case in enumerate(row for row in corpus if row["id"] in ids):
            required = set(case.get("expected_mandatory_tables") or [])
            if not required:
                continue
            relevant = required | set(case.get("expected_optional_tables") or [])
            # Rotate order so the same variant does not always pay cache warm-up.
            offset = index % len(modes)
            for name, semantic, values in modes[offset:] + modes[:offset]:
                started = time.perf_counter()
                got = await retrieve_schema(case["question"], semantic_retrieval=semantic, value_retrieval=values)
                found = {row.table.table_name for row in got.tables}
                results[name].append({
                    "id": case["id"], "all_required": required <= found,
                    "precision": len(found & relevant) / max(1, len(found)),
                    "required_recall": len(found & required) / len(required),
                    "ms": round((time.perf_counter() - started) * 1000, 2),
                })
    finally:
        await close_pool()
    out = {
        name: {
            "cases": rows,
            "all_required": sum(row["all_required"] for row in rows),
            "mean_precision": mean(row["precision"] for row in rows),
            "mean_required_recall": mean(row["required_recall"] for row in rows),
            "mean_ms": mean(row["ms"] for row in rows),
        }
        for name, rows in results.items() if rows
    }
    args.output.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(args.output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True)
    parser.add_argument("--golden", type=Path, required=True)
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    asyncio.run(main(parser.parse_args()))
