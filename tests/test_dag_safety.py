"""
Tests for the safety of running the AccrualFlow DAGs.

A DAG run is **not** side-effect free: it writes to the database, records
email requests, publishes workbooks and — when ``ACCRUALFLOW_DRY_RUN`` is
off — sends email.

The reporting month therefore has to be pinnable, so that a test run can
never touch the live reporting period by accident.  The month rules live
in ``backend.app.core.reporting_period`` and are tested directly; the DAG
structure is checked by parsing the DAG source, because importing a DAG
requires Airflow.
"""

import ast
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from backend.app.core.reporting_period import (
    logical_date_month,
    run_month,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DAG_DIR = PROJECT_ROOT / "airflow" / "dags"
DAG_FILE = DAG_DIR / "accrualflow_daily_monitoring.py"
KICKOFF_FILE = DAG_DIR / "accrualflow_monthly_kickoff.py"


def _dag_source(path: Path = DAG_FILE) -> str:
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# The reporting month
# ---------------------------------------------------------------------------


def test_the_reporting_month_comes_from_the_logical_date(monkeypatch):
    monkeypatch.delenv("ACCRUALFLOW_REPORTING_MONTH", raising=False)

    logical_date = datetime(2026, 11, 17, 9, 0, 0)

    assert run_month({"logical_date": logical_date}) == "2026-11"


def test_the_override_pins_the_reporting_month(monkeypatch):
    """A test run must be able to target a throwaway month."""
    monkeypatch.setenv("ACCRUALFLOW_REPORTING_MONTH", "2098-01")

    logical_date = datetime(2026, 11, 17, 9, 0, 0)

    assert run_month({"logical_date": logical_date}) == "2098-01"


def test_the_override_wins_over_the_month_the_run_names(monkeypatch):
    """A pinned test run must never be redirected to the live month."""
    monkeypatch.setenv("ACCRUALFLOW_REPORTING_MONTH", "2098-01")

    context = {"params": {"reporting_month": "2026-11"}}

    assert run_month(context) == "2098-01"


def test_without_the_override_the_logical_date_is_used(monkeypatch):
    monkeypatch.delenv("ACCRUALFLOW_REPORTING_MONTH", raising=False)

    logical_date = datetime(2026, 11, 17, 9, 0, 0)

    assert run_month({"logical_date": logical_date}) == "2026-11"


def test_an_empty_override_is_ignored(monkeypatch):
    monkeypatch.setenv("ACCRUALFLOW_REPORTING_MONTH", "   ")

    logical_date = datetime(2026, 11, 17, 9, 0, 0)

    assert run_month({"logical_date": logical_date}) == "2026-11"


def test_the_override_must_be_a_single_month(monkeypatch):
    """A malformed override must not silently select the wrong month."""
    monkeypatch.setenv("ACCRUALFLOW_REPORTING_MONTH", "not-a-month")

    with pytest.raises(ValueError):
        run_month({"logical_date": datetime(2026, 11, 17)})


def test_the_month_is_read_in_pacific_time_at_the_month_end():
    """Nov 30 17:00 in Los Angeles is already Dec 1 in UTC.

    Airflow hands out the logical date in UTC.  Taking the month before
    converting it would collect December on the last day of November.
    """
    utc_logical_date = datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc)

    assert logical_date_month(utc_logical_date) == "2026-11"


def test_a_plain_date_is_used_as_it_is():
    assert logical_date_month(date(2026, 11, 30)) == "2026-11"


# ---------------------------------------------------------------------------
# The two DAGs: schedule and wiring
# ---------------------------------------------------------------------------


def _dag_decorator_keywords(path: Path) -> dict:
    """The keyword arguments of the ``@dag(...)`` decorator of a DAG file."""
    tree = ast.parse(_dag_source(path))

    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for decorator in node.decorator_list:
            if (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Name)
                and decorator.func.id == "dag"
            ):
                return {
                    keyword.arg: keyword.value
                    for keyword in decorator.keywords
                }

    raise AssertionError(f"No @dag decorator in {path.name}")


def _constant(node):
    assert isinstance(node, ast.Constant), ast.dump(node)
    return node.value


