"""A join path must not run through a base table that a chosen view already reads (made-up names)."""
from app.catalog.joins import covered_by_views, select_join_context
from app.catalog.models import CatalogFK


def _fk(src, col, dst):
    return CatalogFK(src_table=src, src_column=col, dst_table=dst, dst_column="id")


FKS = [
    _fk("form_a", "person_id", "person"), _fk("form_a", "colour_id", "colour_lookup"),
    _fk("form_b", "person_id", "person"), _fk("form_b", "colour_id", "colour_lookup"),
    _fk("v_people", "person_id", "person"),
]
VIEW_SOURCES = {"v_people": {"person", "form_a", "form_b"}}
ALL = {"person", "form_a", "form_b", "colour_lookup", "v_people"}


def test_covered_bases_exclude_chosen_tables_and_root():
    assert covered_by_views(["v_people", "form_a"], VIEW_SOURCES, "person") == {"form_b"}


def test_lookup_is_not_bridged_through_a_view_source():
    ranked = ["v_people", "colour_lookup", "person"]
    names, _, _ = select_join_context(
        ranked, FKS, allowed_tables=ALL - covered_by_views(ranked, VIEW_SOURCES, "person"),
        patient_root="person", view_names={"v_people"}, limit=6,
    )
    assert not {"form_a", "form_b"} & set(names)


def test_without_the_rule_a_bridge_would_be_added():
    names, _, _ = select_join_context(
        ["person", "colour_lookup"], FKS, allowed_tables=ALL,
        patient_root="person", view_names=set(), limit=6,
    )
    assert {"form_a", "form_b"} & set(names)
