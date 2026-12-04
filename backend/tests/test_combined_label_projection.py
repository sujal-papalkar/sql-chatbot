"""A matched-label column built from several sections, or listed per patient, shows the label (made-up names)."""
from app.catalog.models import CatalogColumn, CatalogTable
from app.sql.projections import missing_projections


def _t(name, cols, kind="view"):
    return CatalogTable(table_name=name, schema_name="public", kind=kind, columns=[
        CatalogColumn(table_name=name, column_name=c, data_type="TEXT") for c in cols])


CAT = {"person": _t("person", ["id", "city"], "patient_root"),
       "v_cond_all": _t("v_cond_all", ["person_id", "cond_name", "compl_name"]),
       "v_diag_all": _t("v_diag_all", ["person_id", "diag_name"])}
FIELD = {("v_cond_all", "cond_name")}
MATCHED = ("WITH m AS (SELECT c.person_id, c.cond_name AS label FROM v_cond_all c WHERE c.cond_name ILIKE '%x%' "
           "UNION SELECT d.person_id, d.diag_name AS label FROM v_diag_all d WHERE d.diag_name ILIKE '%x%') ")


def test_union_of_section_labels_shows_each_label():
    sql = MATCHED + "SELECT p.id, m.label AS matched_label FROM person p JOIN m ON m.person_id = p.id"
    assert missing_projections(sql, FIELD, CAT, {}, canonical=FIELD) == set()


def test_listed_labels_per_patient_show_the_label():
    sql = MATCHED + ("SELECT p.id, ARRAY_AGG(DISTINCT m.label) AS cond_name FROM person p "
                     "JOIN m ON m.person_id = p.id GROUP BY p.id")
    assert missing_projections(sql, FIELD, CAT, {}, canonical=FIELD) == set()


def test_single_label_must_keep_its_field_name_and_counts_do_not_show_labels():
    renamed = "SELECT p.id, c.cond_name AS other_name FROM person p JOIN v_cond_all c ON c.person_id = p.id"
    assert missing_projections(renamed, FIELD, CAT, {}, canonical=FIELD) == FIELD
    counted = ("SELECT p.id, COUNT(c.cond_name) AS cond_name FROM person p "
               "JOIN v_cond_all c ON c.person_id = p.id GROUP BY p.id")
    assert missing_projections(counted, FIELD, CAT, {}) == FIELD
