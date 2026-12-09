"""Event Horizon configuration and dynamic discovery windows (Asia/Kolkata)."""
from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_SOURCE_XLSX = "/home/kali/Downloads/openclaw_hackathon_event_source_registry.xlsx"
DATA_DIR = os.path.join(BASE_DIR, "data")
LOG_DIR = os.path.join(BASE_DIR, "logs")
RAW_DIR = os.path.join(BASE_DIR, "raw")
REPORT_DIR = os.path.join(BASE_DIR, "reports")
CRED_DIR = os.path.join(BASE_DIR, "credentials")
for _d in (DATA_DIR, LOG_DIR, RAW_DIR, REPORT_DIR, CRED_DIR):
    os.makedirs(_d, exist_ok=True)

OUTPUT_XLSX = os.path.join(DATA_DIR, "Event_Horizon_Registry.xlsx")
EVENTS_JSON = os.path.join(DATA_DIR, "events.json")
RUN_JSON = os.path.join(DATA_DIR, "last_run.json")
SOURCE_XLSX = os.environ.get("EVENT_HORIZON_SOURCE_XLSX") or (
    DEFAULT_SOURCE_XLSX if os.path.exists(DEFAULT_SOURCE_XLSX) else OUTPUT_XLSX)

TIMEZONE_NAME = "Asia/Kolkata"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36 "
    "EventHorizon-Agent/1.0 (+local research; contact: operator)"
)
BOT_ID = "EventHorizon-Agent/1.0"

INTERESTS = [
    "AI", "ML", "Data Science", "Cybersecurity", "Software Engineering",
    "Cloud", "DevOps", "Open Source", "Robotics", "Electronics", "Hardware",
    "Blockchain", "Startups", "Web3", "IoT", "Embedded Systems", "Developer Tools",
]

SCHEMA_FIELDS = [
    "event_id", "title", "event_type", "source_id", "source_name", "organizer_name",
    "organizer_website", "source_listing_url", "canonical_event_url", "registration_url",
    "description", "topic_tags", "eligibility", "target_audience", "delivery_mode",
    "city", "region", "country", "timezone", "start_datetime", "end_datetime",
    "registration_open_datetime", "registration_deadline", "registration_status", "cfp_deadline", "event_status",
    "prize_value", "prize_currency", "prize_details", "participation_fee", "travel_support",
    "team_size_min", "team_size_max", "beginner_friendly", "published_at",
    "last_verified_at", "verification_level", "confidence_score", "dedupe_key",
    "evidence_urls", "raw_snapshot_ref", "notes",
]

RUN_LOG_FIELDS = [
    "run_id", "started_at", "finished_at", "source_id", "status", "pages_fetched",
    "events_found", "new_events", "updated_events", "error_count", "error_summary",
]


def now_ist() -> datetime:
    return datetime.now(IST)


def as_date(value: str | date | datetime | None = None) -> date:
    if value is None:
        return now_ist().date()
    if isinstance(value, datetime):
        return value.astimezone(IST).date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(value)


def discovery_windows(as_of: date | None = None) -> dict:
    today = as_of or now_ist().date()
    days_ahead = (7 - today.weekday()) % 7
    if days_ahead == 0:  # Monday -> next Monday, not today
        days_ahead = 7
    next_monday = today + timedelta(days=days_ahead)
    next_sunday = next_monday + timedelta(days=6)
    return {
        "today": today,
        "next_week_start": next_monday,
        "next_week_end": next_sunday,
        "horizon_30": today + timedelta(days=30),
        "horizon_90": today + timedelta(days=90),
        "horizon_365": today + timedelta(days=365),
    }


def load_registry():
    import openpyxl
    if not os.path.exists(SOURCE_XLSX):
        raise FileNotFoundError(
            f"Source registry workbook not found: {SOURCE_XLSX}. Set EVENT_HORIZON_SOURCE_XLSX "
            "or provide data/Event_Horizon_Registry.xlsx."
        )
    wb = openpyxl.load_workbook(SOURCE_XLSX, data_only=True, read_only=True)
    if "Source_Registry" not in wb.sheetnames or "Agent_Config" not in wb.sheetnames:
        wb.close()
        raise ValueError(f"{SOURCE_XLSX} must contain Source_Registry and Agent_Config sheets")
    ws = wb["Source_Registry"]
    headers = [c.value for c in ws[1]]
    rows = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        rec = dict(zip(headers, row))
        if not rec.get("source_id"):
            continue
        rec["enabled"] = str(rec.get("enabled")).strip().lower() in ("true", "1", "yes")
        try:
            rec["authority_score"] = float(rec.get("authority_score") or 0)
        except Exception:
            rec["authority_score"] = 0.0
        rows.append(rec)
    cfg = {}
    ws = wb["Agent_Config"]
    for setting, value, _why in ws.iter_rows(min_row=2, values_only=True):
        if setting:
            cfg[str(setting)] = value
    wb.close()
    return rows, cfg
