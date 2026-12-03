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


def test_requirement_recovery_scans_large_catalog_without_expanding_shortlist():
    relevant = table("baseline_laboratory", "measurement_unit", domain="laboratory")
    neighbors = [table(f"observation_{index}", "value") for index in range(550)]
    catalog = {entry.table_name: entry for entry in [*neighbors, relevant]}
    shortlist = RetrievalResult(tables=[RetrievedTable(table=entry, score=0.6) for entry in neighbors[:8]])
    selected, coverage = cover_query_sections(
        shortlist,
        [QuerySection(entity="laboratory", requested_fields=["measurement unit"], record_scope="baseline")],
        catalog,
    )
    assert not coverage.missing
    assert coverage.field_pins == {("baseline_laboratory", "measurement_unit")}
    assert len(selected.tables) == len(shortlist.tables) + 1


def test_output_coverage_distinguishes_projection_from_filter_and_aggregate():
    from app.sql.projections import missing_projections

    findings = table("clinical_findings", "patient_id", "concept_name")
    catalog = {findings.table_name: findings}
    required = {("clinical_findings", "concept_name")}
    assert missing_projections(
        "SELECT f.patient_id FROM public.clinical_findings f WHERE f.concept_name IS NOT NULL",
        required, catalog, {},
    ) == required
    assert not missing_projections(
        "WITH c AS (SELECT f.concept_name AS label FROM public.clinical_findings f) SELECT label AS term FROM c",
        required, catalog, {},
    )
    assert missing_projections(
        "SELECT COUNT(f.concept_name) AS total FROM public.clinical_findings f",
        required, catalog, {},
    ) == required
    assert missing_projections(
        "WITH c AS (SELECT COUNT(f.concept_name) AS total FROM public.clinical_findings f) SELECT total FROM c",
        required, catalog, {},
    ) == required


def test_field_grounding_requires_the_complete_requested_label():
    from app.catalog.requirements import focused_sources

    source = table("baseline_laboratory", "average", "average_glucose_mmol", "measurement_unit", domain="laboratory")
    distractor = table("family_history", "average")
    eligible = {item.table_name: item for item in (source, distractor)}
    sections = [QuerySection(entity="laboratory", requested_fields=["average glucose"], record_scope="baseline")]
    _, coverage = cover_query_sections(
        RetrievalResult(tables=[RetrievedTable(table=distractor, score=0.9)]), sections, eligible,
    )
    assert coverage.field_pins == {("baseline_laboratory", "average_glucose_mmol")}
    assert focused_sources(sections, coverage, eligible) == {"baseline_laboratory"}


def test_clinical_identity_rejects_related_subtypes_and_preserves_whole_label_typo():
    from app.catalog.linking import LinkCandidate, _value_identity

    def candidate(label, source="value", lexical=0.5):
        return LinkCandidate(label, label.lower(), "clinical_master", "name", "condition", source, 0.99,
                             score_breakdown={"trgm": lexical})

    assert _value_identity(candidate("Diabetic Nephropathy"), ("diabetes", "sugar")) == 0
    assert _value_identity(candidate("Diabetes"), ("diabtes",)) == 2
    assert _value_identity(candidate("Diabetes"), ("madhumeh", "diabetes")) == 3
    assert _value_identity(candidate("Diabetic Nephropathy", "learned", 1.0), ("approved term",)) == 3
    assert _value_identity(candidate("Diabetic Nephropathy", "learned", 0.9), ("related term",)) == 0


def test_view_lookup_join_requires_declared_relationship():
    import pytest

    from app.catalog.models import CatalogFK
    from app.sql.guard import SQLGuardError, validate_and_rewrite_sql

    view = table("v_observations", "category_id", "category_name", kind="view")
    lookup = table("category_master", "id", "name", "description", kind="lookup")
    catalog = {entry.table_name: entry for entry in (view, lookup)}
    fk = CatalogFK(src_table=view.table_name, src_column="category_id", dst_table=lookup.table_name, dst_column="id")
    options = dict(role="doctor", catalog_tables=catalog, one_to_many_tables=set(), catalog_fks=[fk])
    result = validate_and_rewrite_sql(
        "SELECT m.description FROM v_observations v LEFT JOIN category_master m ON v.category_id = m.id", **options,
    )
    assert "LEFT JOIN" in result
    with pytest.raises(SQLGuardError, match="declared foreign key"):
        validate_and_rewrite_sql(
            "SELECT m.description FROM v_observations v LEFT JOIN category_master m ON v.category_name = m.name",
            **options,
        )


