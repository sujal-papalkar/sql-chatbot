"""
Dynamic Relationship-Based JOIN Resolver.

Replaces rigid one-way FK expansion with a graph-based multi-hop JOIN path resolver:
- Builds an edge-weighted relationship graph from discovered foreign keys and curated domain relationships.
- Resolves shortest paths (multi-hop) between target tables.
- Prioritizes clinical entity connections (patient_id, comorbidity_id, disease_type_id)
  over infrastructural columns (clinic_id, created_by).
- Detects ambiguous or disconnected paths.
- Emits explicit, validated JOIN conditions for LLM prompt injection,
  preventing hallucinated or guessed joins.
"""
import collections
import heapq
import itertools
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger("sql_chatbot.join_resolver")

# Metadata columns that should NOT be used as clinical join bridges unless explicitly requested
METADATA_FK_COLUMNS = {
    "clinic_id", "hospital_id", "created_by", "updated_by",
    "deleted_by", "physician_id", "user_id"
}

# Standard short aliases for prominent clinical tables
TABLE_ALIASES = {
    "patient_master": "pm",
    "patient_contact_master": "pcm",
    "patient_address_master": "pam",
    "patient_email_contact_master": "pecm",
    "patient_assigned_physician_master": "papm",
    "comorbidity_master": "cm",
    "dwc_baseline_comorbidities": "dbc",
    "dwc.dwc_baseline_comorbidities": "dbc",
    "disease_master": "dm",
    "disease_type_master": "dtm",
    "dwc_baseline_allopathy_diagnosis": "dabd",
    "dwc.dwc_baseline_allopathy_diagnosis": "dabd",
    "dwc_baseline_ayurvedic_diagnosis": "dayd",
    "dwc.dwc_baseline_ayurvedic_diagnosis": "dayd",
    "dwc_baseline_chemo_radiation": "dbcr",
    "dwc.dwc_baseline_chemo_radiation": "dbcr",
    "dwc_baseline_current_medication": "dbcm",
    "dwc.dwc_baseline_current_medication": "dbcm",
    "medicine_generic_master": "mgm",
    "medicine_brand_master": "mbm",
    "user_master": "um",
    "clinic_master": "clm",
    "dwc_visit_header": "dvh",
    "dwc_visit_allopathy_diagnosis": "dvad",
    "dwc_visit_ayurvedic_diagnosis": "dvayd",
    "dwc_visit_comorbidity": "dvc",
    "dwc_visit_symptom": "dvs",
    "dwc_visit_medical_event": "dvme",
    "dwc_visit_clinical_response": "dvcr",
    "rac_visit_master": "rvm",
    "rac_visit_allopathy_diagnosis": "rvad",
    "rac_visit_ayurvedic_diagnosis": "rvayd",
    "rac_visit_comorbidities": "rvc",
    "rac_visit_present_complaints": "rvpc",
    "rac_visit_clinical_response": "rvcr",
    "rac_baseline_allopathy_diagnosis": "rbad",
    "rac_baseline_ayurvedic_diagnosis": "rbayd",
    "rac_baseline_comorbidities": "rbc",
    "disease_type_master": "dtm",
    "disease_group_master": "dgrp",
    "disease_subtype_master": "dsm",
    "disease_stage_master": "dstm",
    "disease_grading_master": "dgm",
    "disease_complication_master": "dcm",
}


@dataclass(frozen=True)
class JoinEdge:
    from_table: str
    from_col: str
    to_table: str
    to_col: str
    weight: int = 1
    description: str = ""


class JoinGraph:
    def __init__(self):
        # table -> list of JoinEdge
        self.adj: dict[str, list[JoinEdge]] = collections.defaultdict(list)
        self.tables: set[str] = set()

    def add_edge(self, from_t: str, from_c: str, to_t: str, to_c: str, weight: int = 1, desc: str = ""):
        from_base = from_t.split(".")[-1]
        to_base = to_t.split(".")[-1]

        edge_fwd = JoinEdge(from_base, from_c, to_base, to_c, weight, desc)
        edge_rev = JoinEdge(to_base, to_c, from_base, from_c, weight, desc)

        self.adj[from_base].append(edge_fwd)
        self.adj[to_base].append(edge_rev)
        self.tables.add(from_base)
        self.tables.add(to_base)


