"""Baseline-only scope: exact scope file, fixed record scope and ARRAY reference joins."""
from app.catalog import retrieval
from app.catalog.joins import resolve_joins_from_fks
from app.catalog.models import CatalogFK, CatalogTable
from app.core.config import settings


def _table(name: str, kind: str = "table") -> CatalogTable:
    return CatalogTable(table_name=name, schema_name="public", kind=kind)


def test_scope_file_is_exact_and_skips_security_and_unknown_tables(tmp_path, monkeypatch):
    scope = tmp_path / "scope.txt"
    scope.write_text("# comment\npatient_master\ndwc.dwc_baseline_comorbidities  # inline\nmissing_table\nuser_auth\n", encoding="utf-8")
    cache = retrieval._CatalogCache()
    cache.tables = {
        "patient_master": _table("patient_master", "patient_root"),
        "dwc_baseline_comorbidities": _table("dwc_baseline_comorbidities"),
        "comorbidity_master": _table("comorbidity_master", "lookup"),
        "user_auth": _table("user_auth", "security"),
    }
    cache.fks = [CatalogFK(src_table="dwc_baseline_comorbidities", src_column="comorbidity_id",
                           dst_table="comorbidity_master", dst_column="id")]
    monkeypatch.setattr(settings, "catalog_scope_file", str(scope))

    # Unlike patterns, the file is not expanded through foreign keys.
    assert retrieval.get_scoped_tables(cache) == {"patient_master", "dwc_baseline_comorbidities"}


def test_fixed_record_scope_applies_and_detects_conflicts(monkeypatch):
    monkeypatch.setattr(settings, "nl2sql_record_scope", "baseline")
    assert retrieval.effective_record_scope("patients with diabetes") == "baseline"
    assert retrieval.record_scope_conflict("patients with diabetes") is None
    assert retrieval.record_scope_conflict("baseline diagnoses") is None
    assert retrieval.record_scope_conflict("diagnoses recorded at follow-up visits") == "visit"

    monkeypatch.setattr(settings, "nl2sql_record_scope", "")
    assert retrieval.effective_record_scope("patients with diabetes") is None
    assert retrieval.record_scope_conflict("latest visit") is None


def test_array_reference_renders_lateral_label_join_not_equality():
    fks = [
        CatalogFK(src_table="dwc_baseline_weight_history", src_column="weight_loss_reason_id",
                  dst_table="weight_loss_reason_master", dst_column="id", is_array=True),
    ]
    _, instructions, clauses = resolve_joins_from_fks(
        ["dwc_baseline_weight_history", "weight_loss_reason_master"], fks,
    )
    assert len(instructions) == 1
    assert "ARRAY REFERENCE" in instructions[0]
    assert "= ANY(dbwh.weight_loss_reason_id)" in instructions[0]
    assert "EXISTS" in instructions[0]
    assert clauses[0].startswith("LEFT JOIN LATERAL")
    assert "weight_loss_reason_id = wlrm.id" not in clauses[0]


def test_plain_fk_rendering_is_unchanged():
    fks = [CatalogFK(src_table="dwc_baseline_comorbidities", src_column="comorbidity_id",
                     dst_table="comorbidity_master", dst_column="id")]
    _, instructions, clauses = resolve_joins_from_fks(["dwc_baseline_comorbidities", "comorbidity_master"], fks)
    assert instructions[0].startswith("JOIN `comorbidity_master`")
    assert clauses[0] == "JOIN comorbidity_master cm ON dbc.comorbidity_id = cm.id"
