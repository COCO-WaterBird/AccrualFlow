"""
Which reporting month an Airflow run is for.

Both DAGs resolve the month the same way, and the rules live here rather
than in the DAG files so that they can be tested without Airflow.

The order of precedence is:

1. ``ACCRUALFLOW_REPORTING_MONTH``: pins a test run to a throwaway
   period, so that it can never touch the live one by accident.
2. The month the run names in its configuration (``conf``).  A manual
   run from the dashboard always names one.
3. The logical date of the run, read in the business timezone.

A malformed month is always rejected rather than ignored.  A run that
silently fell back to "today" would collect the wrong month and publish
it under the wrong name, and the damage would only surface in the
reconciliation at the very end.
"""

from __future__ import annotations

import os
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo


# The business timezone of the reporting cycle.
BUSINESS_TIMEZONE = ZoneInfo("America/Los_Angeles")

# An explicit override of the reporting month, in ``YYYY-MM``.
REPORTING_MONTH_OVERRIDE_ENV = "ACCRUALFLOW_REPORTING_MONTH"


def validate_month(value: str, source: str = "reporting_month") -> str:
    """Return ``value`` when it is a valid ``YYYY-MM`` month, else raise."""
    if not re.fullmatch(r"\d{4}-\d{2}", value):
        raise ValueError(f"{source} must be in YYYY-MM format, got {value!r}")

    if not 1 <= int(value[5:7]) <= 12:
        raise ValueError(f"{source} has an invalid month: {value!r}")

    return value


def override_month() -> str | None:
    """The month pinned by ``ACCRUALFLOW_REPORTING_MONTH``, if any."""
    override = os.getenv(REPORTING_MONTH_OVERRIDE_ENV, "").strip()

    if not override:
        return None

    return validate_month(override, REPORTING_MONTH_OVERRIDE_ENV)


def conf_month(params) -> str | None:
    """Return the reporting month named by a run configuration, if any.

    Airflow puts the run configuration in two places, and the month is
    read from both.  ``params`` is the merged view of the DAG params and
    the run configuration, so the month sits at its top level.  The raw
    run configuration is under ``conf``.  Reading only one of them would
    silently ignore the month on some Airflow versions.
    """
    if not params:
        return None

    try:
        conf = params.get("conf") or {}
    except AttributeError:
        conf = {}

    if not isinstance(conf, dict):
        conf = {}

    value = conf.get("reporting_month")

    if value is None:
        try:
            value = params.get("reporting_month")
        except AttributeError:
            return None

    if value is None:
        return None

    value = str(value).strip()

    if not value:
        return None

    return validate_month(value)


def logical_date_month(logical_date) -> str:
    """The ``YYYY-MM`` of a logical date, read in the business timezone.

    Airflow hands out logical dates in UTC.  Late on the last day of a
    month in Pacific time it is already the next month in UTC, so the
    date is converted before the month is taken.
    """
    if logical_date is None:
        logical_date = datetime.now(BUSINESS_TIMEZONE)

    if isinstance(logical_date, datetime):
        if logical_date.tzinfo is not None:
            logical_date = logical_date.astimezone(BUSINESS_TIMEZONE)
        logical_date = logical_date.date()

    if not isinstance(logical_date, date):
        raise TypeError(f"Unsupported logical date: {logical_date!r}")

    return logical_date.strftime("%Y-%m")


def _run_conf_sources(context: dict) -> list:
    sources = [context.get("params")]

    dag_run = context.get("dag_run")
    if dag_run is not None:
        raw_conf = getattr(dag_run, "conf", None)
        if raw_conf is None and isinstance(dag_run, dict):
            raw_conf = dag_run.get("conf")
        if raw_conf:
            sources.append({"conf": raw_conf})

    return sources


def named_month(context: dict) -> str | None:
    """The month pinned by the override or named by the run, if any."""
    pinned = override_month()
    if pinned:
        return pinned

    for source in _run_conf_sources(context or {}):
        named = conf_month(source)
        if named:
            return named

    return None


def run_month(context: dict) -> str:
    """The reporting month of an Airflow run.

    The override wins, then the month the run names, then the logical
    date in the business timezone.
    """
    return named_month(context) or logical_date_month(
        (context or {}).get("logical_date")
    )
