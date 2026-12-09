#!/usr/bin/env bash
# Event Horizon weekly runner.
#
# Runs the full discovery pipeline, then updates Google Sheets only when both a
# spreadsheet ID and a service-account key are configured. The pipeline's exit
# status is always preserved so the OpenClaw automation reports crawl failures
# accurately.
#
# Optional environment:
#   GOOGLE_SHEETS_SPREADSHEET_ID   target spreadsheet ID
#   GOOGLE_APPLICATION_CREDENTIALS service-account JSON path
#   PYTHON_BIN                     Python interpreter (default: python3)
#   EVENT_HORIZON_KEEP_LOGS        number of weekly logs to retain (default: 12)

set -u

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$BASE_DIR" || exit 1

# The Gateway service may start with a minimal environment; make coreutils and
# Python discoverable regardless of the login-shell profile.
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH:-}"
export TZ="Asia/Kolkata"

if [ -z "${PYTHON_BIN:-}" ]; then
  if [ -x "$BASE_DIR/.venv/bin/python" ]; then
    PYTHON_BIN="$BASE_DIR/.venv/bin/python"
  elif [ -x /usr/bin/python3 ]; then
    PYTHON_BIN=/usr/bin/python3
  else
    PYTHON_BIN=python3
  fi
fi
KEEP_LOGS="${EVENT_HORIZON_KEEP_LOGS:-12}"

mkdir -p logs
STAMP="$(date +%Y%m%d-%H%M%S)"
LOG_FILE="logs/weekly_${STAMP}.log"

# Serialise runs so a slow crawl cannot overlap the next scheduled run.
exec 9>logs/.event_horizon.lock
if ! flock -n 9; then
  echo "SKIPPED: another Event Horizon run is already active ($(date -Is))." >&2
  exit 75
fi

# Mirror everything to the console (captured by OpenClaw) and the weekly log.
exec > >(tee -a "$LOG_FILE") 2>&1

prune_logs() {
  if [[ "$KEEP_LOGS" =~ ^[0-9]+$ ]] && [ "$KEEP_LOGS" -gt 0 ]; then
    find logs -maxdepth 1 -type f -name 'weekly_*.log' -printf '%T@ %p\n' \
      | sort -rn \
      | tail -n +"$((KEEP_LOGS + 1))" \
      | cut -d' ' -f2- \
      | while IFS= read -r old_log; do
          [ -n "$old_log" ] && rm -f -- "$old_log"
        done
  fi
}
trap prune_logs EXIT

echo "==============================================================="
echo "Event Horizon weekly run started: $(date -Is) (Asia/Kolkata)"
echo "Working directory: $BASE_DIR"
echo "Log: $LOG_FILE"
echo "==============================================================="

started_epoch="$(date +%s)"

"$PYTHON_BIN" pipeline.py
pipeline_status=$?

finished_epoch="$(date +%s)"
echo "---------------------------------------------------------------"
echo "Pipeline exit status: $pipeline_status"
echo "Pipeline duration: $((finished_epoch - started_epoch))s"

# Never sync when the local pipeline rejects a run or fails to write its output.
if [ "$pipeline_status" -ne 0 ]; then
  echo "Google Sheets sync: SKIPPED because the pipeline failed."
  echo "Event Horizon weekly run finished: $(date -Is); status=$pipeline_status"
  exit "$pipeline_status"
fi

SPREADSHEET_ID="${GOOGLE_SHEETS_SPREADSHEET_ID:-}"
CREDENTIALS="${GOOGLE_APPLICATION_CREDENTIALS:-}"
final_status="$pipeline_status"

# Support a key dropped into credentials/ without extra environment setup.
if [ -z "$CREDENTIALS" ] && [ -f "credentials/service_account.json" ]; then
  CREDENTIALS="$BASE_DIR/credentials/service_account.json"
fi

if [ -z "$SPREADSHEET_ID" ] || [ -z "$CREDENTIALS" ]; then
  echo "Google Sheets sync: BLOCKED (spreadsheet ID and/or service-account key not configured)."
  echo "  Set GOOGLE_SHEETS_SPREADSHEET_ID and GOOGLE_APPLICATION_CREDENTIALS to enable it."
  echo "  Local workbook remains authoritative: data/Event_Horizon_Registry.xlsx"
else
  echo "Google Sheets sync: starting for spreadsheet $SPREADSHEET_ID"
  "$PYTHON_BIN" sync_sheets.py \
    --workbook "data/Event_Horizon_Registry.xlsx" \
    --spreadsheet-id "$SPREADSHEET_ID" \
    --credentials "$CREDENTIALS"
  sync_status=$?
  echo "Google Sheets sync exit status: $sync_status"
  if [ "$sync_status" -ne 0 ]; then
    final_status="$sync_status"
  fi
fi

echo "Event Horizon weekly run finished: $(date -Is); status=$final_status"
exit "$final_status"
