"""Baseline record sections are tables: a requested section is covered by its source."""
from app.catalog.models import CatalogColumn, CatalogTable, RetrievalResult
from app.catalog.requirements import cover_query_sections
from app.llm.schemas import QuerySection
from app.sql.executor import strip_unrequested_filters


def _table(name: str, kind: str = "table", columns: tuple[str, ...] = ("id", "patient_id")) -> CatalogTable:
    return CatalogTable(
        table_name=name, schema_name="public", kind=kind,
        columns=[CatalogColumn(table_name=name, column_name=column, data_type="TEXT") for column in columns],
    )


ELIGIBLE = {
    "v_patient_summary": _table("v_patient_summary", "view", ("patient_id", "patient_name", "city")),
    "dwc_diet_habit": _table("dwc_diet_habit"),
    "dwc_diet_lunch": _table("dwc_diet_lunch"),
    "dwc_baseline_family_history": _table("dwc_baseline_family_history", columns=("patient_id", "disease_type_id")),
    "rac_baseline_family_history": _table("rac_baseline_family_history", columns=("patient_id", "disease_type_id")),
    "rac_visit_family_history": _table("rac_visit_family_history"),
    "family_type_master": _table("family_type_master", "lookup"),
    "dwc_baseline_ayurvedic_diagnosis": _table("dwc_baseline_ayurvedic_diagnosis"),
    "dwc_baseline_chemo_radiation": _table("dwc_baseline_chemo_radiation"),
    "v_chemo_radiation_all": _table("v_chemo_radiation_all", "view"),
}


def _cover(fields: list[str], record_scope: str | None = None):
    section = QuerySection(entity="patients", requested_fields=fields, record_scope=record_scope)
    return cover_query_sections(RetrievalResult(tables=[]), [section], ELIGIBLE)[1]


def test_section_field_is_covered_by_its_own_table():
    coverage = _cover(["diet habits"])
    assert coverage.missing == ()
    assert "dwc_diet_habit" in coverage.table_pins
    assert "dwc_diet_lunch" not in coverage.table_pins


def test_section_columns_and_record_scope():
    coverage = _cover(["family history", "disease types"], record_scope="baseline")
    assert coverage.missing == ()
    assert {"dwc_baseline_family_history", "rac_baseline_family_history"} <= set(coverage.table_pins)
    assert "rac_visit_family_history" not in coverage.table_pins
    assert ("dwc_baseline_family_history", "disease_type_id") in coverage.field_pins


def test_plural_and_short_forms_and_view_preference():
    assert "dwc_baseline_ayurvedic_diagnosis" in _cover(["ayurvedic diagnoses"]).table_pins
    coverage = _cover(["chemotherapy history"])
    assert "v_chemo_radiation_all" in coverage.table_pins
    assert "dwc_baseline_chemo_radiation" not in coverage.table_pins


def test_unknown_section_still_reported_missing():
    assert _cover(["blood group"]).missing == ("blood group",)


def test_strip_unrequested_status_filter_only_from_and_conjuncts():
    sql = "SELECT vma.generic_name FROM v_medication_all vma WHERE vma.current_patient_status = 'Active' AND vma.stage = 'baseline'"
    stripped, removed = strip_unrequested_filters(sql, "What medications are patients currently taking?")
    assert removed == ["current_patient_status = 'Active'"]
    assert "current_patient_status" not in stripped and "stage = 'baseline'" in stripped

    under_or = "SELECT 1 FROM v_medication_all vma WHERE vma.current_patient_status = 'Active' OR vma.stage = 'baseline'"
    assert strip_unrequested_filters(under_or, "medications")[1] == []
    asked = "SELECT 1 FROM v_patient_summary vps WHERE vps.current_patient_status = 'Active'"
    assert strip_unrequested_filters(asked, "list patients whose patient status is active")[1] == []
    assert strip_unrequested_filters(asked, "list active patients")[1] == ["current_patient_status = 'Active'"]
