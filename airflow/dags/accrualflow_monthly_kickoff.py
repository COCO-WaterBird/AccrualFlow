"""
AccrualFlow monthly kickoff.

Starts the collection cycle of one reporting month:

    resolve_reporting_period
      -> sync_erp_snapshot
      -> freeze_expected_population
      -> dispatch_collection_requests

Design notes
------------
* The DAG is **manually triggered**, once per reporting month, from the
  dashboard or the Airflow UI.  The run names the month in its
  configuration (``{"reporting_month": "YYYY-MM"}``).
* Collecting the replies is a different rhythm - the departments answer
  over days - so it lives in its own scheduled DAG,
  ``accrualflow_daily_monitoring``, which picks up the period frozen
  here.
* Every task is retry safe.  The ERP import and the freeze are
  idempotent for the same content, and the dispatch skips every
  department whose request was already sent, so a retry or a second
  trigger never emails anyone twice.

The outbound email path is guarded by ``ACCRUALFLOW_DRY_RUN``.  While that
switch is on, the requests are only prepared and recorded.

Testing this DAG is **not** side-effect free.  A run writes to the
database, records email requests, publishes workbooks and can send
email.  ``ACCRUALFLOW_REPORTING_MONTH`` overrides the reporting month
so that a test run can be pointed at a throwaway period instead of the
live one.
"""

from datetime import datetime, timedelta

from airflow.decorators import dag, task

# The DAG must be built from the *core* DAG class, not the Task SDK one:
# the Task SDK class lacks ``next_dagrun_info``, so the processor can
# parse it but never save it, and the DAG stays stale forever.  See
# ``accrualflow_daily_monitoring.py`` for the full story.
from airflow.models.dag import DAG as CoreDAG


LEGAL_ENTITY = "2000"


