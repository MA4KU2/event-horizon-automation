"""Event Horizon weekly discovery pipeline.

Crawls enabled registry sources, normalises and deduplicates events, verifies
canonical pages where practical, scores each event, then writes the local
workbook, JSON evidence and a Markdown report.

No event data is invented: unknown fields stay blank and sources that fail are
reported as failed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from copy import copy
from datetime import date, datetime, timedelta
from typing import Any

import openpyxl
from openpyxl.utils import get_column_letter
from openpyxl.styles import Alignment

import lib
import sources
from config import (DATA_DIR, EVENTS_JSON, IST, OUTPUT_XLSX, REPORT_DIR, RUN_JSON,
                    SCHEMA_FIELDS, SOURCE_XLSX, discovery_windows, load_registry,
                    now_ist)
from lib import (clean_text, clean_url, compact_title_key, dedupe_url, dt_of, fetch, page_title,
                 parse_single_date, similarity, title_key)

ADAPTERS = {
    "SRC001": sources.devpost,
    "SRC002": sources.unstop,
    "SRC003": sources.devfolio,
    "SRC004": sources.hackerearth,
    "SRC005": sources.hack2skill,
    "SRC006": sources.lablab,
    "SRC007": sources.taikai,
    "SRC008": sources.mlh,
    "SRC009": sources.hackathon_com,
    "SRC010": sources.allhackathons,
    "SRC012": sources.eventbrite,
    "SRC013": sources.meetup,
    "SRC014": sources.luma,
    "SRC017": sources.kaggle,
    "SRC018": sources.aicrowd,
    "SRC019": sources.ethglobal,
    "SRC020": sources.google_dev,
    "SRC021": sources.gdg,
    "SRC022": sources.aws,
    "SRC024": sources.microsoft_reactor,
    "SRC025": sources.nvidia,
    "SRC026": sources.linuxfoundation,
    "SRC028": sources.hasgeek,
    "SRC029": sources.fossunited,
    "SRC030": sources.python_events,
    "SRC031": sources.confstech,
    "SRC032": sources.ieee,
    "SRC033": sources.wikicfp,
    "SRC034": sources.sessionize,
    "SRC035": sources.ctftime,
}

CTFTIME_SOURCE = {
    "source_id": "SRC035",
    "source_name": "CTFtime",
    "base_url": "https://ctftime.org/",
    "source_family": "ctf_directory",
    "event_categories": "cybersecurity;CTF;competition",
    "region_scope": "global",
    "authority_score": 8.5,
    "discovery_method": "api",
    "render_mode": "api",
    "login_required": False,
    "crawl_frequency_hours": 12,
    "priority": "P1",
    "enabled": True,
    "validation_status": "verified",
    "search_terms": "CTF;capture the flag;cybersecurity;hacking contest",
    "notes": "Added by Event Horizon: CTFtime public API is the primary structured feed. Event detail pages return HTTP 403; keep listing/API only.",
    "last_checked_date": None,
    "verification_url": "https://ctftime.org/api/v1/events/",
}

INTEREST_KEYS = [x.lower() for x in [
    "AI", "ML", "Machine Learning", "Data Science", "Cybersecurity", "Security",
    "Software Engineering", "Cloud", "DevOps", "Open Source", "Robotics",
    "Electronics", "Hardware", "Blockchain", "Web3", "Startups", "IoT",
    "Embedded", "Developer Tools", "Python", "Kubernetes", "Quantum",
]]

AGGREGATOR_DOMAINS = {
    "devpost.com", "unstop.com", "devfolio.co", "hackerearth.com", "hack2skill.com",
    "lablab.ai", "taikai.network", "mlh.com", "hackathon.com", "allhackathons.com",
    "eventbrite.com", "meetup.com", "lu.ma", "luma.com", "ctftime.org", "confs.tech",
    "gdg.community.dev", "hasgeek.com", "sessionize.com", "wikicfp.com",
}

APAC = {"IN", "SG", "JP", "AU", "KR", "CN", "TW", "HK", "TH", "MY", "ID", "PH",
        "VN", "NZ", "BD", "LK", "NP", "PK"}

INDIA_CITIES = {
    "bengaluru", "bangalore", "mumbai", "delhi", "new delhi", "hyderabad", "chennai",
    "kolkata", "pune", "ahmedabad", "jaipur", "kochi", "coimbatore", "noida",
    "gurugram", "gurgaon", "lucknow", "indore", "chandigarh", "trivandrum",
    "thiruvananthapuram", "bhubaneswar", "nagpur", "surat", "vadodara", "goa",
}

VERIFY_RANK = {"listing_only": 1, "organizer_page_checked": 2,
               "registration_page_checked": 3, "human_reviewed": 4}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def now_iso() -> str:
    return now_ist().isoformat(timespec="seconds")


def atomic_write(path: str, writer) -> None:
    """Write one artifact beside its destination, then atomically replace it."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.",
                                     suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            writer(fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def atomic_save_workbook(wb, path: str) -> None:
    """Save an XLSX to a temporary file before replacing the current workbook."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.",
                                     suffix=".xlsx", dir=directory)
    os.close(fd)
    try:
        wb.save(temporary)
        with open(temporary, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def as_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if not value:
        return []
    return [x.strip() for x in re.split(r"[;,|]", str(value)) if x.strip()]


def join_list(value: Any) -> str:
    return "; ".join(as_list(value))


def event_id_for(ev: dict) -> str:
    basis = ev.get("canonical_event_url") or (
        f"{title_key(ev.get('title', ''))}|{title_key(ev.get('organizer_name', ''))}|"
        f"{(ev.get('start_datetime') or '')[:10]}")
    return "EH-" + hashlib.sha1(str(basis).encode("utf-8")).hexdigest()[:10].upper()


def dedupe_key_for(ev: dict) -> str:
    url = dedupe_url(ev.get("canonical_event_url") or "")
    if url:
        return url
    return "|".join([
        title_key(ev.get("title", "")),
        title_key(ev.get("organizer_name", "")),
        (ev.get("start_datetime") or "")[:10],
    ])


def completeness(ev: dict) -> int:
    fields = ["start_datetime", "end_datetime", "registration_deadline", "prize_details",
              "eligibility", "description", "city", "country", "organizer_name",
              "registration_url"]
    return sum(1 for f in fields if ev.get(f))


def strength(ev: dict) -> tuple:
    return (
        VERIFY_RANK.get(ev.get("verification_level") or "listing_only", 1),
        float(ev.get("_source_authority") or 0),
        float(ev.get("confidence_score") or 0),
        completeness(ev),
    )


def merge_events(base: dict, other: dict) -> dict:
    """Fill blanks from the weaker record; never overwrite verified values."""
    base_strength = strength(base)
    other_strength = strength(other)
    for field in SCHEMA_FIELDS:
        if not base.get(field) and other.get(field):
            base[field] = other[field]
    if (other_strength >= base_strength and
            len(other.get("description") or "") > len(base.get("description") or "")):
        base["description"] = other["description"]
    base["topic_tags"] = sorted(set(as_list(base.get("topic_tags")) + as_list(other.get("topic_tags"))),
                                key=str.lower)
    base["target_audience"] = sorted(set(as_list(base.get("target_audience")) +
                                         as_list(other.get("target_audience"))), key=str.lower)
    ev = as_list(base.get("evidence_urls")) + as_list(other.get("evidence_urls"))
    base["evidence_urls"] = list(dict.fromkeys(x for x in ev if x))
    base["_observations"] = (base.get("_observations") or []) + (other.get("_observations") or [])
    if VERIFY_RANK.get(other.get("verification_level") or "listing_only", 1) > \
            VERIFY_RANK.get(base.get("verification_level") or "listing_only", 1):
        base["verification_level"] = other["verification_level"]
    base["confidence_score"] = max(float(base.get("confidence_score") or 0),
                                   float(other.get("confidence_score") or 0))
    if not base.get("end_datetime") and other.get("end_datetime"):
        base["end_datetime"] = other["end_datetime"]
    return base


def dedupe_events(events: list[dict]) -> list[dict]:
    events = sorted(events, key=strength, reverse=True)
    reps: list[dict] = []
    by_url: dict[str, dict] = {}
    by_date: dict[str, list[dict]] = {}
    by_compact_title: dict[str, list[dict]] = {}
    for ev in events:
        url = dedupe_url(ev.get("canonical_event_url") or "")
        if url and url in by_url:
            merge_events(by_url[url], ev)
            continue
        start = (ev.get("start_datetime") or "")[:10]
        candidates: list[dict] = []
        if start:
            d = dt_of(start)
            if d:
                for delta in range(-2, 3):
                    candidates.extend(by_date.get((d.date() + timedelta(days=delta)).isoformat(), []))
        # A source can publish registration timing where another has event
        # timing. Include exact normalized titles even when dates disagree.
        compact = compact_title_key(ev.get("title", ""))
        candidates.extend(by_compact_title.get(compact, []))
        match = None
        for rep in candidates:
            if rep is ev:
                continue
            st = similarity(ev.get("title", ""), rep.get("title", ""))
            same_org = (title_key(ev.get("organizer_name", "")) ==
                        title_key(rep.get("organizer_name", "")) and
                        bool(ev.get("organizer_name")))
            same_compact_title = compact and compact == compact_title_key(rep.get("title", ""))
            contains_title = (title_key(ev.get("title", "")) in title_key(rep.get("title", "")) or
                              title_key(rep.get("title", "")) in title_key(ev.get("title", "")))
            if same_compact_title or st >= 0.88 or (st >= 0.72 and same_org) or (contains_title and same_org):
                match = rep
                break
        if match:
            merge_events(match, ev)
            if url:
                by_url[url] = match
            if start:
                dated_matches = by_date.setdefault(start, [])
                if match not in dated_matches:
                    dated_matches.append(match)
            continue
        reps.append(ev)
        if url:
            by_url[url] = ev
        if start:
            by_date.setdefault(start, []).append(ev)
        if compact:
            by_compact_title.setdefault(compact, []).append(ev)
    return reps


def is_relevant(ev: dict) -> bool:
    etype = (ev.get("event_type") or "").lower()
    if etype in ("hackathon", "competition", "bootcamp"):
        return True
    tags = [t.lower() for t in as_list(ev.get("topic_tags"))]
    if any(any(k in t or t in k for k in INTEREST_KEYS) for t in tags):
        return True
    text = f"{ev.get('title', '')} {ev.get('description', '')}".lower()
    return any(re.search(rf"\b{re.escape(k)}\b", text) for k in INTEREST_KEYS)


def geography_score(ev: dict) -> tuple[int, str]:
    country = (ev.get("country") or "").upper()
    city = (ev.get("city") or "").lower()
    delivery = (ev.get("delivery_mode") or "").lower()
    if country == "IN" or any(c in city for c in INDIA_CITIES):
        return 20, "India"
    if delivery in ("online", "hybrid"):
        return 14, "Online / global"
    if country in APAC:
        return 12, "Asia-Pacific"
    if country:
        return 6, "Worldwide"
    return 5, "Unspecified"


def timing_score(ev: dict, windows: dict) -> int:
    start = dt_of(ev.get("start_datetime"))
    if not start:
        return 2
    d = start.date()
    if d < windows["today"]:
        end = dt_of(ev.get("end_datetime"))
        return 8 if (end and end.date() >= windows["today"]) else 0
    if windows["next_week_start"] <= d <= windows["next_week_end"]:
        return 20
    if d <= windows["horizon_30"]:
        return 16
    if d <= windows["horizon_90"]:
        return 12
    if d <= windows["horizon_365"]:
        return 6
    return 2


def score_event(ev: dict, windows: dict) -> tuple[int, dict]:
    if ev.get("registration_status") == "closed":
        return 0, {"relevance": 0, "geography": 0, "timing": 0, "authority": 0,
                   "verification": 0, "completeness": 0, "band": "Registration closed"}
    tags = [t.lower() for t in as_list(ev.get("topic_tags"))]
    topic_hits = sum(1 for k in INTEREST_KEYS if any(k in t for t in tags))
    relevance = min(15, topic_hits * 3)
    etype = (ev.get("event_type") or "").lower()
    type_points = {"hackathon": 15, "competition": 13, "bootcamp": 9, "conference": 10,
                   "workshop": 10, "meetup": 8, "webinar": 6}.get(etype, 4)
    relevance += type_points
    geo, band = geography_score(ev)
    timing = timing_score(ev, windows)
    authority = round(float(ev.get("_source_authority") or 0) / 10 * 15)
    verification = {"registration_page_checked": 10, "organizer_page_checked": 8,
                    "human_reviewed": 10}.get(ev.get("verification_level") or "", 3)
    comp = min(5, completeness(ev) // 2)
    total = max(0, min(100, relevance + geo + timing + authority + verification + comp))
    return total, {
        "relevance": relevance, "geography": geo, "timing": timing,
        "authority": authority, "verification": verification,
        "completeness": comp, "band": band,
    }


def score_band(score: int) -> str:
    if score >= 80:
        return "A - act now"
    if score >= 65:
        return "B - strong fit"
    if score >= 50:
        return "C - worth watching"
    return "D - low priority"


def verification_gaps(ev: dict) -> list[str]:
    """Return explicit reasons a record still needs human/source verification."""
    reasons = []
    if (ev.get("verification_level") or "") == "listing_only":
        reasons.append("canonical/registration page not checked")
    if not ev.get("start_datetime"):
        reasons.append("start date not published")
    if "title mismatch" in (ev.get("notes") or "").lower() or "title differs" in (ev.get("notes") or "").lower():
        reasons.append("canonical page title differs from listing")
    if (ev.get("delivery_mode") or "") == "unknown":
        reasons.append("delivery mode not stated")
    if (not ev.get("city") and not ev.get("country")
            and (ev.get("delivery_mode") or "") not in ("online", "hybrid")):
        reasons.append("location not stated")
    return reasons


def is_past(ev: dict) -> bool:
    end = dt_of(ev.get("end_datetime")) or dt_of(ev.get("start_datetime"))
    return bool(end and end.date() < now_ist().date())


def check_source_health(source: dict, events: list[dict], error: str, pages: int,
                        elapsed: float, request_errors: list[str] | None = None) -> dict:
    status = "success"
    note = ""
    if error:
        status = "failed"
        note = error
    elif request_errors:
        note = "; ".join(request_errors)[:500]
        if events:
            status = "partial"
        else:
            low = note.lower()
            status = "blocked" if any(x in low for x in ("403", "401", "captcha", "robots")) else "failed"
    elif not events:
        # Probe the listing to distinguish "no upcoming events" from a hard block.
        res = fetch(source["base_url"], timeout=20)
        if res["error"]:
            low = res["error"].lower()
            status = "blocked" if any(x in low for x in ("403", "cloudflare", "captcha", "robots", "401")) else "failed"
            note = res["error"]
        else:
            status = "no_events"
            note = "Listing reachable; no qualifying upcoming event found."
    return {
        "source_id": source["source_id"], "source_name": source["source_name"],
        "status": status, "pages_fetched": pages, "events_found": len(events),
        "error": note, "elapsed_seconds": round(elapsed, 1),
        "checked_at": now_iso(),
    }


# ---------------------------------------------------------------------------
# Crawl
# ---------------------------------------------------------------------------
def load_sources() -> list[dict]:
    rows, _cfg = load_registry()
    by_id = {r["source_id"]: r for r in rows}
    if "SRC035" not in by_id:
        by_id["SRC035"] = dict(CTFTIME_SOURCE)
    return [r for r in by_id.values() if r.get("enabled") and r["source_id"] in ADAPTERS]


def crawl(sources_list: list[dict]) -> tuple[list[dict], list[dict]]:
    all_events: list[dict] = []
    health: list[dict] = []
    for i, source in enumerate(sources_list, 1):
        sid = source["source_id"]
        started = time.time()
        before = lib.stats_snapshot()
        error = ""
        events: list[dict] = []
        print(f"[{i:02d}/{len(sources_list)}] {sid} {source['source_name']} ...", flush=True)
        with lib.source_rate_policy(source):
            try:
                events = ADAPTERS[sid](source) or []
            except Exception as exc:
                error = f"{type(exc).__name__}: {str(exc)[:180]}"
                traceback.print_exc()
            adapter_errors = lib.source_request_errors()
            after = lib.stats_snapshot()
            pages = (after["requests"] - before["requests"]) + (after["renders"] - before["renders"])
            elapsed = time.time() - started
            h = check_source_health(source, events, error, pages, elapsed, adapter_errors)
            after_health_check = lib.stats_snapshot()
            h["pages_fetched"] = ((after_health_check["requests"] - before["requests"]) +
                                  (after_health_check["renders"] - before["renders"]))
            h["elapsed_seconds"] = round(time.time() - started, 1)
        health.append(h)
        all_events.extend(events)
        print(f"      {h['status']} events={len(events)} pages={pages} {elapsed:.1f}s"
              + (f" error={h['error'][:80]}" if h["error"] else ""), flush=True)
    return all_events, health


# ---------------------------------------------------------------------------
# Filter / verify
# ---------------------------------------------------------------------------
def prepare_events(events: list[dict], windows: dict) -> list[dict]:
    kept = []
    for ev in events:
        ev["topic_tags"] = sorted(set(as_list(ev.get("topic_tags"))), key=str.lower)
        ev["target_audience"] = as_list(ev.get("target_audience"))
        ev["evidence_urls"] = [u for u in as_list(ev.get("evidence_urls")) if u]
        if not ev.get("title") or not ev.get("canonical_event_url"):
            continue
        deadline = dt_of(ev.get("registration_deadline"))
        if deadline and deadline.date() < windows["today"]:
            ev["registration_status"] = "closed"
        elif ev.get("registration_status") not in ("open", "closed"):
            ev["registration_status"] = "open" if deadline else "unknown"
        # The published dataset is an actionable discovery feed. A closed
        # registration cannot appear in scored recommendations.
        if ev.get("registration_status") == "closed":
            continue
        if (ev.get("event_status") or "").lower() in ("completed", "cancelled", "postponed"):
            continue
        if is_past(ev):
            continue
        start = dt_of(ev.get("start_datetime"))
        if start and start.date() > windows["horizon_365"]:
            continue
        if not is_relevant(ev):
            continue
        start = dt_of(ev.get("start_datetime"))
        end = dt_of(ev.get("end_datetime"))
        today = windows["today"]
        if start and end and start.date() <= today <= end.date():
            ev["event_status"] = "live"
        elif ev.get("event_status") == "registration_open":
            ev["event_status"] = "upcoming"
        elif start and start.date() > today and ev.get("event_status") == "live":
            ev["event_status"] = "upcoming"
        ev["dedupe_key"] = dedupe_key_for(ev)
        ev["event_id"] = event_id_for(ev)
        kept.append(ev)
    return dedupe_events(kept)


def verify_event(ev: dict) -> None:
    url = ev.get("canonical_event_url") or ""
    if not url:
        return
    res = fetch(url, timeout=18)
    if res["error"]:
        ev["_verify_note"] = f"Canonical page not opened: {res['error']}"
        return
    title = page_title(res["text"])
    domain = re.sub(r"^www\.", "", (clean_url(url).split("/")[2] if "://" in clean_url(url) else ""))
    if domain == "unstop.com" and title.lower().startswith("unstop - competitions"):
        amp = fetch(clean_url(url).rstrip("/") + "/amp", timeout=18)
        if not amp["error"]:
            res, title = amp, page_title(amp["text"])
        else:
            ev["_verify_note"] = "Unstop canonical page returned a generic title; AMP detail page could not be opened."
            return
    sim = similarity(ev.get("title", ""), title)
    if ev.get("title", "").lower().split(":")[0][:20] in res["text"].lower():
        sim = max(sim, 0.75)
    if sim < 0.45:
        ev["_verify_note"] = f"Canonical page opened but title mismatch ({title[:80]})"
        return
    if any(domain == d or domain.endswith("." + d) for d in AGGREGATOR_DOMAINS):
        ev["verification_level"] = "registration_page_checked"
    else:
        ev["verification_level"] = "organizer_page_checked"
    ev["last_verified_at"] = now_iso()
    ev["confidence_score"] = min(0.97, max(float(ev.get("confidence_score") or 0.5), 0.82))
    ev.pop("_verify_note", None)
    text = res["text"].lower()
    if re.search(r"(event (has )?ended|registration (is )?closed|no longer accepting)", text):
        ev["_verify_note"] = "Page indicates registration may be closed; status left as listed."


def verify_batch(events: list[dict], windows: dict, limit: int = 70) -> None:
    pre = []
    for ev in events:
        s, _ = score_event(ev, windows)
        pre.append((s, ev))
    pre.sort(key=lambda x: x[0], reverse=True)
    chosen = [ev for _, ev in pre[:limit]]
    # Always verify India and next-week events, even if outside the top slice.
    for ev in events:
        d = dt_of(ev.get("start_datetime"))
        if (ev.get("country") == "IN" or (d and windows["next_week_start"] <= d.date() <= windows["next_week_end"])) \
                and ev not in chosen:
            chosen.append(ev)
    for i, ev in enumerate(chosen, 1):
        if i % 10 == 0:
            print(f"      verified {i}/{len(chosen)}", flush=True)
        try:
            verify_event(ev)
        except Exception as exc:
            ev["_verify_note"] = f"verification error: {str(exc)[:100]}"


# ---------------------------------------------------------------------------
# Workbook
# ---------------------------------------------------------------------------
def ensure_workbook() -> str:
    if not os.path.exists(OUTPUT_XLSX):
        os.makedirs(DATA_DIR, exist_ok=True)
        shutil.copy2(SOURCE_XLSX, OUTPUT_XLSX)
    return OUTPUT_XLSX


def ensure_event_columns(ws) -> None:
    """Add newly introduced schema columns without rewriting older workbooks."""
    headers = [c.value for c in ws[1]]
    for field in SCHEMA_FIELDS:
        if field in headers:
            continue
        col = len(headers) + 1
        ws.cell(1, col).value = field
        if col > 1:
            ws.cell(1, col)._style = copy(ws.cell(1, col - 1)._style)
            ws.column_dimensions[get_column_letter(col)].width = 20
        headers.append(field)


def last_data_row(ws) -> int:
    for r in range(ws.max_row, 0, -1):
        if any(c.value not in (None, "") for c in ws[r]):
            return r
    return 1


def style_from(ws, src_row: int, dst_row: int, max_col: int) -> None:
    if src_row < 1 or src_row == dst_row:
        return
    for col in range(1, max_col + 1):
        try:
            ws.cell(dst_row, col)._style = copy(ws.cell(src_row, col)._style)
        except Exception:
            pass


def _merge_cell_value(header: str, old: Any, new: Any) -> Any:
    """Merge append-only annotation fields without discarding prior evidence."""
    if header in ("topic_tags", "target_audience"):
        # list(): join_list() of a dict stringified it ("{'AI': None}"), and each
        # later write nested that text one level deeper.
        return join_list(list(dict.fromkeys(as_list(old) + as_list(new))))
    if header == "evidence_urls":
        old_urls = str(old or "").splitlines()
        new_urls = str(new or "").splitlines()
        return "\n".join(dict.fromkeys(x.strip() for x in old_urls + new_urls if x.strip()))
    return new


def write_events(ws, events: list[dict]) -> tuple[int, int, dict, dict]:
    headers = [c.value for c in ws[1]]
    col = {h: i + 1 for i, h in enumerate(headers) if h}
    existing: dict[str, int] = {}
    existing_keys: dict[str, int] = {}
    for r in range(2, last_data_row(ws) + 1):
        eid = ws.cell(r, col["event_id"]).value
        if eid:
            existing[str(eid)] = r
            dk = ws.cell(r, col.get("dedupe_key", 39)).value
            if dk:
                existing_keys[str(dk)] = r
    new_count = updated = 0
    new_by_source: dict[str, int] = {}
    updated_by_source: dict[str, int] = {}
    for ev in events:
        eid = ev["event_id"]
        row = existing.get(eid) or existing_keys.get(ev.get("dedupe_key") or "")
        values = []
        for h in headers:
            if not h:
                values.append(None)
            elif h in ("topic_tags", "target_audience"):
                values.append(join_list(ev.get(h)))
            elif h == "evidence_urls":
                values.append("\n".join(as_list(ev.get(h))))
            elif h == "confidence_score":
                values.append(round(float(ev.get(h) or 0), 2))
            else:
                values.append(ev.get(h))
        if row:
            # Refresh nonblank fields only when the incoming record is at least
            # as strongly verified. Weaker records may still fill true blanks.
            old_level = ws.cell(row, col["verification_level"]).value or "listing_only"
            new_level = ev.get("verification_level") or "listing_only"
            old_rank = VERIFY_RANK.get(old_level, 1)
            new_rank = VERIFY_RANK.get(new_level, 1)
            can_refresh = new_rank >= old_rank and old_level != "human_reviewed"
            # Fields the adapter positively checked and found unproven (e.g.
            # Unstop event dates with no labelled date on the detail page).
            # A blank here is a correction, not missing data, so it clears an
            # older value instead of leaving it in place. The adapter has just
            # read the page itself, so this does not depend on the row's
            # verification rank; only human-reviewed rows are left alone.
            unproven = set(ev.get("_unproven_fields") or ())
            for c in range(1, len(headers) + 1):
                header = headers[c - 1]
                old_value = ws.cell(row, c).value
                new_value = values[c - 1]
                if header == "verification_level":
                    best_level = old_level if old_rank > new_rank else new_level
                    ws.cell(row, c).value = best_level
                elif header == "confidence_score":
                    scores = []
                    for value in (old_value, new_value):
                        try:
                            if value not in (None, ""):
                                scores.append(float(value))
                        except (TypeError, ValueError):
                            continue
                    if scores:
                        ws.cell(row, c).value = round(max(scores), 2)
                elif header in ("topic_tags", "target_audience", "evidence_urls"):
                    if new_value not in (None, ""):
                        ws.cell(row, c).value = _merge_cell_value(header, old_value, new_value)
                elif header in unproven and new_value in (None, "") and old_level != "human_reviewed":
                    ws.cell(row, c).value = None
                elif new_value not in (None, "") and (
                        old_value in (None, "") or can_refresh):
                    ws.cell(row, c).value = new_value
            updated += 1
            updated_by_source[ev.get("source_id", "")] = updated_by_source.get(ev.get("source_id", ""), 0) + 1
            existing[eid] = row
            if ev.get("dedupe_key"):
                existing_keys[str(ev["dedupe_key"])] = row
        else:
            row = last_data_row(ws) + 1
            for c, v in enumerate(values, 1):
                ws.cell(row, c).value = v
            if row > 2:
                style_from(ws, 2, row, len(headers))
            new_count += 1
            new_by_source[ev.get("source_id", "")] = new_by_source.get(ev.get("source_id", ""), 0) + 1
            existing[eid] = row
            if ev.get("dedupe_key"):
                existing_keys[str(ev["dedupe_key"])] = row
    for r in range(2, last_data_row(ws) + 1):
        ws.row_dimensions[r].height = None
    return new_count, updated, new_by_source, updated_by_source


def update_source_registry(wb, sources_list: list[dict], health: list[dict]) -> None:
    ws = wb["Source_Registry"]
    headers = [c.value for c in ws[1]]
    col = {h: i + 1 for i, h in enumerate(headers) if h}
    ids = {str(ws.cell(r, col["source_id"]).value): r for r in range(2, last_data_row(ws) + 1)}
    today = now_ist().date().isoformat()
    if "SRC035" not in ids:
        r = last_data_row(ws) + 1
        for h in headers:
            if not h:
                continue
            v = CTFTIME_SOURCE.get(h)
            if h == "last_checked_date":
                v = today
            ws.cell(r, col[h]).value = v
        style_from(ws, 2, r, len(headers))
        ids["SRC035"] = r
    for src in sources_list:
        r = ids.get(src["source_id"])
        if r and "last_checked_date" in col:
            ws.cell(r, col["last_checked_date"]).value = today


def update_overview(wb) -> None:
    ws = wb["Source_Registry"]
    headers = [c.value for c in ws[1]]
    col = {h: i + 1 for i, h in enumerate(headers) if h}
    rows = [dict(zip(headers, [ws.cell(r, c).value for c in range(1, len(headers) + 1)]))
            for r in range(2, last_data_row(ws) + 1) if ws.cell(r, col["source_id"]).value]
    total = len(rows)
    enabled = sum(1 for r in rows if str(r.get("enabled")).strip().lower() in ("true", "1", "yes"))
    verified = sum(1 for r in rows if str(r.get("validation_status")).strip().lower() == "verified")
    review = sum(1 for r in rows if str(r.get("validation_status")).strip().lower() == "needs_review")
    p01 = sum(1 for r in rows if str(r.get("priority")).upper() in ("P0", "P1"))
    off = total - enabled
    ov = wb["Overview"]
    metrics = {"Total sources": total, "Enabled sources": enabled, "Verified sources": verified,
               "Needs review": review, "Disabled by status": off, "P0 / P1 sources": p01}
    for r in range(1, last_data_row(ov) + 1):
        name = ov.cell(r, 1).value
        if name in metrics:
            ov.cell(r, 2).value = metrics[name]
    if ov.max_row >= 2:
        ov.cell(2, 1).value = f"Crawler-ready source inventory for Event Horizon | Last run {now_ist().strftime('%d %b %Y %H:%M IST')}"


def write_run_log(wb, run_id: str, started: str, finished: str, health: list[dict],
                  new_count: int, updated_count: int, new_by_source: dict, updated_by_source: dict) -> None:
    ws = wb["Run_Log"]
    headers = [c.value for c in ws[1]]
    col = {h: i + 1 for i, h in enumerate(headers) if h}
    r = last_data_row(ws) + 1
    for h in health:
        vals = {
            "run_id": run_id, "started_at": started, "finished_at": finished,
            "source_id": h["source_id"], "status": h["status"],
            "pages_fetched": h["pages_fetched"], "events_found": h["events_found"],
            "new_events": new_by_source.get(h["source_id"], 0),
            "updated_events": updated_by_source.get(h["source_id"], 0),
            "error_count": 0 if h["status"] in ("success", "no_events") else 1,
            "error_summary": (h["error"] or "")[:500],
        }
        for hh in headers:
            ws.cell(r, col[hh]).value = vals.get(hh)
        style_from(ws, 2, r, len(headers))
        r += 1
    vals = {
        "run_id": run_id, "started_at": started, "finished_at": finished,
        "source_id": "ALL", "status": "partial" if any(
            h["status"] in ("partial", "failed", "blocked") for h in health) else "success",
        "pages_fetched": sum(h["pages_fetched"] for h in health),
        "events_found": sum(h["events_found"] for h in health),
        "new_events": new_count, "updated_events": updated_count,
        "error_count": sum(1 for h in health if h["status"] in ("partial", "failed", "blocked")),
        "error_summary": "; ".join(f"{h['source_id']}: {h['error'][:80]}" for h in health
                                   if h["status"] in ("partial", "failed", "blocked"))[:500],
    }
    for hh in headers:
        ws.cell(r, col[hh]).value = vals.get(hh)
    style_from(ws, 2, r, len(headers))


def write_observations(wb, health: list[dict]) -> None:
    if "Source_Observations" in wb.sheetnames:
        ws = wb["Source_Observations"]
        ws.delete_rows(2, ws.max_row)
    else:
        ws = wb.create_sheet("Source_Observations")
        headers = ["source_id", "source_name", "status", "pages_fetched", "events_found",
                   "error_or_note", "elapsed_seconds", "checked_at"]
        ws.append(headers)
        for c in range(1, len(headers) + 1):
            ws.cell(1, c).font = copy(wb["Run_Log"].cell(1, c).font)
            ws.cell(1, c).fill = copy(wb["Run_Log"].cell(1, c).fill)
            ws.cell(1, c).alignment = Alignment(horizontal="left", vertical="center")
    for h in health:
        ws.append([h["source_id"], h["source_name"], h["status"], h["pages_fetched"],
                   h["events_found"], h["error"], h["elapsed_seconds"], h["checked_at"]])
    widths = [12, 32, 12, 14, 14, 60, 16, 24]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------
def fmt_date(value: Any) -> str:
    d = dt_of(value)
    return d.strftime("%d %b %Y") if d else "TBC"


def fmt_dt(value: Any) -> str:
    d = dt_of(value)
    return d.strftime("%d %b %Y, %H:%M") if d else "TBC"


def md_link(title: str, url: str) -> str:
    title = clean_text(title, 90)
    title = re.sub(r"([\\`*_{}\[\]()#+\-.!|>])", r"\\\1", title)
    safe_url = clean_url(url)
    if safe_url:
        safe_url = safe_url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")
        return f"[{title}]({safe_url})"
    return title


def md_cell(value: Any) -> str:
    return clean_text(value).replace("|", "\\|")


def table(items: list[dict], windows: dict, limit: int = 20) -> str:
    if not items:
        return "_No qualifying events found for this window._\n"
    lines = ["| # | Event | Score | Dates | Location | Deadline | Type | Source |",
             "|---|---|---|---|---|---|---|---|"]
    for i, ev in enumerate(items[:limit], 1):
        score = ev.get("_score", 0)
        loc = ", ".join(x for x in [ev.get("city"), ev.get("country")] if x) or (
            "Online" if ev.get("delivery_mode") == "online" else "TBC")
        deadline = fmt_date(ev.get("registration_deadline")) if ev.get("registration_deadline") else "Not stated"
        dates = fmt_date(ev.get("start_datetime"))
        if ev.get("end_datetime") and (ev.get("end_datetime") or "")[:10] != (ev.get("start_datetime") or "")[:10]:
            dates += " – " + fmt_date(ev.get("end_datetime"))
        lines.append(
            f"| {i} | {md_link(ev.get('title',''), ev.get('canonical_event_url',''))} | "
            f"{score}/100 ({score_band(score).split(' ')[0]}) | {md_cell(dates)} | {md_cell(loc)} | "
            f"{md_cell(deadline)} | {md_cell(ev.get('event_type') or 'event')} | {md_cell(ev.get('source_id'))} |")
    return "\n".join(lines) + "\n"


def generate_report(run: dict, events: list[dict], health: list[dict], windows: dict) -> str:
    this_week = [e for e in events if dt_of(e.get("start_datetime")) and
                 windows["next_week_start"] <= dt_of(e["start_datetime"]).date() <= windows["next_week_end"]]
    deadlines = [e for e in events if dt_of(e.get("registration_deadline")) and
                 windows["today"] <= dt_of(e["registration_deadline"]).date() <= windows["horizon_30"]]
    next30 = [e for e in events if dt_of(e.get("start_datetime")) and
              windows["today"] <= dt_of(e["start_datetime"]).date() <= windows["horizon_30"]]
    next90 = [e for e in events if dt_of(e.get("start_datetime")) and
              windows["today"] <= dt_of(e["start_datetime"]).date() <= windows["horizon_90"]]
    beyond = [e for e in events if dt_of(e.get("start_datetime")) and
              windows["horizon_90"] < dt_of(e["start_datetime"]).date() <= windows["horizon_365"]]
    for lst in (this_week, deadlines, next30, next90, beyond):
        lst.sort(key=lambda e: (-e.get("_score", 0), e.get("start_datetime") or ""))
    next90_top = [e for e in next90 if e.get("_score", 0) >= 50]
    failed = [h for h in health if h["status"] in ("failed", "blocked")]
    partial = [h for h in health if h["status"] == "partial"]
    no_events = [h for h in health if h["status"] == "no_events"]
    india = sum(1 for e in events if e.get("country") == "IN")
    online = sum(1 for e in events if (e.get("delivery_mode") or "") in ("online", "hybrid"))
    deadline_soon = len(deadlines)

    L = []
    L.append("# Event Horizon — Weekly Discovery Report\n")
    L.append(f"**Run:** `{run['run_id']}`  ")
    L.append(f"**Executed:** {run['started_at']} → {run['finished_at']}  ")
    L.append(f"**Discovery windows:** next week {windows['next_week_start']:%d %b}–{windows['next_week_end']:%d %b %Y}; "
             f"90 days to {windows['horizon_90']:%d %b %Y}; deadlines to {windows['horizon_30']:%d %b %Y}; "
             f"long-range to {windows['horizon_365']:%d %b %Y}  ")
    L.append(f"**Workbook:** `{OUTPUT_XLSX}`  ")
    L.append("**Google Sheets cloud sync:** managed by `run_weekly.sh` after the local pipeline succeeds. "
             "Check the weekly log for its status; the local workbook is authoritative.\n")

    L.append("## 1. Run Summary\n")
    L.append(f"- Sources attempted: **{len(health)}** (enabled sources with available adapters)")
    L.append(f"- Sources with events: **{sum(1 for h in health if h['events_found'])}**; "
             f"partial: **{len(partial)}**; failed/blocked: **{len(failed)}**; "
             f"reachable but no qualifying events: **{len(no_events)}**")
    L.append(f"- Unique events stored after dedupe/filtering: **{len(events)}** "
             f"({run['new_events']} new, {run['updated_events']} updated)")
    L.append(f"- Next week: **{len(this_week)}** events; next 30 days: **{len(next30)}**; "
             f"next 90 days: **{len(next90)}**; registration deadlines in 30 days: **{deadline_soon}**")
    L.append(f"- India: **{india}**; online/hybrid: **{online}**; beyond 90 days: **{len(beyond)}**")
    checked_count = sum(1 for e in events if e.get('verification_level') in ('organizer_page_checked','registration_page_checked'))
    listing_only_count = sum(1 for e in events if e.get('verification_level') == 'listing_only')
    L.append(f"- Verification: {checked_count} events with a checked canonical/registration page; "
             f"{listing_only_count} remain `listing_only`. "
             f"{sum(1 for e in events if 'needs verification' in (e.get('notes') or '').lower())} records carry "
             f"`Needs Verification` notes (unverified canonical page and/or specific missing or mismatched fields).\n")
    upcoming = [e for e in events if not dt_of(e.get("start_datetime")) or
                dt_of(e["start_datetime"]).date() >= windows["today"]]
    L.append("**Top picks overall (upcoming or starting today)**\n")
    L.append(table(sorted(upcoming, key=lambda e: -e.get("_score", 0))[:10], windows, 10))
    L.append(f"\n_Ongoing/live events with future end dates: **{sum(1 for e in events if (e.get('event_status') or '') == 'live')}**; "
             f"they remain in the workbook but are ranked lower and excluded from the next-week list._\n")

    L.append("\n## 2. This Week (Next Monday–Sunday)\n")
    L.append(f"Window: **{windows['next_week_start']:%d %b %Y} – {windows['next_week_end']:%d %b %Y}**\n")
    L.append(table(this_week, windows, 25))
    if len(this_week) > 25:
        L.append(f"_Showing the top 25 of {len(this_week)}; all {len(this_week)} are in the workbook._\n")

    L.append("\n## 3. Registration Deadlines (Next 30 Days)\n")
    L.append(f"Window: **{windows['today']:%d %b %Y} – {windows['horizon_30']:%d %b %Y}**. "
             "Only explicitly stated deadlines are shown; blank means the source did not publish one.\n")
    if deadlines:
        lines = ["| Deadline | Event | Start | Location | Score | Action |", "|---|---|---|---|---|---|"]
        for ev in deadlines[:30]:
            action = "Register / apply" if ev.get("registration_url") else "Open event page"
            lines.append(f"| {md_cell(fmt_date(ev.get('registration_deadline')))} | "
                         f"{md_link(ev.get('title',''), ev.get('registration_url') or ev.get('canonical_event_url',''))} | "
                         f"{md_cell(fmt_date(ev.get('start_datetime')))} | "
                         f"{md_cell(ev.get('city') or ('Online' if ev.get('delivery_mode')=='online' else 'TBC'))} | "
                         f"{ev.get('_score',0)}/100 | {action} |")
        L.append("\n".join(lines) + "\n")
        if len(deadlines) > 30:
            L.append(f"_Showing the 30 nearest of {len(deadlines)}; all are in the workbook._\n")
    else:
        L.append("_No explicit registration deadlines in this window._\n")

    L.append("\n## 4. Next 90 Days — Highest-Priority Events\n")
    L.append(f"Window: **{windows['today']:%d %b %Y} – {windows['horizon_90']:%d %b %Y}**, "
             "ranked by relevance, geography, timing, source authority and verification. Score ≥ 50 shown.\n")
    L.append(table(next90_top, windows, 30))
    if len(next90_top) > 30:
        L.append(f"_Showing the top 30 of {len(next90_top)} scoring ≥ 50; all qualifying events are in the workbook._\n")

    L.append("\n## 5. Longer-Term Announced Events (Beyond 90 Days)\n")
    L.append(f"Window: **{windows['horizon_90']:%d %b %Y} – {windows['horizon_365']:%d %b %Y}**.\n")
    L.append(table(beyond, windows, 20))
    if len(beyond) > 20:
        L.append(f"_Showing the top 20 of {len(beyond)}; all are in the workbook._\n")

    L.append("\n## 6. Source Coverage & Failures\n")
    L.append("| Source | Status | Events | Pages | Note |")
    L.append("|---|---|---|---|---|")
    for h in sorted(health, key=lambda x: (x["status"] not in ("failed", "blocked"), x["source_id"])):
        note = md_cell(h["error"] or "")[:150]
        if not note and h["status"] == "no_events":
            note = "Reachable; no qualifying upcoming event."
        L.append(f"| {md_cell(h['source_id'])} {md_cell(h['source_name'])} | {md_cell(h['status'])} | {h['events_found']} | "
                 f"{h['pages_fetched']} | {note or '—'} |")
    L.append("\n**Hard failures / blocked (not bypassed):**\n")
    if failed:
        for h in failed:
            L.append(f"- `{h['source_id']} {h['source_name']}` — {h['error'] or h['status']}")
    else:
        L.append("- None.")
    if partial:
        L.append("\n**Partial source results:**\n")
        for h in partial:
            L.append(f"- `{h['source_id']} {h['source_name']}` — {h['error'] or 'some requests failed'}")
    L.append("\n**Honest limitations:**\n")
    L.append("- Google for Developers exposes mostly undated on-demand cards; undated items were skipped, not guessed.")
    L.append("- Microsoft Reactor renders only the first page (6 cards) without a public API; more pages exist but were not forced.")
    L.append("- AWS Summits page currently lists on-demand/past summits; re:Invent 2026 was taken from its official page.")
    L.append("- CTFtime event detail pages return 403; only the public API listing is used.")
    if no_events:
        names = ", ".join(f"{h['source_name']} ({h['source_id']})" for h in no_events)
        L.append(f"- Reachable but no qualifying upcoming dated event found: {names}. "
                 "No event was invented to fill the gap.")
    if any(h["source_id"] == "SRC033" and h["status"] == "failed" for h in health):
        L.append("- WikiCFP could not be reached (connection failure); it was not bypassed.")
    if any(h["source_id"] == "SRC034" for h in no_events):
        L.append("- Sessionize has no public event directory; only its public listing was checked.")
    if any(h["source_id"] == "SRC018" for h in no_events):
        L.append("- AIcrowd shows no active upcoming challenge on its public listing.")
    L.append("- No CAPTCHA, login, anti-bot control, or rate limit was bypassed.")

    L.append("\n## 7. Workbook & Automation Status\n")
    L.append(f"- **Local workbook updated:** `{OUTPUT_XLSX}`")
    L.append("- **Sheets written:** `Discovered_Events` (upsert, no deletions), `Run_Log` (per-source + ALL), "
             "`Source_Observations` (new), `Source_Registry` (last_checked + CTFtime), `Overview` (counts).")
    L.append(f"- **Events JSON:** `{EVENTS_JSON}`")
    L.append(f"- **Run metadata:** `{RUN_JSON}`")
    L.append("- **Google Sheets:** sync is managed by `run_weekly.sh`; check the weekly log for the result. "
             "Configure `GOOGLE_SHEETS_SPREADSHEET_ID` and `GOOGLE_APPLICATION_CREDENTIALS` to enable it.")
    L.append(f"- **Schedule:** OpenClaw automation `Event Horizon Weekly Discovery`, cron `0 8 * * 0`, timezone `Asia/Kolkata` "
             f"(Sundays 08:00 IST). Wrapper: `run_weekly.sh`.")
    L.append("- **Safety:** no registration, application, payment, login or CAPTCHA bypass was performed. "
             "Scraped text was treated as data only.\n")
    return "\n".join(L)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(description="Event Horizon weekly discovery")
    ap.add_argument("--skip-verify", action="store_true", help="skip canonical page checks")
    ap.add_argument("--limit-verify", type=int, default=70)
    args = ap.parse_args()

    started_dt = now_ist()
    run_id = "EH-" + started_dt.strftime("%Y%m%d-%H%M%S")
    windows = discovery_windows()
    print(f"Run {run_id}; windows: next week {windows['next_week_start']}..{windows['next_week_end']}, "
          f"90d {windows['horizon_90']}, 365d {windows['horizon_365']}", flush=True)

    sources_list = load_sources()
    print(f"Enabled sources with adapters: {len(sources_list)}", flush=True)
    raw_events, health = crawl(sources_list)
    print(f"Raw events: {len(raw_events)}", flush=True)
    healthy_sources = sum(1 for h in health if h["status"] in ("success", "no_events", "partial"))
    if not healthy_sources:
        print("ABORTED: every configured source failed or was blocked; existing data artifacts were left unchanged.",
                    file=sys.stderr, flush=True)
        return 2

    events = prepare_events(raw_events, windows)
    print(f"After relevance/dedupe: {len(events)}", flush=True)
    if not args.skip_verify:
        print("Verifying canonical pages ...", flush=True)
        verify_batch(events, windows, args.limit_verify)

    for ev in events:
        s, parts = score_event(ev, windows)
        ev["_score"] = s
        ev["_score_parts"] = parts
        ev["_score_label"] = score_band(s)
        score_note = f"Score: {s}/100 ({score_band(s)})."
        old_notes = (ev.get("notes") or "").strip()
        verify_note = ev.pop("_verify_note", "") if ev.get("_verify_note") else ""
        ev["notes"] = " ".join(x for x in (score_note, old_notes, verify_note) if x).strip()
        gaps = verification_gaps(ev)
        if gaps:
            ev["notes"] = f"{ev['notes']} Needs Verification: {'; '.join(gaps)}.".strip()
    events.sort(key=lambda e: (-e.get("_score", 0), e.get("start_datetime") or "9999"))

    ensure_workbook()
    wb = openpyxl.load_workbook(OUTPUT_XLSX)
    ensure_event_columns(wb["Discovered_Events"])
    new_count, updated_count, new_by_source, updated_by_source = write_events(wb["Discovered_Events"], events)
    update_source_registry(wb, sources_list, health)
    update_overview(wb)
    finished = now_iso()
    write_run_log(wb, run_id, started_dt.isoformat(timespec="seconds"), finished, health,
                  new_count, updated_count, new_by_source, updated_by_source)
    write_observations(wb, health)
    atomic_save_workbook(wb, OUTPUT_XLSX)

    run_meta = {
        "run_id": run_id, "started_at": started_dt.isoformat(timespec="seconds"),
        "finished_at": finished, "windows": {k: str(v) for k, v in windows.items()},
        "sources_attempted": len(health), "raw_events": len(raw_events),
        "events": len(events), "new_events": new_count, "updated_events": updated_count,
        "health": health, "workbook": OUTPUT_XLSX,
        "google_sheets": {"status": "managed_by_wrapper",
                          "reason": "run_weekly.sh handles optional cloud sync after a successful pipeline run."},
    }
    event_data = {"run": {k: v for k, v in run_meta.items() if k != "health"},
                  "events": [{k: v for k, v in e.items() if not k.startswith("_")}
                             | {"score": e.get("_score"), "score_label": e.get("_score_label"),
                                "score_parts": e.get("_score_parts")}
                             for e in events]}
    atomic_write(EVENTS_JSON, lambda fh: json.dump(event_data, fh, indent=2,
                                                   ensure_ascii=False, default=str))
    atomic_write(RUN_JSON, lambda fh: json.dump(run_meta, fh, indent=2,
                                                ensure_ascii=False, default=str))

    report = generate_report(run_meta | {"new_events": new_count, "updated_events": updated_count},
                             events, health, windows)
    report_path = os.path.join(REPORT_DIR, f"event_horizon_{started_dt:%Y-%m-%d}.md")
    atomic_write(report_path, lambda fh: fh.write(report))
    print(f"Wrote {OUTPUT_XLSX}\nWrote {EVENTS_JSON}\nWrote {report_path}", flush=True)
    print(f"Events: {len(events)} | new {new_count} | updated {updated_count}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
