"""
Catalog-driven Relationship-Based JOIN Resolver.
Builds the FK graph from chatbot.catalog_fks (no hardcoded table names).
"""
from __future__ import annotations

import collections
import heapq
import itertools
from dataclasses import dataclass

from app.catalog.models import CatalogFK, CatalogTable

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
    multiplies_rows: bool = False
    # Table holding the ARRAY reference column, when the relationship is array-valued.
    array_table: str = ""


class JoinGraph:
    def __init__(self) -> None:
        self.adj: dict[str, list[JoinEdge]] = collections.defaultdict(list)
        self.tables: set[str] = set()

    def add_edge(
        self, from_t: str, from_c: str, to_t: str, to_c: str, weight: int = 1,
        is_one_to_many: bool = False, is_array: bool = False,
    ) -> None:
        fb = from_t.split(".")[-1].lower()
        tb = to_t.split(".")[-1].lower()
        array_table = fb if is_array else ""
        self.adj[fb].append(JoinEdge(fb, from_c, tb, to_c, weight, False, array_table))
        self.adj[tb].append(JoinEdge(tb, to_c, fb, from_c, weight, is_one_to_many, array_table))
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
        visited: dict[tuple[str, int], int] = {(sb, 0): 0}

        while heap:
            cost, _, curr, path = heapq.heappop(heap)
            if cost > visited[(curr, len(path))]:
                continue
            if curr == eb:
                return path
            if len(path) >= max_hops:
                continue
            for edge in self.adj[curr]:
                new_cost = cost + edge.weight
                key = (edge.to_table, len(path) + 1)
                if key not in visited or new_cost < visited[key]:
                    visited[key] = new_cost
                    heapq.heappush(heap, (new_cost, next(counter), edge.to_table, path + [edge]))
        return None


def build_join_graph(
    fks: list[CatalogFK],
    patient_root: str = "",
    selected_tables: set[str] | None = None,
    view_names: set[str] | None = None,
) -> JoinGraph:
    graph = JoinGraph()
    root_base = patient_root.split(".")[-1].lower()
    sel = {t.split(".")[-1].lower() for t in (selected_tables or set())}
    views = {v.split(".")[-1].lower() for v in (view_names or set())}
    for fk in fks:
        sc = fk.src_column.lower()
        sb = fk.src_table.split(".")[-1].lower()
        tb = fk.dst_table.split(".")[-1].lower()
        if sc.startswith("transfer_from_"):
            continue
        if sc in METADATA_FK_COLUMNS:
            # Allow clinic_id -> clinic_master ONLY when clinic_master is explicitly requested to display clinic name
            if not (sc == "clinic_id" and tb == "clinic_master" and "clinic_master" in sel):
                continue
        # Never join a view to a master/lookup table (views already expose resolved names; only allow view <-> patient_root)
        if views and (sb in views or tb in views):
            other = tb if sb in views else sb
            if root_base and other != root_base:
                continue
        graph.add_edge(sb, sc, tb, fk.dst_column.lower(), is_one_to_many=fk.is_one_to_many, is_array=fk.is_array)
    return graph


def resolve_joins_from_fks(
    selected_tables: list[str],
    fks: list[CatalogFK],
    patient_root: str = "",
    view_names: set[str] | None = None,
) -> tuple[set[str], list[str], list[str]]:
    if not selected_tables:
        return set(), [], []

    clean_selected = [t.split(".")[-1].lower() for t in selected_tables]
    graph = build_join_graph(
        fks,
        patient_root=patient_root,
        selected_tables=set(clean_selected),
        view_names=view_names,
    )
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
                    # Keep distinct roles such as referring and treating clinician visible.
                    for alternative in graph.adj[edge.from_table]:
                        if alternative.to_table != edge.to_table:
                            continue
                        sig = tuple(sorted([
                            f"{alternative.from_table}.{alternative.from_col}",
                            f"{alternative.to_table}.{alternative.to_col}",
                        ]))
                        if sig not in seen_sigs:
                            seen_sigs.add(sig)
                            collected.append(alternative)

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
        if edge.array_table:
            array_side = edge.from_table if edge.array_table == edge.from_table else edge.to_table
            array_col = edge.from_col if array_side == edge.from_table else edge.to_col
            lookup = edge.to_table if array_side == edge.from_table else edge.from_table
            key_col = edge.to_col if array_side == edge.from_table else edge.from_col
            aa, la = _alias(array_side), _alias(lookup)
            instructions.append(
                f"ARRAY REFERENCE `{array_side}`.{array_col} holds many `{lookup}`.{key_col} values "
                f"(no plain JOIN). Show labels without multiplying `{array_side}` rows: LEFT JOIN LATERAL "
                f"(SELECT STRING_AGG(DISTINCT {la}.name, ', ' ORDER BY {la}.name) AS {array_col.removesuffix('_id')} "
                f"FROM {lookup} {la} WHERE {la}.{key_col} = ANY({aa}.{array_col})) {la}_labels ON TRUE. "
                f"Filter with EXISTS (SELECT 1 FROM {lookup} {la} WHERE {la}.{key_col} = ANY({aa}.{array_col}) "
                f"AND {la}.name ILIKE '%term%')."
            )
            sql_clauses.append(
                f"LEFT JOIN LATERAL (SELECT STRING_AGG(DISTINCT {la}.name, ', ' ORDER BY {la}.name) "
                f"AS {array_col.removesuffix('_id')} FROM {lookup} {la} WHERE {la}.{key_col} = ANY({aa}.{array_col})) "
                f"{la}_labels ON TRUE"
            )
            continue
        instructions.append(
            f"JOIN `{edge.to_table}` ({ta}) ON `{edge.from_table}`.{edge.from_col} = `{edge.to_table}`.{edge.to_col}"
            + (
                f" [can multiply {edge.from_table} rows]"
                if edge.multiplies_rows else f" [at most one target per source row from {edge.from_table}]"
            )
        )
        sql_clauses.append(f"JOIN {edge.to_table} {ta} ON {fa}.{edge.from_col} = {ta}.{edge.to_col}")

    return expanded, instructions, sql_clauses


