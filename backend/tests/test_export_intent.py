from datetime import datetime, timedelta, timezone
import pytest

from app.conversation.export_intent import detect_export_intent
from app.conversation.models import PendingAction, PendingOption


def _offer(fmt: str = "pdf", expired: bool = False) -> PendingAction:
    delta = timedelta(minutes=-5) if expired else timedelta(minutes=10)
    return PendingAction(
        type="offer_export",
        options=[PendingOption(label=fmt.upper(), value=fmt)],
        question_ref="list patients",
        expires_at=datetime.now(timezone.utc) + delta,
    )


@pytest.mark.parametrize(
    "phrase,expected_fmt",
    [
        ("pdf", "pdf"),
        ("excel", "excel"),
        ("xlsx", "excel"),
        ("word", "word"),
        ("docx", "word"),
        ("export pdf", "pdf"),
        ("export to pdf", "pdf"),
        ("export as pdf", "pdf"),
        ("export this to pdf", "pdf"),
        ("export these results to pdf", "pdf"),
        ("download pdf", "pdf"),
        ("download as pdf", "pdf"),
        ("generate pdf", "pdf"),
        ("save as pdf", "pdf"),
        ("convert to pdf", "pdf"),
        ("give me pdf", "pdf"),
        ("export excel", "excel"),
        ("export to excel", "excel"),
        ("download excel", "excel"),
        ("download xlsx", "excel"),
        ("save as excel", "excel"),
        ("generate excel report", "excel"),
        ("export these results as excel", "excel"),
        ("export word", "word"),
        ("export to word", "word"),
        ("download word", "word"),
        ("download docx", "word"),
        ("save as word", "word"),
        ("generate word document", "word"),
        ("make it a pdf please", "pdf"),
        ("send me the excel file", "excel"),
        ("get this report in word", "word"),
        ("prepare pdf report", "pdf"),
        ("print as pdf", "pdf"),
    ],
)
def test_pure_export_commands_detected(phrase: str, expected_fmt: str):
    res = detect_export_intent(phrase, pending_action=None)
    assert res.is_export is True
    assert res.format == expected_fmt


@pytest.mark.parametrize(
    "phrase",
    [
        "yes",
        "ok",
        "sure",
        "yeah",
        "show patients who prefer word of mouth",
        "give me excel patients",
        "list patients with pdf report pending",
        "how many patients prefer word",
        "patients with diabetes",
        "show me allopathy diagnosis",
        "export diabetes patients to pdf",
        "download all female patients in excel",
        "hello",
        "",
        "   ",
    ],
)
def test_non_export_and_bare_affirmative_without_pending_rejected(phrase: str):
    res = detect_export_intent(phrase, pending_action=None)
    assert res.is_export is False


@pytest.mark.parametrize("affirmative", ["yes", "ok", "sure", "yeah", "please", "go ahead"])
def test_affirmative_with_active_offer_export_succeeds(affirmative: str):
    res = detect_export_intent(affirmative, pending_action=_offer("excel"))
    assert res.is_export is True
    assert res.format == "excel"


def test_affirmative_with_expired_offer_export_rejected():
    res = detect_export_intent("yes", pending_action=_offer("pdf", expired=True))
    assert res.is_export is False


def test_affirmative_with_confirm_patient_pending_not_export():
    pending = PendingAction(
        type="confirm_patient",
        options=[PendingOption(label="RCC-001", value="RCC-001")],
        question_ref="diagnosis of patil",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    res = detect_export_intent("yes", pending_action=pending)
    assert res.is_export is False
