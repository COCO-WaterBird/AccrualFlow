"""
Tests for the collection request generation.

The request workbook is the contract with the department: it must contain
exactly the PO lines of that department, and the completion cell must be
percent formatted so that the submitted value is unambiguous.
"""

import pytest
from openpyxl import load_workbook

from backend.app.services.collection_request_service import (
    CollectionRequestError,
    build_request_body,
    build_request_subject,
    build_template_workbook,
    prepare_request,
    send_request,
)


def _rows(count: int = 5):
    return [
        {
            "po_number": f"457{index:05d}",
            "po_line": 1,
            "cost_center": "2000-100",
            "po_description": f"Capital equipment line {index}",
            "po_line_amount": 113350.0,
            "cumulative_gr": 34005.0,
            "currency": "USD",
            "previous_completion_pct": 0.40,
            "requester": "alex.chen",
            "supplier_code": "SUP-200005",
            "supplier_name": "Cognex Corporation",
        }
        for index in range(1, count + 1)
    ]


def test_template_workbook_contains_every_po_line(tmp_path):
    path, checksum = build_template_workbook(
        "2026-11",
        "2000-100",
        "Manufacturing Engineering",
        "2000-100",
        _rows(5),
        output_dir=tmp_path,
    )

    assert checksum

    workbook = load_workbook(path)

    assert set(workbook.sheetnames) == {"PO Completion", "Instructions"}

    worksheet = workbook["PO Completion"]

    # One header row plus five PO lines.
    assert worksheet.max_row == 6

    header = [cell.value for cell in worksheet[1]]
    assert "Current Estimated Completion %" in header
    assert "Comments / Explanation" in header

    workbook.close()


def test_the_completion_cell_is_percent_formatted(tmp_path):
    """The template removes the ambiguity for the department."""
    path, _ = build_template_workbook(
        "2026-11",
        "2000-100",
        "Manufacturing Engineering",
        "2000-100",
        _rows(3),
        output_dir=tmp_path,
    )

    workbook = load_workbook(path)
    worksheet = workbook["PO Completion"]

    # Column L is the completion column, column K the previous completion.
    assert worksheet.cell(row=2, column=12).number_format == "0.00%"
    assert worksheet.cell(row=2, column=11).number_format == "0.00%"

    workbook.close()


def test_the_completion_cell_starts_empty(tmp_path):
    path, _ = build_template_workbook(
        "2026-11",
        "2000-100",
        "Manufacturing Engineering",
        "2000-100",
        _rows(3),
        output_dir=tmp_path,
    )

    workbook = load_workbook(path)
    worksheet = workbook["PO Completion"]

    for row in range(2, worksheet.max_row + 1):
        assert worksheet.cell(row=row, column=12).value is None

    workbook.close()


def test_the_previous_completion_is_carried_over(tmp_path):
    path, _ = build_template_workbook(
        "2026-11",
        "2000-100",
        "Manufacturing Engineering",
        "2000-100",
        _rows(3),
        output_dir=tmp_path,
    )

    workbook = load_workbook(path)
    worksheet = workbook["PO Completion"]

    assert worksheet.cell(row=2, column=11).value == 0.40

    workbook.close()


def test_request_subject_and_body_mention_the_period():
    from datetime import date

    subject = build_request_subject("2026-11", "Manufacturing Engineering")
    body = build_request_body(
        "2026-11",
        "Manufacturing Engineering",
        5,
        date(2026, 11, 20),
    )

    assert "November 2026" in subject
    assert "Manufacturing Engineering" in subject

    assert "November 2026" in body
    assert "5 open PO line" in body
    assert "November 20, 2026" in body


def test_an_invalid_recipient_is_rejected(tmp_path):
    with pytest.raises(CollectionRequestError):
        prepare_request(
            reporting_month="2026-11",
            legal_entity="2000",
            department_id="2000-100",
            department_name="Manufacturing Engineering",
            cost_center="2000-100",
            recipient="not-an-address",
            rows=_rows(1),
            output_dir=tmp_path,
        )


def test_a_dry_run_request_is_never_sent(tmp_path):
    request = prepare_request(
        reporting_month="2026-11",
        legal_entity="2000",
        department_id="2000-100",
        department_name="Manufacturing Engineering",
        cost_center="2000-100",
        recipient="alex.chen@example.com",
        rows=_rows(3),
        output_dir=tmp_path,
        dry_run=True,
    )

    assert request.dry_run is True
    assert request.sent is False
    assert request.gmail_message_id is None

    class ExplodingService:
        def users(self):  # pragma: no cover - must never be reached
            raise AssertionError(
                "The Gmail API must not be called while DRY_RUN is enabled."
            )

    with pytest.raises(CollectionRequestError):
        send_request(request, gmail_service=ExplodingService())