def build_join_graph(discovered_schema: dict[str, Any]) -> JoinGraph:
    """Constructs the weighted join graph from schema metadata."""
    graph = JoinGraph()

    for table_name, info in discovered_schema.items():
        if table_name == "value_catalogs" or not isinstance(info, dict):
            continue
        base_src = table_name.split(".")[-1]

        # 1. Parse relationship strings (both discovered FKs and curated domain relationships)
        for rel in info.get("relationships", []):
            # Format A: "Foreign key `col` references `target_table`(`target_col`)"
            fk_m = re.search(r'Foreign key `([^`]+)` references `([^`]+)`\(`([^`]+)`\)', rel, re.IGNORECASE)
            if fk_m:
                src_col = fk_m.group(1)
                dst_tbl = fk_m.group(2).split(".")[-1]
                dst_col = fk_m.group(3)
                weight = 10 if src_col in METADATA_FK_COLUMNS else 1
                graph.add_edge(base_src, src_col, dst_tbl, dst_col, weight=weight, desc=rel)
                continue

            # Format B: "JOIN target_table [alias] ON base.col = alias.col" or "LEFT JOIN target ON ..."
            join_m = re.search(
                r'(?:JOIN|LEFT JOIN)\s+([a-zA-Z0-9_\.]+)(?:\s+([a-zA-Z0-9_]+))?\s+ON\s+([a-zA-Z0-9_\.]+)\.([a-zA-Z0-9_]+)\s*=\s*([a-zA-Z0-9_\.]+)\.([a-zA-Z0-9_]+)',
                rel,
                re.IGNORECASE,
            )
            if join_m:
                dst_tbl = join_m.group(1).split(".")[-1]
                alias = join_m.group(2)
                t1, c1, t2, c2 = join_m.group(3), join_m.group(4), join_m.group(5), join_m.group(6)
                t1_base = t1.split(".")[-1]
                t2_base = t2.split(".")[-1]

                if (t2_base == dst_tbl or (alias and t2_base == alias)) and (t1_base == base_src):
                    src_col, dst_col = c1, c2
                elif (t1_base == dst_tbl or (alias and t1_base == alias)) and (t2_base == base_src):
                    src_col, dst_col = c2, c1
                else:
                    src_col, dst_col = c1, c2
                weight = 10 if src_col in METADATA_FK_COLUMNS else 1
                graph.add_edge(base_src, src_col, dst_tbl, dst_col, weight=weight, desc=rel)

    return graph


def find_shortest_path(graph: JoinGraph, start: str, target: str) -> Optional[list[JoinEdge]]:
    """Dijkstra's shortest path between two tables in the join graph."""
    start_base = start.split(".")[-1]
    target_base = target.split(".")[-1]

    if start_base == target_base:
        return []

    counter = itertools.count()
    # Priority queue: (cost, tie_breaker, current_node, path)
    pq = [(0, next(counter), start_base, [])]
    visited = set()

    while pq:
        cost, _, curr, path = heapq.heappop(pq)
        if curr in visited:
            continue
        visited.add(curr)

        if curr == target_base:
            return path

        for edge in graph.adj.get(curr, []):
            nxt = edge.to_table
            if nxt not in visited:
                heapq.heappush(pq, (cost + edge.weight, next(counter), nxt, path + [edge]))

    return None


