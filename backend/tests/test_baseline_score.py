"""The baseline scorer must not pass wrong or uncheckable answers."""
from evals.baseline_score import score_grouped, score_patient_set, score_scalar


def _table(*rows):
    return [{"rows": list(rows)}]


def test_scalar():
    assert score_scalar(_table({"total_count": 3}), 3)[0] == "correct"
    assert score_scalar(_table({"total_count": 20}), 3)[0] == "wrong"
    assert score_scalar(_table({"a": 1}, {"a": 2}), 3)[0] == "wrong"


def test_patient_set():
    assert score_patient_set(_table({"patient_id": 1}, {"patient_id": 1}, {"patient_id": 2}), {1, 2}, {})[0] == "correct"
    assert score_patient_set(_table({"patient_id": 1}), {1, 2}, {})[0] == "wrong"
    assert score_patient_set(_table({"patient_name": "A  B"}), {7}, {"patient_name": {"a b": 7}})[0] == "correct"
    assert score_patient_set(_table({"clinic_name": "RAC"}), {7}, {})[0] == "unverifiable"
    assert score_patient_set(_table(), set(), {})[0] == "correct"
    assert score_patient_set(_table(), {1}, {})[0] == "wrong"


def test_grouped_treats_missing_label_as_not_recorded():
    expected = [{"marital_status": "Not recorded", "total": 20}]
    assert score_grouped(_table({"marital_status": None, "total_count": 20}), expected)[0] == "correct"
    assert score_grouped(_table(), expected)[0] == "wrong"
