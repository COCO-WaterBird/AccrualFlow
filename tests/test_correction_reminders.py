"""
Tests for the reminders of unanswered correction requests (owner decision
D-4: every business day, at most three reminders).

The schedule rules are pure and always run.  The database tests are marked
``integration`` and use the throwaway month 2099-07.
"""

from datetime import date

import pytest

from backend.app.services.correction_reminder_service import (
    MAX_REMINDERS,
    build_reminder_subject,
    business_days_after,
    is_business_day,
    reminder_due,
)


# 2026-11-27 is a Friday.
FRIDAY = date(2026, 11, 27)
SATURDAY = date(2026, 11, 28)
SUNDAY = date(2026, 11, 29)
MONDAY = date(2026, 11, 30)
TUESDAY = date(2026, 12, 1)


# ---------------------------------------------------------------------------
# The schedule
# ---------------------------------------------------------------------------


def test_the_owner_decision_is_three_reminders():
    assert MAX_REMINDERS == 3


def test_weekends_are_not_business_days():
    assert is_business_day(FRIDAY)
    assert not is_business_day(SATURDAY)
    assert not is_business_day(SUNDAY)
    assert is_business_day(MONDAY)


def test_business_days_skip_the_weekend():
    assert business_days_after(FRIDAY, MONDAY) == 1
    assert business_days_after(FRIDAY, TUESDAY) == 2
    assert business_days_after(MONDAY, MONDAY) == 0
    assert business_days_after(TUESDAY, MONDAY) == 0


def test_no_reminder_on_the_day_of_the_correction():
    assert not reminder_due(MONDAY, MONDAY, reminders_sent=0)


def test_the_first_reminder_is_the_next_business_day():
    assert reminder_due(MONDAY, TUESDAY, reminders_sent=0)


def test_a_friday_correction_is_reminded_on_monday_not_on_the_weekend():
    assert not reminder_due(FRIDAY, SATURDAY, reminders_sent=0)
    assert not reminder_due(FRIDAY, SUNDAY, reminders_sent=0)
    assert reminder_due(FRIDAY, MONDAY, reminders_sent=0)


def test_one_reminder_per_business_day():
    # The second reminder is due the business day after the first.
    assert not reminder_due(TUESDAY, TUESDAY, reminders_sent=1)
    assert reminder_due(MONDAY, TUESDAY, reminders_sent=1)


def test_never_more_than_three_reminders():
    assert reminder_due(MONDAY, TUESDAY, reminders_sent=2)
    assert not reminder_due(MONDAY, TUESDAY, reminders_sent=3)


def test_the_reminder_subject_says_which_reminder_it_is():
    subject = build_reminder_subject("Correction Request - Facilities", 2)

    assert subject == "Reminder 2 of 3 - Correction Request - Facilities"


# ---------------------------------------------------------------------------
# Against the database
# ---------------------------------------------------------------------------

MONTH = "2099-07"
ENTITY = "2000"


def _database_available() -> bool:
    try:
        from backend.app.services.submission_persistence_service import connect

        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM correction_reminders LIMIT 1")
    except Exception:  # noqa: BLE001
        return False
    return True


needs_db = pytest.mark.skipif(
    not _database_available(),
    reason="No AccrualFlow database with correction_reminders is reachable.",
)


@pytest.fixture
def clean_month(tmp_path):
    from backend.app.services.submission_persistence_service import (
        connect,
        ensure_reporting_period,
    )

    def wipe():
        with connect() as conn:
            with conn.cursor() as cur:
                for table in (
                    "correction_reminders",
                    "correction_requests",
                    "department_submissions",
                ):
                    cur.execute(
                        f"DELETE FROM {table} WHERE reporting_month = %s",
                        (f"{MONTH}-01",),
                    )

    wipe()
    ensure_reporting_period(MONTH, ENTITY)

    workbook = tmp_path / "correction.xlsx"
    workbook.write_bytes(b"workbook")

    yield workbook

    wipe()


