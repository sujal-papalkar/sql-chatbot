"""RAC questions: population words, clinic preference, and twin tables with different names."""
from app.catalog.builder import detect_twin_groups, resolve_lookup_table
from app.catalog.models import CatalogColumn, CatalogTable, RetrievalResult, RetrievedTable
from app.catalog.requirements import cover_query_sections
from app.llm.schemas import QuerySection


def _table(name, schema, kind="table", twin=None):
    return CatalogTable(
        table_name=name, schema_name=schema, kind=kind, twin_group=twin,
        columns=[CatalogColumn(table_name=name, column_name=c, data_type="TEXT") for c in ("id", "patient_id")],
    )


ELIGIBLE = {
    "patient_master": _table("patient_master", "public", "patient_root"),
    "rac_baseline_current_medicines": _table("rac_baseline_current_medicines", "rac", twin="baseline_current_medication"),
    "dwc_baseline_current_medication": _table("dwc_baseline_current_medication", "dwc", twin="baseline_current_medication"),
    "rac_baseline_allopathy_diagnosis": _table("rac_baseline_allopathy_diagnosis", "rac", twin="baseline_allopathy_diagnosis"),
    "dwc_baseline_allopathy_diagnosis": _table("dwc_baseline_allopathy_diagnosis", "dwc", twin="baseline_allopathy_diagnosis"),
    "rac_baseline_comorbidity": _table("rac_baseline_comorbidity", "rac"),
    "dwc_baseline_comorbidity": _table("dwc_baseline_comorbidity", "dwc"),
    "v_comorbidity_all": _table("v_comorbidity_all", "public", "view"),
}
VIEW_SOURCES = {"v_comorbidity_all": {"rac_baseline_comorbidity", "dwc_baseline_comorbidity", "patient_master"}}


def _cover(entity, scope, clinic=None, retrieved=()):
    section = QuerySection(entity=entity, record_scope="baseline", clinic_scope=scope)
    tables = RetrievalResult(tables=[RetrievedTable(table=ELIGIBLE[t], score=0.5) for t in retrieved])
    return cover_query_sections(tables, [section], ELIGIBLE, VIEW_SOURCES, clinic=clinic)[1]


def test_twins_pair_on_spelling_and_shared_columns():
    shared = {"id", "patient_id", "strength", "duration", "remark"}
    groups = detect_twin_groups({
        "rac_baseline_current_medicines": shared | {"brand_name_id"},
        "dwc_baseline_current_medication": shared | {"brand_id"},
        "rac_visit_comorbidities": {"id"},
        "dwc_visit_comorbidity": {"id", "visit_id"},
        "rac_baseline_allopathy_diagnosis": {"id"},
        "dwc_baseline_allopathy_diagnosis": {"id"},
        "rac_medical_notes": {"id", "note"},
        "dwc_medicine_notes": {"id", "brand", "dose", "unit"},
    })
    assert groups["rac_baseline_current_medicines"] == groups["dwc_baseline_current_medication"]
    assert groups["rac_visit_comorbidities"] == groups["dwc_visit_comorbidity"] == "visit_comorbidity"
    assert groups["rac_baseline_allopathy_diagnosis"] == "baseline_allopathy_diagnosis"
    # Similar spelling without shared columns is not evidence of one section.
    assert "rac_medical_notes" not in groups and "dwc_medicine_notes" not in groups


def test_lookup_convention_and_qualifier_words_come_from_lookup_names():
    names = {"finding_master", "certificate_type_master", "additional_food_item_master",
             "mode_of_delivery_master", "photo_site_master", "disease_type_master", "unit_type_master"}
    assert resolve_lookup_table("dwc_exam_skin", "other_finding_ids", names) == "finding_master"
    assert resolve_lookup_table("log", "certificate_id", names) == "certificate_type_master"
    assert resolve_lookup_table("diet", "additional_food_item_id", names) == "additional_food_item_master"
    assert resolve_lookup_table("rac_visit_master", "mode_of_consultation_id", names) is None
    assert resolve_lookup_table("photo", "compare_photo_id", names) is None


def test_population_words_need_not_name_the_source():
    coverage = _cover("patients with current medications", "single", clinic="rac")
    assert coverage.missing == ()
    assert coverage.table_pins == ("rac_baseline_current_medicines",)


def test_named_clinic_source_is_preferred():
    coverage = _cover("patients with a baseline allopathy diagnosis", "single", clinic="rac")
    assert coverage.table_pins == ("rac_baseline_allopathy_diagnosis",)


def test_combined_scope_pairs_twins_not_unrelated_views():
    coverage = _cover("patients with baseline current medicines", "combined",
                      retrieved=("patient_master", "rac_baseline_current_medicines"))
    assert coverage.missing == ()
    assert set(coverage.table_pins) == {"rac_baseline_current_medicines", "dwc_baseline_current_medication"}
    assert "v_comorbidity_all" not in coverage.table_pins


def test_twin_of_a_retrieved_source_counts_as_retrieved():
    coverage = _cover("patients with current medications recorded", "combined",
                      retrieved=("patient_master", "rac_baseline_current_medicines"))
    assert coverage.missing == ()
    assert set(coverage.table_pins) == {"rac_baseline_current_medicines", "dwc_baseline_current_medication"}


def test_named_clinic_does_not_outrank_the_population_source():
    eligible = dict(ELIGIBLE, rac_management=CatalogTable(
        table_name="rac_management", schema_name="rac", kind="table", description="Patient management plan",
        columns=[CatalogColumn(table_name="rac_management", column_name="patient_id", data_type="TEXT")],
    ))
    section = QuerySection(entity="patients", clinic_scope="single")
    tables = RetrievalResult(tables=[RetrievedTable(table=eligible["patient_master"], score=0.5)])
    coverage = cover_query_sections(tables, [section], eligible, VIEW_SOURCES, clinic="RAC")[1]
    assert coverage.missing == ()
    assert coverage.table_pins == ("patient_master",)


def test_population_follow_up_does_not_inherit_the_prior_patient():
    from app.pipeline import asks_about_population
    assert asks_about_population("Which patients with hypertension live in Pune?", "patient_master")
    assert not asks_about_population("What are the medications of <PERSON_1>?", "patient_master")
    assert not asks_about_population("What is her blood group?", "patient_master")