def test_the_kickoff_is_manual():
    keywords = _dag_decorator_keywords(KICKOFF_FILE)

    assert _constant(keywords["dag_id"]) == "accrualflow_monthly_kickoff"
    assert _constant(keywords["schedule"]) is None
    assert _constant(keywords["max_active_runs"]) == 1


def test_the_monitoring_runs_daily_at_nine_pacific():
    """MVP section 10: the monitoring runs daily at 09:00 Pacific."""
    keywords = _dag_decorator_keywords(DAG_FILE)

    assert _constant(keywords["dag_id"]) == "accrualflow_daily_monitoring"
    assert _constant(keywords["schedule"]) == "0 9 * * *"
    assert _constant(keywords["catchup"]) is False
    assert _constant(keywords["max_active_runs"]) == 1

    # The cron is read in Pacific time, not UTC.
    assert 'pendulum.timezone("America/Los_Angeles")' in _dag_source()
    assert "tzinfo=BUSINESS_TZ" in ast.unparse(keywords["start_date"])


def _wiring(path: Path) -> dict:
    """``variable -> (task, [argument variables])`` of the DAG body."""
    tree = ast.parse(_dag_source(path))
    wiring: dict = {}

    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or not node.name.startswith(
            "accrualflow_"
        ):
            continue
        for statement in node.body:
            call = None
            target = None
            if isinstance(statement, ast.Assign) and isinstance(
                statement.value, ast.Call
            ):
                call = statement.value
                target = statement.targets[0].id
            elif isinstance(statement, ast.Expr) and isinstance(
                statement.value, ast.Call
            ):
                call = statement.value
                target = f"_{call.func.id}"
            if call is None or not isinstance(call.func, ast.Name):
                continue
            wiring[target] = (
                call.func.id,
                [arg.id for arg in call.args if isinstance(arg, ast.Name)],
            )

    return wiring


def _upstream(wiring: dict, task: str) -> set:
    """Every task upstream of ``task``, following the data dependencies."""
    by_task = {name: args for name, args in wiring.values()}
    by_variable = {variable: name for variable, (name, _) in wiring.items()}

    seen: set = set()
    stack = list(by_task[task])
    while stack:
        variable = stack.pop()
        name = by_variable.get(variable)
        if name is None or name in seen:
            continue
        seen.add(name)
        stack.extend(by_task[name])
    return seen


def test_the_department_status_runs_after_the_export():
    """A department is only COMPLETED once the Master Excel exists."""
    wiring = _wiring(DAG_FILE)

    assert "export_master_excel" in _upstream(
        wiring, "update_department_status"
    )


def test_data_ready_waits_for_the_status_and_the_archive():
    wiring = _wiring(DAG_FILE)

    upstream = _upstream(wiring, "mark_data_ready")

    assert {
        "update_department_status",
        "export_master_excel",
        "archive_raw_emails_and_attachments",
        "parse_validate_and_persist",
    } <= upstream


def test_the_kickoff_dispatches_only_after_the_freeze():
    wiring = _wiring(KICKOFF_FILE)

    assert {"sync_erp_snapshot", "freeze_expected_population"} <= _upstream(
        wiring, "dispatch_collection_requests"
    )


def test_the_monitoring_does_not_send_collection_requests():
    """Only the kickoff asks the departments; a daily run never does."""
    assert "dispatch_collection_requests" not in _dag_source(DAG_FILE)


def test_the_dag_registration_does_not_claim_the_message():
    """Registering is not a processing attempt; the parse task claims it."""
    assert "claim=False" in _dag_source(DAG_FILE)


# ---------------------------------------------------------------------------
# The dry run switch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", [DAG_FILE, KICKOFF_FILE])
def test_the_dag_documents_that_a_run_is_not_side_effect_free(path):
    assert "not** side-effect free" in _dag_source(path)


@pytest.mark.parametrize("path", [DAG_FILE, KICKOFF_FILE])
def test_the_dag_documents_the_reporting_month_override(path):
    assert "ACCRUALFLOW_REPORTING_MONTH" in _dag_source(path)


# ---------------------------------------------------------------------------
# The correction request of one department
# ---------------------------------------------------------------------------


