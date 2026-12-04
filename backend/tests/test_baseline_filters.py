"""Scope filters are structural rules; these cases use made-up sources on purpose."""
import pytest

from app.catalog.models import CatalogColumn, CatalogTable
from app.sql.executor import strip_visit_link_filters
from app.sql.guard import SQLSchemaError, validate_and_rewrite_sql


def _table(name, kind, columns):
    return CatalogTable(
        table_name=name, schema_name="public", kind=kind,
        columns=[CatalogColumn(table_name=name, column_name=c, data_type="TEXT") for c in columns],
    )


CATALOG = {
    "person": _table("person", "table", ["id", "label"]),
    "v_event_all": _table("v_event_all", "view", ["person_id", "stage", "label"]),
}


def _guard(sql):
    return validate_and_rewrite_sql(
        sql, role="doctor", catalog_tables=CATALOG, one_to_many_tables=set(),
        security_tables=set(), record_scope="baseline",
    )


def test_left_joined_view_gets_stage_in_on_not_where():
    out = _guard("SELECT p.id FROM person p LEFT JOIN v_event_all e ON e.person_id = p.id")
    assert "e.stage = 'baseline'" in out
    assert "WHERE" not in out.upper()


def test_stage_already_in_left_join_on_is_not_repeated():
    out = _guard("SELECT p.id FROM person p LEFT JOIN v_event_all e ON e.person_id = p.id AND e.stage = 'baseline'")
    assert out.count("e.stage = 'baseline'") == 1
    assert "WHERE" not in out.upper()


def test_contradictory_stage_in_on_is_rejected():
    with pytest.raises(SQLSchemaError):
        _guard("SELECT p.id FROM person p LEFT JOIN v_event_all e ON e.person_id = p.id AND e.stage = 'visit'")


@pytest.mark.parametrize("sql", [
    "SELECT p.id FROM person p JOIN v_event_all e ON e.person_id = p.id",
    "SELECT e.person_id FROM v_event_all e",
])
def test_required_view_still_gets_stage_in_where(sql):
    assert "WHERE e.stage = 'baseline'" in _guard(sql)


@pytest.mark.parametrize("sql", [
    "SELECT a.x FROM anything a WHERE a.visit_id IS NULL AND a.x > 1",
    "SELECT a.x FROM other o JOIN anything a ON a.o_id = o.id AND a.visit_id IS NULL",
    "SELECT a.x FROM other o LEFT JOIN anything a ON a.o_id = o.id AND a.visit_id IS NULL",
    "SELECT o.id FROM other o WHERE EXISTS (SELECT 1 FROM anything a WHERE a.o_id = o.id AND a.visit_id IS NULL)",
])
def test_visit_link_restriction_is_removed(sql):
    out, removed = strip_visit_link_filters(sql)
    assert removed and "visit_id" not in out


@pytest.mark.parametrize("sql", [
    "SELECT o.id FROM other o LEFT JOIN anything a ON a.o_id = o.id WHERE a.visit_id IS NULL",
    "SELECT a.x FROM anything a WHERE a.visit_id IS NOT NULL",
    "SELECT a.x FROM anything a WHERE a.visit_id IS NULL OR a.x > 1",
    "SELECT a.x FROM anything a WHERE a.closed_at IS NULL",
    "SELECT a.visit_id IS NULL FROM anything a",
])
def test_other_null_tests_are_kept(sql):
    assert strip_visit_link_filters(sql) == (sql, [])