@dag(
    dag_id="accrualflow_monthly_kickoff",
    schedule=None,
    start_date=datetime(2026, 11, 1),
    catchup=False,
    max_active_runs=1,
    tags=["accrualflow", "finance", "kickoff"],
    __DAG_class=CoreDAG,
    default_args={
        "retries": 2,
        "retry_delay": timedelta(minutes=5),
    },
)
def accrualflow_monthly_kickoff():

    # ------------------------------------------------------------------
    @task
    def resolve_reporting_period(**context) -> dict:
        """Resolve the reporting month and the legal entity of the run.

        The month comes from ``ACCRUALFLOW_REPORTING_MONTH`` when it is
        set, otherwise from the run configuration, otherwise from the
        logical date read in the business timezone.
        """
        from backend.app.core.reporting_period import run_month

        reporting_month = run_month(context)

        print(f"REPORTING MONTH: {reporting_month}")

        return {
            "reporting_month": reporting_month,
            "legal_entity": LEGAL_ENTITY,
        }

    # ------------------------------------------------------------------
    @task
    def sync_erp_snapshot(period: dict, **context) -> dict:
        """Pull the ERP master data and refresh the PO snapshot.

        The import is recorded in ``import_batch``, so the dashboard can
        show when the data was last pulled and how many rows it held.
        An identical file that was already imported creates no second
        batch.
        """
        from backend.app.core.xcom_payload import as_dict
        from backend.app.services.cycle_progress_service import (
            stage_recorder,
        )
        from backend.app.services.po_sync_service import (
            sync_purchase_orders,
        )

        period = as_dict(period, "sync_erp_snapshot.period")

        finish = stage_recorder(
            "ERP_IMPORT", period["reporting_month"], context.get("run_id")
        )

        try:
            result = sync_purchase_orders(period["reporting_month"])
        except Exception as exc:  # noqa: BLE001
            print(f"ERP SYNC FAILED: {type(exc).__name__}: {exc}")
            finish(
                status="FAILED",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

        print(f"ERP SYNC: {result}")

        finish(detail={
            "row_count": result.get("row_count"),
            "batch_id": result.get("batch_id"),
            "reused_existing_batch": result.get("reused_existing_batch"),
            "data_hash": result.get("data_hash"),
        })

        return {
            "reporting_month": period["reporting_month"],
            "legal_entity": period["legal_entity"],
            "erp_import": result,
        }

    # ------------------------------------------------------------------
    @task
    def freeze_expected_population(period: dict, **context) -> dict:
        """Freeze the expected PO line population of the month.

        The frozen population is the authority the whole report is
        validated against.  The freeze is idempotent for the same
        content; a different content is refused, because a frozen
        population must never silently change underneath an in-flight
        submission.
        """
        from backend.app.core.xcom_payload import as_dict
        from backend.app.services.cycle_progress_service import (
            stage_recorder,
        )
        from backend.app.services.population_freeze_service import (
            freeze_population,
        )

        period = as_dict(period, "freeze_expected_population.period")

        finish = stage_recorder(
            "FREEZE", period["reporting_month"], context.get("run_id")
        )

        try:
            result = freeze_population(
                period["reporting_month"],
                period["legal_entity"],
            )
        except Exception as exc:  # noqa: BLE001
            print(f"FREEZE FAILED: {type(exc).__name__}: {exc}")
            finish(
                status="FAILED",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

        print(
            f"FROZEN: {result['frozen_line_count']} PO lines | "
            f"excluded departments: {result['excluded_department_count']} | "
            f"filtered lines: {result['filtered_line_count']}"
        )

        finish(detail={
            "frozen_line_count": result["frozen_line_count"],
            "excluded_department_count": result["excluded_department_count"],
            "filtered_line_count": result["filtered_line_count"],
            "closed_in_month_count": result["closed_in_month_count"],
            "authorized_contact_count": result.get("authorized_contact_count"),
        })

        return {
            "reporting_month": period["reporting_month"],
            "legal_entity": period["legal_entity"],
            "population": result,
        }

    # ------------------------------------------------------------------
    @task
    def dispatch_collection_requests(period: dict, **context) -> list:
        """Prepare and, outside DRY_RUN, send each department's request.

        A department whose request was already sent is skipped, so the
        Airflow retry of this task is safe.  A send that Gmail rejected
        fails the task: the retry then sends only to the departments
        that are still missing.
        """
        from backend.app.core.config import DRY_RUN
        from backend.app.core.xcom_payload import as_dict
        from backend.app.services.collection_request_service import (
            dispatch_collection_requests as dispatch,
        )
        from backend.app.services.cycle_progress_service import (
            stage_recorder,
        )

        period = as_dict(period, "dispatch_collection_requests.period")

        finish = stage_recorder(
            "DISPATCH", period["reporting_month"], context.get("run_id")
        )

        try:
            results = dispatch(
                period["reporting_month"],
                period["legal_entity"],
            )
        except Exception as exc:  # noqa: BLE001
            finish(
                status="FAILED",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

        already_sent = [item for item in results if item.get("already_sent")]
        sent = [
            item for item in results
            if item.get("sent") and not item.get("already_sent")
        ]
        failed = [
            item for item in results
            if not item.get("sent") and item.get("error_message")
        ]
        prepared = [
            item for item in results
            if not item.get("sent") and not item.get("error_message")
        ]

        detail = {
            "request_count": len(results),
            "sent_count": len(sent),
            "already_sent_count": len(already_sent),
            "prepared_count": len(prepared),
            "failed_count": len(failed),
            "dry_run": DRY_RUN,
        }

        if failed:
            message = (
                f"{len(failed)} request(s) could not be sent: "
                + ", ".join(str(item.get("department_id")) for item in failed)
            )
            finish(status="FAILED", detail=detail, error_message=message)
            raise RuntimeError(message)

        finish(detail=detail)

        return results

    # ------------------------------------------------------------------
    period = resolve_reporting_period()

    # The ERP snapshot and the frozen population come first.  Every later
    # step is validated against the frozen population, so it has to exist
    # before the departments are asked to report.
    erp = sync_erp_snapshot(period)

    frozen = freeze_expected_population(erp)

    dispatch_collection_requests(frozen)


accrualflow_monthly_kickoff()
