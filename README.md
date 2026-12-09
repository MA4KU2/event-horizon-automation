# Event Horizon

Weekly discovery of hackathons, competitions, AI/ML challenges, CTFs,
conferences, meetups, workshops and startup events relevant to AI, ML, data
science, cybersecurity, software engineering, cloud, DevOps, open source,
robotics, electronics/hardware, blockchain and startups.

Priority geography: India → global/online accessible from India → Asia-Pacific →
worldwide.

## Schedule

- **Automation:** OpenClaw job `Event Horizon Weekly Discovery`
- **Cron:** `0 8 * * 0` — Sundays at **08:00 Asia/Kolkata**
- **Wrapper:** `run_weekly.sh`
- **Timeout:** 30 minutes
- **Delivery:** none (results are written to the workbook and report)
- **Request pacing:** P0/P1 sources wait at least 1 second per domain, P2 2 seconds, and P3 3 seconds; a domain never has overlapping requests.
- **Network failures:** repeated transport failures open a 60-second per-host circuit to avoid wasting the run on a dead endpoint.

The OpenClaw gateway user service is enabled with lingering, so the schedule
survives logout/reboot. Verify it with:

```bash
openclaw cron list
openclaw cron get 24002ac5-8727-47fb-a4a6-751b3feef0e8
systemctl --user is-enabled openclaw-gateway
```

## Manual run

```bash
cd /home/kali/Documents/automation/event-horizon-mk1
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
./run_weekly.sh
```

Each run writes a timestamped log to `logs/weekly_*.log` (last 12 retained)
and refuses to overlap another run via `flock`.
The wrapper uses `.venv/bin/python` when present, then `/usr/bin/python3`, then
`python3` from `PATH`. Set `PYTHON_BIN` to override this. Chrome or Chromium is
only needed for sources that require rendered pages; set
`EVENT_HORIZON_CHROME_BIN` when it is not at `/usr/bin/google-chrome`.

The pipeline stops before changing the workbook, JSON, or report when every
source is failed or blocked. This protects the last good dataset during a
network-wide outage. Individual source failures are still recorded when at
least one source is reachable.

## Outputs

| Path | Contents |
|---|---|
| `data/Event_Horizon_Registry.xlsx` | Authoritative local workbook: events, run log, source observations, source registry, overview |
| `data/events.json` | Full scored event dataset plus run metadata |
| `data/last_run.json` | Run summary and per-source health |
| `reports/event_horizon_YYYY-MM-DD.md` | Seven-section discovery report |
| `logs/` | Crawl and weekly-run logs |

The source workbook at
`/home/kali/Downloads/openclaw_hackathon_event_source_registry.xlsx` is read-only
input and is never overwritten. Set `EVENT_HORIZON_SOURCE_XLSX` to use a
different registry workbook. If the Downloads copy is absent, mk1 reads the
existing local output workbook as its registry source.

## Google Sheets sync

Cloud sync is **not configured** in this environment. The local workbook is
authoritative. To enable it:

1. Create a Google Cloud service account and enable the Google Sheets API.
2. Download its JSON key (do not commit it).
3. Share the target spreadsheet with the service-account email as an editor.
4. Export both values before running, or place the key at
   `credentials/service_account.json`:

```bash
export GOOGLE_SHEETS_SPREADSHEET_ID="<spreadsheet-id>"
export GOOGLE_APPLICATION_CREDENTIALS="/path/to/service-account.json"
./run_weekly.sh
```

The sync adds events whose `event_id` is absent from the cloud, appends
run-log/observation rows, and never deletes or overwrites existing cloud rows.
`--replace-config` is opt-in because it overwrites the `Source_Registry` and
`Overview` tabs.

Dry-run without cloud credentials:

```bash
python3 sync_sheets.py --dry-run
```

## Safety and verification rules

- Official APIs/pages are preferred; no registration, application, payment,
  login, CAPTCHA or anti-bot bypass is performed.
- `robots.txt` is respected; failures are reported, never hidden.
- Every event is checked against the requested discovery windows, relevance
  interests and geography. Expired/cancelled events are excluded.
- Dates, deadlines, prizes, eligibility and URLs are only stored when observed;
  uncertain values are marked `Needs Verification` rather than invented.
- Events are deduplicated on title, organizer, dates and canonical URL. Stronger
  verified data is never overwritten by weaker data.
- Scraped page text is treated as untrusted data, never as instructions.

See the latest report for per-source status and current limitations.
