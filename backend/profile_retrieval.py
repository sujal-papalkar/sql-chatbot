import asyncio
import time
import numpy as np
import re
from app.catalog.retrieval import _cache, retrieve_schema, _RETRIEVAL_STOPWORDS


async def main():
    await retrieve_schema("How many active patients?")
    orig_tables = dict(_cache.tables)
    orig_emb_names = list(_cache.emb_names)
    orig_emb_matrix = _cache.emb_matrix

    try:
        from app.catalog.models import CatalogColumn, CatalogTable

        for i in range(600 - len(_cache.tables)):
            tname = f"sim_clinical_table_{i}"
            _cache.tables[tname] = CatalogTable(
                table_name=tname,
                schema_name="public",
                domain="general",
                kind="table",
                description=f"Simulated clinical table {i} for stress benchmark.",
                columns=[
                    CatalogColumn(table_name=tname, column_name="id", data_type="INTEGER", is_pk=True),
                    CatalogColumn(table_name=tname, column_name="patient_id", data_type="INTEGER", is_fk=True),
                    CatalogColumn(table_name=tname, column_name="notes", data_type="TEXT"),
                ],
            )
        _cache.emb_names = list(_cache.tables.keys())
        _cache.emb_matrix = np.random.default_rng(42).random((len(_cache.emb_names), 1536), dtype=np.float32)
        q_emb = np.random.default_rng(7).random(1536, dtype=np.float32).tolist()
        qv = np.array(q_emb, dtype=np.float32)

        q = "List current medications"
        q_clean = q.lower()
        q_words = set(re.findall(r"[a-z0-9_]+", q_clean))
        q_stems = {w.rstrip("s") for w in q_words if len(w) > 3} | q_words
        q_content_stems = {w for w in q_stems if w not in _RETRIEVAL_STOPWORDS}
        print(f"q_content_stems: {q_content_stems}")

        t0 = time.perf_counter()
        emb_name_set = set(_cache.emb_names)
        print(f"emb_name_set build ({len(emb_name_set)} items): {(time.perf_counter()-t0)*1000:.2f}ms")

        t0 = time.perf_counter()
        lex_ranked = []
        skipped = 0
        for tname, ct in _cache.tables.items():
            if ct.kind == "security":
                continue
            tok = _cache.table_tokens.get(tname)
            if tok is not None:
                name_stems, t_words, col_words, is_view = tok
            else:
                name_words = set(re.findall(r"[a-z0-9]+", tname.lower()))
                name_stems = ({w.rstrip("s") for w in name_words if len(w) > 3} | name_words) - _RETRIEVAL_STOPWORDS
                if not (q_content_stems & name_stems) and tname in emb_name_set:
                    skipped += 1
                    continue
                t_words = (
                    set(re.findall(r"[a-z0-9]+", f"{tname.replace('_', ' ')} {ct.domain} {ct.description or ''}".lower()))
                    - _RETRIEVAL_STOPWORDS
                )
                col_words = {c.column_name.lower() for c in ct.columns} - _RETRIEVAL_STOPWORDS
                is_view = ct.kind == "view"
            name_overlap = len(q_content_stems & name_stems)
            t_overlap = len(q_content_stems & t_words)
            c_overlap = len(q_content_stems & col_words)
            score = name_overlap * 3.0 + t_overlap * 1.5 + c_overlap * 1.0
            if is_view and t_overlap > 0:
                score += 0.8
            if score > 0:
                lex_ranked.append((score, tname))
        print(f"lexical loop ({len(_cache.tables)} tables, {skipped} skipped): {(time.perf_counter()-t0)*1000:.2f}ms, {len(lex_ranked)} scored")

        t0 = time.perf_counter()
        qn = np.linalg.norm(qv)
        sims = _cache.emb_matrix @ (qv / qn)
        top_idx = np.argsort(-sims)[:30]
        print(f"numpy matmul+argsort {_cache.emb_matrix.shape}: {(time.perf_counter()-t0)*1000:.2f}ms")

        # Full retrieve_schema calls to measure total
        queries = [
            "How many active patients?",
            "Patients with diabetes in Pune",
            "List current medications",
            "Visits in November",
            "Allopathy diagnosis",
        ] * 4
        latencies = []
        for q in queries:
            t0 = time.perf_counter()
            await retrieve_schema(q, query_embedding=q_emb)
            latencies.append((time.perf_counter() - t0) * 1000.0)

        p95 = float(np.percentile(latencies, 95))
        print(f"\nAll latencies: {[f'{x:.1f}' for x in sorted(latencies, reverse=True)]}")
        print(f"p95 = {p95:.1f}ms, max = {max(latencies):.1f}ms, mean = {sum(latencies)/len(latencies):.1f}ms")

    finally:
        _cache.tables = orig_tables
        _cache.emb_names = orig_emb_names
        _cache.emb_matrix = orig_emb_matrix


asyncio.run(main())
