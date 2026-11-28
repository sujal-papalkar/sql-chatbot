import asyncio
import json
import logging
from pathlib import Path
import asyncpg

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("extract_schema")

DB_USER = "postgres"
DB_PASS = "root123"
DB_HOST = "127.0.0.1"
DB_PORT = 5432
DB_NAME = "sql_chatbot_rasayu"

SCHEMAS = ("public", "dwc", "rac")

async def extract_schema():
    conn = await asyncpg.connect(
        user=DB_USER,
        password=DB_PASS,
        database=DB_NAME,
        host=DB_HOST,
        port=DB_PORT,
    )
    logger.info("Connected to %s on %s:%s", DB_NAME, DB_HOST, DB_PORT)

    # 1. Fetch tables
    tables_rows = await conn.fetch("""
        SELECT table_schema, table_name
        FROM information_schema.tables
        WHERE table_schema IN ('public', 'dwc', 'rac')
          AND table_type = 'BASE TABLE'
        ORDER BY table_schema, table_name;
    """)
    logger.info("Found %d base tables across %s", len(tables_rows), SCHEMAS)

    # 2. Fetch PKs
    pk_rows = await conn.fetch("""
        SELECT tc.table_schema, tc.table_name, kcu.column_name
        FROM information_schema.table_constraints tc
        JOIN information_schema.key_column_usage kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
        WHERE tc.constraint_type = 'PRIMARY KEY'
          AND tc.table_schema IN ('public', 'dwc', 'rac');
    """)
    pks = {(r["table_schema"], r["table_name"], r["column_name"]) for r in pk_rows}

    # 3. Fetch FKs
    fk_rows = await conn.fetch("""
        SELECT
            tc.table_schema,
            tc.table_name,
            kcu.column_name,
            ccu.table_schema AS foreign_table_schema,
            ccu.table_name AS foreign_table_name,
            ccu.column_name AS foreign_column_name
        FROM information_schema.table_constraints AS tc
        JOIN information_schema.key_column_usage AS kcu
          ON tc.constraint_name = kcu.constraint_name
         AND tc.table_schema = kcu.table_schema
        JOIN information_schema.constraint_column_usage AS ccu
          ON ccu.constraint_name = tc.constraint_name
         AND ccu.table_schema = tc.table_schema
        WHERE tc.constraint_type = 'FOREIGN KEY'
          AND tc.table_schema IN ('public', 'dwc', 'rac');
    """)
    fks = set()
    relationships_by_table = {}
    for r in fk_rows:
        src_table = r["table_name"] if r["table_schema"] == "public" else f"{r['table_schema']}.{r['table_name']}"
        target_table = r["foreign_table_name"] if r["foreign_table_schema"] == "public" else f"{r['foreign_table_schema']}.{r['foreign_table_name']}"
        fks.add((r["table_schema"], r["table_name"], r["column_name"]))
        rel_str = f"Foreign key `{r['column_name']}` references `{target_table}`(`{r['foreign_column_name']}`)"
        relationships_by_table.setdefault((r["table_schema"], r["table_name"]), []).append(rel_str)

    # 4. Fetch columns
    cols_rows = await conn.fetch("""
        SELECT table_schema, table_name, column_name, data_type, is_nullable
        FROM information_schema.columns
        WHERE table_schema IN ('public', 'dwc', 'rac')
        ORDER BY table_schema, table_name, ordinal_position;
    """)

    schema_dict = {}

    # Map SQL types to friendly types
    type_map = {
        "integer": "INTEGER",
        "bigint": "BIGINT",
        "smallint": "SMALLINT",
        "character varying": "STRING",
        "text": "TEXT",
        "boolean": "BOOLEAN",
        "timestamp without time zone": "TIMESTAMP",
        "timestamp with time zone": "TIMESTAMP",
        "date": "DATE",
        "time without time zone": "TIME",
        "numeric": "NUMERIC",
        "double precision": "FLOAT",
        "json": "JSON",
        "jsonb": "JSONB",
        "uuid": "UUID",
    }

    cols_by_table = {}
    for c in cols_rows:
        key = (c["table_schema"], c["table_name"])
        col_name = c["column_name"]
        raw_type = c["data_type"].lower()
        friendly_type = type_map.get(raw_type, raw_type.upper())
        is_pk = (c["table_schema"], c["table_name"], col_name) in pks
        is_fk = (c["table_schema"], c["table_name"], col_name) in fks
        cols_by_table.setdefault(key, []).append({
            "name": col_name,
            "type": friendly_type,
            "nullable": c["is_nullable"] == "YES",
            "pk": is_pk,
            "fk": is_fk,
        })

    for t in tables_rows:
        s = t["table_schema"]
        tbl = t["table_name"]
        key = (s, tbl)
        table_key = tbl if s == "public" else f"{s}.{tbl}"
        
        # Human readable description
        clean_name = tbl.replace("_", " ").title()
        desc = f"Stores data for {clean_name} (Schema: {s})."

        schema_dict[table_key] = {
            "schema": s,
            "table_name": tbl,
            "description": desc,
            "columns": cols_by_table.get(key, []),
            "relationships": relationships_by_table.get(key, []),
        }
        # Also store bare name if schema is dwc/rac so it's recognized under both dwc.table and table
        if s != "public" and tbl not in schema_dict:
            schema_dict[tbl] = {
                "schema": s,
                "table_name": tbl,
                "description": desc,
                "columns": cols_by_table.get(key, []),
                "relationships": relationships_by_table.get(key, []),
            }

    out_path = Path(__file__).parent / "schema_context.json"
    out_path.write_text(json.dumps(schema_dict, indent=2))
    logger.info("Saved %d tables into %s", len(schema_dict), out_path)
    await conn.close()

if __name__ == "__main__":
    asyncio.run(extract_schema())
