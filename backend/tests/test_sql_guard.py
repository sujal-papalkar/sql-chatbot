import pytest

from app.catalog.models import CatalogColumn, CatalogFK, CatalogTable
from app.sql.guard import SQLGuardError, validate_and_rewrite_sql


def _sample_catalog() -> tuple[dict[str, CatalogTable], set[str], set[str]]:
    tables = {
        "patient_master": CatalogTable(
            table_name="patient_master",
            schema_name="public",
            kind="patient_root",
            columns=[
                CatalogColumn(table_name="patient_master", column_name="id", data_type="INTEGER", is_pk=True, role="identifier"),
                CatalogColumn(table_name="patient_master", column_name="first_name", data_type="TEXT", role="name_part"),
                CatalogColumn(table_name="patient_master", column_name="clinic_id", data_type="INTEGER", is_fk=True, role="clinic_ref"),
                CatalogColumn(table_name="patient_master", column_name="id_number", data_type="TEXT", is_sensitive=True),
                CatalogColumn(table_name="patient_master", column_name="is_active", data_type="BOOLEAN"),
            ],
        ),
        "dwc_baseline_current_medication": CatalogTable(
            table_name="dwc_baseline_current_medication",
            schema_name="dwc",
            kind="table",
            columns=[
                CatalogColumn(table_name="dwc_baseline_current_medication", column_name="id", data_type="INTEGER", is_pk=True, role="identifier"),
                CatalogColumn(table_name="dwc_baseline_current_medication", column_name="patient_id", data_type="INTEGER", is_fk=True),
            ],
        ),
        "visit_log": CatalogTable(
            table_name="visit_log",
            schema_name="public",
            kind="table",
            columns=[
                CatalogColumn(table_name="visit_log", column_name="id", data_type="INTEGER", is_pk=True, role="identifier"),
                CatalogColumn(table_name="visit_log", column_name="patient_id", data_type="INTEGER", is_fk=True),
                CatalogColumn(table_name="visit_log", column_name="site_id", data_type="INTEGER", is_fk=True),
            ],
        ),
        "clinic_lookup": CatalogTable(
            table_name="clinic_lookup",
            schema_name="public",
            kind="lookup",
            columns=[
                CatalogColumn(table_name="clinic_lookup", column_name="id", data_type="INTEGER", is_pk=True, role="identifier"),
                CatalogColumn(table_name="clinic_lookup", column_name="name", data_type="TEXT", role="label"),
            ],
        ),
        "v_patient_unscoped": CatalogTable(
            table_name="v_patient_unscoped",
            schema_name="public",
            kind="view",
            columns=[
                CatalogColumn(table_name="v_patient_unscoped", column_name="id", data_type="INTEGER"),
                CatalogColumn(table_name="v_patient_unscoped", column_name="first_name", data_type="TEXT"),
            ],
        ),
        "user_master": CatalogTable(
            table_name="user_master",
            schema_name="public",
            kind="security",
            columns=[
                CatalogColumn(table_name="user_master", column_name="id", data_type="INTEGER", is_pk=True),
            ],
        ),
    }
    return tables, {"dwc_baseline_current_medication"}, {"user_master"}


def test_sql_guard_blocks_unsafe_queries():
    cats, one_to_many, sec = _sample_catalog()

    with pytest.raises(SQLGuardError):
        validate_and_rewrite_sql("DELETE FROM patient_master", role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many, security_tables=sec)

    with pytest.raises(SQLGuardError):
        validate_and_rewrite_sql("SELECT * FROM patient_master", role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many, security_tables=sec)

    with pytest.raises(SQLGuardError):
        validate_and_rewrite_sql("SELECT id FROM chatbot.conversations", role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many, security_tables=sec)

    with pytest.raises(SQLGuardError):
        validate_and_rewrite_sql("SELECT id FROM pg_catalog.pg_class", role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many, security_tables=sec)

    with pytest.raises(SQLGuardError):
        validate_and_rewrite_sql("SELECT id_number FROM patient_master", role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many, security_tables=sec)

    with pytest.raises(SQLGuardError):
        validate_and_rewrite_sql("SELECT id FROM user_master", role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many, security_tables=sec)


