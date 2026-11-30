"""
Catalog-driven Relationship-Based JOIN Resolver.
Builds the FK graph from chatbot.catalog_fks (no hardcoded table names).
"""
from __future__ import annotations

import collections
import heapq
import itertools
from dataclasses import dataclass

from app.catalog.models import CatalogFK

METADATA_FK_COLUMNS = {
    "clinic_id", "hospital_id", "created_by", "updated_by",
    "deleted_by", "physician_id", "user_id",
}


def make_alias(table_name: str, used: set[str]) -> str:
    base = table_name.split(".")[-1]
    words = [w for w in base.split("_") if w]
    alias = "".join(w[0] for w in words) or "t"
    if alias not in used:
        used.add(alias)
        return alias
    for i in range(2, len(words) + 1):
        candidate = "".join(w[0] for w in words[:i]) + words[-1][1:2]
        if candidate not in used:
            used.add(candidate)
            return candidate
    for n in range(2, 999):
        candidate = f"{alias}{n}"
        if candidate not in used:
            used.add(candidate)
            return candidate
    return alias


@dataclass(frozen=True)
class JoinEdge:
    from_table: str
    from_col: str
    to_table: str
    to_col: str
    weight: int = 1


class JoinGraph:
    def __init__(self) -> None:
        self.adj: dict[str, list[JoinEdge]] = collections.defaultdict(list)
        self.tables: set[str] = set()

    def add_edge(self, from_t: str, from_c: str, to_t: str, to_c: str, weight: int = 1) -> None:
        fb = from_t.split(".")[-1].lower()
        tb = to_t.split(".")[-1].lower()
        self.adj[fb].append(JoinEdge(fb, from_c, tb, to_c, weight))
        self.adj[tb].append(JoinEdge(tb, to_c, fb, from_c, weight))
        self.tables.add(fb)
        self.tables.add(tb)

    def shortest_path(self, start: str, end: str, max_hops: int = 4) -> list[JoinEdge] | None:
        sb = start.split(".")[-1].lower()
        eb = end.split(".")[-1].lower()
        if sb == eb:
            return []
        if sb not in self.tables or eb not in self.tables:
            return None

        counter = itertools.count()
        heap: list[tuple[int, int, str, list[JoinEdge]]] = [(0, next(counter), sb, [])]
        visited: dict[str, int] = {sb: 0}

        while heap:
            cost, _, curr, path = heapq.heappop(heap)
            if curr == eb:
                return path
            if len(path) >= max_hops:
                continue
            for edge in self.adj[curr]:
                new_cost = cost + edge.weight
                if edge.to_table not in visited or new_cost < visited[edge.to_table]:
                    visited[edge.to_table] = new_cost
                    heapq.heappush(heap, (new_cost, next(counter), edge.to_table, path + [edge]))
        return None


def build_join_graph(fks: list[CatalogFK], patient_root: str = "") -> JoinGraph:
    graph = JoinGraph()
    root_base = patient_root.split(".")[-1].lower()
    for fk in fks:
        sc = fk.src_column.lower()
        if sc.startswith("transfer_from_"):
            continue
        weight = 10 if sc in METADATA_FK_COLUMNS else 1
        if fk.dst_table.split(".")[-1].lower() == root_base and weight == 1:
            weight = 1
        graph.add_edge(fk.src_table, sc, fk.dst_table, fk.dst_column.lower(), weight=weight)
    return graph


def resolve_joins_from_fks(
    selected_tables: list[str],
    fks: list[CatalogFK],
    patient_root: str = "",
) -> tuple[set[str], list[str], list[str]]:
    if not selected_tables:
        return set(), [], []

    graph = build_join_graph(fks, patient_root=patient_root)
    clean_selected = [t.split(".")[-1].lower() for t in selected_tables]
    expanded: set[str] = set(clean_selected)
    collected: list[JoinEdge] = []
    seen_sigs: set[tuple[str, str]] = set()

    for i in range(len(clean_selected)):
        for j in range(i + 1, len(clean_selected)):
            t1, t2 = clean_selected[i], clean_selected[j]
            path = graph.shortest_path(t1, t2, max_hops=3)
            if path:
                for edge in path:
                    expanded.add(edge.to_table)
                    sig = tuple(sorted([f"{edge.from_table}.{edge.from_col}", f"{edge.to_table}.{edge.to_col}"]))
                    if sig not in seen_sigs:
                        seen_sigs.add(sig)
                        collected.append(edge)

    used_aliases: set[str] = set()
    assigned: dict[str, str] = {}

    def _alias(tbl: str) -> str:
        if tbl not in assigned:
            assigned[tbl] = make_alias(tbl, used_aliases)
        return assigned[tbl]

    instructions: list[str] = []
    sql_clauses: list[str] = []
    for edge in collected:
        fa = _alias(edge.from_table)
        ta = _alias(edge.to_table)
        instructions.append(
            f"JOIN `{edge.to_table}` ({ta}) ON `{edge.from_table}`.{edge.from_col} = `{edge.to_table}`.{edge.to_col}"
        )
        sql_clauses.append(f"JOIN {edge.to_table} {ta} ON {fa}.{edge.from_col} = {ta}.{edge.to_col}")

    return expanded, instructions, sql_clauses
