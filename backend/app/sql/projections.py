"""Projection requirements resolved against the actual output columns."""
from collections import defaultdict

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError
from sqlglot.lineage import lineage
from sqlglot.optimizer.scope import traverse_scope

from app.catalog.models import CatalogTable


def _projected_fields(sql, catalog, view_sources, *, contains=False):
    """Catalog fields each output column carries.

    By default a column is a field only when every set-operation branch is that field and no
    aggregate transforms it. With ``contains`` a column also carries the fields of any branch
    and of list aggregates (array_agg, string_agg), which still display the stored labels.
    """
    tree = parse_one(sql, read="postgres")
    schema = {}
    for name in {node.name.lower() for node in tree.find_all(exp.Table)}:
        table = catalog.get(name)
        if table:
            schema.setdefault(table.schema_name, {})[name] = {
                column.column_name: "UNKNOWN" for column in table.columns
            }
    outputs = lineage(None, tree, schema=schema, dialect="postgres")

    def fields(node, seen):
        listing = (exp.GroupConcat, exp.ArrayAgg) if contains else (exp.GroupConcat,)
        if id(node) in seen or any(
            not isinstance(agg, listing) for agg in node.expression.find_all(exp.AggFunc)
        ):
            return set()
        if isinstance(node.expression, exp.Table):
            source = node.expression.name.lower()
            column = node.name.rsplit(".", 1)[-1].strip('"').lower()
            matched = {(source, column)}
            table = catalog.get(source)
            if table and table.twin_group:
                matched.update((other.table_name, column) for other in catalog.values()
                               if other.twin_group == table.twin_group
                               and any(item.column_name == column for item in other.columns))
            if table and table.reviewed:
                bases = {base for base in view_sources.get(source, set()) if base in catalog
                         and any(item.column_name == column for item in catalog[base].columns)}
                if len(bases) == 1:
                    matched.update((base, column) for base in bases)
            return matched
        children = [fields(child, seen | {id(node)}) for child in node.downstream]
        def combine(*groups):
            # A branch without the field (NULL, a literal) hides it for its rows, so a
            # combined column shows labels only when every branch carries one.
            if contains and all(groups):
                return set.union(*groups)
            return set.intersection(*groups)
        if isinstance(node.source, exp.SetOperation):
            return combine(*children) if children else set()
        # sqlglot flattens nested set-operation lineage into numbered branch
        # nodes sharing a source alias and projection position.
        branches = defaultdict(list)
        direct = []
        for child, columns in zip(node.downstream, children):
            if child.name.isdecimal() and child.reference_node_name:
                branches[child.reference_node_name, child.name].append(columns)
            else:
                direct.append(columns)
        return set().union(*direct, *(combine(*group) for group in branches.values()))


    return {name.casefold(): fields(node, set()) for name, node in outputs.items()}


def lookup_foreign_keys(fks, catalog: dict[str, CatalogTable]) -> dict[tuple[str, str], str]:
    """Foreign keys whose raw ID must be shown through its lookup or master table."""
    found = {}
    for fk in fks or []:
        target = fk.dst_table.split(".")[-1].lower()
        table = catalog.get(target)
        if table and table.kind in ("lookup", "master"):
            found[fk.src_table.split(".")[-1].lower(), fk.src_column.lower()] = target
    return found


def _uses_column(sql: str, table: str, column: str) -> bool:
    tree = parse_one(sql, read="postgres")
    aliases = {node.alias_or_name.casefold(): node.name.casefold() for node in tree.find_all(exp.Table)}
    for node in tree.find_all(exp.Column):
        if node.name.casefold() != column:
            continue
        if not node.table and table in aliases.values() or aliases.get(node.table.casefold()) == table:
            return True
    return False


def _shown_through_lookup(sql, field, projected, catalog, lookups) -> bool:
    """A raw foreign key is shown by joining on it and selecting the lookup's label."""
    target = lookups.get(field)
    if target is None:
        return False
    labels = {(target, column.column_name) for column in catalog[target].columns
              if column.column_name == "name" or column.role == "label"}
    if not _uses_column(sql, *field):
        return False
    if any(labels & columns for columns in projected.values()):
        return True
    # Column lineage does not follow LATERAL subqueries, so also accept the lookup's label
    # selected in any SELECT list, e.g. STRING_AGG(m.name) inside a LATERAL join.
    return _selects_label(sql, target, {column for _, column in labels})


