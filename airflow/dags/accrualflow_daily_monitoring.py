"""
AccrualFlow daily monitoring.

Collects and validates the replies of the open reporting period, every
day at 09:00 Pacific:

    resolve_monitored_period
      -> discover_replies
      -> register_and_deduplicate
      -> archive_raw_emails_and_attachments
      -> parse_validate_and_persist
      -> generate_correction_workbooks_and_drafts
      -> send_correction_reminders
      -> export_master_excel
      -> update_department_status
      -> mark_data_ready

Design notes
------------
* The cycle has two rhythms.  ``accrualflow_monthly_kickoff`` runs once
  per month: ERP snapshot, population freeze, collection requests.  The
  departments then answer over several days, and this DAG picks the
  replies up on a schedule, so nobody has to remember to re-run anything.
* The month is the live frozen period (the newest frozen period that is
  neither a dry run nor in a future year).  When there is none, the run
  is skipped, not failed.  A manual run may name a month in its
  configuration, and ``ACCRUALFLOW_REPORTING_MONTH`` pins a test run.
* Every task is retry safe.  A Gmail message is only finished once it
  reached a final processing status, so a message interrupted by an
  error is picked up again by the next run instead of being lost, and a
  finished one is never processed twice.
* A correction request answers a submission: a department gets one only
  when its current submission is newer than its last correction request.
  A daily run therefore never re-sends the same correction.
* An unanswered correction is reminded every business day, at most three
  times (owner decision D-4).  The reminders stop as soon as the
  department sends a new submission.
* A single corrupt workbook never blocks the other messages: each message
  is processed inside its own try/except and the failures are collected.
* Only identifiers and paths travel through XCom, never binary payloads.

The outbound email path is guarded by ``ACCRUALFLOW_DRY_RUN``.  While that
switch is on, correction requests are only prepared.

Testing this DAG is **not** side-effect free.  A run writes to the
database, publishes workbooks and can send email.
``ACCRUALFLOW_REPORTING_MONTH`` overrides the reporting month so that a
test run can be pointed at a throwaway period instead of the live one.
"""

from datetime import datetime, timedelta

import pendulum
from airflow.decorators import dag, task
from airflow.exceptions import AirflowSkipException

# The DAG must be built from the *core* DAG class, not the Task SDK
# one.
#
# The Task SDK exposes ``airflow.sdk.definitions.dag.DAG``, which does
# not carry ``next_dagrun_info``.  The core serializer needs that
# attribute when it writes a parsed DAG back to the database.  A DAG
# built from the SDK class therefore parses without error but can never
# be saved: the processor reads the DagBag, fails on the write, marks
# the DAG stale and parses it again, forever.  The DAG stays stale, the
# Airflow API refuses to trigger it, and every run stays queued.
#
# Passing ``__DAG_class`` makes the decorator build the core DAG, which
# the serializer can write.
from airflow.models.dag import DAG as CoreDAG


LEGAL_ENTITY = "2000"

# The schedule is read in the business timezone, so 09:00 stays 09:00
# Pacific across daylight saving time.
BUSINESS_TZ = pendulum.timezone("America/Los_Angeles")