def test_sql_guard_count_distinct_and_clinic_scope():
    cats, one_to_many, sec = _sample_catalog()
    sql = "SELECT COUNT(*) AS total_count FROM patient_master pm JOIN dwc_baseline_current_medication m ON pm.id = m.patient_id"
    out = validate_and_rewrite_sql(
        sql,
        role="doctor",
        catalog_tables=cats,
        one_to_many_tables=one_to_many,
        security_tables=sec,
        counts_mode="patients",
        allowed_clinic_ids=[2],
    )
    assert "COUNT(DISTINCT pm.id)" in out
    assert "pm.clinic_id IN (2)" in out


def test_clinic_scope_adversarial_ast_cases():
    cats, one_to_many, sec = _sample_catalog()
    fks = [
        CatalogFK(src_table="patient_master", src_column="clinic_id", dst_table="clinic_lookup", dst_column="id"),
        CatalogFK(src_table="visit_log", src_column="site_id", dst_table="clinic_lookup", dst_column="id"),
    ]
    view_sources = {"v_patient_unscoped": {"patient_master"}}

    # 1. UNION and UNION ALL
    for union_kw in ("UNION", "UNION ALL"):
        sql = f"SELECT id FROM patient_master {union_kw} SELECT id FROM visit_log"
        out = validate_and_rewrite_sql(
            sql, role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many,
            security_tables=sec, allowed_clinic_ids=[3], catalog_fks=fks,
        )
        assert "patient_master.clinic_id IN (3)" in out
        assert "visit_log.site_id IN (3)" in out

    # 2. Scalar subquery
    sql = "SELECT id, (SELECT COUNT(*) FROM visit_log v WHERE v.patient_id = pm.id) AS vc FROM patient_master pm"
    out = validate_and_rewrite_sql(
        sql, role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many,
        security_tables=sec, allowed_clinic_ids=[4], catalog_fks=fks,
    )
    assert "pm.clinic_id IN (4)" in out
    assert "v.site_id IN (4)" in out

    # 3. CTE
    sql = "WITH cte AS (SELECT id, first_name FROM patient_master) SELECT id, first_name FROM cte"
    out = validate_and_rewrite_sql(
        sql, role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many,
        security_tables=sec, allowed_clinic_ids=[5], catalog_fks=fks,
    )
    assert "patient_master.clinic_id IN (5)" in out

    # 4. Derived table
    sql = "SELECT sub.id FROM (SELECT id FROM patient_master) AS sub"
    out = validate_and_rewrite_sql(
        sql, role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many,
        security_tables=sec, allowed_clinic_ids=[6], catalog_fks=fks,
    )
    assert "patient_master.clinic_id IN (6)" in out

    # 5. Correlated NOT EXISTS
    sql = (
        "SELECT pm.id FROM patient_master pm "
        "WHERE NOT EXISTS (SELECT 1 FROM visit_log vl WHERE vl.patient_id = pm.id)"
    )
    out = validate_and_rewrite_sql(
        sql, role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many,
        security_tables=sec, allowed_clinic_ids=[7], catalog_fks=fks,
    )
    assert "pm.clinic_id IN (7)" in out
    assert "vl.site_id IN (7)" in out

    # 6. Alias shadowing a table name in a subquery
    sql = (
        "SELECT pm.id FROM patient_master pm "
        "WHERE EXISTS (SELECT 1 FROM visit_log AS patient_master WHERE patient_master.patient_id = pm.id)"
    )
    out = validate_and_rewrite_sql(
        sql, role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many,
        security_tables=sec, allowed_clinic_ids=[8], catalog_fks=fks,
    )
    assert "pm.clinic_id IN (8)" in out
    assert "patient_master.site_id IN (8)" in out

    # 7. Schema-qualified table names
    sql = "SELECT public.patient_master.id FROM public.patient_master"
    out = validate_and_rewrite_sql(
        sql, role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many,
        security_tables=sec, allowed_clinic_ids=[9], catalog_fks=fks,
    )
    assert "patient_master.clinic_id IN (9)" in out

    # 8. View over a scoped table without clinic_ref column is rejected (fail-closed)
    with pytest.raises(SQLGuardError):
        validate_and_rewrite_sql(
            "SELECT id, first_name FROM v_patient_unscoped",
            role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many,
            security_tables=sec, allowed_clinic_ids=[2], catalog_fks=fks,
            view_sources=view_sources,
        )

    # 9. OR precedence cannot bypass clinic scope
    sql = "SELECT id FROM patient_master WHERE id = 1 OR id = 2"
    out = validate_and_rewrite_sql(
        sql, role="doctor", catalog_tables=cats, one_to_many_tables=one_to_many,
        security_tables=sec, allowed_clinic_ids=[2], catalog_fks=fks,
    )
    assert "(id = 1 OR id = 2) AND patient_master.clinic_id IN (2)" in out

    # 10. Unscoped admin is unaffected
    out_admin = validate_and_rewrite_sql(
        "SELECT id FROM patient_master UNION SELECT id FROM visit_log",
        role="admin", catalog_tables=cats, one_to_many_tables=one_to_many,
        security_tables=sec, allowed_clinic_ids=None, catalog_fks=fks,
        view_sources=view_sources,
    )
    assert "clinic_id IN" not in out_admin
    assert "site_id IN" not in out_admin