def test_combined_source_coverage_accepts_split_queries_but_rejects_missing_clinic():
    from app.sql.executor import covers_batch_sources

    groups = (frozenset({"alpha_records"}), frozenset({"beta_records"}))
    alpha = "SELECT patient_id FROM alpha.alpha_records"
    beta = "SELECT patient_id FROM beta.beta_records"
    assert not covers_batch_sources([alpha], groups)
    assert covers_batch_sources([alpha, beta], groups)


def test_oracle_scores_all_rows_and_rejects_empty_or_missing_schema(monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "evals"))
    from oracle_eval import score_query_batch

    expected = [{"patient_id": 1}, {"patient_id": 2}]
    alpha = SimpleNamespace(rows=expected[:1], columns=["patient_id"], truncated=False)
    beta = SimpleNamespace(rows=expected[1:], columns=["patient_id"], truncated=False)
    assert score_query_batch([alpha, beta], ["patient_id"], expected, require_nonempty=True)[0]
    assert not score_query_batch([alpha], ["patient_id"], expected, require_nonempty=True)[0]
    assert not score_query_batch([alpha, beta, beta], ["patient_id"], expected)[0]
    beta.columns = ["wrong_field"]
    assert score_query_batch([alpha, beta], ["patient_id"], expected)[1] == "missing_expected_columns"
    alpha.rows = []
    assert score_query_batch([alpha], ["patient_id"], [], require_nonempty=True)[1] == "empty_reference_cannot_verify_coverage"


def test_prompt_budget_keeps_required_field_fk_bridge_and_reviewed_rule():
    from app.catalog.prompt_builder import build_schema_prompt

    source = table("fact_records", "bridge_id", "result_code").model_copy(update={
        "reviewed": True, "business_rules": ["The result grain is one row per record."],
    })
    bridge = table("record_bridge", "id", "lookup_id")
    lookup = table("label_lookup", "id", "name", kind="lookup")
    unrelated = table("unrelated_records", "value")
    instructions = [
        "JOIN `record_bridge` (b) ON `fact_records`.bridge_id = `record_bridge`.id",
        "JOIN `label_lookup` (l) ON `record_bridge`.lookup_id = `label_lookup`.id",
    ]
    prompt = build_schema_prompt(
        "List record labels",
        RetrievalResult(tables=[RetrievedTable(table=t, score=0.5) for t in (source, bridge, lookup, unrelated)],
                        join_instructions=instructions),
        token_budget=70,
        required_tables={"fact_records", "label_lookup"},
        required_fields={("fact_records", "result_code"), ("label_lookup", "name")},
    )
    assert set(prompt.included_tables) == {"fact_records", "record_bridge", "label_lookup"}
    assert "result_code" in prompt.included_columns["fact_records"]
    assert set(prompt.included_relationships) == set(instructions)
    assert prompt.reviewed_rule_tables == ["fact_records"]
    assert "one row per record" in prompt.schema_text


def test_projection_checks_aliases_ctes_and_every_union_branch():
    from app.sql.projections import canonical_projection_aliases, missing_projections

    source = table("findings", "patient_id", "label")
    catalog = {"findings": source}
    required = {("findings", "label")}
    assert not missing_projections(
        "WITH c AS (SELECT label AS summary FROM findings) SELECT summary AS shown FROM c",
        required, catalog, {},
    )
    assert missing_projections(
        "SELECT label FROM findings UNION ALL SELECT NULL FROM findings WHERE label = 'example'",
        required, catalog, {},
    ) == required
    assert not missing_projections(
        "SELECT label FROM findings UNION ALL SELECT label FROM findings",
        required, catalog, {},
    )
    sql = "SELECT STRING_AGG(f.label, ', ') AS shown FROM findings f WHERE f.label ILIKE '%example%'"
    corrected = canonical_projection_aliases(sql, required, catalog, {})
    assert "AS label" in corrected
    cte = (
        "WITH c AS (SELECT STRING_AGG(f.label, ', ') AS shown FROM findings f WHERE f.label ILIKE '%x%') "
        "SELECT c.shown FROM c"
    )
    assert "c.shown AS label" in canonical_projection_aliases(cte, required, catalog, {})
    assert missing_projections(
        "WITH c AS (SELECT label AS shown FROM findings UNION ALL SELECT NULL FROM findings) SELECT c.shown FROM c",
        required, catalog, {},
    ) == required
    assert not missing_projections(corrected, required, catalog, {}, canonical=required)
    assert missing_projections(
        "SELECT a.patient_id FROM findings a JOIN findings b ON a.label = b.label",
        required, catalog, {},
    ) == required
