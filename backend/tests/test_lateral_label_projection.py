"""A lookup ID shown as labels from a LATERAL subquery counts as shown (made-up names)."""
from app.catalog.models import CatalogColumn, CatalogTable
from app.sql.projections import missing_projections


def _t(name, cols, kind="table"):
    return CatalogTable(table_name=name, schema_name="s", kind=kind, columns=[
        CatalogColumn(table_name=name, column_name=c, data_type="TEXT", role="label" if c == "name" else "other")
        for c in cols])


CAT = {"person": _t("person", ["id"], "patient_root"), "use_t": _t("use_t", ["id", "person_id", "method_id"]),
       "method_master": _t("method_master", ["id", "name"], "lookup")}
LOOKUPS = {("use_t", "method_id"): "method_master"}
FIELD = {("use_t", "method_id")}


def test_master_driven_lateral_labels_count_as_shown():
    sql = ("SELECT p.id, m.methods FROM person p LEFT JOIN LATERAL (SELECT STRING_AGG(mm.name, ', ') AS methods "
           "FROM method_master mm WHERE EXISTS (SELECT 1 FROM use_t u WHERE u.person_id = p.id "
           "AND mm.id = ANY(u.method_id))) m ON TRUE")
    assert missing_projections(sql, FIELD, CAT, {}, lookups=LOOKUPS) == set()


def test_labels_without_using_the_id_do_not_count():
    sql = "SELECT p.id, (SELECT STRING_AGG(mm.name, ', ') FROM method_master mm) AS methods FROM person p"
    assert missing_projections(sql, FIELD, CAT, {}, lookups=LOOKUPS) == FIELD
