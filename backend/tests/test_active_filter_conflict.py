"""'Active patients' must not be demanded as a status filter that another rule removes."""
from app.sql.executor import unrequested_watch_columns


def test_active_patients_does_not_require_status_filter():
    assert "current_patient_status" in unrequested_watch_columns("How many active female patients are there?")


def test_explicit_status_question_keeps_status():
    assert "current_patient_status" not in unrequested_watch_columns("Count patients by current status")


def test_named_system_keeps_system_column():
    cols = unrequested_watch_columns("Show the allopathy diagnosis of the patient")
    assert "system" not in cols and "current_patient_status" in cols
