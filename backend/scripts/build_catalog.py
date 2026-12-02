"""
CLI to build/refresh chatbot.catalog_* from PostgreSQL pg_catalog + curated JSON.
Usage:
  python scripts/build_catalog.py
  python scripts/build_catalog.py --no-embeddings
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.catalog.builder import build_catalog, refresh_catalog_values  # noqa: E402
from scripts.run_migrations import run_migrations  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser(description="Build/refresh the NL2SQL PostgreSQL catalog.")
    parser.add_argument("--no-embeddings", action="store_true", help="Skip OpenAI embedding calls.")
    parser.add_argument("--llm-descriptions", action="store_true", help="Generate LLM descriptions for undocumented tables.")
    parser.add_argument("--values-only", action="store_true", help="Refresh indexed values without rebuilding schemas or embeddings.")
    args = parser.parse_args()

    await run_migrations()
    if args.values_only:
        refreshed = await refresh_catalog_values()
        print("Catalog values refreshed." if refreshed else "Catalog value refresh already running.")
        return
    stats = await build_catalog(
        compute_embeddings=not args.no_embeddings,
        use_llm_descriptions=args.llm_descriptions,
    )
    print("Catalog build complete:", stats)
    if stats.get("failed_embeddings"):
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