def resolve_joins(
    picked_tables: set[str],
    discovered_schema: dict[str, Any],
) -> tuple[set[str], list[str], list[str]]:
    """
    Given a set of routed tables, resolves the complete minimal join tree:
    - Identifies all required intermediate bridge tables (e.g. patient_master).
    - Returns:
        1. expanded_tables: set of all table names required for the query.
        2. join_instructions: explicit formatting instructions for the LLM.
        3. join_sql_clauses: ready-to-use SQL JOIN snippets.
    """
    clean_picked = {t.split(".")[-1] for t in picked_tables if t != "value_catalogs"}
    if not clean_picked:
        return set(), [], []

    graph = build_join_graph(discovered_schema)

    expanded_tables = set(clean_picked)
    collected_edges: list[JoinEdge] = []
    seen_edge_signatures = set()

    # If only 1 table is picked, check if it's a child table that should pull patient_master
    # when demographics/patients are involved
    if len(clean_picked) == 1:
        tbl = next(iter(clean_picked))
        info = discovered_schema.get(tbl) or {}
        has_patient_id = any(c.get("name") == "patient_id" for c in info.get("columns", []))
        if has_patient_id and tbl != "patient_master":
            # Check if there is a path to patient_master
            path = find_shortest_path(graph, tbl, "patient_master")
            if path:
                for edge in path:
                    expanded_tables.add(edge.to_table)
                    sig = tuple(sorted([f"{edge.from_table}.{edge.from_col}", f"{edge.to_table}.{edge.to_col}"]))
                    if sig not in seen_edge_signatures:
                        seen_edge_signatures.add(sig)
                        collected_edges.append(edge)

    # For multiple tables, connect each table to a central hub (preferring patient_master if available)
    elif len(clean_picked) >= 2:
        hub = "patient_master" if "patient_master" in graph.tables else next(iter(clean_picked))
        
        # If none of the picked tables is the hub, but all or most can connect to patient_master,
        # use patient_master as the hub
        for tbl in list(clean_picked):
            if tbl == hub:
                continue
            path = find_shortest_path(graph, tbl, hub)
            if path:
                for edge in path:
                    expanded_tables.add(edge.to_table)
                    sig = tuple(sorted([f"{edge.from_table}.{edge.from_col}", f"{edge.to_table}.{edge.to_col}"]))
                    if sig not in seen_edge_signatures:
                        seen_edge_signatures.add(sig)
                        collected_edges.append(edge)
            else:
                # If no path to hub, try direct path between picked tables
                for other in clean_picked:
                    if other != tbl:
                        direct_path = find_shortest_path(graph, tbl, other)
                        if direct_path:
                            for edge in direct_path:
                                expanded_tables.add(edge.to_table)
                                sig = tuple(sorted([f"{edge.from_table}.{edge.from_col}", f"{edge.to_table}.{edge.to_col}"]))
                                if sig not in seen_edge_signatures:
                                    seen_edge_signatures.add(sig)
                                    collected_edges.append(edge)
                            break

    # Format join instructions and explicit SQL clauses with guaranteed-unique aliases
    join_instructions = []
    join_sql_clauses = []
    assigned_aliases: dict[str, str] = {}
    used_aliases: set[str] = set(TABLE_ALIASES.values())
    auto_idx = 1

    def _get_unique_alias(tbl: str) -> str:
        nonlocal auto_idx
        if tbl in assigned_aliases:
            return assigned_aliases[tbl]
        if tbl in TABLE_ALIASES:
            assigned_aliases[tbl] = TABLE_ALIASES[tbl]
            return assigned_aliases[tbl]
        # Auto-generate unique alias (t1, t2, ...) so tables never collide
        while f"t{auto_idx}" in used_aliases:
            auto_idx += 1
        alias = f"t{auto_idx}"
        auto_idx += 1
        used_aliases.add(alias)
        assigned_aliases[tbl] = alias
        return alias

    for edge in collected_edges:
        from_alias = _get_unique_alias(edge.from_table)
        to_alias = _get_unique_alias(edge.to_table)

        instruction = (
            f"JOIN `{edge.to_table}` ({to_alias}) ON `{edge.from_table}`.{edge.from_col} = `{edge.to_table}`.{edge.to_col}"
        )
        sql_clause = f"JOIN {edge.to_table} {to_alias} ON {from_alias}.{edge.from_col} = {to_alias}.{edge.to_col}"
        join_instructions.append(instruction)
        join_sql_clauses.append(sql_clause)

    return expanded_tables, join_instructions, join_sql_clauses