def covered_by_views(selected: list[str], view_sources: dict[str, set[str]], patient_root: str) -> set[str]:
    """Base tables a selected view already reads. They must not serve as join bridges:
    a path through one of them sees only that table's clinic, not the view's combined rows."""
    chosen = set(selected)
    covered = set().union(*(view_sources.get(name, set()) for name in chosen))
    return covered - chosen - {patient_root}


def select_join_context(
    ranked_tables: list[str],
    fks: list[CatalogFK],
    *,
    allowed_tables: set[str],
    patient_root: str,
    view_names: set[str],
    limit: int,
    required_tables: set[str] | None = None,
    catalog: dict[str, CatalogTable] | None = None,
    base_to_views: dict[str, list[str]] | None = None,
    single_clinic: bool = True,
    _depth: int = 0,
) -> tuple[list[str], list[str], list[str]]:
    """Keep a ranked candidate and its required bridge tables within the same budget.

    With ``catalog`` and ``single_clinic=False``, one clinic's copy of a section (chosen as
    a candidate or as a bridge) is replaced by a source covering every clinic.
    """
    scoped_fks = [
        fk for fk in fks if fk.src_table in allowed_tables and fk.dst_table in allowed_tables
    ]
    candidates = [name for name in dict.fromkeys(ranked_tables) if name in allowed_tables]
    graph = build_join_graph(
        scoped_fks, patient_root=patient_root, selected_tables=set(candidates),
        view_names=view_names,
    )
    required = required_tables or set()
    selected = [candidate for candidate in candidates if candidate in required]
    covered = set(selected)
    optional = [candidate for candidate in candidates if candidate not in required]
    for candidate in optional:
        related = {candidate}
        for table in selected:
            path = graph.shortest_path(table, candidate, max_hops=3) or []
            related.update(edge.to_table for edge in path)
        if len(covered | related) <= limit:
            selected.append(candidate)
            covered.update(related)
    # Recompute over the supplied schema so every advertised join can be used.
    selected_fks = [
        fk for fk in scoped_fks if fk.src_table in covered and fk.dst_table in covered
    ]
    names = selected + sorted(covered - set(selected))
    if catalog is not None and not single_clinic and _depth < 3:
        substitutes = all_clinic_sources(names, catalog, base_to_views or {}, allowed_tables, required)
        if substitutes:
            # A copy read through a unified view leaves the context with all its twins, so no
            # other clinic copy can come back as a bridge. Copies without a view keep their twins.
            through_view = {
                name for name, items in substitutes.items() if any(catalog[item].kind == "view" for item in items)
            }
            groups = {catalog[name].twin_group for name in through_view}
            dropped = {name for name, table in catalog.items() if table.twin_group in groups} - required
            ranked = list(dict.fromkeys(
                item for name in names for item in (substitutes.get(name) or [name]) if item not in dropped
            ))
            # The substitutes cover what the copies did; no new bridges are searched for, so a
            # lookup the view already labels does not pull in an unrelated table.
            return select_join_context(
                ranked, fks, allowed_tables=set(ranked), patient_root=patient_root,
                view_names=view_names, limit=max(limit, len(ranked)), required_tables=required_tables,
                catalog=catalog, base_to_views=base_to_views, single_clinic=False, _depth=_depth + 1,
            )
    _, instructions, clauses = resolve_joins_from_fks(
        names, selected_fks, patient_root=patient_root, view_names=view_names,
    )
    return names, instructions, clauses


def all_clinic_sources(
    names: list[str],
    catalog: dict[str, CatalogTable],
    base_to_views: dict[str, list[str]],
    allowed_tables: set[str],
    required: set[str],
) -> dict[str, list[str]]:
    """Replace each clinic's copy of a section with a source covering every clinic.

    A table with a twin holds one clinic's rows. Without a named clinic the question covers
    every clinic, so the copy becomes the unified view reading all its twins, or, without
    such a view, the copy together with its twins.
    """
    substitutes: dict[str, list[str]] = {}
    for name in names:
        table = catalog.get(name)
        if name in required or table is None or table.kind != "table" or not table.twin_group:
            continue
        twins = sorted(
            other for other, candidate in catalog.items()
            if candidate.twin_group == table.twin_group and candidate.kind == "table" and other in allowed_tables
        )
        views = [
            view for view in base_to_views.get(name, [])
            if view in allowed_tables and all(view in base_to_views.get(twin, []) for twin in twins)
        ]
        if views:
            substitutes[name] = views[:1]
        elif len(twins) > 1 and not set(twins) <= set(names):
            substitutes[name] = twins
    return substitutes
