"""
Reminders for unanswered correction requests.

Owner decision D-4 (2026-11-27): a department that does not answer a
correction request is reminded automatically, **every business day, at
most three times**.

The rules
---------
* Only the latest correction request of a department is reminded.
* A correction is *answered* once the department sends a new submission
  after it; from then on it is never reminded again.
* A reminder is due on a business day (Monday to Friday) when at least one
  business day has passed since the last contact - the correction itself
  or the previous reminder.  A correction sent on Friday is therefore
  first reminded on Monday.
* Outside DRY_RUN only a correction that was really sent is reminded.  In
  DRY_RUN a prepared correction gets a prepared reminder, so the flow can
  be tested without email.
* A failed send does not use up a reminder; the next run tries again.

Public holidays are not known to the system: a weekday holiday counts as a
business day.

The reminder reuses the correction workbook, so the department can answer
the reminder directly.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from backend.app.core.config import (
    CORRECTION_DIR,
    DRY_RUN,
    REPORTING_TIMEZONE,
    ensure_runtime_dirs,
    resolve_data_path,
)
from backend.app.services.correction_email_service import (
    CorrectionDraft,
    _safe_component,
    send_correction_draft,
)
from backend.app.services.submission_persistence_service import (
    _month_start,
    connect,
)


# Owner decision D-4: every business day, at most three reminders.
MAX_REMINDERS = 3
REMINDER_INTERVAL_BUSINESS_DAYS = 1


# ---------------------------------------------------------------------------
# The schedule - pure functions
# ---------------------------------------------------------------------------


def is_business_day(day: date) -> bool:
    """Monday to Friday."""
    return day.weekday() < 5


def business_days_after(start: date, end: date) -> int:
    """The number of business days in ``(start, end]``."""
    if end <= start:
        return 0

    count = 0
    day = start + timedelta(days=1)
    while day <= end:
        if is_business_day(day):
            count += 1
        day += timedelta(days=1)
    return count


def reminder_due(
    last_contact: date,
    today: date,
    reminders_sent: int,
    max_reminders: int = MAX_REMINDERS,
    interval: int = REMINDER_INTERVAL_BUSINESS_DAYS,
) -> bool:
    """True when another reminder should go out today."""
    if reminders_sent >= max_reminders:
        return False

    if not is_business_day(today):
        return False

    return business_days_after(last_contact, today) >= interval


def build_reminder_subject(correction_subject: str, number: int) -> str:
    return f"Reminder {number} of {MAX_REMINDERS} - {correction_subject}"


def build_reminder_body(
    department_name: str,
    reporting_month: str,
    number: int,
    corrected_at: date,
) -> str:
    label = date.fromisoformat(f"{reporting_month}-01").strftime("%B %Y")

    lines = [
        f"Dear {department_name} team,",
        "",
        f"This is reminder {number} of {MAX_REMINDERS} about the correction "
        f"request for the {label} CapEx completion report, sent on "
        f"{corrected_at.strftime('%B %d, %Y')}. We have not received your "
        "corrected workbook yet.",
        "",
        "The correction workbook is attached again. Please complete the "
        "'Corrected Completion %' and 'Corrected Explanation' columns on the "
        "'Correction_Detail' sheet and reply with the workbook attached.",
        "",
        "If you have already replied, please disregard this message.",
        "",
        "Best regards,",
        "Finance Operations",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The database
# ---------------------------------------------------------------------------


def outstanding_corrections(
    reporting_month: str,
    legal_entity: str = "2000",
    dry_run: bool | None = None,
) -> list[dict]:
    """The latest unanswered correction request of each department.

    Each row carries ``reminders_sent`` and ``last_reminder_date``, the
    business date of its last successful reminder (None before the first).
    """
    month = _month_start(reporting_month)
    effective_dry_run = DRY_RUN if dry_run is None else dry_run
    statuses = ["SENT", "PREPARED"] if effective_dry_run else ["SENT"]

    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (legal_entity, department_id) *
                    FROM correction_requests
                    WHERE reporting_month = %s
                      AND legal_entity = %s
                    ORDER BY legal_entity, department_id, attempt DESC
                )
                SELECT
                    cr.correction_id,
                    cr.department_id,
                    cr.department_name,
                    cr.cost_center,
                    cr.attempt,
                    cr.recipient,
                    cr.draft_subject,
                    cr.workbook_path,
                    cr.workbook_sha256,
                    cr.gmail_thread_id,
                    cr.status,
                    COALESCE(cr.sent_at, cr.prepared_at) AS corrected_at,
                    COUNT(r.reminder_id) AS reminders_sent,
                    MAX(r.reminder_date) AS last_reminder_date
                FROM latest cr
                LEFT JOIN correction_reminders r
                  ON r.correction_id = cr.correction_id
                 AND r.status <> 'FAILED'
                WHERE cr.status = ANY(%s)
                  -- Answered: a submission arrived after the correction.
                  AND NOT EXISTS (
                      SELECT 1
                      FROM department_submissions ds
                      WHERE ds.reporting_month = cr.reporting_month
                        AND ds.legal_entity = cr.legal_entity
                        AND ds.department_id = cr.department_id
                        AND ds.created_at > cr.prepared_at
                  )
                GROUP BY
                    cr.correction_id, cr.department_id, cr.department_name,
                    cr.cost_center, cr.attempt, cr.recipient,
                    cr.draft_subject, cr.workbook_path, cr.workbook_sha256,
                    cr.gmail_thread_id, cr.status, cr.sent_at, cr.prepared_at
                ORDER BY cr.department_id
                """,
                (month, legal_entity, statuses),
            )
            return list(cur.fetchall())