def _selects_label(sql: str, target: str, label_columns: set[str]) -> bool:
    tree = parse_one(sql, read="postgres")
    aliases = {node.alias_or_name.casefold(): node.name.casefold() for node in tree.find_all(exp.Table)}
    for select in tree.find_all(exp.Select):
        for item in select.expressions:
            for column in item.find_all(exp.Column):
                if column.name.casefold() in label_columns and aliases.get(column.table.casefold()) == target:
                    return True
    return False


def missing_projections(
    sql: str,
    required: set[tuple[str, str]],
    catalog: dict[str, CatalogTable],
    view_sources: dict[str, set[str]],
    *,
    canonical: set[tuple[str, str]] | None = None,
    lookups: dict[tuple[str, str], str] | None = None,
) -> set[tuple[str, str]]:
    if not required:
        return set()
    try:
        projected = _projected_fields(sql, catalog, view_sources)
    except (SqlglotError, ValueError):
        return required.copy()
    named = canonical or set()
    missing = {
        field for field in required
        if not any(field in columns and (field not in named or alias == field[1])
                   for alias, columns in projected.items())
        and not _shown_through_lookup(sql, field, projected, catalog, lookups or {})
    }
    if not missing:
        return missing
    try:
        contained = _projected_fields(sql, catalog, view_sources, contains=True)
    except (SqlglotError, ValueError):
        return missing
    # A listed or combined label column displays the field's values. One that combines
    # several label columns (matched labels across sections) cannot carry a single
    # field's name, so its own name is accepted.
    return {
        field for field in missing
        if not any(field in columns and (field not in named or alias == field[1]
                                         or len({column for _, column in columns}) > 1)
                   for alias, columns in contained.items())
    }


def filtered_display_fields(sql, eligible):
    """Resolve positive, literal label predicates to catalog fields."""
    if not eligible:
        return set()
    result = set()
    for scope in traverse_scope(parse_one(sql, read="postgres")):
        sources = {alias.casefold(): source.name.casefold() for alias, source in scope.sources.items()
                   if isinstance(source, exp.Table)}
        where = scope.expression.args.get("where")
        if where is None or scope.expression.find_ancestor(exp.Not):
            continue
        for predicate in where.find_all(exp.EQ, exp.ILike, exp.Like):
            if predicate.find_ancestor(exp.Select) is not scope.expression or predicate.find_ancestor(exp.Not):
                continue
            for col, val in ((predicate.left, predicate.right), (predicate.right, predicate.left)):
                if not isinstance(col, exp.Column) or not isinstance(val, exp.Literal) or not val.is_string:
                    continue
                field = (sources.get(col.table.casefold()) if col.table else
                         next(iter(sources.values())) if len(sources) == 1 else None, col.name.casefold())
                if field in eligible:
                    result.add(field)
    return result


def canonical_projection_aliases(sql, canonical, catalog, view_sources):
    """Rename an unambiguous outer display alias without changing expressions or rows."""
    if not canonical:
        return sql
    try:
        projected = _projected_fields(sql, catalog, view_sources)
        tree = parse_one(sql, read="postgres")
    except (SqlglotError, ValueError):
        return sql
    if not isinstance(tree, exp.Select):
        return sql
    existing = {item.alias_or_name.casefold() for item in tree.selects}
    if len(existing) != len(tree.selects):
        return sql
    changed = False
    for field in sorted(canonical):
        name = field[1]
        if name in existing:
            continue
        aliases = [alias for alias, fields in projected.items() if field in fields]
        if len(aliases) != 1:
            continue
        alias = aliases[0]
        # Unqualified references can bind to an output alias in ORDER BY,
        # GROUP BY, or DISTINCT ON. Leave those queries to bounded correction.
        if any(not column.table and column.name.casefold() == alias for column in tree.find_all(exp.Column)):
            continue
        for item in tree.selects:
            if item.alias_or_name.casefold() == alias:
                if isinstance(item, exp.Alias):
                    item.set("alias", exp.to_identifier(name))
                elif isinstance(item, exp.Column):
                    item.replace(exp.alias_(item.copy(), name))
                else:
                    continue
                existing.add(name)
                changed = True
                break
    return tree.sql(dialect="postgres") if changed else sql
