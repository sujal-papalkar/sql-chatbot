from app.catalog.models import CatalogColumn, CatalogTable, RetrievalResult, RetrievedTable
from app.catalog.requirements import cover_query_sections
from app.llm.schemas import QuerySection


def table(name, *fields, domain="observations", kind="table"):
    return CatalogTable(
        schema_name="public", table_name=name, domain=domain, kind=kind,
        columns=[CatalogColumn(table_name=name, column_name=field, data_type="text") for field in fields],
    )


def test_requested_field_recovers_eligible_baseline_source():
    baseline = table("baseline_laboratory", "test_name", "measurement_unit", domain="laboratory")
    visit = table("visit_laboratory", "test_name", "measurement_unit", domain="laboratory")
    partial = table("laboratory_summary", "test_name", domain="laboratory", kind="view")
    retrieved = RetrievalResult(tables=[RetrievedTable(table=partial, score=0.9), RetrievedTable(table=visit, score=0.7)])
    reranked, coverage = cover_query_sections(
        retrieved,
        [QuerySection(entity="laboratory", requested_fields=["measurement unit"], record_scope="baseline")],
        {t.table_name: t for t in [baseline, visit, partial]},
    )
    assert coverage.table_pins == ("baseline_laboratory",)
    assert coverage.field_pins == {("baseline_laboratory", "measurement_unit")}
    assert {item.table.table_name for item in reranked.tables} >= {"baseline_laboratory", "laboratory_summary"}
    assert not coverage.missing


def test_disallowed_sources_are_not_used_to_fill_context():
    requested = QuerySection(entity="laboratory", requested_fields=["private result"])
    _, coverage = cover_query_sections(RetrievalResult(), [requested], {})
    assert coverage.missing == ("laboratory",)
    assert not coverage.table_pins



def test_clinic_counts_follow_catalog_names_and_keep_combined_grain():
    from app.catalog.models import CatalogFK
    from app.sql.clinical_plan import parse_patient_plan
    from app.sql.guard import validate_and_rewrite_sql

    owners = {"north", "south"}
    total = parse_patient_plan("How many patients are present in both clinics?", clinic_names=owners)
    follow_up = parse_patient_plan("How many are in south?", total, clinic_names=owners)
    assert total.clinics == ("north", "south") and not total.group_by_clinic
    assert follow_up.clinics == ("south",)
    patient_table = table("patient_master", "id", "clinic_id", "is_active")
    location = table("facilities", "id", "name", kind="lookup")
    relation = CatalogFK(src_table="patient_master", src_column="clinic_id", dst_table="facilities", dst_column="id")
    query = follow_up.compile(patient_table, (location, relation, "name"))
    assert query._parameters == ("south",)
    guarded = validate_and_rewrite_sql(
        query.sql, role="doctor", catalog_tables={"patient_master": patient_table, "facilities": location},
        one_to_many_tables=set(), catalog_fks=[relation], allowed_clinic_ids=[2],
    )
    assert "$1" in guarded and "clinic_id IN (2)" in guarded



def test_combined_view_coverage_requires_records_from_both_catalog_schemas():
    from app.sql.executor import _covers_source_groups

    alpha = table("alpha_baseline_findings", "severity", domain="findings").model_copy(update={"schema_name": "alpha"})
    beta = table("beta_baseline_findings", "severity", domain="findings").model_copy(update={"schema_name": "beta"})
    view = table("findings_all", "severity", kind="view", domain="findings")
    eligible = {item.table_name: item for item in (alpha, beta, view)}
    retrieved = RetrievalResult(tables=[RetrievedTable(table=alpha, score=0.9), RetrievedTable(table=view, score=0.2)])
    _, coverage = cover_query_sections(
        retrieved,
        [QuerySection(entity="findings", requested_fields=["severity"], record_scope="baseline", clinic_scope="combined")],
        eligible, {view.table_name: {alpha.table_name, beta.table_name}},
    )
    assert coverage.table_pins == (view.table_name,)
    assert not _covers_source_groups("SELECT severity FROM alpha.alpha_baseline_findings", coverage.combined_sources)
    assert _covers_source_groups(
        "SELECT severity FROM alpha.alpha_baseline_findings UNION ALL SELECT severity FROM beta.beta_baseline_findings",
        coverage.combined_sources,
    )
    assert _covers_source_groups("SELECT severity FROM findings_all", coverage.combined_sources)


def test_text_type_preflight_rejects_numeric_field_without_a_cast():
    import pytest
    from app.sql.guard import SQLSchemaError, validate_and_rewrite_sql

    catalog = {"findings": CatalogTable(
        table_name="findings", schema_name="public",
        columns=[CatalogColumn(table_name="findings", column_name="score", data_type="integer")],
    )}
    with pytest.raises(SQLSchemaError, match="type-compatible"):
        validate_and_rewrite_sql(
            "SELECT LOWER(f.score) FROM findings f",
            role="doctor", catalog_tables=catalog, one_to_many_tables=set(),
        )
    assert "CAST" in validate_and_rewrite_sql(
        "SELECT LOWER(CAST(f.score AS TEXT)) FROM findings f",
        role="doctor", catalog_tables=catalog, one_to_many_tables=set(),
    )



def test_overlapping_view_and_base_join_by_patient_requires_a_record_key():
    import pytest
    from app.sql.guard import SQLSchemaError, validate_and_rewrite_sql

    base = table("west_observation", "id", "patient_id", "measurement")
    view = table("observations_all", "patient_id", "measurement", kind="view")
    catalog = {t.table_name: t for t in (base, view)}
    with pytest.raises(SQLSchemaError, match="overlapping fact sources"):
        validate_and_rewrite_sql(
            "SELECT v.measurement FROM west_observation b JOIN observations_all v ON b.patient_id = v.patient_id",
            role="doctor", catalog_tables=catalog, one_to_many_tables=set(),
            view_sources={"observations_all": {"west_observation"}},
        )
