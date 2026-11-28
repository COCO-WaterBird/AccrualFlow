#!/bin/bash
# Run the AccrualFlow DAGs against a throwaway reporting month.
#
# A DAG run is not side-effect free (AGENTS.md rule 5): it writes to the
# database and publishes files.  This script therefore
#   * pins the month with ACCRUALFLOW_REPORTING_MONTH, so a test run never
#     writes into the live reporting period, and
#   * forces ACCRUALFLOW_DRY_RUN=true, so it never sends email, whatever
#     the container's own setting is.
#
# The kickoff runs first (ERP snapshot, freeze, collection requests), then
# one run of the daily monitoring (replies, validation, Master Excel).
#
# Usage: scripts/run_dag_test.sh [YYYY-MM]
#
# The default is the pre-seeded demo period.  Run it from a terminal where
# the Docker socket is reachable, not from inside a sandboxed shell.
set -uo pipefail

MONTH="${1:-2098-11}"
CONTAINER="accrualflow-airflow-airflow-scheduler-1"

run_dag() {
  local dag_id="$1"
  echo "=== ${dag_id} for ${MONTH} (DRY_RUN forced on)"
  docker exec \
    -e ACCRUALFLOW_REPORTING_MONTH="${MONTH}" \
    -e ACCRUALFLOW_DRY_RUN=true \
    "${CONTAINER}" \
    airflow dags test "${dag_id}" "${MONTH}-01"
}

# `airflow dags test` logs to stdout, not to the task log files, so the
# result is read from this run's own output.  Reading the log files would
# report an older, real run's result as this test's.
OUTPUT="$(mktemp)"
trap 'rm -f "${OUTPUT}"' EXIT

run_dag accrualflow_monthly_kickoff
status=$?

if [ "${status}" -eq 0 ]; then
  echo
  run_dag accrualflow_daily_monitoring 2>&1 | tee "${OUTPUT}"
  status=${PIPESTATUS[0]}
else
  echo "=== The kickoff failed; the monitoring was not run."
fi

echo
echo "=== RECONCILE (this test only)"
grep -hoE 'RECONCILE: [^"]*' "${OUTPUT}" | tail -1 || echo "(none)"

echo "=== EXIT: ${status}"
exit "${status}"