@dag(
    dag_id="accrualflow_daily_monitoring",
    schedule="0 9 * * *",
    start_date=datetime(2026, 11, 1, tzinfo=BUSINESS_TZ),
    catchup=False,
    max_active_runs=1,
    tags=["accrualflow", "finance", "monitoring"],
    # The core DAG class, so that the processor can save the parsed
    # DAG.  See the import at the top of this file.
    __DAG_class=CoreDAG,
    default_args={
        "retries": 2,
        "retry_delay": timedelta(minutes=5),
    },
)
def accrualflow_daily_monitoring():

    # ------------------------------------------------------------------
    @task
    def resolve_monitored_period(**context) -> dict:
        """Resolve the reporting month this run monitors.

        The override or a month named by the run wins.  Otherwise the
        live frozen period is monitored.  Without one, there is nothing
        to collect yet and the run is skipped.
        """
        from backend.app.core.reporting_period import named_month

        reporting_month = named_month(context)

        if reporting_month is None:
            from backend.app.services.dashboard_service import live_month

            reporting_month = live_month()

        if reporting_month is None:
            raise AirflowSkipException(
                "No live reporting period is frozen yet. Start the month "
                "with accrualflow_monthly_kickoff first."
            )

        print(f"REPORTING MONTH: {reporting_month}")

        return {
            "reporting_month": reporting_month,
            "legal_entity": LEGAL_ENTITY,
        }

    # ------------------------------------------------------------------
    @task
    def discover_replies(period: dict, **context) -> list:
        """Discover the inbound replies of the reporting month.

        The reply is correlated to the stored original request thread
        ids.  Without them (a dry run sends nothing, so it has none) the
        search falls back to the subject, restricted to the month label.
        """
        from backend.app.core.xcom_payload import as_dict
        from backend.app.services.cycle_progress_service import (
            stage_recorder,
        )
        from backend.app.services.gmail_auth_service import (
            GmailAuthorizationError,
            get_gmail_service,
        )
        from backend.app.services.gmail_reply_service import (
            discover_replies as discover,
        )
        from backend.app.services.submission_persistence_service import connect

        period = as_dict(period, "discover_replies.period")

        finish = stage_recorder(
            "DISCOVER", period["reporting_month"], context.get("run_id")
        )

        request_ids: set = set()
        request_threads: set = set()

        try:
            # A failure here must fail the task.  Swallowing it would
            # silently widen the search from the request threads to a
            # subject search.
            with connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT gmail_message_id, gmail_thread_id
                        FROM email_requests
                        WHERE reporting_month = %s
                          AND gmail_message_id IS NOT NULL
                        """,
                        (f"{period['reporting_month']}-01",),
                    )
                    for row in cur.fetchall():
                        request_ids.add(row["gmail_message_id"])
                        if row["gmail_thread_id"]:
                            request_threads.add(row["gmail_thread_id"])

            service = get_gmail_service()

            replies = discover(
                service,
                days=30,
                request_thread_ids=request_threads or None,
                request_message_ids=request_ids or None,
                reporting_month=period["reporting_month"],
            )
        except GmailAuthorizationError as exc:
            # A revoked refresh token cannot be repaired by the pipeline.
            # Retrying will not help, so the remedy goes into the log
            # instead of an opaque invalid_grant.
            print(f"GMAIL UNAUTHORIZED: {exc}")
            print(f"REMEDY: {exc.remediation}")
            finish(
                status="FAILED",
                error_message=f"Gmail authorization failed: {exc}",
            )
            raise
        except Exception as exc:  # noqa: BLE001
            finish(
                status="FAILED",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

        print(
            f"Reporting month: {period['reporting_month']} | "
            f"Discovered replies: {len(replies)}"
        )

        finish(detail={
            "reply_count": len(replies),
            "request_count": len(request_ids),
        })

        # Only identifiers travel through XCom.
        return [reply.message_id for reply in replies]

    # ------------------------------------------------------------------
    @task
    def register_and_deduplicate(
        period: dict, message_ids: list
    ) -> list:
        """Register every message and drop the ones already finished.

        A message that was registered by an earlier run but never reached
        a final status is kept, so it is processed again.
        """
        from backend.app.core.xcom_payload import as_dict, as_list
        from backend.app.services.submission_persistence_service import (
            register_gmail_message,
        )

        period = as_dict(period, "register_and_deduplicate.period")
        message_ids = as_list(
            message_ids,
            "register_and_deduplicate.message_ids",
        )

        registered = []

        for message_id in message_ids:
            # claim=False: registering is not a processing attempt.  The
            # parse task claims the message when it processes it.
            should_process, _ = register_gmail_message(
                gmail_message_id=message_id,
                reporting_month=period["reporting_month"],
                claim=False,
            )

            if should_process:
                registered.append(message_id)
            else:
                print(f"SKIP finished message: {message_id}")

        print(f"Registered messages: {len(registered)}")

        return registered

    # ------------------------------------------------------------------
    @task
    def archive_raw_emails_and_attachments(
        period: dict, message_ids: list
    ) -> dict:
        """Archive the original raw bytes and the attachments of each message.

        The archiving happens before any validation so that even an
        invalid submission keeps its original evidence.  The failures are
        returned with the archived ids: a message that could not be
        archived keeps the period from being marked ready.
        """
        from backend.app.core.xcom_payload import as_dict, as_list
        from backend.app.services.email_archive_service import archive_message
        from backend.app.services.gmail_auth_service import get_gmail_service
        from backend.app.services.gmail_reply_service import (
            fetch_message,
            fetch_raw_bytes,
        )
        from backend.app.services.submission_persistence_service import (
            persist_email_archive,
            persist_email_attachments,
        )

        period = as_dict(period, "archive_raw_emails_and_attachments.period")
        message_ids = as_list(
            message_ids,
            "archive_raw_emails_and_attachments.message_ids",
        )

        service = get_gmail_service()

        archived: list = []
        failures: list = []

        for message_id in message_ids:
            try:
                raw_bytes = fetch_raw_bytes(service, message_id)
                message = fetch_message(service, message_id)

                result = archive_message(
                    raw_bytes=raw_bytes,
                    message=message,
                    gmail_message_id=message_id,
                    reporting_month=period["reporting_month"],
                )

                archive_id = persist_email_archive(
                    gmail_message_id=message_id,
                    reporting_month=period["reporting_month"],
                    eml_path=result.eml_path,
                    eml_sha256=result.eml_sha256,
                    eml_size_bytes=result.eml_size_bytes,
                    gmail_thread_id=result.gmail_thread_id,
                    subject=result.subject,
                    sender_address=result.from_address,
                    recipient_address=result.to_address,
                    message_date=result.date_header,
                )

                persist_email_attachments(
                    archive_id=archive_id,
                    gmail_message_id=message_id,
                    attachments=[
                        {
                            "original_filename": a.original_filename,
                            "stored_filename": a.stored_filename,
                            "stored_path": a.stored_path,
                            "sha256": a.sha256,
                            "size_bytes": a.size_bytes,
                            "content_type": a.content_type,
                            "status": "ARCHIVED" if a.stored_path else "REJECTED",
                        }
                        for a in result.attachments
                    ],
                )

                archived.append(message_id)

            except Exception as exc:  # noqa: BLE001 - one bad message
                # A single failure must never block the other messages.
                # The message stays unfinished, so the next run retries it.
                failures.append({"message_id": message_id, "error": str(exc)})
                print(f"ARCHIVE FAILED {message_id}: {type(exc).__name__}")

        print(f"Archived: {len(archived)} | Failed: {len(failures)}")

        return {"archived": archived, "failed": failures}

    # ------------------------------------------------------------------
    @task
    def parse_validate_and_persist(
        period: dict, archive: dict, **context
    ) -> dict:
        """Parse, validate, compare and persist every archived message."""
        from backend.app.core.xcom_payload import as_dict
        from backend.app.services.completion_pipeline_service import (
            process_inbound_message,
        )
        from backend.app.services.cycle_progress_service import (
            stage_recorder,
        )
        from backend.app.services.gmail_auth_service import get_gmail_service
        from backend.app.services.gmail_reply_service import (
            fetch_message,
            fetch_raw_bytes,
        )

        period = as_dict(period, "parse_validate_and_persist.period")
        archive = as_dict(archive, "parse_validate_and_persist.archive")
        message_ids = archive.get("archived") or []

        finish = stage_recorder(
            "PARSE", period["reporting_month"], context.get("run_id")
        )

        service = get_gmail_service()

        processed = []
        failed = []

        for message_id in message_ids:
            try:
                raw_bytes = fetch_raw_bytes(service, message_id)
                message = fetch_message(service, message_id)

                result = process_inbound_message(
                    gmail_message_id=message_id,
                    reporting_month=period["reporting_month"],
                    raw_bytes=raw_bytes,
                    message=message,
                    subject=None,
                    legal_entity=period["legal_entity"],
                    service=service,
                )

                processed.append(result.to_dict())

            except Exception as exc:  # noqa: BLE001 - one bad message
                failed.append({"message_id": message_id, "error": str(exc)})
                print(f"PROCESS FAILED {message_id}: {type(exc).__name__}")

        print(f"Processed: {len(processed)} | Failed: {len(failed)}")

        finish(
            status="FAILED" if failed else "SUCCESS",
            detail={
                "processed_count": len(processed),
                "failed_count": len(failed),
            },
            error_message=(
                f"{len(failed)} message(s) could not be processed."
                if failed
                else None
            ),
        )

        return {"processed": processed, "failed": failed}

    # ------------------------------------------------------------------
    @task
    def generate_correction_workbooks_and_drafts(
        period: dict, outcome: dict, **context
    ) -> list:
        """Build the correction workbooks and drafts, and send them.

        A department gets a correction request only when its current
        submission is newer than its last correction request that did
        not fail.  The daily run therefore answers each submission once,
        and a send that failed is tried again by the next run, within the
        attempt cap.

        While ``ACCRUALFLOW_DRY_RUN`` is enabled nothing is sent and the
        request is recorded as ``PREPARED``.
        """
        from backend.app.core.xcom_payload import as_dict
        from backend.app.services.correction_email_service import (
            check_correction_attempt_limit,
            prepare_correction_draft,
            send_correction_draft,
            write_dry_run_log,
        )
        from backend.app.services.correction_workbook_service import (
            CorrectionRow,
            ExceptionRow,
            generate_correction_workbook,
        )
        from backend.app.services.cycle_progress_service import (
            stage_recorder,
        )
        from backend.app.services.submission_persistence_service import connect

        period = as_dict(
            period,
            "generate_correction_workbooks_and_drafts.period",
        )
        # The outcome is only a dependency: the corrections are derived
        # from the database, which also covers an earlier run's leftovers.
        as_dict(outcome, "generate_correction_workbooks_and_drafts.outcome")

        finish = stage_recorder(
            "CORRECTION", period["reporting_month"], context.get("run_id")
        )

        month = f"{period['reporting_month']}-01"

        corrections: list = []
        failures: list = []

        try:
            with connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT
                            sl.reporting_month,
                            sl.legal_entity,
                            sl.department_id,
                            sl.po_number,
                            sl.po_line,
                            sl.previous_pct,
                            sl.raw_value,
                            sl.raw_number_format,
                            sl.source_row,
                            sl.validation_status,
                            sl.reason_status,
                            sl.exception_codes,
                            sl.remarks,
                            e.department_name,
                            e.cost_center,
                            e.po_description,
                            COALESCE(e.authorized_email, s.authorized_email)
                                AS authorized_email
                        FROM submission_lines sl
                        LEFT JOIN expected_po_lines e
                          ON e.reporting_month = sl.reporting_month
                         AND e.legal_entity   = sl.legal_entity
                         AND e.po_number      = sl.po_number
                         AND e.po_line        = sl.po_line
                        LEFT JOIN department_submissions ds
                          ON ds.submission_id = sl.submission_id
                        LEFT JOIN LATERAL (
                            SELECT c.authorized_email
                            FROM department_contacts c
                            WHERE c.legal_entity = sl.legal_entity
                              AND c.cost_center = ds.cost_center
                              AND c.active = TRUE
                            ORDER BY c.contact_id
                            LIMIT 1
                        ) s ON TRUE
                        WHERE sl.reporting_month = %s
                          AND sl.is_current_version
                          AND sl.accepted_current_pct IS NULL
                          -- Only a submission that no correction request
                          -- has answered yet.
                          AND NOT EXISTS (
                              SELECT 1
                              FROM correction_requests cr
                              WHERE cr.reporting_month = sl.reporting_month
                                AND cr.legal_entity = sl.legal_entity
                                AND cr.department_id = sl.department_id
                                AND cr.status <> 'FAILED'
                                AND cr.prepared_at >= ds.created_at
                          )
                        ORDER BY
                            sl.legal_entity, sl.department_id,
                            sl.po_number, sl.po_line
                        """,
                        (month,),
                    )
                    unresolved = list(cur.fetchall())

                    # Group by department.
                    grouped: dict = {}
                    for row in unresolved:
                        key = (row["legal_entity"], row["department_id"])
                        grouped.setdefault(key, []).append(row)

                    for (entity, department_id), rows in grouped.items():
                        try:
                            # A savepoint per department: one department's
                            # failure must not undo the others.
                            with conn.transaction():
                                correction = _correct_department(
                                    cur,
                                    period=period,
                                    month=month,
                                    entity=entity,
                                    department_id=department_id,
                                    rows=rows,
                                    CorrectionRow=CorrectionRow,
                                    ExceptionRow=ExceptionRow,
                                    generate_correction_workbook=(
                                        generate_correction_workbook
                                    ),
                                    prepare_correction_draft=(
                                        prepare_correction_draft
                                    ),
                                    send_correction_draft=send_correction_draft,
                                    write_dry_run_log=write_dry_run_log,
                                    check_correction_attempt_limit=(
                                        check_correction_attempt_limit
                                    ),
                                )
                        except Exception as exc:  # noqa: BLE001
                            failures.append({
                                "department_id": department_id,
                                "error": f"{type(exc).__name__}: {exc}",
                            })
                            print(
                                f"CORRECTION FAILED {department_id}: "
                                f"{type(exc).__name__}: {exc}"
                            )
                            continue

                        if correction is None:
                            continue

                        corrections.append(correction)

                        if correction["status"] == "FAILED":
                            failures.append({
                                "department_id": department_id,
                                "error": correction["error_message"],
                            })
        except Exception as exc:  # noqa: BLE001
            finish(
                status="FAILED",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

        detail = {
            "correction_count": len(corrections),
            "prepared_count": sum(
                1 for item in corrections if item["status"] == "PREPARED"
            ),
            "sent_count": sum(
                1 for item in corrections if item["status"] == "SENT"
            ),
            "failed_count": len(failures),
        }

        if failures:
            finish(
                status="FAILED",
                detail=detail,
                error_message="; ".join(
                    f"{item['department_id']}: {item['error']}"
                    for item in failures
                ),
            )
        else:
            finish(detail=detail)

        # The failures are recorded, not raised: a retry would not fix a
        # missing recipient, and the next daily run retries a failed send.
        return corrections

    # ------------------------------------------------------------------
    @task
    def send_correction_reminders(
        period: dict, corrections: list, **context
    ) -> list:
        """Remind the departments that have not answered a correction.

        Every business day, at most three reminders per correction (D-4).
        A failed send is recorded and retried by the next run; it does not
        fail the task, because a retry minutes later would not fix it.
        """
        from backend.app.core.xcom_payload import as_dict, as_list
        from backend.app.services.correction_reminder_service import (
            send_due_reminders,
        )
        from backend.app.services.cycle_progress_service import (
            stage_recorder,
        )

        period = as_dict(period, "send_correction_reminders.period")
        # Only a dependency: today's new corrections are not reminded today.
        as_list(corrections, "send_correction_reminders.corrections")

        finish = stage_recorder(
            "REMINDER", period["reporting_month"], context.get("run_id")
        )

        try:
            reminders = send_due_reminders(
                period["reporting_month"],
                period["legal_entity"],
            )
        except Exception as exc:  # noqa: BLE001
            finish(
                status="FAILED",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

        failed = [item for item in reminders if item["status"] == "FAILED"]

        detail = {
            "reminder_count": len(reminders),
            "sent_count": sum(
                1 for item in reminders if item["status"] == "SENT"
            ),
            "prepared_count": sum(
                1 for item in reminders if item["status"] == "PREPARED"
            ),
            "failed_count": len(failed),
        }

        if failed:
            finish(
                status="FAILED",
                detail=detail,
                error_message="; ".join(
                    f"{item['department_id']}: {item['error_message']}"
                    for item in failed
                ),
            )
        else:
            finish(detail=detail)

        return reminders

    # ------------------------------------------------------------------
    @task
    def export_master_excel(
        period: dict, outcome: dict, reminders: list, **context
    ) -> dict:
        """Publish the consolidated Master Excel workbook.

        The task depends on the collection outcome on purpose.  Without
        that dependency the export would still run when the reply
        discovery failed, and it would publish a workbook that covers
        every expected line while containing no submitted data at all.
        """
        from backend.app.core.xcom_payload import as_dict
        from backend.app.services.cycle_progress_service import (
            stage_recorder,
        )
        from backend.app.services.master_excel_service import (
            export_master_excel,
            record_failed_export,
        )

        period = as_dict(period, "export_master_excel.period")
        as_dict(outcome, "export_master_excel.outcome")

        finish = stage_recorder(
            "MASTER_EXCEL", period["reporting_month"], context.get("run_id")
        )

        try:
            result = export_master_excel(
                period["reporting_month"],
                period["legal_entity"],
            )
        except Exception as exc:  # noqa: BLE001
            record_failed_export(
                period["reporting_month"],
                f"{type(exc).__name__}: {exc}",
                period["legal_entity"],
            )
            finish(
                status="FAILED",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

        print(
            f"MASTER EXPORT: {result.file_name} | "
            f"expected={result.expected_line_count} | "
            f"accepted={result.accepted_line_count} | "
            f"exceptions={result.exception_count} | "
            f"excluded_departments={result.excluded_department_count}"
        )

        finish(detail={
            "file_name": result.file_name,
            "expected_line_count": result.expected_line_count,
            "accepted_line_count": result.accepted_line_count,
            "exception_count": result.exception_count,
        })

        return result.to_dict()

    # ------------------------------------------------------------------
    @task
    def update_department_status(
        period: dict, export: dict, **context
    ) -> list:
        """Recompute and persist the status of every department.

        It runs after the export, because a department can only be
        COMPLETED once the Master Excel of the month was published.
        """
        from backend.app.core.xcom_payload import as_dict
        from backend.app.services.cycle_progress_service import (
            stage_recorder,
        )
        from backend.app.services.department_status_service import (
            evaluate_department,
            record_status,
        )
        from backend.app.services.submission_persistence_service import (
            build_accepted_dataset,
            connect,
        )

        period = as_dict(period, "update_department_status.period")
        as_dict(export, "update_department_status.export")

        finish = stage_recorder(
            "STATUS", period["reporting_month"], context.get("run_id")
        )

        month = f"{period['reporting_month']}-01"

        try:
            statuses = _evaluate_departments(
                period,
                month,
                connect=connect,
                build_accepted_dataset=build_accepted_dataset,
                evaluate_department=evaluate_department,
                record_status=record_status,
            )
        except Exception as exc:  # noqa: BLE001
            finish(
                status="FAILED",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

        counts: dict = {}
        for item in statuses:
            counts[item["status"]] = counts.get(item["status"], 0) + 1

        finish(detail={
            "department_count": len(statuses),
            "status_counts": counts,
        })

        return statuses

    # ------------------------------------------------------------------
    @task
    def mark_data_ready(
        period: dict,
        export: dict,
        outcome: dict,
        archive: dict,
        statuses: list,
        **context,
    ) -> dict:
        """Confirm that the reporting views are consistent with the export.

        The Power BI Service refresh itself is deliberately NOT triggered
        from here: it needs its own credentials and permissions.

        The reconciliation also has to prove that the collection actually
        ran: a message that could not be archived or processed keeps the
        period from being ready, because its department's data is missing.
        """
        from backend.app.core.xcom_payload import as_dict
        from backend.app.services.cycle_progress_service import (
            stage_recorder,
        )
        from backend.app.services.submission_persistence_service import connect

        period = as_dict(period, "mark_data_ready.period")
        export = as_dict(export, "mark_data_ready.export")
        outcome = as_dict(outcome, "mark_data_ready.outcome")
        archive = as_dict(archive, "mark_data_ready.archive")

        finish = stage_recorder(
            "DATA_READY", period["reporting_month"], context.get("run_id")
        )

        month = f"{period['reporting_month']}-01"

        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        (SELECT COUNT(*)
                         FROM expected_po_lines
                         WHERE reporting_month = %s) AS expected_rows,
                        -- Only lines of the frozen population count, as in
                        -- the Master Excel: a line outside it is never an
                        -- accepted line of this report.
                        (SELECT COUNT(*)
                         FROM submission_lines sl
                         JOIN expected_po_lines e
                           ON e.reporting_month = sl.reporting_month
                          AND e.legal_entity   = sl.legal_entity
                          AND e.po_number      = sl.po_number
                          AND e.po_line        = sl.po_line
                         WHERE sl.reporting_month = %s
                           AND sl.is_current_version
                           AND sl.accepted_current_pct IS NOT NULL)
                            AS accepted_rows
                    """,
                    (month, month),
                )
                counts = cur.fetchone()

        failed = (outcome.get("failed") or []) + (archive.get("failed") or [])
        processed = outcome.get("processed") or []

        # The counts have to agree ...
        reconciled = (
            counts["expected_rows"] == export["expected_line_count"]
        )

        # ... and every message has to have been archived and processed.
        collection_complete = not failed

        data_ready = reconciled and collection_complete

        if not reconciled:
            print(
                "RECONCILE FAILED: the export does not cover the whole "
                "expected population."
            )

        if not collection_complete:
            print(
                f"NOT READY: {len(failed)} message(s) could not be "
                f"archived or processed. The period is not ready for "
                f"reporting."
            )

        print(
            f"RECONCILE: expected={counts['expected_rows']} | "
            f"accepted={counts['accepted_rows']} | "
            f"export={export['expected_line_count']} | "
            f"reconciled={reconciled} | "
            f"collection_complete={collection_complete} | "
            f"data_ready={data_ready}"
        )

        finish(
            status="SUCCESS" if data_ready else "FAILED",
            detail={
                "expected_rows": counts["expected_rows"],
                "accepted_rows": counts["accepted_rows"],
                "reconciled": reconciled,
                "collection_complete": collection_complete,
                "data_ready": data_ready,
                "master_file": export["file_name"],
            },
            error_message=(
                None if data_ready
                else "The period did not reconcile; it is not ready."
            ),
        )

        return {
            "reporting_month": period["reporting_month"],
            "expected_rows": counts["expected_rows"],
            "accepted_rows": counts["accepted_rows"],
            "export_rows": export["expected_line_count"],
            "reconciled": reconciled,
            "collection_complete": collection_complete,
            "data_ready": data_ready,
            "processed_count": len(processed),
            "failed_count": len(failed),
            "department_count": len(statuses or []),
            "master_file": export["file_name"],
            "powerbi_refresh": "NOT_TRIGGERED",
        }

    # ------------------------------------------------------------------
    period = resolve_monitored_period()

    discovered = discover_replies(period)

    registered = register_and_deduplicate(period, discovered)

    archive = archive_raw_emails_and_attachments(period, registered)

    outcome = parse_validate_and_persist(period, archive)

    corrections = generate_correction_workbooks_and_drafts(period, outcome)

    reminders = send_correction_reminders(period, corrections)

    export = export_master_excel(period, outcome, reminders)

    # The status needs the published export: a department is only
    # COMPLETED once the Master Excel of the month exists.
    statuses = update_department_status(period, export)

    mark_data_ready(period, export, outcome, archive, statuses)


# ---------------------------------------------------------------------------
# Helpers.  They run inside the tasks above; the services they need are
# passed in, so that the DAG file stays importable without the backend.
# ---------------------------------------------------------------------------


def _correct_department(
    cur,
    *,
    period: dict,
    month: str,
    entity: str,
    department_id: str,
    rows: list,
    CorrectionRow,
    ExceptionRow,
    generate_correction_workbook,
    prepare_correction_draft,
    send_correction_draft,
    write_dry_run_log,
    check_correction_attempt_limit,
) -> dict | None:
    """Prepare, record and (outside DRY_RUN) send one correction request.

    Returns the recorded correction, or None when the department needs
    none or reached the attempt cap.
    """
    department_name = rows[0]["department_name"]
    cost_center = rows[0]["cost_center"]
    recipient = rows[0]["authorized_email"]

    detail_rows: list = []
    exception_rows: list = []

    for row in rows:
        codes = list(row["exception_codes"] or [])

        # A line that is not part of the expected population can never
        # be corrected inline.  It always goes to the exception sheet,
        # even when it carries other codes as well.
        is_unknown = (
            row["validation_status"] == "UNKNOWN_PO_LINE"
            or "UNKNOWN_PO_LINE" in codes
        )

        editable = [
            code
            for code in codes
            if code
            not in (
                "UNKNOWN_PO_LINE",
                "DUPLICATE_PO_LINE",
                "DEPARTMENT_MISMATCH",
                "PERIOD_MISMATCH",
            )
        ]

        if editable and not is_unknown:
            detail_rows.append(
                CorrectionRow(
                    po_number=row["po_number"],
                    po_line=row["po_line"],
                    po_description=row["po_description"],
                    cost_center=cost_center,
                    previous_pct=(
                        float(row["previous_pct"])
                        if row["previous_pct"] is not None
                        else None
                    ),
                    submitted_raw_value=row["raw_value"],
                    submitted_number_format=row["raw_number_format"],
                    source_row=row["source_row"],
                    issue_codes=codes,
                    issue_detail="; ".join(codes),
                    remarks=row["remarks"],
                )
            )
        else:
            exception_rows.append(
                ExceptionRow(
                    po_number=row["po_number"],
                    po_line=row["po_line"],
                    po_description=row["po_description"],
                    cost_center=cost_center,
                    issue_codes=codes,
                    issue_detail="; ".join(codes),
                    submitted_raw_value=row["raw_value"],
                    submitted_number_format=row["raw_number_format"],
                    source_row=row["source_row"],
                )
            )

    if not detail_rows and not exception_rows:
        return None

    # The retry cap prevents an endless correction loop.
    cur.execute(
        """
        SELECT COUNT(*)
        FROM correction_requests
        WHERE reporting_month = %s
          AND legal_entity = %s
          AND department_id = %s
        """,
        (month, entity, department_id),
    )
    attempts = cur.fetchone()["count"]

    if not check_correction_attempt_limit(attempts):
        print(
            f"SKIP {department_id}: correction attempt cap reached "
            f"({attempts})."
        )
        return None

    attempt = attempts + 1

    workbook = generate_correction_workbook(
        reporting_month=period["reporting_month"],
        department_id=department_id,
        department_name=department_name,
        cost_center=cost_center,
        rows=detail_rows,
        exception_rows=exception_rows,
        attempt=attempt,
    )

    draft = prepare_correction_draft(
        reporting_month=period["reporting_month"],
        department_id=department_id,
        department_name=department_name,
        cost_center=cost_center,
        recipient=recipient,
        workbook_path=workbook.file_path,
        workbook_sha256=workbook.sha256,
        unresolved_count=len(detail_rows),
        exception_count=len(exception_rows),
        attempt=attempt,
    )

    if draft.dry_run:
        write_dry_run_log(draft)
        status = "PREPARED"
    else:
        draft = send_correction_draft(draft)
        status = "SENT" if draft.sent else "FAILED"

    cur.execute(
        """
        INSERT INTO correction_requests (
            reporting_month, legal_entity,
            department_id, department_name, cost_center,
            attempt, issue_count, unresolved_line_count,
            workbook_path, workbook_sha256,
            draft_path, draft_subject, draft_body,
            recipient, gmail_thread_id, gmail_message_id,
            status, sent_at, error_message
        )
        VALUES (
            %s, %s, %s, %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s, %s, %s, %s,
            %s, CASE WHEN %s = 'SENT' THEN NOW() END, %s
        )
        RETURNING correction_id
        """,
        (
            month,
            entity,
            department_id,
            department_name,
            cost_center,
            attempt,
            len(detail_rows) + len(exception_rows),
            len(detail_rows),
            workbook.file_path,
            workbook.sha256,
            draft.draft_path,
            draft.subject,
            draft.body,
            draft.recipient,
            draft.gmail_thread_id,
            draft.gmail_message_id,
            status,
            status,
            draft.error_message,
        ),
    )
    correction_id = cur.fetchone()["correction_id"]

    print(
        f"CORRECTION {department_id}: {len(detail_rows)} line(s), "
        f"{len(exception_rows)} exception(s), status={status}"
    )

    return {
        "correction_id": correction_id,
        "department_id": department_id,
        "workbook_path": workbook.file_path,
        "draft_path": draft.draft_path,
        "dry_run": draft.dry_run,
        "status": status,
        "error_message": draft.error_message,
        "line_count": len(detail_rows),
        "exception_count": len(exception_rows),
    }


def _evaluate_departments(
    period: dict,
    month: str,
    *,
    connect,
    build_accepted_dataset,
    evaluate_department,
    record_status,
) -> list:
    """Evaluate and record the status of every expected department."""
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT
                    legal_entity, department_id, department_name
                FROM expected_po_lines
                WHERE reporting_month = %s
                ORDER BY legal_entity, department_id
                """,
                (month,),
            )
            departments = list(cur.fetchall())

            # The latest correction request of each department, from the
            # database rather than from this run: a daily run that sends
            # no new correction must not forget yesterday's.
            cur.execute(
                """
                SELECT DISTINCT ON (legal_entity, department_id)
                    legal_entity, department_id, status
                FROM correction_requests
                WHERE reporting_month = %s
                ORDER BY legal_entity, department_id, attempt DESC
                """,
                (month,),
            )
            correction_status = {
                (row["legal_entity"], row["department_id"]): row["status"]
                for row in cur.fetchall()
            }

            cur.execute(
                """
                SELECT COUNT(*)
                FROM master_export_runs
                WHERE reporting_month = %s
                  AND status = 'SUCCESS'
                """,
                (month,),
            )
            export_count = cur.fetchone()["count"]

    rows = build_accepted_dataset(
        period["reporting_month"], period["legal_entity"]
    )

    by_department: dict = {}
    for row in rows:
        key = (row["legal_entity"], row["department_id"])
        by_department.setdefault(key, []).append(row)

    statuses = []

    for department in departments:
        key = (department["legal_entity"], department["department_id"])

        with connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT exception_code, po_number, po_line
                    FROM validation_issues
                    WHERE reporting_month = %s
                      AND legal_entity = %s
                      AND department_id = %s
                      AND status = 'OPEN'
                    """,
                    (month, key[0], key[1]),
                )
                open_issues = list(cur.fetchall())

                cur.execute(
                    """
                    SELECT COUNT(*)
                    FROM email_archives ea
                    JOIN department_submissions ds
                      ON ds.archive_id = ea.archive_id
                    WHERE ea.reporting_month = %s
                      AND ds.legal_entity = %s
                      AND ds.department_id = %s
                    """,
                    (month, key[0], key[1]),
                )
                evidence_count = cur.fetchone()["count"]

        evaluation = evaluate_department(
            reporting_month=period["reporting_month"],
            legal_entity=key[0],
            department_id=key[1],
            accepted_rows=by_department.get(key, []),
            open_issues=open_issues,
            latest_correction_status=correction_status.get(key),
            has_evidence=evidence_count > 0,
            master_export_succeeded=export_count > 0,
        )

        record_status(evaluation)

        statuses.append(evaluation.to_dict())

        print(
            f"{key[1]}: {evaluation.status} "
            f"({evaluation.accepted_line_count}/"
            f"{evaluation.expected_line_count} accepted)"
        )

    return statuses


accrualflow_daily_monitoring()
