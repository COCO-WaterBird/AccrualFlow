# AccrualFlow

**CapEx completion submission automation** — deterministic, evidence-first collection of the monthly CapEx completion rates from every reporting department.

> **No guessing.** Every percentage is interpreted from the submitted cell value, its Excel number format and its column-wide context. Nothing is inferred, repaired or silently accepted.

AccrualFlow freezes the expected PO line population for a reporting month, sends each department its own pre-formatted completion workbook, discovers the replies, archives the raw evidence, validates every line against the frozen population and the previous finalized baseline, and publishes a consolidated Master Excel plus read-only reporting views.

---

## Table of contents

- [What it does](#what-it-does)
- [The percentage contract](#the-percentage-contract)
- [The frozen population](#the-frozen-population)
- [The monthly cycle](#the-monthly-cycle)
- [Architecture](#architecture)
- [Setup](#setup)
- [Running it](#running-it)
- [Configuration](#configuration)
- [Reporting](#reporting)
- [Testing](#testing)
- [Operational notes](#operational-notes)
- [Further documentation](#further-documentation)

---

## What it does

The monthly CapEx completion cycle, end to end:

1. **Freeze** the expected PO line population per reporting month — built once from the ERP master data, then immutable.
2. **Dispatch** one completion request per department, with the workbook pre-formatted as `0.00%` so the percentage is unambiguous at the source.
3. **Discover** the inbound replies, correlated by the outbound thread id.
4. **Archive** the original raw `.eml` and the attached workbook — *before* validation, so even a failed submission keeps its evidence.
5. **Parse** the workbook losslessly: raw value, number format, data type, sheet and row are all preserved.
6. **Validate** every line against the frozen population and the previous finalized baseline.
7. **Persist** the submission as an immutable version.
8. **Correct** — issue a correction request that contains only the unresolved lines.
9. **Publish** the consolidated Master Excel and expose the reporting views for Power BI.

Department status reaches `COMPLETED` only when every expected line is accepted, nothing is missing, no review is pending, the evidence archive exists and the Master Excel was published.

---

## The percentage contract

A completion percentage is stored as a `DECIMAL` **fraction in `[0, 1]`**. `0.45` means 45 %. The canonical column and the Excel display format never disagree, because the export re-applies the `0.00%` display format.

| Submitted cell | Number format | Result | Status |
|---|---|---|---|
| `0.45` | `0%` | `0.45` | `ACCEPTED` |
| `45%` (text) | any | `0.45` | `ACCEPTED` |
| `45` | `General` | suggested `0.45` | `FORMAT_CONFIRMATION_REQUIRED` |
| `0.45` | `General` | suggested `0.45` | `FORMAT_CONFIRMATION_REQUIRED` |
| `0` or `1` | `General` | suggested `0` / `1` | `FORMAT_CONFIRMATION_REQUIRED` |
| `120` | any | out of range | `INVALID` |
| `-5` | any | negative | `INVALID` |
| `forty` | any | not numeric | `INVALID` |
| `=A1/B1` | any | formula not executed | `INVALID` |
| `#VALUE!` | any | Excel error | `INVALID` |
| blank | any | missing | `MISSING` |

Column-wide diagnostics raise the confidence of an ambiguous value from `LOW` to `MEDIUM`, but they never turn an ambiguous value into an accepted one. Historical similarity is evidence, not proof.

Four separate columns carry the outcome — `validation_status`, `reason_status`, `format_confirmation_status` and `review_status` — because a line that is perfectly valid can still await a business review, and a line that is invalid can still carry a good explanation.

### Month-over-month comparison

The baseline is the **previous finalized** value of the same PO line, keyed by `reporting period + entity + PO number + PO line`. The change is expressed in **percentage points**:

```
delta_pp = (current_fraction - previous_fraction) * 100
```

| Situation | `reason_status` | Correction requested? |
|---|---|---|
| Completion increased or unchanged | `NOT_APPLICABLE` | No |
| Completion decreased, remark supplied | `DECREASE_REASON_PROVIDED` | No — review only |
| Completion decreased, remark blank | `DECREASE_REASON_MISSING` | **Yes** |
| No previous baseline exists | `NOT_APPLICABLE` + `BASELINE_MISSING` | No |

A missing baseline is **never** treated as 0 %. It is reported explicitly, and it never blocks an otherwise valid submitted value.

---

## The frozen population

The frozen population is the authority the whole pipeline validates against. It is built once per reporting month and never changes afterwards, so a report can always be reconciled against the exact set of lines that was asked for.

| Rule | Behaviour |
|---|---|
| **Source** | `capex_po` joined with `costcenter_mapping` for one legal entity |
| **PO status scope** | Only the **`Open`** PO lines are reported. A filtered line is recorded on the exclusion ledger, never silently dropped |
| **Mid-month closure** | A line that closes **during** a reporting month is marked closed and **retained in its last active month** — the month in which the work finished. It leaves the population the following month |
| **Recipient** | The `manager` of the cost centre is the authorised recipient, stored as both `department_owner` and `authorized_email` |
| **Empty departments** | A cost centre with **no PO line** is excluded — it has nothing to report on |
| **Unmapped cost centres** | PO lines whose cost centre is not in the mapping are excluded and reported |
| **Ambiguous managers** | A cost centre with two different managers aborts the freeze — the recipient would be ambiguous |
| **Previous baseline** | Taken only from the **finalized** baselines of the previous month; a missing baseline stays `MISSING` and is never defaulted to 0 |
| **Idempotency** | Re-running with the same content is a no-op; re-running with different content is refused |

### Nothing disappears silently

Every excluded department and every filtered PO line is recorded in **three** places:

1. **`population_exclusions`** / **`population_status_exclusions`** — the queryable ledgers.
2. **`data/runtime/population/<YYYY-MM>/excluded_departments.csv`** and **`excluded_po_lines.csv`** — the files that can go to finance without database access.
3. **`Department_Summary`** in the Master Excel and **Power BI Page 6** — the report states its own scope.

A department that was excluded is never an authorised contact, because it is never asked to report. The invariant *every department is either in the population or on the exclusion ledger* is enforced by a test.

---

## The monthly cycle

The cycle has two rhythms, so it runs as **two Airflow DAGs**:

| DAG | Schedule | What it does |
|---|---|---|
| `accrualflow_monthly_kickoff` | Manual — once per month, from the dashboard | ERP snapshot, population freeze, collection requests |
| `accrualflow_daily_monitoring` | Daily at **09:00 Pacific** (`0 9 * * *`, `catchup=False`) | Replies, validation, corrections, Master Excel, data-ready gate |

```
accrualflow_monthly_kickoff                accrualflow_daily_monitoring
  resolve_reporting_period                   resolve_monitored_period
  → sync_erp_snapshot                        → discover_replies
  → freeze_expected_population               → register_and_deduplicate
  → dispatch_collection_requests             → archive_raw_emails_and_attachments
                                             → parse_validate_and_persist
                                             → generate_correction_workbooks_and_drafts
                                             → send_correction_reminders
                                             → export_master_excel
                                             → update_department_status
                                             → mark_data_ready
```

The departments answer over several days, so the replies are collected on a schedule instead of by re-running the whole month. The monitoring DAG works on the **live frozen period** (the newest frozen month that is neither a dry run nor in a future year); until the kickoff has frozen one, its run is skipped.

Every task is retry safe:

- **Collection requests are sent once.** `dispatch_collection_requests` skips every department whose request is already `SENT`, and never overwrites a `SENT` row — its thread id is the key the replies are matched on. A Gmail failure is recorded as `FAILED` and fails the task; the retry only sends what is still missing.
- **A message is finished only at a final status** (`PERSISTED`, `FAILED`, `SKIPPED_*`). A message interrupted part-way is picked up again by the next run; a finished one is never processed twice.
- **A correction answers a submission.** A department gets a correction request only when its current submission is newer than its last correction request, so a daily run never repeats one. A failed send is retried by the next run, within the attempt cap.
- **An unanswered correction is reminded** every business day, at most **3** times (owner decision D-4), and the reminders stop as soon as the department sends a new submission. Each reminder is recorded in `correction_reminders`; a failed send does not use up a reminder.
- **The month is read in Pacific time.** Airflow's logical date is in UTC; it is converted before the month is taken.

A single corrupt workbook never blocks the other messages: each message is processed inside its own `try/except` and the failures are collected. A message that could not be archived or processed keeps the period from being marked ready. Only identifiers and paths travel through XCom — never binary payloads.

Each stage is recorded in `cycle_stage_runs` the moment it finishes, with the error message when it fails, so the dashboard shows where the month stands.

---

## Architecture

```
backend/
  app/
    core/config.py                        # paths, DRY_RUN switch, DB settings
    core/deterministic_xlsx.py            # byte-stable XLSX packaging
    main.py                               # read-only FastAPI endpoints
    services/
      completion_parser_service.py        # lossless workbook parsing
      percentage_validation_service.py    # deterministic interpretation
      month_comparison_service.py         # MoM + decrease reasons
      email_archive_service.py            # raw .eml + attachment archiving
      submission_persistence_service.py   # transactional, idempotent storage
      completion_pipeline_service.py      # the orchestrator
      correction_workbook_service.py      # correction-only workbook
      correction_email_service.py         # draft + DRY_RUN gate
      department_status_service.py        # status computation
      master_excel_service.py             # 4-sheet atomic export
      collection_request_service.py       # the outbound request cycle
      gmail_reply_service.py              # thread-correlated discovery
      population_freeze_service.py        # the frozen population
      population_status_scope_service.py  # the Open-only PO status scope
      dashboard_service.py                # read-only data layer for the dashboard
      cycle_progress_service.py           # the per-stage progress ledger
      cycle_trigger_service.py            # the dashboard -> Airflow trigger
    static/dashboard.html                 # the whole frontend, one file
  sql/                                    # 18 numbered migrations
  data/runtime/                           # writable runtime root
    email_archive/<YYYY-MM>/<msg_id>/*.eml
    attachments/<YYYY-MM>/<msg_id>/*.xlsx
    corrections/<YYYY-MM>/*.xlsx + *.json
    population/<YYYY-MM>/expected_population.csv
    population/<YYYY-MM>/excluded_departments.csv
    population/<YYYY-MM>/excluded_po_lines.csv
    reports/<YYYY-MM>/CapEx_Completion_Master_<YYYY-MM>.xlsx
airflow/dags/accrualflow_monthly_kickoff.py   # manual, once per month
airflow/dags/accrualflow_daily_monitoring.py  # scheduled, daily 09:00 Pacific
mock-erp/                                # the mock ERP API and its seed data
scripts/dry_run_e2e.py                   # offline end-to-end dry run
scripts/freeze_population.py             # freeze the expected population
scripts/start_dashboard.sh               # the web dashboard
scripts/run_dag_test.sh                  # the DAG against a throwaway month
tests/                                   # 301 tests (194 run without a database)
docs/ACCRUALFLOW_MVP.md                  # the full specification
```

### The stack

| Layer | Technology | Note |
|---|---|---|
| Database | PostgreSQL 17 | The source of truth |
| Reporting | 9 read-only SQL views | `vw_pbi_*` |
| API | FastAPI | Read-only endpoints |
| Frontend | **One self-contained HTML file** | `backend/app/static/dashboard.html` |
| Orchestration | Airflow 3 (Docker) | `accrualflow_monthly_kickoff` + `accrualflow_daily_monitoring` |
| Tests | pytest, in `.venv` | `.venv/bin/python -m pytest` |

There is no React, no `node_modules` and no build step. That is a deliberate decision, not an accident — the dashboard is served by FastAPI from one file and must work with no network.

---

## Setup

### 1. Python environment

```bash
python3 -m venv .venv
.venv/bin/pip install fastapi uvicorn psycopg[binary] openpyxl \
  python-dotenv requests google-api-python-client google-auth google-auth-oauthlib pytest
```

### 2. Database

```bash
docker compose up -d postgres
```

The PostgreSQL container listens on **5433**. AccrualFlow uses **two** databases: `accrualflow_db` (the pipeline) and `mock_erp_db` (the mock ERP source). `docker compose` creates the first; create the second once:

```bash
PGPASSWORD=local_dev_password psql -h 127.0.0.1 -p 5433 -U accrualflow \
  -d postgres -c "CREATE DATABASE mock_erp_db OWNER accrualflow"
```

### 3. Schema

```bash
for f in backend/sql/*.sql; do
  PGPASSWORD=local_dev_password psql -h 127.0.0.1 -p 5433 \
    -U accrualflow -d accrualflow_db -v ON_ERROR_STOP=1 -f "$f"
done
```

### 4. Seed data

The mock ERP tables, then the CapEx PO lines from the source workbook:

```bash
PGPASSWORD=local_dev_password psql -h 127.0.0.1 -p 5433 -U accrualflow \
  -d mock_erp_db -v ON_ERROR_STOP=1 -f mock-erp/sql/001_create_tables.sql
.venv/bin/python mock-erp/scripts/import_excel.py
```

Then the cost centre → department → manager mapping, which lives in the AccrualFlow database:

```bash
mkdir -p backend/data
cp mock-erp/data/Costcenter_Mapping.xlsx backend/data/
.venv/bin/python -m backend.app.services.mapping_import_service
```

### 5. Environment

```bash
cp .env.example .env    # then set ACCRUALFLOW_DB_PASSWORD
```

### 6. Tests

```bash
.venv/bin/python -m pytest -q
```

### 7. Freeze the expected population

```bash
.venv/bin/python scripts/freeze_population.py --month 2026-11
```

### 8. The mock ERP API

The kickoff pulls the PO lines from the mock ERP on port **8001**. Start it before triggering a month; the Airflow containers reach it at `host.docker.internal:8001`:

```bash
set -a; . ./.env; set +a
.venv/bin/python -m uvicorn main:app --app-dir mock-erp/api --host 127.0.0.1 --port 8001
```

Without it, `sync_erp_snapshot` fails with `Connection refused`.

### 8a. Airflow (the monthly cycle)

The DAGs run in Airflow 3, in Docker, on port **8081**. A newly created DAG starts paused, but a DAG id that already existed keeps its pause state — after renaming or rescheduling a DAG, check it with `airflow dags list` before leaving it unpaused. Its credentials must match `ACCRUALFLOW_AIRFLOW_USER` / `ACCRUALFLOW_AIRFLOW_PASSWORD` in `.env`.

```bash
cd airflow
docker compose up -d
#   -> http://127.0.0.1:8081
```

### 9. Dashboard

```bash
scripts/start_dashboard.sh
#   -> http://127.0.0.1:8000/dashboard/dashboard.html
```

---

## Running it

### The offline end-to-end dry run

No email, no network. It works on its own throwaway period `2098-11` and resets it on every run:

```bash
.venv/bin/python scripts/dry_run_e2e.py
```

### Freeze the population

```bash
.venv/bin/python scripts/freeze_population.py --month 2026-11
.venv/bin/python scripts/freeze_population.py --month 2026-11 --dry-run   # preview
```

### Prepare the collection request workbooks

```bash
.venv/bin/python -m backend.app.services.collection_request_service --month 2026-11
# Add --send to actually send. Without it, only the drafts are prepared.
```

### The monthly cycle

Start each reporting month once, from the dashboard or through the API. This triggers `accrualflow_monthly_kickoff`; the daily monitoring then collects the replies on its own:

```bash
curl -X POST "http://127.0.0.1:8000/api/v1/cycle/trigger?reporting_month=2026-11"
```

The trigger only asks Airflow to start a run — the pipeline still lives in the DAGs, where every task is retryable. It refuses to start while a kickoff run is still active, and answers 503 when Airflow is unreachable.

### A DAG test

```bash
scripts/run_dag_test.sh [YYYY-MM]
```

It runs the kickoff and then one monitoring run against the pinned month, with `ACCRUALFLOW_DRY_RUN=true` forced.

> **A DAG test is not side-effect free.** It writes to the database, prepares email and publishes files. Use a throwaway month — never the live one.

### Gmail authorisation

The OAuth token lives in `backend/config/gmail_token.json` and is gitignored. To (re-)authorise:

```bash
.venv/bin/python -m backend.app.services.gmail_auth_service
```

A **revoked** refresh token cannot be repaired by the application — the account has to grant access again, otherwise `discover_replies` fails with `invalid_grant`.

---

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `ACCRUALFLOW_DB_HOST` | `127.0.0.1` | PostgreSQL host |
| `ACCRUALFLOW_DB_PORT` | `5433` | PostgreSQL port |
| `ACCRUALFLOW_DB_USER` | `accrualflow` | PostgreSQL user |
| `ACCRUALFLOW_DB_PASSWORD` | — | **required** |
| `ACCRUALFLOW_DB_NAME` | `mock_erp_db` | Mock ERP database |
| `ACCRUALFLOW_MAIN_DB_NAME` | `accrualflow_db` | AccrualFlow database |
| `MOCK_ERP_BASE_URL` | `http://127.0.0.1:8001` | Mock ERP API |
| `ACCRUALFLOW_DATA_DIR` | `backend/data/runtime` | Writable runtime root |
| `ACCRUALFLOW_DRY_RUN` | `true` | **Master outbound-email switch** |
| `ACCRUALFLOW_MAX_CORRECTION_ATTEMPTS` | `3` | Correction retry cap |
| `ACCRUALFLOW_REPORTING_TIMEZONE` | `America/Los_Angeles` | Business timezone |
| `ACCRUALFLOW_AIRFLOW_API_URL` | `http://127.0.0.1:8081` | Airflow API, for the cycle trigger |
| `ACCRUALFLOW_AIRFLOW_USER` / `_PASSWORD` | `airflow` / `change_me` | Airflow admin credentials |

### The DRY_RUN switch

While `ACCRUALFLOW_DRY_RUN=true` (the default):

- correction workbooks and email drafts **are** written to disk,
- the correction request is recorded as `PREPARED`,
- **nothing is ever sent** — the Gmail API is not even called.

Only `ACCRUALFLOW_DRY_RUN=false` allows a real send, and the state becomes `SENT` only after the Gmail API confirms the send.

---

## Reporting

### The Master Excel

Four sheets, published atomically (written to a temporary file, re-opened, validated, then moved into place).

| Sheet | Content |
|---|---|
| `Master_Data` | Every expected PO line, including the unresolved ones |
| `Validation_Exceptions` | Every exception, with the raw evidence |
| `Department_Summary` | Per department counts, completion rate and population status |
| `Email_Audit_Log` | Every archived message with the full evidence chain, and the text the department wrote in its reply (from the archived EML, without the quoted original) |

`Master_Data` always contains one row per **expected** PO line. An unresolved line is present with a blank accepted value — it is never dropped and never receives a fabricated value.

### The Power BI views

Power BI reads the **database views**, not the Master Excel. Import mode with a scheduled refresh keeps the numbers and the audit trail in sync.

| View | Page |
|---|---|
| `vw_pbi_department_submission_overview` | 1 — Department submission overview |
| `vw_pbi_validation_exceptions` | 2 — Validation exceptions |
| `vw_pbi_submission_audit_history` | 3 — Submission history / audit trail |
| `vw_pbi_completion_trends` | 4 — Completion trends |
| `vw_pbi_reporting_freshness` | Freshness indicator |
| `vw_pbi_population_scope` | 6 — Population scope (who was asked to report) |
| `vw_pbi_population_exclusions` | 6 — The excluded departments and why |
| `vw_pbi_population_status_exclusions` | 6 — The PO lines filtered out by status and why |
| `vw_pbi_population_closed_lines` | 6 — The PO lines that closed during the month |

The views expose `suggested_pct` separately from `accepted_current_pct`, so a suggestion is never presented to a reviewer as an accepted number.

Grant the reporting role read-only access:

```sql
CREATE ROLE accrualflow_pbi LOGIN PASSWORD '...';
GRANT USAGE ON SCHEMA public TO accrualflow_pbi;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO accrualflow_pbi;
```

> The Power BI Service refresh is **not** triggered from Airflow. It needs its own credentials and permissions; the DAG only marks the data as ready.

### The web dashboard

Power BI is Microsoft's own software and is not part of this repository. For a browser view that needs no licence and no gateway, the project ships its own dashboard — and it reads **the same nine views**, so the two can never disagree. A test asserts exactly that.

```bash
scripts/start_dashboard.sh
#   -> http://127.0.0.1:8000/dashboard/dashboard.html
```

| Tab | View | What it shows |
|---|---|---|
| Overview | `vw_pbi_department_submission_overview` | Per department: expected, submitted and accepted lines, the acceptance rate and the current state |
| Exceptions | `vw_pbi_validation_exceptions` | Every line-level exception, with the raw value, the detected format, the suggested value **and** the accepted value shown separately |
| Audit Trail | `vw_pbi_submission_audit_history` | One row per submission version with the full email evidence chain |
| Trends | `vw_pbi_completion_trends` | The month-by-month acceptance series, and the PO lines of the month |
| Population Scope | `vw_pbi_population_scope`, `vw_pbi_population_exclusions` | Who was asked to report and who was not, and why |
| PO Status Scope | `vw_pbi_population_status_exclusions`, `vw_pbi_population_closed_lines` | The PO lines filtered out by status, and the lines that closed during the month |

The API is read only:

```
GET  /api/v1/dashboard/months
GET  /api/v1/dashboard/department_overview?reporting_month=2026-11
GET  /api/v1/dashboard/validation_exceptions?reporting_month=2026-11
GET  /api/v1/dashboard/submission_audit?reporting_month=2026-11
GET  /api/v1/dashboard/completion_trends?reporting_month=2026-11
GET  /api/v1/dashboard/trend_series
GET  /api/v1/dashboard/freshness?reporting_month=2026-11
GET  /api/v1/dashboard/population_scope?reporting_month=2026-11
GET  /api/v1/dashboard/population_exclusions?reporting_month=2026-11
GET  /api/v1/dashboard/population_status_exclusions?reporting_month=2026-11
GET  /api/v1/dashboard/population_closed_lines?reporting_month=2026-11
GET  /api/v1/cycle/progress?reporting_month=2026-11
POST /api/v1/cycle/trigger        # the only write endpoint: it starts a DAG run
```

> The dashboard cannot change a submission, a status, a population or a financial record.

---

## Testing

```bash
.venv/bin/python -m pytest -q
```

**Use `.venv/bin/python`, not the system `python3`.** The system interpreter lacks the Google libraries; the venv lacks nothing. A run with the system interpreter silently skips the database tests and fails the Gmail ones.

The suite covers the percentage contract, the range and format validation, the month-over-month rules, the correction workflow, the email archive, the pipeline integration, the frozen population, the exclusion ledgers, the status scope, the dashboard, the DAG safety and the reproducible checksums.

| Suite | What it covers |
|---|---|
| `test_percentage_validation.py` | The percentage contract and every exception class |
| `test_month_comparison.py` | Baselines, decrease reasons, missing baselines |
| `test_correction_workflow.py` | Correction workbooks, DRY_RUN, the live send gate |
| `test_email_archive.py` | Raw EML archiving, filename sanitisation, authorisation |
| `test_pipeline_integration.py` | The orchestrator, versioning, dedup, the Master Excel |
| `test_freeze_population.py` | The freeze rules |
| `test_population_exclusions.py` | Exclusion visibility |
| `test_population_status_scope.py` | The status filter, the last active month, mid-month closure |
| `test_dashboard.py` | Every tab agrees with the underlying view |
| `test_dag_safety.py` | The DAG writes nowhere it should not |
| `test_xcom_payload.py` | The Airflow 3 XCom payload normalisation |
| `test_deterministic_xlsx.py` | The reproducible workbook checksum |

After any frontend change, verify in a **real browser** and capture a screenshot. A page that renders "loading…" forever is not a page.

---

## Operational notes

- **The source tree is mounted read-only into Airflow.** Every runtime artefact goes to `ACCRUALFLOW_DATA_DIR`.
- **The workbook checksum is reproducible.** An `.xlsx` is a ZIP archive and carries a timestamp in every entry header; openpyxl also stamps the save time into the document properties. Both are normalised by `backend/app/core/deterministic_xlsx.py`, so the `sha256` of the Master Excel and of a correction workbook is a pure function of the exported content. A reviewer can verify it with a plain `sha256sum`.
- **Secrets are excluded.** The OAuth client secret, the OAuth token, `.env` and the whole `backend/config/` folder are in `.gitignore`. `.env.example` carries placeholders only.
- **A mid-month closure needs an ERP status history.** The rule can only recognise a closing when the ERP has been imported more than once. With a single import the last active month stays empty rather than holding a guess.

---

## Further documentation

| Document | Content |
|---|---|
| [`docs/ACCRUALFLOW_MVP.md`](docs/ACCRUALFLOW_MVP.md) | The full specification — every rule, every table, the mandatory test matrix |
| [`AGENTS.md`](AGENTS.md) | The operating rules for the agent working with the Finance Product Owner |
| [`docs/AGENT_STATUS.md`](docs/AGENT_STATUS.md) | The handover record: current task, completed work, blockers, evidence, next actions |
| [`docs/DECISION_QUEUE.md`](docs/DECISION_QUEUE.md) | The owner decision queue — business decisions only |
| [`.cursor/rules/project-rules.md`](.cursor/rules/project-rules.md) | The standing engineering, design and financial-safety rules for this repository |

---

## License

Proprietary — internal use only.