def _load_dag_helper(name: str):
    """Compile one module-level helper out of the DAG file.

    The helpers receive every service they use as an argument, so they
    run without Airflow and without a database.
    """
    tree = ast.parse(_dag_source())

    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            namespace: dict = {}
            exec(
                compile(ast.Module(body=[node], type_ignores=[]), str(DAG_FILE), "exec"),
                namespace,
            )
            return namespace[name]

    raise AssertionError(f"{name} is not a module level helper of the DAG")


class _RecordingCursor:
    def __init__(self, existing_attempts: int = 0):
        self.existing_attempts = existing_attempts
        self.inserted: list = []
        self._next = None

    def execute(self, sql, params=None):
        if "SELECT COUNT(*)" in sql:
            self._next = {"count": self.existing_attempts}
        elif "INSERT INTO correction_requests" in sql:
            self.inserted.append(params)
            self._next = {"correction_id": 7}

    def fetchone(self):
        return self._next


def _correction_services(tmp_path, dry_run: bool, send_ok: bool = True):
    from types import SimpleNamespace

    sent: list = []

    def generate_correction_workbook(**kwargs):
        return SimpleNamespace(file_path=str(tmp_path / "c.xlsx"), sha256="h")

    def prepare_correction_draft(**kwargs):
        return SimpleNamespace(
            dry_run=dry_run,
            draft_path=str(tmp_path / "c.json"),
            subject="s",
            body="b",
            recipient=kwargs["recipient"],
            gmail_thread_id=None,
            gmail_message_id=None,
            sent=False,
            error_message=None,
        )

    def send_correction_draft(draft):
        sent.append(draft.recipient)
        draft.sent = send_ok
        draft.gmail_message_id = "gm1" if send_ok else None
        draft.error_message = None if send_ok else "RuntimeError: boom"
        return draft

    services = {
        "CorrectionRow": lambda **kwargs: kwargs,
        "ExceptionRow": lambda **kwargs: kwargs,
        "generate_correction_workbook": generate_correction_workbook,
        "prepare_correction_draft": prepare_correction_draft,
        "send_correction_draft": send_correction_draft,
        "write_dry_run_log": lambda draft: None,
        "check_correction_attempt_limit": lambda attempts: attempts < 3,
    }
    return services, sent


def _unresolved_row():
    return {
        "department_name": "Facilities",
        "cost_center": "2000-200",
        "authorized_email": "sam.lee@example.com",
        "exception_codes": ["INVALID_FORMAT"],
        "validation_status": "INVALID_FORMAT",
        "po_number": "PO1",
        "po_line": 1,
        "po_description": "Pump",
        "previous_pct": None,
        "raw_value": "abc",
        "raw_number_format": "General",
        "source_row": 2,
        "remarks": None,
    }


def _run_correction(tmp_path, dry_run, send_ok=True, attempts=0):
    helper = _load_dag_helper("_correct_department")
    services, sent = _correction_services(tmp_path, dry_run, send_ok)
    cursor = _RecordingCursor(attempts)

    result = helper(
        cursor,
        period={"reporting_month": "2026-11", "legal_entity": "2000"},
        month="2026-11-01",
        entity="2000",
        department_id="2000-200",
        rows=[_unresolved_row()],
        **services,
    )
    return result, sent, cursor


def test_a_dry_run_correction_is_prepared_and_never_sent(tmp_path):
    result, sent, cursor = _run_correction(tmp_path, dry_run=True)

    assert result["status"] == "PREPARED"
    assert sent == []
    assert len(cursor.inserted) == 1


def test_outside_dry_run_the_correction_is_really_sent(tmp_path):
    """The old task only prepared the draft and then crashed."""
    result, sent, cursor = _run_correction(tmp_path, dry_run=False)

    assert result["status"] == "SENT"
    assert sent == ["sam.lee@example.com"]
    assert "SENT" in cursor.inserted[0]


def test_a_rejected_send_is_recorded_as_failed(tmp_path):
    result, sent, cursor = _run_correction(
        tmp_path, dry_run=False, send_ok=False
    )

    assert result["status"] == "FAILED"
    assert result["error_message"] == "RuntimeError: boom"
    assert "FAILED" in cursor.inserted[0]


def test_the_attempt_cap_stops_the_correction(tmp_path):
    result, sent, cursor = _run_correction(tmp_path, dry_run=False, attempts=3)

    assert result is None
    assert sent == []
    assert cursor.inserted == []
