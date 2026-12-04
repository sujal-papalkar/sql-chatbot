"""Regression tests for the security and accuracy fixes from the code review."""
import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch

from app.catalog.models import CatalogColumn, CatalogFK, CatalogTable
from app.core.config import settings
from app.sql.executor import unrequested_filters
from app.sql.generator import _drop_noise_tables
from app.sql.guard import SQLGuardError, validate_and_rewrite_sql


def _catalog():
    cols = [
        CatalogColumn(table_name="patient_master", column_name=c, data_type="text", role=r)
        for c, r in [("id", "id"), ("first_name", "name_part"), ("clinic_id", "clinic_ref")]
    ]
    return {
        "patient_master": CatalogTable(
            table_name="patient_master", schema_name="public", kind="patient_root", columns=cols,
        )
    }


def _guard(sql: str) -> str:
    return validate_and_rewrite_sql(
        sql, role="doctor", catalog_tables=_catalog(), one_to_many_tables=set(),
        allowed_clinic_ids=[1], patient_root="patient_master",
    )


@pytest.mark.parametrize("call", [
    "pg_ls_dir('.')",
    "pg_read_binary_file('/etc/passwd')",
    "set_config('statement_timeout', '0', false)",
    "current_setting('data_directory')",
    "pg_terminate_backend(1)",
    "dblink('host=x', 'select 1')",
    "lo_import('/etc/passwd')",
    "version()",
    "current_user",
])
def test_guard_blocks_server_functions(call):
    with pytest.raises(SQLGuardError):
        _guard(f"SELECT {call} AS x, pm.id FROM patient_master pm")


def test_guard_allows_ordinary_clinical_functions():
    sql = _guard(
        "SELECT TRIM(CONCAT_WS(' ', pm.first_name)) AS patient_name, "
        "COALESCE(pm.first_name, '') AS n, split_part(pm.first_name, ' ', 1) AS p "
        "FROM patient_master pm"
    )
    assert "clinic_id IN (1)" in sql


def test_unrequested_filters_detects_added_system_and_status():
    sql = "SELECT a FROM v_diagnosis_all WHERE patient_id = 20 AND system = 'allopathy'"
    assert unrequested_filters(sql, "show diagnosis of <PERSON_1>") == ["system = 'allopathy'"]
    assert unrequested_filters(sql, "show allopathic diagnosis of <PERSON_1>") == []
    status_sql = "SELECT ps.patient_id FROM v_patient_summary ps WHERE ps.current_patient_status = 'Active'"
    assert unrequested_filters(status_sql, "list cancer patients")
    assert unrequested_filters(status_sql, "list active cancer patients")
    assert unrequested_filters(status_sql, "list cancer patients with active patient status") == []
    assert unrequested_filters("SELECT a FROM v_diagnosis_all WHERE system = 'ayurvedic'", "nidan of <PERSON_1>") == []


def _table(name, kind="table", rows=None):
    return CatalogTable(table_name=name, schema_name="public", kind=kind, row_count=rows)


def test_drop_noise_tables_removes_unjoinable_masters_empty_and_weak_tables():
    tables = {
        "v_diagnosis_all": _table("v_diagnosis_all", "view", 13),
        "patient_master": _table("patient_master", "patient_root", 20),
        "disease_type_master": _table("disease_type_master", "master", 101),
        "medicine_master": _table("medicine_master", "master", 50),
        "rac_baseline_family_history": _table("rac_baseline_family_history", rows=0),
        "dwc_visit_medicine": _table("dwc_visit_medicine", rows=9),
        "weak_table": _table("weak_table", rows=5),
    }
    scores = {
        "v_diagnosis_all": 1.28, "patient_master": 0.01, "disease_type_master": 0.6,
        "medicine_master": 0.5, "rac_baseline_family_history": 0.5,
        "dwc_visit_medicine": 0.4, "weak_table": 0.05,
    }
    fks = [CatalogFK(src_table="dwc_visit_medicine", src_column="medicine_id", dst_table="medicine_master", dst_column="id")]
    kept = _drop_noise_tables(
        list(tables), table_of=tables.__getitem__, score_of=scores.__getitem__,
        required=set(), patient_root="patient_master", fks=fks,
    )
    assert "v_diagnosis_all" in kept and "patient_master" in kept
    assert "disease_type_master" not in kept  # view already carries the label; guard rejects the join
    assert "medicine_master" in kept  # reachable via a declared FK from a selected base table
    assert "rac_baseline_family_history" not in kept  # empty table
    assert "weak_table" not in kept  # far below the best score


def test_drop_noise_tables_keeps_masters_when_no_view_and_required_tables():
    tables = {"disease_type_master": _table("disease_type_master", "master", 10)}
    kept = _drop_noise_tables(
        ["disease_type_master"], table_of=tables.__getitem__, score_of=lambda _: 0.3,
        required=set(), patient_root="", fks=[],
    )
    assert kept == ["disease_type_master"]


def test_dev_token_requires_loopback_client():
    from app.main import app

    with patch.object(settings, "app_env", "dev"):
        remote = TestClient(app, client=("203.0.113.9", 5000))
        assert remote.post("/api/dev/token", json={"role": "doctor"}).status_code == 404
        local = TestClient(app, client=("127.0.0.1", 5000))
        assert local.post("/api/dev/token", json={"role": "doctor"}).status_code == 200


def test_chat_message_length_is_capped():
    from pydantic import ValidationError
    from app.pipeline import ChatRequest

    with pytest.raises(ValidationError):
        ChatRequest(message="x" * 2001)
    with pytest.raises(ValidationError):
        ChatRequest(message="")