def test_required_patient_unqualified_anchor_in_join():
    import sqlglot
    from app.sql.guard import SQLSchemaError, _validate_required_patient

    cats, one_to_many, sec = _sample_catalog()
    # Unqualified patient_id is unambiguous when joining patient_master and dwc_baseline_current_medication
    parsed = sqlglot.parse_one(
        "SELECT pm.id FROM patient_master pm JOIN dwc_baseline_current_medication m ON pm.id = m.patient_id WHERE patient_id = 1",
        read="postgres",
    )
    _validate_required_patient(parsed, cats, "patient_master", 1)

    # Missing or mismatched patient ID still fails
    bad = sqlglot.parse_one(
        "SELECT pm.id FROM patient_master pm JOIN dwc_baseline_current_medication m ON pm.id = m.patient_id WHERE patient_id = 2",
        read="postgres",
    )
    with pytest.raises(SQLSchemaError):
        _validate_required_patient(bad, cats, "patient_master", 1)


def test_view_lookup_join_without_fk_rejected_and_patient_root_allowed():
    cats, one_to_many, sec = _sample_catalog()
    cats["disease_subtype_master"] = CatalogTable(
        table_name="disease_subtype_master",
        schema_name="public",
        kind="lookup",
        columns=[
            CatalogColumn(table_name="disease_subtype_master", column_name="id", data_type="INTEGER", is_pk=True),
            CatalogColumn(table_name="disease_subtype_master", column_name="name", data_type="VARCHAR"),
        ],
    )
    with pytest.raises(SQLGuardError):
        validate_and_rewrite_sql(
            "SELECT v.id FROM v_patient_unscoped v JOIN disease_subtype_master d ON v.id = d.id",
            role="doctor",
            catalog_tables=cats,
            one_to_many_tables=one_to_many,
            security_tables=sec,
            patient_root="patient_master",
        )
    # Joining unified view to patient_root is allowed
    out = validate_and_rewrite_sql(
        "SELECT pm.id FROM v_patient_unscoped v JOIN patient_master pm ON v.id = pm.id",
        role="doctor",
        catalog_tables=cats,
        one_to_many_tables=one_to_many,
        security_tables=sec,
        patient_root="patient_master",
    )
    assert "patient_master" in out