def _insert_correction(workbook, prepared_at: str, status="PREPARED") -> int:
    from backend.app.services.submission_persistence_service import connect

    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO correction_requests (
                    reporting_month, legal_entity, department_id,
                    department_name, cost_center, attempt,
                    workbook_path, workbook_sha256, draft_subject,
                    recipient, status, prepared_at
                )
                VALUES (%s, %s, '2000-130', 'Facilities Engineering',
                        '2000-130', 1, %s, 'h', 'Correction Request',
                        'facilities@example.com', %s, %s)
                RETURNING correction_id
                """,
                (f"{MONTH}-01", ENTITY, str(workbook), status, prepared_at),
            )
            return cur.fetchone()["correction_id"]


def _send(today: date, tmp_path, dry_run=True):
    from backend.app.services import correction_reminder_service as service

    return service.send_due_reminders(
        MONTH, ENTITY, today=today, dry_run=dry_run
    )


@pytest.mark.integration
@needs_db
def test_three_business_day_reminders_then_none(clean_month, tmp_path, monkeypatch):
    from backend.app.services import correction_reminder_service as service

    monkeypatch.setattr(service, "CORRECTION_DIR", tmp_path)
    _insert_correction(clean_month, "2099-07-03 10:00:00-07")  # a Friday

    assert _send(date(2099, 7, 4), tmp_path) == []  # Saturday

    first = _send(date(2099, 7, 6), tmp_path)  # Monday
    assert [item["reminder_number"] for item in first] == [1]
    assert first[0]["status"] == "PREPARED"

    # A second run on the same day sends nothing more.
    assert _send(date(2099, 7, 6), tmp_path) == []

    # One per business day after that, up to three.
    assert [i["reminder_number"] for i in _send(date(2099, 7, 7), tmp_path)] == [2]
    assert [i["reminder_number"] for i in _send(date(2099, 7, 8), tmp_path)] == [3]

    # The cap: never a fourth.
    assert _send(date(2099, 7, 9), tmp_path) == []


@pytest.mark.integration
@needs_db
def test_an_answered_correction_is_not_reminded(clean_month, tmp_path, monkeypatch):
    from backend.app.services import correction_reminder_service as service
    from backend.app.services.submission_persistence_service import connect

    monkeypatch.setattr(service, "CORRECTION_DIR", tmp_path)
    _insert_correction(clean_month, "2099-07-03 10:00:00-07")

    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO department_submissions (
                    gmail_message_id, reporting_month, legal_entity,
                    department_id, department_name, created_at
                )
                VALUES ('msg_reminder_answer', %s, %s, '2000-130',
                        'Facilities Engineering', '2099-07-03 15:00:00-07')
                """,
                (f"{MONTH}-01", ENTITY),
            )

    assert _send(date(2099, 7, 6), tmp_path) == []


@pytest.mark.integration
@needs_db
def test_outside_dry_run_a_prepared_correction_is_not_reminded(
    clean_month, tmp_path, monkeypatch
):
    """The department never received it, so there is nothing to remind."""
    from backend.app.services import correction_reminder_service as service

    monkeypatch.setattr(service, "CORRECTION_DIR", tmp_path)
    _insert_correction(clean_month, "2099-07-03 10:00:00-07", status="PREPARED")

    class ExplodingService:
        def users(self):  # pragma: no cover - must never be reached
            raise AssertionError("No email may be sent here.")

    assert service.send_due_reminders(
        MONTH, ENTITY, today=date(2099, 7, 6), dry_run=False,
        gmail_service=ExplodingService(),
    ) == []


@pytest.mark.integration
@needs_db
def test_a_failed_send_does_not_use_up_a_reminder(
    clean_month, tmp_path, monkeypatch
):
    from backend.app.services import correction_reminder_service as service

    monkeypatch.setattr(service, "CORRECTION_DIR", tmp_path)
    _insert_correction(clean_month, "2099-07-03 10:00:00-07", status="SENT")

    def failing_send(draft, gmail_service=None):
        draft.sent = False
        draft.error_message = "RuntimeError: transport failure"
        return draft

    monkeypatch.setattr(service, "send_correction_draft", failing_send)

    failed = service.send_due_reminders(
        MONTH, ENTITY, today=date(2099, 7, 6), dry_run=False
    )
    assert [item["status"] for item in failed] == ["FAILED"]

    def working_send(draft, gmail_service=None):
        draft.sent = True
        draft.gmail_message_id = "gm-reminder"
        return draft

    monkeypatch.setattr(service, "send_correction_draft", working_send)

    sent = service.send_due_reminders(
        MONTH, ENTITY, today=date(2099, 7, 6), dry_run=False
    )
    assert [(i["status"], i["reminder_number"]) for i in sent] == [("SENT", 1)]
