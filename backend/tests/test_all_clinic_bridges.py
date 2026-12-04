"""Without a named clinic, one clinic's copy of a section is not a join bridge (made-up names)."""
from app.catalog.joins import select_join_context
from app.catalog.models import CatalogColumn, CatalogFK, CatalogTable


def _t(name, kind="table", twin=None, schema="public"):
    return CatalogTable(table_name=name, schema_name=schema, kind=kind, twin_group=twin,
                        columns=[CatalogColumn(table_name=name, column_name="id", data_type="INT")])


CAT = {
    "person": _t("person", "patient_root"),
    "kind_master": _t("kind_master", "lookup"),
    "a_diag": _t("a_diag", twin="diag", schema="a"),
    "b_diag": _t("b_diag", twin="diag", schema="b"),
    "a_hist": _t("a_hist", twin="hist", schema="a"),
    "b_hist": _t("b_hist", twin="hist", schema="b"),
    "v_diag_all": _t("v_diag_all", "view"),
}
FKS = [CatalogFK(src_table=s, src_column=c, dst_table=d, dst_column="id") for s, c, d in (
    ("a_diag", "person_id", "person"), ("a_diag", "kind_id", "kind_master"),
    ("b_diag", "person_id", "person"), ("b_diag", "kind_id", "kind_master"),
    ("a_hist", "person_id", "person"), ("b_hist", "person_id", "person"),
    ("v_diag_all", "person_id", "person"),
)]
B2V = {"a_diag": ["v_diag_all"], "b_diag": ["v_diag_all"]}


def _select(ranked, single):
    return select_join_context(ranked, FKS, allowed_tables=set(CAT), patient_root="person", view_names={"v_diag_all"},
                               limit=8, catalog=CAT, base_to_views=B2V, single_clinic=single)[0]


def test_bridge_through_one_clinic_becomes_the_unified_view():
    names = _select(["person", "kind_master"], single=False)
    assert "v_diag_all" in names and not {"a_diag", "b_diag"} & set(names)


def test_copy_without_a_view_brings_its_twins():
    names = _select(["person", "a_hist"], single=False)
    assert {"a_hist", "b_hist"} <= set(names)


def test_named_clinic_keeps_the_clinic_copy():
    names = _select(["person", "kind_master"], single=True)
    assert {"a_diag", "b_diag"} & set(names) and "v_diag_all" not in names