def _record_reminder(
    correction: dict,
    reporting_month: str,
    legal_entity: str,
    number: int | None,
    reminder_date: date,
    draft: CorrectionDraft,
    status: str,
) -> int:
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO correction_reminders (
                    correction_id, reporting_month, legal_entity,
                    department_id, reminder_number, reminder_date,
                    recipient, subject, body, draft_path,
                    gmail_message_id, status, sent_at, error_message
                )
                VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    CASE WHEN %s = 'SENT' THEN NOW() END, %s
                )
                RETURNING reminder_id
                """,
                (
                    correction["correction_id"],
                    _month_start(reporting_month),
                    legal_entity,
                    correction["department_id"],
                    number,
                    reminder_date,
                    draft.recipient,
                    draft.subject,
                    draft.body,
                    draft.draft_path,
                    draft.gmail_message_id,
                    status,
                    status,
                    draft.error_message,
                ),
            )
            return cur.fetchone()["reminder_id"]


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def _today() -> date:
    return datetime.now(ZoneInfo(REPORTING_TIMEZONE)).date()


def _as_local_date(value) -> date:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(ZoneInfo(REPORTING_TIMEZONE))
        return value.date()
    return value


def build_reminder_draft(
    correction: dict,
    reporting_month: str,
    number: int,
    dry_run: bool,
    output_dir: Path | None = None,
) -> CorrectionDraft:
    """The reminder as a draft, with a JSON preview written to disk."""
    workbook = resolve_data_path(correction["workbook_path"])

    draft = CorrectionDraft(
        reporting_month=reporting_month,
        department_id=correction["department_id"],
        department_name=correction["department_name"],
        cost_center=correction["cost_center"],
        recipient=correction["recipient"],
        subject=build_reminder_subject(correction["draft_subject"], number),
        body=build_reminder_body(
            correction["department_name"],
            reporting_month,
            number,
            _as_local_date(correction["corrected_at"]),
        ),
        attachment_path=str(workbook),
        attachment_name=workbook.name,
        attachment_sha256=correction["workbook_sha256"],
        gmail_thread_id=correction["gmail_thread_id"],
        dry_run=dry_run,
    )

    if output_dir is None:
        ensure_runtime_dirs()
    month_dir = (output_dir or CORRECTION_DIR) / reporting_month
    month_dir.mkdir(parents=True, exist_ok=True)

    safe = _safe_component(correction["cost_center"] or correction["department_id"])
    preview = (
        month_dir
        / f"{safe}_correction_v{correction['attempt']}_reminder_{number}.json"
    )
    draft.draft_path = str(preview)
    preview.write_text(
        json.dumps(draft.to_dict(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    return draft


def send_due_reminders(
    reporting_month: str,
    legal_entity: str = "2000",
    today: date | None = None,
    dry_run: bool | None = None,
    gmail_service=None,
) -> list[dict]:
    """Send (or, in DRY_RUN, prepare) every reminder that is due today.

    Returns one result per reminder attempted.  A failed send is recorded
    as FAILED and returned; it does not use up a reminder number.
    """
    effective_dry_run = DRY_RUN if dry_run is None else dry_run
    today = today or _today()

    results = []

    for correction in outstanding_corrections(
        reporting_month, legal_entity, effective_dry_run
    ):
        sent_before = int(correction["reminders_sent"])

        last_contact = _as_local_date(correction["corrected_at"])
        if correction["last_reminder_date"] is not None:
            last_contact = max(last_contact, correction["last_reminder_date"])

        if not reminder_due(last_contact, today, sent_before):
            continue

        number = sent_before + 1

        draft = build_reminder_draft(
            correction, reporting_month, number, effective_dry_run
        )

        if effective_dry_run:
            status = "PREPARED"
        else:
            draft = send_correction_draft(draft, gmail_service=gmail_service)
            status = "SENT" if draft.sent else "FAILED"

        reminder_id = _record_reminder(
            correction,
            reporting_month,
            legal_entity,
            None if status == "FAILED" else number,
            today,
            draft,
            status,
        )

        print(
            f"REMINDER {correction['department_id']}: "
            f"{number} of {MAX_REMINDERS}, status={status}"
        )

        results.append({
            "reminder_id": reminder_id,
            "correction_id": correction["correction_id"],
            "department_id": correction["department_id"],
            "reminder_number": number,
            "status": status,
            "error_message": draft.error_message,
        })

    return results