def test_the_request_is_confirmed_only_after_the_api_returns(tmp_path):
    request = prepare_request(
        reporting_month="2026-11",
        legal_entity="2000",
        department_id="2000-100",
        department_name="Manufacturing Engineering",
        cost_center="2000-100",
        recipient="alex.chen@example.com",
        rows=_rows(3),
        output_dir=tmp_path,
        dry_run=False,
    )

    class FailingService:
        def users(self):
            class Users:
                def messages(self):
                    def send(self, userId, body):
                        class Sender:
                            def execute(self):
                                raise RuntimeError("transport failure")

                        return Sender()

            return Users()

    failed = send_request(request, gmail_service=FailingService())

    assert failed.sent is False
    assert failed.error_message is not None
    assert failed.gmail_message_id is None

# ---------------------------------------------------------------------------
# The recorded status and the retry safety of the dispatch
# ---------------------------------------------------------------------------


def _request(tmp_path, dry_run: bool):
    return prepare_request(
        reporting_month="2026-11",
        legal_entity="2000",
        department_id="2000-100",
        department_name="Manufacturing Engineering",
        cost_center="2000-100",
        recipient="alex.chen@example.com",
        rows=_rows(3),
        output_dir=tmp_path,
        dry_run=dry_run,
    )


def test_a_failed_send_is_recorded_as_failed_not_as_a_dry_run(tmp_path):
    from backend.app.services.collection_request_service import request_status

    request = _request(tmp_path, dry_run=False)
    request.error_message = "RuntimeError: transport failure"

    assert request_status(request) == "FAILED"


def test_a_sent_and_a_dry_run_request_keep_their_status(tmp_path):
    from backend.app.services.collection_request_service import request_status

    sent = _request(tmp_path, dry_run=False)
    sent.sent = True

    assert request_status(sent) == "SENT"
    assert request_status(_request(tmp_path, dry_run=True)) == "DRY_RUN"


class _FakeCursor:
    """Answers the department query of ``dispatch_collection_requests``."""

    def __init__(self, departments, lines):
        self._departments = departments
        self._lines = lines
        self._result = []

    def execute(self, sql, params=None):
        if "GROUP BY" in sql:
            self._result = self._departments
        else:
            self._result = self._lines

    def fetchall(self):
        return list(self._result)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_a_retry_never_emails_a_department_twice(monkeypatch, tmp_path):
    """A department whose request was already SENT is skipped.

    The DAG task has retries.  Without this guard a failure part-way
    through the loop would re-send to every department before it.
    """
    from backend.app.services import collection_request_service as service

    departments = [
        {
            "department_id": "2000-100",
            "department_name": "Manufacturing Engineering",
            "cost_center": "2000-100",
            "authorized_email": "alex.chen@example.com",
            "line_count": 1,
        },
        {
            "department_id": "2000-200",
            "department_name": "Facilities",
            "cost_center": "2000-200",
            "authorized_email": "sam.lee@example.com",
            "line_count": 1,
        },
    ]

    cursor = _FakeCursor(departments, _rows(1))
    monkeypatch.setattr(service, "connect", lambda: _FakeConnection(cursor))
    monkeypatch.setattr(
        service, "already_sent_cost_centers", lambda *args: {"2000-100"}
    )

    sent_to: list = []
    recorded: list = []

    from dataclasses import replace

    template = _request(tmp_path, dry_run=False)

    def fake_prepare(**kwargs):
        return replace(
            template,
            department_id=kwargs["department_id"],
            cost_center=kwargs["cost_center"],
            recipient=kwargs["recipient"],
        )

    def fake_send(request):
        sent_to.append(request.cost_center)
        request.sent = True
        return request

    monkeypatch.setattr(service, "prepare_request", fake_prepare)
    monkeypatch.setattr(service, "send_request", fake_send)
    monkeypatch.setattr(service, "record_request", recorded.append)

    results = service.dispatch_collection_requests("2026-11", "2000")

    assert sent_to == ["2000-200"]
    assert [item["cost_center"] for item in results] == ["2000-100", "2000-200"]
    assert results[0]["already_sent"] is True
    assert [request.cost_center for request in recorded] == ["2000-200"]


def test_a_sent_request_row_is_never_overwritten():
    """The thread id of a SENT request is the key the replies match on."""
    import inspect

    from backend.app.services.collection_request_service import record_request

    assert "WHERE email_requests.status <> 'SENT'" in inspect.getsource(
        record_request
    )
