"""
CLI to review, approve, or reject learned terms in chatbot.catalog_learned_terms (A6).
Usage:
  python scripts/review_learned_terms.py list
  python scripts/review_learned_terms.py approve <raw_term>
  python scripts/review_learned_terms.py reject <raw_term>
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.core.db import get_pool  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    p_app = sub.add_parser("approve")
    p_app.add_argument("raw_term")
    p_rej = sub.add_parser("reject")
    p_rej.add_argument("raw_term")
    args = parser.parse_args()

    pool = await get_pool()
    async with pool.acquire() as conn:
        if args.cmd == "list":
            rows = await conn.fetch(
                "SELECT raw_term, resolved_value, target_table, confirmations, thumbs_up, thumbs_down, status FROM chatbot.catalog_learned_terms ORDER BY status, confirmations DESC;"
            )
            for r in rows:
                print(dict(r))
        elif args.cmd == "approve":
            await conn.execute("UPDATE chatbot.catalog_learned_terms SET status = 'approved' WHERE raw_term = $1;", args.raw_term.lower())
            print("Approved:", args.raw_term)
        elif args.cmd == "reject":
            await conn.execute("UPDATE chatbot.catalog_learned_terms SET status = 'rejected' WHERE raw_term = $1;", args.raw_term.lower())
            print("Rejected:", args.raw_term)


if __name__ == "__main__":
    asyncio.run(main())
