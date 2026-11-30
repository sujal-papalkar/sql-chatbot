"""
CLI to export auto-generated catalog descriptions to CSV for human review,
and import reviewed descriptions back into chatbot.catalog_tables.
Usage:
  python scripts/review_catalog.py export catalog_review.csv
  python scripts/review_catalog.py import catalog_review.csv
"""
import argparse
import asyncio
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.core.db import get_pool  # noqa: E402


async def export_csv(out_path: Path) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT table_name, schema_name, domain, kind, description, description_source, reviewed
            FROM chatbot.catalog_tables
            ORDER BY reviewed ASC, table_name ASC;
            """
        )
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["table_name", "schema_name", "domain", "kind", "description", "description_source", "reviewed"])
        for r in rows:
            writer.writerow([r["table_name"], r["schema_name"], r["domain"], r["kind"], r["description"], r["description_source"], r["reviewed"]])
    print(f"Exported {len(rows)} catalog tables to {out_path}")


async def import_csv(in_path: Path) -> None:
    pool = await get_pool()
    updated = 0
    with in_path.open("r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        async with pool.acquire() as conn:
            async with conn.transaction():
                for row in reader:
                    tbl = (row.get("table_name") or "").strip()
                    desc = (row.get("description") or "").strip()
                    if not tbl or not desc:
                        continue
                    res = await conn.execute(
                        """
                        UPDATE chatbot.catalog_tables
                        SET description = $2, description_source = 'human', reviewed = TRUE, updated_at = now()
                        WHERE table_name = $1;
                        """,
                        tbl,
                        desc,
                    )
                    if res.endswith("1"):
                        updated += 1
    print(f"Imported {updated} reviewed descriptions from {in_path}")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Export/import catalog descriptions for human review.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_exp = sub.add_parser("export")
    p_exp.add_argument("csv_path", type=Path)
    p_imp = sub.add_parser("import")
    p_imp.add_argument("csv_path", type=Path)
    args = parser.parse_args()

    if args.cmd == "export":
        await export_csv(args.csv_path)
    else:
        await import_csv(args.csv_path)


if __name__ == "__main__":
    asyncio.run(main())
