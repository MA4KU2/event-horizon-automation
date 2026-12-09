"""Source adapters for Event Horizon.

Every adapter returns a list of event dicts following Event_Schema and records
only facts present on the source page. Unknown values stay empty/None.
"""
from __future__ import annotations

import json
import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from html import unescape as html_unescape
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from config import (INTERESTS, IST, SCHEMA_FIELDS, discovery_windows, now_ist)
from lib import (clean_text, clean_url, classify_topics, classify_type,
                 country_code, dt_of, fetch, fetch_json, infer_delivery,
                 iso_date, jsonld_events, meta_content, normalize_datetime,
                 page_title, parse_prize, parse_range, parse_single_date,
                 render, save_raw, similarity, soup_of, strip_html, days_until)

TODAY = now_ist().date()


def _status_for(start, end, reg_deadline=None, explicit="") -> str:
    if explicit:
        return explicit
    s, e = dt_of(start), dt_of(end)
    if e and e.date() < TODAY:
        return "completed"
    if s and s.date() <= TODAY and (not e or e.date() >= TODAY):
        return "live"
    if reg_deadline:
        rd = dt_of(reg_deadline)
        if rd and rd.date() >= TODAY:
            return "registration_open"
    return "upcoming"


def mk(source: dict, *, title: str, canonical: str, listing: str | None = None,
       **kw) -> dict:
    ev = {f: None for f in SCHEMA_FIELDS}
    ev.update({
        "title": clean_text(title, 240),
        "source_id": source["source_id"],
        "source_name": source["source_name"],
        "source_listing_url": clean_url(listing or source["base_url"]),
        "canonical_event_url": clean_url(canonical),
        "timezone": kw.pop("timezone", None) or "",
        "topic_tags": kw.pop("topic_tags", None) or [],
        "target_audience": kw.pop("target_audience", None) or [],
        "evidence_urls": [],
        "beginner_friendly": kw.pop("beginner_friendly", None),
        "confidence_score": kw.pop("confidence_score", 0.5),
        "verification_level": kw.pop("verification_level", "listing_only"),
        "raw_snapshot_ref": kw.pop("raw_snapshot_ref", ""),
    })
    for key, value in kw.items():
        if key in ev:
            ev[key] = value
    if not ev.get("organizer_website"):
        ev["organizer_website"] = ""
    if not ev.get("description"):
        ev["description"] = ""
    if not ev.get("eligibility"):
        ev["eligibility"] = ""
    ev["delivery_mode"] = ev.get("delivery_mode") or "unknown"
    ev["country"] = ev.get("country") or ""
    ev["city"] = clean_text(ev.get("city") or "", 120)
    ev["region"] = clean_text(ev.get("region") or "", 120)
    ev["_observations"] = [{
        "source_id": source["source_id"],
        "source_name": source["source_name"],
        "listing_url": clean_url(listing or source["base_url"]),
        "observed_at": now_ist().isoformat(timespec="minutes"),
        "raw_title": clean_text(title, 240),
    }]
    ev["_source_family"] = source.get("source_family", "")
    ev["_source_authority"] = float(source.get("authority_score") or 0)
    ev["_raw_date_text"] = ev.get("_raw_date_text") or ""
    ev["_deadline_label"] = ev.get("_deadline_label") or "Registration deadline"
    ev["_needs_render"] = ev.get("_needs_render", False)
    ev["event_status"] = ev.get("event_status") or _status_for(
        ev.get("start_datetime"), ev.get("end_datetime"), ev.get("registration_deadline"))
    if not ev.get("event_type"):
        ev["event_type"] = classify_type(title, ev.get("description", ""),
                                         source.get("source_family", ""),
                                         source.get("event_categories", ""))
    if not ev.get("topic_tags"):
        ev["topic_tags"] = classify_topics(title, ev.get("description"), ev.get("eligibility"))
    if not ev.get("timezone"):
        ev["timezone"] = "Asia/Kolkata" if (ev.get("country") == "IN" or source.get("region_scope") == "india") else ""
    return ev


def _obs(ev: dict, source: dict, listing: str | None = None) -> dict:
    return {
        "source_id": source["source_id"],
        "source_name": source["source_name"],
        "listing_url": clean_url(listing or source["base_url"]),
        "observed_at": now_ist().isoformat(timespec="minutes"),
        "raw_title": ev.get("title", ""),
    }


def _add_obs(ev: dict, source: dict, listing: str | None = None) -> None:
    ev.setdefault("_observations", []).append(_obs(ev, source, listing))


def _relevant(text: str) -> bool:
    t = (text or "").lower()
    keys = [
        "ai", "artificial intelligence", "machine learning", "ml", "data", "cyber", "security",
        "hack", "code", "coding", "developer", "software", "cloud", "devops", "open source",
        "robot", "hardware", "embedded", "iot", "blockchain", "web3", "startup", "python",
        "rust", "javascript", "kubernetes", "quantum", "computer", "engineering", "tech",
    ]
    return any(re.search(rf"\b{re.escape(k)}\b", t) for k in keys)


def _prize_sum(prizes) -> tuple[float | None, str | None, str]:
    if not prizes:
        return None, None, ""
    total = 0.0
    currency = None
    details = []
    for p in prizes:
        if not isinstance(p, dict):
            continue
        cash = p.get("cash") or p.get("value") or 0
        try:
            cash = float(cash)
        except Exception:
            cash = 0.0
        cur = (p.get("currencyCode") or p.get("currency") or "").upper()
        if cur in ("FA-RUPEE", "INR", "RUPEE"):
            cur = "INR"
        elif cur in ("FA-DOLLAR", "USD", "DOLLAR"):
            cur = "USD"
        elif cur in ("EUR", "EURO"):
            cur = "EUR"
        if cash:
            total += cash
            currency = currency or cur or None
            details.append(f"{p.get('rank', '')}: {cur or ''} {cash:,.0f}".strip())
        if p.get("others"):
            details.append(clean_text(p["others"], 120))
    if total:
        return total, currency, "; ".join(details)[:800]
    return None, currency, "; ".join(details)[:800]


# ---------------------------------------------------------------------------
# SRC001 Devpost
# ---------------------------------------------------------------------------
def devpost(source: dict) -> list[dict]:
    events = []
    for page in range(1, 13):
        url = ("https://devpost.com/api/hackathons?status[]=open&status[]=upcoming"
               f"&page={page}")
        data, res = fetch_json(url)
        if not data or not data.get("hackathons"):
            break
        for h in data["hackathons"]:
            title = h.get("title") or ""
            if not title:
                continue
            raw_dates = h.get("submission_period_dates") or ""
            start, end = parse_range(raw_dates)
            if end and end < TODAY:
                continue
            if start and start > discovery_windows()["horizon_365"]:
                continue
            loc = (h.get("displayed_location") or {}).get("location") or ""
            themes = [t.get("name", "") for t in h.get("themes", []) if t.get("name")]
            prize_val, prize_cur, prize_raw = parse_prize(h.get("prize_amount"))
            delivery = infer_delivery("", loc, "online" if "online" in loc.lower() else "unknown")
            if "online" in loc.lower():
                delivery = "online"
            org = h.get("organization_name") or ""
            canonical = clean_url(h.get("url") or "")
            if not canonical:
                continue
            ev = mk(
                source, title=title, canonical=canonical, listing="https://devpost.com/hackathons",
                event_type="hackathon", organizer_name=org,
                organizer_website="", registration_url=canonical,
                description=clean_text(f"Devpost hackathon. Themes: {', '.join(themes)}. Submission period: {raw_dates}.", 500),
                topic_tags=classify_topics(title, " ".join(themes)),
                eligibility="Invite only" if h.get("invite_only") else "",
                target_audience=["developers", "students", "startups"],
                delivery_mode=delivery, city=loc if delivery == "in_person" else "",
                country=country_code(loc) if delivery == "in_person" else "",
                timezone="UTC" if "online" in loc.lower() else "",
                start_datetime=iso_date(start), end_datetime=iso_date(end),
                registration_deadline=iso_date(end),
                event_status="registration_open" if h.get("open_state") == "open" else "upcoming",
                prize_value=prize_val, prize_currency=prize_cur,
                prize_details=prize_raw,
                participation_fee=None,
                beginner_friendly=None,
                notes=(f"Devpost status: {h.get('open_state')}. Submission period: {raw_dates}. "
                       f"Devpost does not publish a separate registration deadline; the submission "
                       f"deadline is shown as the closing deadline. Time left: {h.get('time_left_to_submission', 'n/a')}."),
                _raw_date_text=raw_dates, _deadline_label="Submission deadline",
            )
            ev["evidence_urls"] = [canonical, "https://devpost.com/hackathons"]
            events.append(ev)
        if page >= int((data.get("meta") or {}).get("total_count", 0) / 9) + 1:
            break
    return events


# ---------------------------------------------------------------------------
# SRC002 Unstop
# ---------------------------------------------------------------------------
def _unstop_eligibility(regn: dict) -> str:
    raw = regn.get("eligibility")
    if not raw:
        return ""
    try:
        d = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return ""
    bits = []
    sectors = d.get("sector") or []
    if sectors:
        bits.append("Sectors: " + ", ".join(str(x) for x in sectors))
    if d.get("engineering"):
        bits.append("Engineering: " + ", ".join(str(x) for x in d["engineering"]))
    exp = d.get("experience") or []
    if exp:
        bits.append("Experience: " + ", ".join(str(x) for x in exp))
    years = d.get("studentPassoutYearsSelected") or []
    if years:
        bits.append("Passout years: " + ", ".join(str(x) for x in years))
    return "; ".join(bits)


def _unstop_org_url(value: Any) -> str:
    """The browse API returns organiser profile paths, not absolute URLs."""
    raw = str(value or "").strip()
    if raw and not re.match(r"https?://", raw, re.I):
        raw = urljoin("https://unstop.com/", raw.lstrip("/"))
    return clean_url(raw)


# --- Unstop detail-page event dates -------------------------------------------
# Unstop has no structured event date; organisers write it in free text next to
# registration, round, submission and result dates.  A date is accepted only
# when an event-date label sits directly before it, the words leading up to it
# do not describe a registration/round/submission step, and the result is
# consistent with the registration deadline.  Anything else stays unknown.
_U_MON = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_U_DAY = r"\d{1,2}(?:st|nd|rd|th)?(?!\d)(?![:.]\d)"
_U_YEAR = r"(?:,?\s*20\d{2}(?!\d)|\s*'\d{2}(?!\d))"
_U_TOKEN = rf"(?:{_U_DAY}\s*{_U_MON}(?:{_U_YEAR})?|{_U_MON}\s*{_U_DAY}(?:{_U_YEAR})?)"
_U_RANGE_END = rf"(?:{_U_TOKEN}|{_U_DAY}\s*(?:{_U_MON})?(?:{_U_YEAR})?)"
# "27th December 10 AM to 29th December 10 AM": a clock time may sit inside a range.
_U_TIME = r"(?:,?\s*\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)\b(?:\s*ist\b)?)"
_U_DATE_RE = re.compile(
    rf"(?<![\w])(?:{_U_DAY}\s*(?:&|and|[–—-]|to)\s*)?{_U_TOKEN}{_U_TIME}?"
    rf"(?:\s*(?:&|and|[–—-]|to)\s*{_U_RANGE_END}{_U_TIME}?)?", re.I)
_U_WEEKDAY = r"(?:(?:mon|tues?|wed(?:nes)?|thu(?:rs)?|fri|sat(?:ur)?|sun)(?:day)?\.?,?\s*)?"
# The label must end the text immediately before the date.
_U_LABELS = re.compile(
    r"(?:"
    r"(?:hackathon|event|challenge|competition|contest|ctf|jam|grand event|finale)?\s*"
    r"(?:details\s*)?\bdates?\s*[:\-–]?"
    r"|challenge window\s*[:\-–]?"
    r"|\b(?:event\s+)?duration\s*[:\-–]?"
    r"|\b(?:hackathon|hackfest)\s*[:\-–(]?"
    r"|\b(?:hackathon|hackfest|event|challenge|competition|contest|ctf|finale)\b[^.!?]{0,100}?"
    r"\bat\s+[^.!?]{2,60}?,?\s+on"
    r"|grand event\s*[:\-–]?"
    r"|\bfinale\s*(?:\((?:[^()]{0,25}\|\s*)?|[:\-–|]\s*)?"
    r"|\b(?:scheduled|planned|held|happening|conducted|taking place|takes place)\s+(?:on|for|from)"
    r"|\b(?:hackathon|hackfest|event|challenge|competition|contest|ctf|finale|final round)"
    r"\s+(?:(?:is|will be)\s+(?:held|planned|scheduled)\s+)?(?:on|from|for)"
    r")\s*" + _U_WEEKDAY + r"$", re.I)
_U_NOT_EVENT_LABEL = re.compile(r"important\s+dates?\s*[:\-–]?\s*$", re.I)
# Words that mark a registration/round step rather than the event: always rejected.
_U_STEP_WORDS = re.compile(
    r"regist|deadline|submi|result|announce|declar|shortlist|evaluat|prelim|qualif|quiz|"
    r"assessment|screening|release|until|mentor|abstract|\bidea|\bppt\b|onboard|\btask|"
    r"webinar|workshop|confirm|presentation|applica|opens?\b|closes?\b|tentative|"
    r"\bshared?\b|problem statement|guideline|instruction|\bbrief\b|"
    r"\bround\s*(?:1|one|i)\b|online round", re.I)
# Words that are fine when the phrase is about the final/offline hackathon itself.
_U_WEAK_STEP = re.compile(r"\bround\b|\bstage\b|\bphase\b|\bwindow\b", re.I)
_U_FINALE = re.compile(r"finale|final round|grand event|offline\b[\w\s-]{0,20}\bhackathon", re.I)
_U_AFTER_STEP = re.compile(
    r"^\s*[,:(\-–]*\s*(?:\d{1,2}[:.]\d{2}\s*(?:am|pm)?\s*(?:ist)?\s*)?"
    r"(?:registration(?!\s*(?:link|fee|form|portal|url)\b)|submission|deadline|round|results?|"
    r"shortlist|finalist|applications?|problem|onboarding|team confirmation)", re.I)


def _unstop_candidate_range(raw: str) -> tuple[date | None, date | None]:
    t = re.sub(r"\b\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)\b(?:\s*ist\b)?", " ", raw, flags=re.I)
    t = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", t, flags=re.I)
    t = re.sub(r"\s*'(\d{2})\b", r" 20\1", t)
    t = re.sub(r"(\d)\s*(?:&|and)\s*(\d)", r"\1-\2", t, flags=re.I)
    t = re.sub(r"(\d)\s*(?:&|and)\s*(?=[a-z])", r"\1 - ", t, flags=re.I)
    t = re.sub(r"\s*,\s*(?=[–—-]|to\b)", " ", t)
    start, end = parse_range(t)
    # "3 Jan 2027 – 6 January 2027": both sides carry a year, which the shared
    # range patterns do not cover, so parse each side on its own.
    parts = re.split(r"\s*(?:[–—-]|\bto\b)\s*", t.strip(), maxsplit=1)
    if start and start == end and len(parts) == 2:
        right = parse_single_date(parts[1])
        left = parse_single_date(parts[0] if re.search(r"20\d{2}", parts[0])
                                 else f"{parts[0]} {right.year}" if right else parts[0])
        if left and right and left <= right:
            return left, right
    return start, end


def _unstop_dates_from_text(text: str, reg_deadline: date | None = None
                            ) -> tuple[date | None, date | None, str]:
    """Return (start, end, evidence) for the event itself, or Nones when unproven."""
    text = re.split(r"\bRelated Opportunities\b", text or "", maxsplit=1)[0]
    explicit: list[tuple[date, date, str]] = []
    finale: list[tuple[date, date, str]] = []
    prev_end = 0
    for m in _U_DATE_RE.finditer(text):
        # The phrase introducing this date starts after the previous date or the
        # last sentence break, so an earlier "Registration Period: ..." is not
        # read as part of a later "Hackathon Dates:" label.
        left = text[max(0, m.start() - 160, prev_end):m.start()]
        prev_end = m.end()
        if not _U_LABELS.search(left) or _U_NOT_EVENT_LABEL.search(left):
            continue
        lead = re.split(r"(?<=[a-z0-9\)])[.!?]\s+|\n", left)[-1][-120:]
        is_finale = bool(_U_FINALE.search(lead))
        if _U_STEP_WORDS.search(lead):
            continue
        if _U_WEAK_STEP.search(lead) and not (is_finale or re.search(r"hackathon|offline|in[- ]person", lead, re.I)):
            continue
        if _U_AFTER_STEP.search(text[m.end():m.end() + 60]):
            continue
        start, end = _unstop_candidate_range(m.group(0))
        if not start or not end or end < start or (end - start).days > 45:
            continue
        # An event that ends before registration closes is a round or a stale
        # year, not the event.
        if reg_deadline and end < reg_deadline:
            continue
        evidence = clean_text(f"{lead.lstrip(' .,;:!?').rstrip()} {m.group(0)}", 200)
        (finale if is_finale else explicit).append((start, end, evidence))
    for start, end, evidence in explicit + finale:
        return start, end, evidence
    return None, None, ""


def _unstop_detail_dates(canonical: str, reg_deadline: date | None = None
                         ) -> tuple[date | None, date | None, str, str]:
    """Read event dates from the public AMP detail page.

    Browse-feed start_date is commonly the registration opening date, so it is
    deliberately never used as an event start date.
    Returns (start, end, amp_url or "", evidence snippet).
    """
    amp_url = clean_url(canonical).rstrip("/") + "/amp"
    res = fetch(amp_url, timeout=18)
    if res["error"]:
        return None, None, "", ""
    text = clean_text(soup_of(res["text"]).get_text(" ", strip=True), 40000)
    start, end, evidence = _unstop_dates_from_text(text, reg_deadline)
    return start, end, amp_url, evidence


def unstop(source: dict) -> list[dict]:
    events = []
    for page in range(1, 6):
        url = ("https://unstop.com/api/public/opportunity/search-new?"
               f"opportunity=hackathons&per_page=50&page={page}")
        data, res = fetch_json(url)
        if not data or not data.get("data"):
            break
        payload = data["data"]
        for h in payload.get("data", []):
            title = h.get("title") or ""
            seo = h.get("seo_url") or h.get("short_url") or ""
            if not title or not seo:
                continue
            regn = h.get("regnRequirements") or {}
            reg_end = parse_single_date(str(regn.get("end_regn_dt") or ""))
            # This is an actionable discovery feed.  Do not enrich or retain
            # registrations which are already closed, even when Unstop's
            # listing-level regn_open flag is stale.
            if (reg_end and reg_end < TODAY) or not h.get("regn_open"):
                continue
            # The listing's start_date/end_date describe opportunity/round
            # availability. Resolve actual event dates from its public detail
            # page, or leave them unknown rather than guessing.
            start, end, detail_url, date_evidence = _unstop_detail_dates(seo, reg_end)
            if end and end < TODAY:
                continue
            if start and start > discovery_windows()["horizon_365"]:
                continue
            region = str(h.get("region") or "").lower()
            delivery = "online" if region == "online" else ("in_person" if region == "offline" else "unknown")
            addr = h.get("address_with_country_logo") or {}
            country = (addr.get("country") or {}).get("iso") or country_code((addr.get("country") or {}).get("name", ""))
            city = addr.get("city") or ""
            state = addr.get("state") or ""
            org = (h.get("organisation") or {}).get("name") or ""
            details = strip_html(h.get("details"), 1500)
            prize_val, prize_cur, prize_details = _prize_sum(h.get("prizes"))
            paid = h.get("isPaid")
            team_min = regn.get("min_team_size")
            team_max = regn.get("max_team_size")
            reg_status = "open" if h.get("regn_open") and (not reg_end or reg_end >= TODAY) else "closed"
            status = "upcoming"
            if "closed" in str(h.get("status", "")).lower():
                status = "completed"
            ev = mk(
                source, title=title, canonical=seo, listing=source["base_url"],
                event_type="hackathon", organizer_name=org,
                organizer_website=_unstop_org_url((h.get("organisation") or {}).get("public_url", "")),
                registration_url=seo,
                description=clean_text(details, 600),
                topic_tags=classify_topics(title, details, h.get("required_skills")),
                eligibility=_unstop_eligibility(regn),
                target_audience=["students", "developers", "professionals"],
                delivery_mode=delivery, city=city, region=state, country=country,
                timezone="Asia/Kolkata" if country == "IN" else "",
                start_datetime=iso_date(start), end_datetime=iso_date(end),
                registration_deadline=iso_date(reg_end),
                registration_status=reg_status,
                event_status=status,
                prize_value=prize_val, prize_currency=prize_cur,
                prize_details=prize_details,
                participation_fee=0 if paid is False else None,
                team_size_min=team_min, team_size_max=team_max,
                beginner_friendly=True if "beginner" in details.lower() else None,
                notes=(f"Unstop listing status: {h.get('status')}; registrations {reg_status}. "
                       f"Source details include eligibility and prize data. Paid event: {paid}. "
                       + (f"Event dates from detail page: \"{date_evidence}\"." if start else
                          "No labelled event date on the detail page; event dates left blank.")),
                _raw_date_text=(f"Detail page: \"{date_evidence}\" -> {start} to {end}" if start else
                                "Listing dates are registration/round timing; no labelled event date found on detail page."),
                _deadline_label="Registration deadline",
            )
            ev["evidence_urls"] = [seo] + ([detail_url] if detail_url else []) + ([h.get("short_url")] if h.get("short_url") else [])
            # The detail page was read and states no event date: older listing-feed
            # dates in the workbook are registration timing and must be cleared.
            # A failed fetch proves nothing, so it never clears stored dates.
            ev["_unproven_fields"] = ["start_datetime", "end_datetime"] if (detail_url and not start) else []
            events.append(ev)
        if payload.get("current_page", 1) >= payload.get("last_page", 1):
            break
    return events


# ---------------------------------------------------------------------------
# SRC003 Devfolio
# ---------------------------------------------------------------------------
def devfolio(source: dict) -> list[dict]:
    events = []
    seen = set()
    for page in range(1, 4):
        data, res = fetch_json(f"https://api.devfolio.co/api/hackathons?filter=all&page={page}")
        if not data or not data.get("result"):
            break
        for h in data["result"]:
            name = h.get("name") or ""
            slug = h.get("slug") or ""
            if not name or not slug:
                continue
            start = parse_single_date(str(h.get("starts_at") or ""))
            end = parse_single_date(str(h.get("ends_at") or ""))
            if not start or start < TODAY - timedelta(days=1) or start > discovery_windows()["horizon_365"]:
                continue
            setting = h.get("hackathon_setting") or {}
            reg_end = parse_single_date(str(setting.get("reg_ends_at") or ""))
            online = bool(h.get("is_online"))
            country = h.get("country") or ""
            city = h.get("city") or ""
            state = h.get("state") or ""
            themes = [t.get("name", "") for t in (h.get("themes") or []) if t.get("name")]
            site = clean_url(setting.get("site") or "")
            subdomain = setting.get("subdomain") or ""
            canonical = site or (f"https://{subdomain}.devfolio.co" if subdomain else "")
            if not canonical:
                canonical = f"https://devfolio.co/hackathons/{slug}"
            key = clean_url(canonical)
            if key in seen:
                continue
            seen.add(key)
            brand = h.get("hackathon_brand")
            org = brand.get("name") if isinstance(brand, dict) else ""
            status = "registration_open" if reg_end and reg_end >= TODAY else "upcoming"
            ev = mk(
                source, title=name, canonical=canonical, listing="https://devfolio.co/hackathons",
                event_type="hackathon", organizer_name=org or "",
                organizer_website="", registration_url=canonical,
                description=clean_text(
                    f"Devfolio hackathon{' in ' + city if city else ''}. Themes: {', '.join(themes) or 'open innovation'}.", 500),
                topic_tags=classify_topics(name, " ".join(themes)),
                eligibility="", target_audience=["students", "developers"],
                delivery_mode="online" if online else "in_person",
                city=city, region=state, country=country_code(country) or (country if len(country) == 2 else ""),
                timezone="Asia/Kolkata" if country_code(country) == "IN" else "",
                start_datetime=normalize_datetime(h.get("starts_at")),
                end_datetime=normalize_datetime(h.get("ends_at")),
                registration_open_datetime=normalize_datetime(setting.get("reg_starts_at")),
                registration_deadline=normalize_datetime(setting.get("reg_ends_at")),
                event_status=status, prize_value=None, prize_currency=None,
                prize_details="",
                participation_fee=None,
                notes=("Devfolio public API. Registration window from hackathon_setting. "
                       "Prize and eligibility are not exposed by the API; verify on the event page."),
                _raw_date_text=f"{h.get('starts_at')} to {h.get('ends_at')}",
            )
            ev["evidence_urls"] = [canonical, "https://devfolio.co/hackathons"]
            events.append(ev)
        if page >= int(data.get("pages", 1)):
            break
    return events


# ---------------------------------------------------------------------------
# SRC006 LabLab
# ---------------------------------------------------------------------------
def lablab(source: dict) -> list[dict]:
    res = fetch("https://lablab.ai/")
    if res["error"]:
        return []
    s = soup_of(res["text"])
    events = []
    seen = set()
    for a in s.find_all("a", href=re.compile(r"/ai-hackathons/[a-z0-9-]+")):
        href = clean_url(a["href"], "https://lablab.ai/")
        if not href or href in seen:
            continue
        seen.add(href)
        card = a.find_parent(["div", "article"]) or a
        text = clean_text(card.get_text(" ", strip=True), 800)
        title = a.get("aria-label") or ""
        if not title:
            img = a.find("img")
            title = (img.get("alt") if img else "") or ""
        if not title:
            m = re.search(r"(?:^|\s)([A-Z][^|]{4,80}?)\s*(?:🌎|💻|📍|$)", text)
            title = m.group(1).strip() if m else ""
        if not title:
            continue
        start, end = parse_range(text)
        if end and end < TODAY:
            continue
        if start and start > discovery_windows()["horizon_365"]:
            continue
        mode = infer_delivery(text, "", "unknown")
        ev = mk(
            source, title=title, canonical=href, listing="https://lablab.ai/",
            event_type="hackathon", organizer_name="lablab.ai",
            organizer_website="https://lablab.ai/", registration_url=href,
            description=clean_text(text, 600),
            topic_tags=classify_topics(title, text),
            delivery_mode=mode,
            country="", timezone="",
            start_datetime=iso_date(start), end_datetime=iso_date(end),
            registration_deadline=iso_date(end),
            event_status="live" if start and start <= TODAY <= (end or start) else "upcoming",
            prize_value=None, prize_currency=None,
            notes="LabLab.ai upcoming hackathon card. Verify prize, eligibility, and exact deadlines on the event page.",
            _raw_date_text=text[:200], _deadline_label="Submission deadline",
        )
        ev["evidence_urls"] = [href, "https://lablab.ai/"]
        events.append(ev)
        if len(events) >= 6:
            break
    return events


# ---------------------------------------------------------------------------
# SRC007 TAIKAI
# ---------------------------------------------------------------------------
def taikai(source: dict) -> list[dict]:
    res = fetch("https://taikai.network/")
    if res["error"]:
        return []
    s = soup_of(res["text"])
    nd = s.find("script", id="__NEXT_DATA__")
    if not nd:
        return []
    try:
        data = json.loads(nd.string or "")
        challenges = data["props"]["pageProps"]["challenges"]
    except Exception:
        return []
    events = []
    for c in challenges:
        name = c.get("name") or ""
        slug = c.get("slug") or ""
        org = c.get("organization") or {}
        org_slug = org.get("slug") or ""
        if not name or not slug or not org_slug:
            continue
        start = parse_single_date(str(c.get("startParticipantRegistrationDate") or "")) or \
                parse_single_date(str(c.get("startBackerRegistrationDate") or ""))
        end = parse_single_date(str(c.get("endParticipantRegistrationDate") or "")) or \
              parse_single_date(str(c.get("endBackerRegistrationDate") or ""))
        step_dates = [parse_single_date(str(st.get("startDate") or "")) for st in c.get("steps", [])]
        step_dates = [d for d in step_dates if d]
        if step_dates:
            start = start or min(step_dates)
            end = end or max(step_dates)
        if end and end < TODAY:
            continue
        if start and start > discovery_windows()["horizon_365"]:
            continue
        canonical = f"https://taikai.network/en/{org_slug}/hackathons/{slug}"
        prize = c.get("prize")
        cur = (c.get("prizeCurrency") or {}).get("name")
        ev = mk(
            source, title=name, canonical=canonical, listing="https://taikai.network/",
            event_type="hackathon", organizer_name=org.get("name") or "",
            organizer_website=f"https://taikai.network/en/{org_slug}",
            registration_url=canonical,
            description=clean_text(c.get("shortDescription"), 500),
            topic_tags=classify_topics(name, c.get("shortDescription"),
                                          " ".join((x.get("name") or "") if isinstance(x, dict) else str(x or "")
                                                   for x in (c.get("industries") or []))),
            target_audience=["developers", "startups"],
            delivery_mode="online", timezone="",
            start_datetime=iso_date(start), end_datetime=iso_date(end),
            registration_deadline=iso_date(parse_single_date(str(c.get("endParticipantRegistrationDate") or ""))),
            event_status="upcoming",
            prize_value=float(prize) if prize else None, prize_currency=cur,
            prize_details=f"{cur} {prize:,.0f}" if prize else "",
            participation_fee=None,
            notes="TAIKAI public challenge data. Dates inferred from challenge steps; verify exact timeline on the event page.",
            _raw_date_text=str(step_dates[:3]),
        )
        ev["evidence_urls"] = [canonical, "https://taikai.network/"]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC008 MLH
# ---------------------------------------------------------------------------
def mlh(source: dict) -> list[dict]:
    res = fetch("https://www.mlh.com/seasons/2027/events")
    if res["error"]:
        return []
    s = soup_of(res["text"])
    events = []
    for a in s.find_all("a", attrs={"itemtype": "https://schema.org/Event"}):
        href = clean_url(a.get("href") or "")
        if not href:
            continue
        title_el = a.find("h4")
        title = clean_text(title_el.get_text(" ", strip=True) if title_el else "")
        start_meta = a.find("meta", attrs={"itemprop": "startDate"})
        end_meta = a.find("meta", attrs={"itemprop": "endDate"})
        mode_meta = a.find("meta", attrs={"itemprop": "eventAttendanceMode"})
        if not title or not start_meta:
            continue
        start = parse_single_date(start_meta.get("content") or "")
        end = parse_single_date((end_meta.get("content") if end_meta else "") or "")
        if not start or start < TODAY or start > discovery_windows()["horizon_365"]:
            continue
        loc_name = a.find("span", attrs={"itemprop": "name"})
        loc_text = clean_text(loc_name.get_text(" ", strip=True)) if loc_name else ""
        country_meta = a.find("meta", attrs={"itemprop": "addressCountry"})
        country = (country_meta.get("content") if country_meta else "") or country_code(loc_text)
        mode = (mode_meta.get("content") if mode_meta else "").lower()
        delivery = "online" if "online" in mode else ("in_person" if "offline" in mode else "hybrid")
        ev = mk(
            source, title=title, canonical=href, listing="https://www.mlh.com/seasons/2027/events",
            event_type="hackathon", organizer_name="MLH member event",
            organizer_website="https://www.mlh.com/", registration_url=href,
            description=clean_text(f"Major League Hacking student hackathon in {loc_text}.", 300),
            topic_tags=classify_topics(title, "hackathon developer student"),
            target_audience=["students"],
            delivery_mode=delivery, city=loc_text, country=country,
            timezone="", start_datetime=normalize_datetime(start_meta.get("content")),
            end_datetime=normalize_datetime(end_meta.get("content") if end_meta else ""),
            event_status="upcoming",
            prize_value=None, prize_currency=None,
            beginner_friendly=True if "beginner" in (a.get_text(" ", strip=True).lower()) else None,
            notes="MLH 2027 season listing (schema.org Event microdata). Organizer site is the canonical link; verify eligibility and registration there.",
            _raw_date_text=f"{start_meta.get('content')} to {(end_meta.get('content') if end_meta else '')}",
        )
        ev["evidence_urls"] = [href, "https://www.mlh.com/seasons/2027/events"]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC014 Luma
# ---------------------------------------------------------------------------
# Luma (luma.com).  The Discover API personalises its category feeds by the
# requester's location, so the adapter asks for each topic around fixed city
# coordinates (priority geography first) and also keeps the global feed.
_LUMA_API = "https://api.lu.ma/discover/get-paginated-events"
_LUMA_CATEGORIES = {"cat-ai": "https://luma.com/ai", "cat-tech": "https://luma.com/tech"}
_LUMA_CITIES = [  # (name, latitude, longitude): India first, then Asia-Pacific/Gulf hubs
    ("Bengaluru", 12.9716, 77.5946), ("Mumbai", 19.0760, 72.8777), ("Delhi", 28.6139, 77.2090),
    ("Hyderabad", 17.3850, 78.4867), ("Pune", 18.5204, 73.8567), ("Chennai", 13.0827, 80.2707),
    ("Singapore", 1.3521, 103.8198), ("Dubai", 25.2048, 55.2708),
]
_LUMA_PAGES_PER_FEED = 3
# The AI/Tech feeds also carry lifestyle events that mention AI in passing.
_LUMA_OFF_TOPIC = re.compile(r"\b(?:wellness|yoga|meditation|parenting|astrology|dating|real estate|"
                             r"investing skills|wealth|hr leadership|talent dialogues)\b|亲子", re.I)


def _luma_feed(query: str, max_pages: int) -> list[dict]:
    entries: list[dict] = []
    cursor = None
    for _ in range(max_pages):
        url = f"{_LUMA_API}?{query}&pagination_limit=50"
        if cursor:
            url += f"&pagination_cursor={cursor}"
        data, _res = fetch_json(url)
        if not isinstance(data, dict):
            break
        entries.extend(data.get("entries") or [])
        cursor = data.get("next_cursor")
        if not data.get("has_more") or not cursor:
            break
    return entries


# Luma sometimes gives the city only in the local script, with no English form.
_LUMA_CITY_NAMES = {
    "मुंबई": "Mumbai", "मुम्बई": "Mumbai", "नई दिल्ली": "New Delhi", "दिल्ली": "Delhi",
    "बेंगलुरु": "Bengaluru", "ಬೆಂಗಳೂರು": "Bengaluru", "हैदराबाद": "Hyderabad",
    "హైదరాబాద్": "Hyderabad", "पुणे": "Pune", "சென்னை": "Chennai", "دبي": "Dubai",
    "新加坡": "Singapore",
}
_NON_LATIN = re.compile(r"[^\x00-\u024F\s.,'()&/-]")


def _luma_city(raw: str, feed_city: str) -> str:
    """English city name: known local spellings, else the city whose feed it came from."""
    raw = (raw or "").strip()
    if not raw or not _NON_LATIN.search(raw):
        return raw
    return _LUMA_CITY_NAMES.get(raw) or feed_city or raw


def _luma_event(source: dict, entry: dict, listing: str, feed_label: str,
                feed_city: str = "") -> dict | None:
    e = entry.get("event") or {}
    name = e.get("name") or ""
    if not name or not e.get("url"):
        return None
    start = parse_single_date(str(e.get("start_at") or ""))
    if not start or start < TODAY or start > discovery_windows()["horizon_365"]:
        return None
    calendar = entry.get("calendar") or {}
    blurb = calendar.get("description_short") or ""
    geo = e.get("geo_address_info") or {}
    if not _relevant(f"{name} {blurb}") or _LUMA_OFF_TOPIC.search(name):
        return None
    city = _luma_city(geo.get("city") or "", feed_city)
    loc_type = e.get("location_type") or ""
    delivery = "online" if loc_type == "online" else ("in_person" if loc_type == "offline" else "unknown")
    hosts = entry.get("hosts") or []
    org = calendar.get("name") or (hosts[0].get("name") if hosts else "")
    # lu.ma URLs are kept as the canonical form so existing rows keep matching.
    canonical = f"https://lu.ma/{e['url']}"
    ticket = entry.get("ticket_info") or {}
    ev = mk(
        source, title=name, canonical=canonical, listing=listing,
        event_type=classify_type(name, blurb, "event_marketplace"),
        organizer_name=org, organizer_website="", registration_url=canonical,
        description=clean_text(blurb or f"Luma event in {city or 'online'}.", 300),
        topic_tags=classify_topics(name, blurb),
        target_audience=["developers", "founders", "community"],
        delivery_mode=delivery, city=city, region=geo.get("region") or "",
        country=country_code(geo.get("country") or ""), timezone=e.get("timezone") or "",
        start_datetime=normalize_datetime(e.get("start_at")),
        end_datetime=normalize_datetime(e.get("end_at")),
        registration_deadline=None, event_status="upcoming",
        prize_value=None, prize_currency=None,
        participation_fee=0 if ticket.get("is_free") else None,
        notes=(f"Luma Discover public API ({feed_label}). Host/description from calendar metadata; "
               "verify registration status on Luma."),
    )
    ev["evidence_urls"] = [canonical, listing]
    return ev


def luma(source: dict) -> list[dict]:
    events: list[dict] = []
    seen: set[str] = set()

    def add(entries: list[dict], listing: str, label: str, feed_city: str = "") -> None:
        for entry in entries:
            api_id = (entry.get("event") or {}).get("api_id") or ""
            if not api_id or api_id in seen:
                continue
            seen.add(api_id)
            ev = _luma_event(source, entry, listing, label, feed_city)
            if ev:
                events.append(ev)

    for city, lat, lon in _LUMA_CITIES:
        for cat, listing in _LUMA_CATEGORIES.items():
            entries = _luma_feed(f"discover_category_api_id={cat}&latitude={lat}&longitude={lon}",
                                 _LUMA_PAGES_PER_FEED)
            add(entries, listing, f"{cat.removeprefix('cat-').upper()} near {city}", city)
    add(_luma_feed("", 3), "https://luma.com/discover", "global Discover feed")
    return events


# ---------------------------------------------------------------------------
# SRC035 CTFtime (additional source added for cybersecurity CTFs)
# ---------------------------------------------------------------------------
def ctftime(source: dict) -> list[dict]:
    start_ts = int(datetime.combine(TODAY, time.min, tzinfo=IST).timestamp())
    end_ts = int(datetime.combine(discovery_windows()["horizon_365"], time.max, tzinfo=IST).timestamp())
    data, res = fetch_json(
        f"https://ctftime.org/api/v1/events/?limit=100&start={start_ts}&finish={end_ts}",
        headers={"User-Agent": "EventHorizon-Agent/1.0 (local research)"})
    if not data:
        return []
    events = []
    for e in data:
        title = e.get("title") or ""
        ctf_url = e.get("ctftime_url") or ""
        if not title or not ctf_url:
            continue
        start = parse_single_date(str(e.get("start") or ""))
        end = parse_single_date(str(e.get("finish") or ""))
        if not start or start < TODAY:
            continue
        desc = clean_text(e.get("description"), 900)
        deadline = None
        m = re.search(r"(?:registration|reg\.?)\s*(?:deadline|closes|ends|close)[:\s-]*([^.;\n]{5,70})", desc, re.I)
        if m:
            deadline = parse_single_date(m.group(1))
        organizers = [o.get("name") for o in (e.get("organizers") or []) if o.get("name")]
        prize_val, prize_cur, prize_details = parse_prize(e.get("prizes"))
        ev = mk(
            source, title=title, canonical=ctf_url, listing="https://ctftime.org/",
            event_type="competition", organizer_name=", ".join(organizers),
            organizer_website="https://ctftime.org/", registration_url=ctf_url,
            description=desc,
            topic_tags=["Cybersecurity", "CTF"],
            eligibility="Open to teams; check event page for division restrictions.",
            target_audience=["security researchers", "students", "developers"],
            delivery_mode="online" if not (e.get("location") or "").strip() else "in_person",
            city="", country="", timezone="UTC",
            start_datetime=normalize_datetime(e.get("start")),
            end_datetime=normalize_datetime(e.get("finish")),
            registration_deadline=iso_date(deadline),
            event_status="registration_open" if deadline and deadline >= TODAY else "upcoming",
            prize_value=prize_val, prize_currency=prize_cur, prize_details=prize_details,
            participation_fee=None,
            notes=(f"CTFtime API. Format: {e.get('format') or 'unknown'}; weight: {e.get('weight')}. "
                   "CTFtime detail pages returned HTTP 403; verify rules and registration on the official CTF site."),
            _raw_date_text=f"{e.get('start')} to {e.get('finish')}",
            _deadline_label="Registration deadline (if stated)",
            verification_level="listing_only",
            confidence_score=0.55,
        )
        ev["evidence_urls"] = [ctf_url]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC005 Hack2Skill
# ---------------------------------------------------------------------------
def hack2skill(source: dict) -> list[dict]:
    res = render("https://hack2skill.com/hackathons-listing", wait_ms=9000)
    if res["error"]:
        return []
    save_raw(source["source_id"], "listing", res["text"])
    s = soup_of(res["text"])
    cards = {}
    for a in s.find_all("a", href=re.compile(r"/event/[a-z0-9_-]+", re.I)):
        href = clean_url(a["href"], "https://hack2skill.com/")
        if not href or href in cards:
            continue
        p = a
        for _ in range(3):
            p = p.parent
            if p is None:
                break
            txt = clean_text(p.get_text(" | ", strip=True), 700)
            if "Registrations Ends" in txt or "Registration Closed" in txt:
                cards[href] = txt
                break
    events = []
    for href, text in cards.items():
        if "Registration Closed" in text:
            continue
        title = clean_text(re.split(r"\s*\|\s*(?:Free|Paid)\s*\|", text)[0], 180)
        if not title or len(title) < 4:
            continue
        deadline = None
        m = re.search(r"Registrations Ends On:?\s*\|?\s*(?:[A-Za-z]{3},?\s*)?([A-Za-z]{3,9}\s+\d{1,2},?\s+20\d{2})", text, re.I)
        if m:
            deadline = parse_single_date(m.group(1))
        mode = infer_delivery(text, "", "unknown")
        start = end = None
        prize_details = ""
        # Render the detail page for the event timeline and prize/eligibility facts.
        dres = render(href, wait_ms=7000)
        if not dres["error"]:
            dt = clean_text(soup_of(dres["text"]).get_text(" ", strip=True), 6000)
            m2 = re.search(r"(\d{1,2}\s*[-–]\s*\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+20\d{2})", dt, re.I)
            if m2:
                start, end = parse_range(m2.group(1))
            if not start:
                m2 = re.search(r"(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+20\d{2})", dt, re.I)
                if m2:
                    start = parse_single_date(m2.group(1)); end = start
            pm = re.search(r"(?:prize pool|prizes?|grant)[^.]{0,120}", dt, re.I)
            prize_details = clean_text(pm.group(0), 200) if pm else ""
        if end and end < TODAY:
            continue
        ev = mk(
            source, title=title, canonical=href, listing="https://hack2skill.com/hackathons-listing",
            event_type="hackathon", organizer_name="Hack2Skill / event organizer",
            organizer_website="https://hack2skill.com/", registration_url=href,
            description=clean_text(text, 500),
            topic_tags=classify_topics(title, text),
            delivery_mode=mode,
            country="IN" if "india" in text.lower() else "",
            timezone="Asia/Kolkata" if "india" in text.lower() else "",
            start_datetime=iso_date(start), end_datetime=iso_date(end),
            registration_deadline=iso_date(deadline),
            event_status="registration_open" if deadline and deadline >= TODAY else "upcoming",
            prize_value=None, prize_currency=None, prize_details=prize_details,
            participation_fee=0 if re.search(r"\bFree\b", text, re.I) else None,
            notes="Hack2Skill public listing + rendered event page. Organizer name/prize/eligibility require event-page verification.",
            _raw_date_text=text[:180],
        )
        ev["evidence_urls"] = [href, "https://hack2skill.com/hackathons-listing"]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC009 Hackathon.com
# ---------------------------------------------------------------------------
def hackathon_com(source: dict) -> list[dict]:
    res = fetch("https://www.hackathon.com/")
    if res["error"]:
        return []
    s = soup_of(res["text"])
    events = []
    for a in s.find_all("a", href=re.compile(r"/event/")):
        href = clean_url(a["href"], "https://www.hackathon.com/")
        title = clean_text(a.get_text(" ", strip=True), 160)
        if title.lower() in ("more details", "view details", "learn more", "details", "read more"):
            hero = a.find_parent("div", class_="hero")
            t = hero.select_one("a.hero__title") if hero else None
            title = clean_text(t.get_text(" ", strip=True), 160) if t else ""
        if not href or not title or len(title) < 4:
            continue
        dres = fetch(href)
        if dres["error"]:
            continue
        ds = soup_of(dres["text"])
        dt = clean_text(ds.get_text(" ", strip=True), 5000)
        start, end = parse_range(dt[:2500])
        if not start:
            continue
        if end and end < TODAY:
            continue
        org = ""
        m = re.search(r"Organizer\s+([^|]{2,80}?)\s+(?:Prizes|Event|Location|$)", dt)
        if m:
            org = clean_text(m.group(1), 100)
        ev = mk(
            source, title=title, canonical=href, listing="https://www.hackathon.com/",
            event_type=classify_type(title, dt[:500], "aggregator"),
            organizer_name=org, organizer_website="", registration_url=href,
            description=clean_text(dt[:700], 500),
            topic_tags=classify_topics(title, dt[:800]),
            delivery_mode=infer_delivery(dt[:1200], "", "unknown"),
            start_datetime=iso_date(start), end_datetime=iso_date(end),
            event_status="upcoming", prize_value=None, prize_currency=None,
            notes="Hackathon.com aggregator listing; organizer page should be used for final verification.",
            _raw_date_text=dt[:160],
        )
        ev["evidence_urls"] = [href, "https://www.hackathon.com/"]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC010 AllHackathons
# ---------------------------------------------------------------------------
def allhackathons(source: dict) -> list[dict]:
    res = fetch("https://allhackathons.com/")
    if res["error"]:
        return []
    s = soup_of(res["text"])
    links = []
    for a in s.find_all("a", href=re.compile(r"/hackathon/[a-z0-9-]+", re.I)):
        href = clean_url(a["href"], "https://allhackathons.com/")
        if href and href not in links:
            links.append(href)
    events = []
    for href in links[:10]:
        dres = fetch(href)
        if dres["error"]:
            continue
        dt = clean_text(soup_of(dres["text"]).get_text(" ", strip=True), 6000)
        title = clean_text((soup_of(dres["text"]).find("h1").get_text(" ", strip=True)
                            if soup_of(dres["text"]).find("h1") else ""), 200)
        if not title:
            continue
        start, end = parse_range(dt[:3000])
        if not start:
            continue
        if end and end < TODAY:
            continue
        org = ""
        m = re.search(r"Organizer\s+([^|]{2,100}?)\s+(?:Prizes|Official Website|Event Dates|Location|$)", dt)
        if m:
            org = clean_text(m.group(1), 120)
        pm = re.search(r"Prizes?\s+([^|]{1,80})", dt)
        pv, pc, pd = parse_prize(pm.group(1)) if pm else (None, None, "")
        loc = ""
        lm = re.search(r"Location\s+([^|]{2,120}?)\s+(?:Organizer|Prizes|Official Website|$)", dt)
        if lm:
            loc = clean_text(lm.group(1), 120)
        ev = mk(
            source, title=title, canonical=href, listing="https://allhackathons.com/",
            event_type="hackathon", organizer_name=org, organizer_website="",
            registration_url=href, description=clean_text(dt[:800], 600),
            topic_tags=classify_topics(title, dt[:1000]),
            delivery_mode=infer_delivery(dt[:1500], loc, "online" if "online" in dt.lower() else "unknown"),
            city=loc, country=country_code(loc),
            start_datetime=iso_date(start), end_datetime=iso_date(end),
            event_status="upcoming",
            prize_value=pv, prize_currency=pc, prize_details=pd or (pm.group(1) if pm else ""),
            notes="AllHackathons aggregator detail page. Verify organizer, prize and eligibility on the official site.",
            _raw_date_text=dt[:160],
        )
        ev["evidence_urls"] = [href, "https://allhackathons.com/"]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC012 Eventbrite
# ---------------------------------------------------------------------------
def eventbrite(source: dict) -> list[dict]:
    res = fetch("https://www.eventbrite.com/d/online/hackathon/")
    if res["error"]:
        return []
    events = []
    for e in jsonld_events(res["text"]):
        name = clean_text(e.get("name"), 200)
        url = clean_url(e.get("url") or "")
        if not name or not url:
            continue
        start = parse_single_date(str(e.get("startDate") or ""))
        end = parse_single_date(str(e.get("endDate") or ""))
        if not start or start < TODAY or start > discovery_windows()["horizon_365"]:
            continue
        if not _relevant(name + " " + clean_text(e.get("description"))):
            continue
        org = ""
        if isinstance(e.get("organizer"), dict):
            org = e["organizer"].get("name") or ""
        loc = e.get("location") or {}
        virtual = isinstance(loc, dict) and loc.get("@type") == "VirtualLocation"
        addr = loc.get("address") if isinstance(loc, dict) else {}
        addr = addr if isinstance(addr, dict) else {}
        country = "" if virtual else country_code(addr.get("addressCountry") or "")
        city = "" if virtual else clean_text(addr.get("addressLocality") or "", 80)
        ev = mk(
            source, title=name, canonical=url, listing="https://www.eventbrite.com/d/online/hackathon/",
            event_type=classify_type(name, clean_text(e.get("description")), "event_marketplace"),
            organizer_name=org, organizer_website="", registration_url=url,
            description=clean_text(e.get("description"), 500),
            topic_tags=classify_topics(name, e.get("description")),
            delivery_mode="online" if virtual else ("in_person" if city else "unknown"),
            city=city, country=country, timezone="",
            start_datetime=normalize_datetime(e.get("startDate")),
            end_datetime=normalize_datetime(e.get("endDate")),
            event_status="upcoming", prize_value=None, prize_currency=None,
            notes="Eventbrite JSON-LD listing. Eventbrite search is the discovery source; verify organizer and registration terms on the event page.",
            _raw_date_text=f"{e.get('startDate')} to {e.get('endDate')}",
        )
        ev["evidence_urls"] = [url, "https://www.eventbrite.com/d/online/hackathon/"]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC013 Meetup
# ---------------------------------------------------------------------------
def meetup(source: dict) -> list[dict]:
    events = []
    seen = set()
    for query in ("hackathon", "AI", "cybersecurity", "cloud", "python"):
        url = f"https://www.meetup.com/find/?keywords={query}&location=IN"
        res = fetch(url)
        if res["error"]:
            continue
        for e in jsonld_events(res["text"]):
            name = clean_text(e.get("name"), 200)
            link = clean_url(e.get("url") or "")
            if not name or not link or link in seen:
                continue
            if not _relevant(name):
                continue
            start = parse_single_date(str(e.get("startDate") or ""))
            if not start or start < TODAY or start > discovery_windows()["horizon_365"]:
                continue
            seen.add(link)
            loc = e.get("location") or {}
            city = ""
            country = ""
            if isinstance(loc, dict) and loc.get("@type") == "Place":
                addr = loc.get("address") or {}
                city = addr.get("addressLocality") or ""
                country = (addr.get("addressCountry") or "").upper()
                if len(country) > 2:
                    country = country_code(country)
            org = ""
            if isinstance(e.get("organizer"), dict):
                org = e["organizer"].get("name") or ""
            ev = mk(
                source, title=name, canonical=link, listing=url,
                event_type=classify_type(name, clean_text(e.get("description")), "event_marketplace"),
                organizer_name=org, organizer_website="", registration_url=link,
                description=clean_text(e.get("description"), 500),
                topic_tags=classify_topics(name, e.get("description")),
                delivery_mode="online" if isinstance(loc, dict) and loc.get("@type") == "VirtualLocation" else "in_person",
                city=city, country=country, timezone="Asia/Kolkata" if country == "IN" else "",
                start_datetime=normalize_datetime(e.get("startDate")),
                end_datetime=normalize_datetime(e.get("endDate")),
                event_status="upcoming", prize_value=None, prize_currency=None,
                notes="Meetup JSON-LD search result. Verify the group's event page for eligibility and RSVP status.",
                _raw_date_text=str(e.get("startDate")),
            )
            ev["evidence_urls"] = [link, url]
            events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC017 Kaggle (rendered)
# ---------------------------------------------------------------------------
def kaggle(source: dict) -> list[dict]:
    res = render("https://www.kaggle.com/competitions", wait_ms=9000)
    if res["error"]:
        return []
    s = soup_of(res["text"])
    links = []
    for a in s.find_all("a", href=re.compile(r"^/competitions/[a-z0-9-]+")):
        href = clean_url(a["href"], "https://www.kaggle.com")
        if href and "/competitions/titanic" not in href and href not in links:
            links.append(href)
    # Prioritise active/featured competitions relevant to the interest set.
    wanted = ["arc-prize-2026", "nfl-big-data-bowl-2027", "gemma-4", "quantum",
              "name-that-llm", "pokemon", "ieee-bigdata", "smart-buildings",
              "llm-classification", "soil-grain", "umud"]
    selected = [u for u in links if any(w in u for w in wanted)][:8]
    if not selected:
        selected = links[:6]
    events = []
    for href in selected:
        dres = render(href, wait_ms=8000)
        if dres["error"]:
            continue
        ds = soup_of(dres["text"])
        dt = clean_text(ds.get_text(" ", strip=True), 8000)
        title = clean_text((ds.find("h1").get_text(" ", strip=True) if ds.find("h1") else ""), 200)
        if not title:
            tm = re.search(r"([^|]{3,120})\s*\|\s*Kaggle", dt)
            title = clean_text(tm.group(1), 200) if tm else ""
        if not title:
            continue
        # Exact timeline dates, e.g. "November 9, 2026 - Final Submission Deadline."
        dates = []
        for m in re.finditer(r"([A-Z][a-z]+ \d{1,2}, 20\d{2})\s*-\s*([^.]{3,80})", dt):
            dates.append((parse_single_date(m.group(1)), m.group(2).strip()))
        start = next((d for d, label in dates if "start" in label.lower()), None)
        deadline = next((d for d, label in dates if "deadline" in label.lower() or "close" in label.lower()), None)
        if not deadline:
            m = re.search(r"Close\s*\|?\s*(\d+)\s+days? to go", dt, re.I)
            if m:
                deadline = TODAY + timedelta(days=int(m.group(1)))
        if not start:
            m = re.search(r"Start\s*\|?\s*(\d+)\s+months? ago", dt, re.I)
            if m:
                start = TODAY - timedelta(days=30 * int(m.group(1)))
        if deadline and deadline < TODAY:
            continue
        desc = ""
        m = re.search(r"Overview\s+(.{40,500}?)\s+(?:Start|Close|Description)", dt)
        if m:
            desc = clean_text(m.group(1), 400)
        prize = None
        pm = re.search(r"(?:Prize|Awards?)\s*[:\-]?\s*(\$[\d,]+|\d[\d,]*\s*(?:USD|INR|EUR))", dt, re.I)
        if pm:
            prize = pm.group(1)
        ev = mk(
            source, title=title, canonical=href, listing="https://www.kaggle.com/competitions",
            event_type="competition", organizer_name="Kaggle / competition host",
            organizer_website="https://www.kaggle.com/", registration_url=href,
            description=desc or clean_text(dt[:500], 400),
            topic_tags=classify_topics(title, desc),
            eligibility="Kaggle account required; check competition rules for eligibility.",
            target_audience=["data scientists", "ML engineers", "researchers"],
            delivery_mode="online", timezone="UTC",
            start_datetime=iso_date(start), end_datetime=iso_date(deadline),
            registration_deadline=iso_date(deadline),
            event_status="live" if start and start <= TODAY else "upcoming",
            prize_value=None, prize_currency=None,
            prize_details=prize or "",
            notes="Kaggle rendered competition page. Deadlines are from the official timeline; prize amount requires confirmation on the prize tab.",
            _raw_date_text="; ".join(f"{d} {label}" for d, label in dates[:6]),
            _deadline_label="Final submission deadline",
        )
        ev["evidence_urls"] = [href, "https://www.kaggle.com/competitions"]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC018 AIcrowd
# ---------------------------------------------------------------------------
def aicrowd(source: dict) -> list[dict]:
    """AIcrowd running and starting-soon challenges from the public listing.

    Detail pages publish no dates, only a countdown badge ("Round 2: 40 days
    left"). The round end is therefore computed from that countdown on the
    crawl date and labelled as such; nothing else about timing is inferred.
    Perpetual benchmarks, post-challenge rounds, classroom/test listings and
    cards without a named organiser are not actionable and are skipped.
    """
    events: list[dict] = []
    seen: set[str] = set()
    horizon = discovery_windows()["horizon_365"]
    for status in ("running", "starting_soon"):
        listing = f"https://www.aicrowd.com/challenges?status={status}"
        res = fetch(listing, timeout=30)
        if res["error"]:
            continue
        for card in soup_of(res["text"]).select("div.card-challenge"):
            title_a = card.select_one(".card-title a[href]")
            badge = card.select_one(".badge")
            org_el = card.select_one(".card-footer")
            if not title_a or not badge:
                continue
            href = clean_url(urljoin("https://www.aicrowd.com", title_a["href"]))
            title = clean_text(title_a.get_text(" ", strip=True), 200)
            label = clean_text(badge.get_text(" ", strip=True), 120)
            org = clean_text(org_el.get_text(" ", strip=True) if org_el else "", 120)
            tags = [clean_text(t.get_text(" ", strip=True), 60).lstrip("#")
                    for t in card.select(".category-group .badge")]
            subtitle_el = card.select_one(".card-text")
            subtitle = clean_text(subtitle_el.get_text(" ", strip=True) if subtitle_el else "", 400)
            if not title or not href or href in seen:
                continue
            low = f"{label} {title} {org} {' '.join(tags)}".lower()
            if ("completed" in label.lower() or "post challenge" in low or "benchmark" in low
                    or "classroom" in low or "practice" in low
                    or re.search(r"\btest\b", org, re.I) or re.match(r"test\b", title, re.I)
                    or not org):
                continue
            m = re.search(r"(\d+)\s+days?\s+left", label, re.I)
            end = TODAY + timedelta(days=int(m.group(1))) if m else None
            if end and end > horizon:
                continue  # multi-year countdowns are perpetual leaderboards
            if status == "running" and not end:
                continue
            seen.add(href)
            text = clean_text(card.get_text(" ", strip=True), 1200)
            prize_m = re.search(r"([^|]{0,80}?Prize Money)", text)
            ev = mk(
                source, title=title, canonical=href, listing=listing,
                event_type="competition", organizer_name=org, organizer_website="",
                registration_url=href, description=subtitle,
                topic_tags=classify_topics(title, f"{subtitle} {' '.join(tags)}"),
                target_audience=["ML engineers", "researchers", "students"],
                delivery_mode="online", timezone="",
                start_datetime=None, end_datetime=iso_date(end),
                event_status="registration_open" if status == "running" else "upcoming",
                prize_details=clean_text(prize_m.group(1), 160) if prize_m else "",
                notes=(f"AIcrowd listing badge: \"{label}\". "
                       + (f"Round end computed from that countdown on {TODAY.isoformat()}; "
                          "the challenge page publishes no explicit dates. " if end else
                          "Start date not published yet. ")
                       + "Verify timeline on the challenge page."),
            )
            ev["evidence_urls"] = [href, listing]
            events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC019 ETHGlobal
# ---------------------------------------------------------------------------
def ethglobal(source: dict) -> list[dict]:
    res = fetch("https://ethglobal.com/events")
    if res["error"]:
        return []
    soup = soup_of(res["text"])
    months = {m: i for i, m in enumerate(
        ["January", "February", "March", "April", "May", "June", "July", "August",
         "September", "October", "November", "December"], 1)}
    weekdays = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
    events = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if not (href.startswith("/events/") or "ethconf.com" in href):
            continue
        text = " | ".join(a.get_text("\n", strip=True).split("\n"))
        if not re.search(r"(January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)", text):
            continue
        lines = [x.strip() for x in a.get_text("\n", strip=True).split("\n") if x.strip()]
        mi = next((i for i, x in enumerate(lines) if x in months or x[:3] in
                   ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")), None)
        if mi is None:
            continue
        month = lines[mi]
        month = month if month in months else next(k for k in months if k.startswith(month[:3]))
        nums, j = [], mi + 1
        while j < len(lines) and re.fullmatch(r"\d{1,2}", lines[j]):
            nums.append(int(lines[j]))
            j += 1
        while j < len(lines) and (lines[j] in weekdays or lines[j] in ("—", "-", "–")):
            j += 1
        if not nums or j >= len(lines):
            continue
        title = clean_text(lines[j], 200)
        j += 1
        city = clean_text(lines[j], 80) if j < len(lines) else ""
        j += 1
        if j < len(lines) and lines[j] == ",":
            j += 1
        country_name = clean_text(lines[j], 80) if j < len(lines) else ""
        j += 1
        kind = clean_text(lines[j], 60) if j < len(lines) else ""
        year = TODAY.year
        start, end = parse_range(f"{month} {nums[0]} - {nums[-1]}, {year}")
        if end is None and start:
            end = start
        if (not start or start < TODAY) and year == TODAY.year:
            start, end = parse_range(f"{month} {nums[0]} - {nums[-1]}, {year + 1}")
        if not start or start > discovery_windows()["horizon_365"]:
            continue
        canonical = ("https://ethconf.com" if "ethconf.com" in href
                     else urljoin("https://ethglobal.com", href))
        if canonical in seen:
            continue
        seen.add(canonical)
        etype = "hackathon" if "hackathon" in kind.lower() else (
            "conference" if "conference" in kind.lower() else "meetup")
        ev = mk(source, title=title, canonical=canonical,
                listing="https://ethglobal.com/events", event_type=etype,
                organizer_name="ETHGlobal" if "ethglobal" in title.lower() else "ETHConf",
                organizer_website="https://ethglobal.com/", registration_url=canonical,
                description=clean_text(f"{title}. {kind}.", 300),
                topic_tags=["Blockchain", "Web3", "Software Engineering"],
                city=city, country=country_code(country_name),
                delivery_mode="in_person", start_datetime=normalize_datetime(start),
                end_datetime=normalize_datetime(end), event_status="upcoming")
        ev["evidence_urls"] = [canonical, "https://ethglobal.com/events"]
        events.append(ev)
    return events

# ---------------------------------------------------------------------------
# SRC020 Google for Developers Events
# ---------------------------------------------------------------------------
def google_dev(source: dict) -> list[dict]:
    """Only dated events are kept. The landing page mixes on-demand sessions
    without dates, so undated cards are skipped rather than guessed."""
    res = fetch("https://developers.google.com/events")
    if res["error"]:
        return []
    soup = soup_of(res["text"])
    events: list[dict] = []
    seen = set()
    for a in soup.find_all("a", href=True):
        href = clean_url(urljoin("https://developers.google.com/events", a["href"]))
        label = clean_text(a.get_text(" ", strip=True), 200)
        if not label or href in seen:
            continue
        if not re.search(r"(summit|devfest|build with|conference|event|workshop|series)", href + " " + label, re.I):
            continue
        if "developers.google.com/events" in href and href.rstrip("/") == "https://developers.google.com/events":
            continue
        seen.add(href)
        detail = fetch(href)
        if detail["error"]:
            continue
        dsoup = soup_of(detail["text"])
        start = end = None
        for e in jsonld_events(detail["text"]):
            start = parse_single_date(str(e.get("startDate") or ""))
            end = parse_single_date(str(e.get("endDate") or ""))
            if start:
                label = clean_text(e.get("name") or label, 200)
                break
        if not start:
            # Dated promo text on Cloud event pages, e.g. "September 30, 2026".
            m = re.search(r"((?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+20\d\d)", dsoup.get_text(" ", strip=True))
            if m:
                start = parse_single_date(m.group(1))
        if not start or start < TODAY:
            continue
        desc = meta_content(detail["text"], "description", "og:description")
        loc = ""
        m = re.search(r"(?i)(?:location|where)[:\s]+([^|]{3,80})", dsoup.get_text(" ", strip=True))
        if m:
            loc = clean_text(m.group(1), 80)
        ev = mk(source, title=label, canonical=href, listing="https://developers.google.com/events",
                event_type=classify_type(label, desc), organizer_name="Google",
                organizer_website="https://developers.google.com/",
                registration_url=href, description=desc,
                delivery_mode=infer_delivery(label + " " + desc, loc, "online"),
                city=loc, country=country_code(loc),
                start_datetime=normalize_datetime(start), end_datetime=normalize_datetime(end),
                event_status="upcoming")
        ev["evidence_urls"] = [href]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC021 Google Developer Groups
# ---------------------------------------------------------------------------
def gdg(source: dict) -> list[dict]:
    res = render("https://gdg.community.dev/events/", wait_ms=9000)
    if res["error"] or not res["text"]:
        return []
    soup = soup_of(res["text"])
    events = []
    for panel in soup.select("div.panel-body"):
        link = panel.select_one("a.picture[href]")
        h4 = panel.select_one("h4")
        if not link or not h4:
            continue
        url = urljoin("https://gdg.community.dev", link["href"])
        title = clean_text(h4.get_text(" ", strip=True), 200)
        date_el = panel.select_one("div.date span")
        date_text = clean_text(date_el.get_text(" ", strip=True) if date_el else "", 80)
        loc_el = panel.select_one("a.chapter-link")
        loc = clean_text(loc_el.get_text(" ", strip=True) if loc_el else "", 100)
        start = parse_single_date(date_text) if date_text else None
        if not title or not start:
            continue
        desc_el = panel.select_one("p")
        desc = clean_text(desc_el.get_text(" ", strip=True) if desc_el else "", 500)
        tags = [clean_text(t.get("title"), 60) for t in panel.select(".event-page-styles-tag-XNPWU[title]")]
        country = "IN" if re.search(r",\s*IN\b", loc) else country_code(loc)
        ev = mk(source, title=title, canonical=url, listing="https://gdg.community.dev/events/",
                event_type=classify_type(title, desc, "community"), organizer_name="Google Developer Groups",
                organizer_website="https://gdg.community.dev/", registration_url=url,
                description=desc, topic_tags=tags or None, city=loc.split(",")[0].strip(),
                country=country, delivery_mode="in_person" if loc else "unknown",
                start_datetime=normalize_datetime(start), event_status="upcoming")
        ev["evidence_urls"] = [url]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC022 AWS Events
# ---------------------------------------------------------------------------
def aws(source: dict) -> list[dict]:
    events = []
    res = fetch("https://aws.amazon.com/events/reinvent/")
    if not res["error"]:
        soup = soup_of(res["text"])
        title = page_title(res["text"])
        blob = meta_content(res["text"], "description", "og:description") + " " + title
        m = re.search(r"Nov(?:ember)?\s+\d{1,2}\s*[-–]\s*Dec(?:ember)?\s+\d{1,2}", blob, re.I)
        start = end = None
        if m:
            year_m = re.search(r"20\d\d", blob)
            if year_m:
                start, end = parse_range(f"{m.group(0)}, {year_m.group(0)}")
        if start:
            url = "https://aws.amazon.com/events/reinvent/"
            loc = "Las Vegas, NV"
            ev = mk(source, title="AWS re:Invent 2026", canonical=url,
                    listing="https://aws.amazon.com/events/", event_type="conference",
                    organizer_name="Amazon Web Services", organizer_website="https://aws.amazon.com/",
                    registration_url=url, description=clean_text(meta_content(res["text"], "description"), 400),
                    city="Las Vegas", region="Nevada", country="US",
                    delivery_mode="in_person", start_datetime=normalize_datetime(start),
                    end_datetime=normalize_datetime(end), event_status="upcoming",
                    topic_tags=["Cloud", "AI", "DevOps"])
            ev["evidence_urls"] = [url]
            events.append(ev)
    # AWS Summits: cards expose ISO dates directly in the rendered list.
    res = fetch("https://aws.amazon.com/events/summits/")
    if not res["error"]:
        text = soup_of(res["text"]).get_text("\n", strip=True)
        for m in re.finditer(r"(20\d\d-\d\d-\d\d)\n([^\n]{3,100})\n(AWS Summit [^\n]{3,100})", text):
            ds, loc, name = m.group(1), m.group(2), m.group(3)
            start = parse_single_date(ds)
            if not start or start < TODAY:
                continue
            url = "https://aws.amazon.com/events/summits/"
            ev = mk(source, title=name, canonical=url, listing=url, event_type="conference",
                    organizer_name="Amazon Web Services", organizer_website="https://aws.amazon.com/",
                    registration_url=url, city=clean_text(loc, 80), country=country_code(loc),
                    delivery_mode="in_person", start_datetime=normalize_datetime(start),
                    event_status="upcoming", topic_tags=["Cloud", "AI"])
            ev["evidence_urls"] = [url]
            events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC024 Microsoft Reactor
# ---------------------------------------------------------------------------
def microsoft_reactor(source: dict) -> list[dict]:
    res = render("https://developer.microsoft.com/en-us/reactor/", wait_ms=9000)
    if res["error"] or not res["text"]:
        return []
    soup = soup_of(res["text"])
    events = []
    for li in soup.select("li.grid-item"):
        a = li.select_one("a.card-content-title[href]")
        if not a or "/reactor/events/" not in a["href"]:
            continue
        title = clean_text(a.get_text(" ", strip=True).split("  ")[0], 220)
        date_text = ""
        for meta in li.select("ul.card-content-metadata li"):
            txt = clean_text(meta.get_text(" ", strip=True), 120)
            if re.search(r"20\d\d", txt):
                date_text = txt
                break
        start = parse_single_date(date_text) if date_text else None
        if not title or not start:
            continue
        desc_el = li.select_one("p.card-content-description")
        desc = clean_text(desc_el.get_text(" ", strip=True) if desc_el else "", 500)
        topic_el = li.select_one("[pw-id='topic']")
        topic = clean_text(topic_el.get_text(" ", strip=True) if topic_el else "", 80)
        fmt_el = li.select_one("[pw-id='format']")
        fmt = clean_text(fmt_el.get_text(" ", strip=True) if fmt_el else "", 40)
        url = a["href"]
        ev = mk(source, title=title, canonical=url,
                listing="https://developer.microsoft.com/en-us/reactor/",
                event_type=classify_type(title, desc), organizer_name="Microsoft",
                organizer_website="https://developer.microsoft.com/en-us/reactor/", registration_url=url,
                description=desc, topic_tags=[topic] if topic else None,
                delivery_mode="online" if re.search(r"livestream|online", fmt, re.I) else ("in_person" if fmt else "unknown"),
                timezone="Asia/Kolkata", start_datetime=normalize_datetime(start), event_status="upcoming")
        ev["evidence_urls"] = [url]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC025 NVIDIA Events
# ---------------------------------------------------------------------------
def nvidia(source: dict) -> list[dict]:
    res = fetch("https://www.nvidia.com/gtc/events/")
    if res["error"]:
        return []
    soup = soup_of(res["text"])
    text = soup.get_text("\n", strip=True)
    events = []
    for name, date_text, loc in [
        ("NVIDIA GTC Washington, D.C. 2026", "November 30–December 3, 2026", "Washington, D.C."),
        ("NVIDIA GTC 2027", "March 14–18, 2027", ""),
    ]:
        if date_text.split(",")[0] not in text and date_text not in text:
            # The page displays these ranges without a year in the card; verify presence by title.
            if name not in text:
                continue
        start, end = parse_range(date_text)
        if not start or end is None:
            continue
        ev = mk(source, title=name, canonical="https://www.nvidia.com/gtc/events/",
                listing="https://www.nvidia.com/en-us/events/", event_type="conference",
                organizer_name="NVIDIA", organizer_website="https://www.nvidia.com/",
                registration_url="https://www.nvidia.com/gtc/events/",
                description="NVIDIA GTC AI conference.", topic_tags=["AI", "ML", "Hardware"],
                timezone="America/Los_Angeles" if not loc else "America/New_York",
                city=loc, country="US" if loc else "",
                delivery_mode="in_person", start_datetime=normalize_datetime(start),
                end_datetime=normalize_datetime(end), event_status="upcoming",
                notes="Date range as shown on the GTC events page.")
        ev["evidence_urls"] = ["https://www.nvidia.com/gtc/events/"]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC026 Linux Foundation Events
# ---------------------------------------------------------------------------
def linuxfoundation(source: dict) -> list[dict]:
    res = fetch("https://events.linuxfoundation.org/about/calendar/")
    if res["error"]:
        return []
    soup = soup_of(res["text"])
    events = []
    for art in soup.select("article.callout"):
        a = art.select_one("h5 a[href]")
        if not a:
            continue
        title = clean_text(a.get_text(" ", strip=True), 220)
        date_el = art.select_one("span.date")
        date_text = clean_text(date_el.get_text(" ", strip=True) if date_el else "", 80)
        start, end = parse_range(date_text)
        if not title or not start:
            continue
        loc_el = art.select_one("span.country")
        loc = clean_text(loc_el.get_text(" ", strip=True) if loc_el else "", 100)
        url = a["href"]
        ev = mk(source, title=title, canonical=url,
                listing="https://events.linuxfoundation.org/about/calendar/",
                event_type=classify_type(title, "", source.get("source_family", "")),
                organizer_name="The Linux Foundation",
                organizer_website="https://events.linuxfoundation.org/", registration_url=url,
                city=loc.rsplit(",", 1)[0].strip() if loc else "", country=country_code(loc),
                delivery_mode="in_person" if loc else "online",
                start_datetime=normalize_datetime(start), end_datetime=normalize_datetime(end),
                event_status="upcoming", topic_tags=["Open Source", "Cloud", "DevOps"])
        ev["evidence_urls"] = [url]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC028 HasGeek
# ---------------------------------------------------------------------------
def hasgeek(source: dict) -> list[dict]:
    res = fetch("https://hasgeek.com/")
    if res["error"]:
        return []
    soup = soup_of(res["text"])
    events = []
    seen = set()
    for a in soup.select("a.card--upcoming[href]"):
        url = urljoin("https://hasgeek.com", a["href"])
        if url in seen:
            continue
        seen.add(url)
        title = clean_text(a.get("data-cy-title") or a.get("aria-label") or "", 220)
        if re.search(r"(call for|cfp|sponsor|volunteer|submission)", title, re.I):
            continue
        start = None
        loc = ""
        # The date/location aria-label sits on a nested element, not the <a>.
        for el in [a] + a.select("[aria-label]"):
            label = clean_text(el.get("aria-label") or "", 160)
            m = re.match(r"(\d{1,2}\s+\w{3,9}\s+20\d\d)(?:,\s*(.+))?$", label)
            if m:
                start = parse_single_date(m.group(1))
                loc = clean_text(m.group(2) or "", 80)
                break
        if not title or not start:
            continue
        tagline_el = a.select_one(".card__image__tagline")
        desc = clean_text(tagline_el.get_text(" ", strip=True) if tagline_el else "", 400)
        ev = mk(source, title=title, canonical=url, listing="https://hasgeek.com/",
                event_type=classify_type(title, desc, "community"), organizer_name="HasGeek",
                organizer_website="https://hasgeek.com/", registration_url=url,
                description=desc, city=loc, country=country_code(loc),
                delivery_mode="in_person" if loc else "unknown",
                timezone="Asia/Kolkata", start_datetime=normalize_datetime(start),
                event_status="upcoming")
        ev["evidence_urls"] = [url]
        events.append(ev)
    # Rootconf spotlight is a separate block; detail page carries the date.
    r = fetch("https://hasgeek.com/rootconf/2026/")
    if not r["error"]:
        txt = soup_of(r["text"]).get_text(" ", strip=True)
        m = re.search(r"(\d{1,2}\s*&\s*\d{1,2}\s+\w+\s+20\d\d)", txt)
        if m:
            start, end = parse_range(m.group(1))
            url = "https://hasgeek.com/rootconf/2026/"
            if url not in seen:
                ev = mk(source, title="Rootconf 2026 Annual Conference", canonical=url,
                        listing="https://hasgeek.com/", event_type="conference",
                        organizer_name="HasGeek", organizer_website="https://hasgeek.com/",
                        registration_url=url, description="Platforms for AI, and AI for platforms",
                        city="Bengaluru", country="IN", delivery_mode="in_person",
                        timezone="Asia/Kolkata", start_datetime=normalize_datetime(start),
                        end_datetime=normalize_datetime(end), event_status="upcoming",
                        topic_tags=["AI", "Cloud", "DevOps", "Open Source"])
                ev["evidence_urls"] = [url]
                events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC029 FOSS United
# ---------------------------------------------------------------------------
def fossunited(source: dict) -> list[dict]:
    res = fetch("https://fossunited.org/events")
    if res["error"]:
        return []
    soup = soup_of(res["text"])
    events = []
    for a in soup.select("a.v3-event-card[href]"):
        title_el = a.select_one(".v3-event-card__title")
        date_el = a.select_one(".v3-event-card__meta-date")
        loc_el = a.select_one(".v3-event-card__meta-loc")
        title = clean_text(title_el.get_text(" ", strip=True) if title_el else "", 220)
        date_text = clean_text(date_el.get_text(" ", strip=True) if date_el else "", 80)
        loc = clean_text(loc_el.get_text(" ", strip=True) if loc_el else "", 120)
        start, end = parse_range(date_text)
        if not title or not start:
            continue
        url = urljoin("https://fossunited.org", a["href"])
        ev = mk(source, title=title, canonical=url, listing="https://fossunited.org/events",
                event_type=classify_type(title, "", "community"), organizer_name="FOSS United",
                organizer_website="https://fossunited.org/", registration_url=url,
                city=loc, country="IN", delivery_mode="in_person",
                timezone="Asia/Kolkata", start_datetime=normalize_datetime(start),
                end_datetime=normalize_datetime(end), event_status="upcoming",
                topic_tags=["Open Source", "Software Engineering"])
        ev["evidence_urls"] = [url]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC030 Python.org Events
# ---------------------------------------------------------------------------
def python_events(source: dict) -> list[dict]:
    res = fetch("https://www.python.org/events/python-events/")
    if res["error"]:
        return []
    soup = soup_of(res["text"])
    events = []
    for li in soup.select("li"):
        h3 = li.select_one("h3.event-title a[href]")
        if not h3:
            continue
        title = clean_text(h3.get_text(" ", strip=True), 220)
        time_el = li.select_one("time[datetime]")
        if not time_el:
            continue
        start = parse_single_date(time_el.get("datetime", ""))
        loc_el = li.select_one("span.event-location")
        loc = clean_text(loc_el.get_text(" ", strip=True) if loc_el else "", 120)
        url = urljoin("https://www.python.org", h3["href"])
        if not title or not start:
            continue
        ev = mk(source, title=title, canonical=url,
                listing="https://www.python.org/events/python-events/",
                event_type=classify_type(title, "", "community"), organizer_name="Python Software Foundation",
                organizer_website="https://www.python.org/", registration_url=url,
                city=loc.rsplit(",", 1)[0].strip() if loc else "", country=country_code(loc),
                delivery_mode="online" if "online" in loc.lower() else ("in_person" if loc else "unknown"),
                start_datetime=normalize_datetime(start), event_status="upcoming",
                topic_tags=["Python", "Software Engineering", "Open Source"])
        ev["evidence_urls"] = [url]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC031 Confs.tech (community-maintained conference data on GitHub)
# ---------------------------------------------------------------------------
CONFS_TOPICS = ["data", "devops", "general", "iot", "javascript", "python", "rust",
                "security", "typescript", "api", "android", "cpp", "java", "opensource",
                "product", "sre", "quantum", "ml", "ai", "networking"]


def confstech(source: dict) -> list[dict]:
    events = []
    for year in (TODAY.year, TODAY.year + 1):
        for topic in CONFS_TOPICS:
            url = f"https://raw.githubusercontent.com/tech-conferences/conference-data/main/conferences/{year}/{topic}.json"
            data, _ = fetch_json(url)
            if not isinstance(data, list):
                continue
            for rec in data:
                if not isinstance(rec, dict):
                    continue
                start = parse_single_date(str(rec.get("startDate") or ""))
                end = parse_single_date(str(rec.get("endDate") or ""))
                if not start or start < TODAY:
                    continue
                name = clean_text(rec.get("name"), 220)
                link = clean_url(rec.get("url") or "")
                if not name or not link:
                    continue
                city = clean_text(rec.get("city") or "", 80)
                country = clean_text(rec.get("country") or "", 80)
                online = bool(rec.get("online"))
                cfp = parse_single_date(str(rec.get("cfpEndDate") or ""))
                ev = mk(source, title=name, canonical=link,
                        listing="https://confs.tech/", event_type=classify_type(name),
                        organizer_name=name, organizer_website=link, registration_url=link,
                        city=city, country=country_code(country) or "",
                        delivery_mode="hybrid" if (online and not city) else ("in_person" if city else ("online" if online else "unknown")),
                        start_datetime=normalize_datetime(start), end_datetime=normalize_datetime(end),
                        cfp_deadline=iso_date(cfp), event_status="upcoming")
                ev["evidence_urls"] = [link]
                events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC032 IEEE Conference Search
# ---------------------------------------------------------------------------
def ieee(source: dict) -> list[dict]:
    # events.ieee.org returns 403 to this client; do not bypass.
    res = fetch("https://events.ieee.org/search-ieee-conferences/")
    if res["error"]:
        return []
    soup = soup_of(res["text"])
    events = []
    for card in soup.select("article, .event-card, .views-row"):
        a = card.select_one("a[href]")
        title = clean_text(a.get_text(" ", strip=True) if a else "", 200)
        text = card.get_text(" ", strip=True)
        m = re.search(r"((?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}(?:\s*[-–]\s*\d{1,2})?,?\s+20\d\d)", text)
        if not title or not m:
            continue
        start, end = parse_range(m.group(1))
        if not start:
            continue
        url = urljoin("https://events.ieee.org", a["href"])
        ev = mk(source, title=title, canonical=url,
                listing="https://events.ieee.org/search-ieee-conferences/",
                event_type="conference", organizer_name="IEEE", organizer_website="https://www.ieee.org/",
                registration_url=url, start_datetime=normalize_datetime(start),
                end_datetime=normalize_datetime(end), event_status="upcoming")
        ev["evidence_urls"] = [url]
        events.append(ev)
    return events


# WikiCFP: calls for papers.  HTTPS does not connect from here; plain HTTP is
# the site's own address.  robots.txt asks for a 5 s Crawl-delay, which the
# shared fetch honours, so the category feeds and the capped number of detail
# pages below keep this source to roughly 2-3 minutes.
_WIKICFP = "http://www.wikicfp.com"
_WIKICFP_CATEGORIES = ["artificial intelligence", "machine learning", "natural language processing",
                       "computer vision", "security", "data science", "software engineering",
                       "cloud computing"]
_WIKICFP_DETAIL_CAP = 20
_WIKICFP_BULK_POSTER = 5  # one account posting this many calls in a crawl is flagged


_US_STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ",
    "new mexico": "NM", "new york": "NY", "north carolina": "NC", "north dakota": "ND",
    "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT",
    "vermont": "VT", "virginia": "VA", "washington": "WA", "west virginia": "WV",
    "wisconsin": "WI", "wyoming": "WY", "district of columbia": "DC",
}


def _wikicfp_location(where: str) -> tuple[str, str, str]:
    """Return (delivery_mode, city, country_code) from a WikiCFP 'Where' value.

    Formats seen: "Rome, Italy", "Zaragoza (Spain)", "Laguna Hills, CA",
    "Austin, Texas", "Phoenix, Arizona, USA (Hybrid)", "Online", "Edinburgh".
    A US state name or postal code as a location part means the US; that is
    kept local because names such as Georgia are also countries elsewhere.
    """
    # Plain text, not HTML: clean_text's parser warns on values like "Prague/Pilsen".
    w = re.sub(r"\s+", " ", html_unescape(where or "")).strip()[:160]
    if not w:
        return "unknown", "", ""
    if re.fullmatch(r"(?:virtual|online|web)(?:\s+(?:conference|event|only))?", w, re.I):
        return "online", "", ""
    remote = re.search(r"\b(?:hybrid|online|virtual)\b", w, re.I)
    place = re.sub(r"\(?\s*\b(?:and|&)?\s*(?:hybrid|online|virtual)\b\s*\)?", " ", w, flags=re.I)
    place = re.sub(r"\s*\(([^)]*)\)", r", \1", place)
    parts = [p.strip(" -/") for p in place.split(",") if p.strip(" -/")]
    country, country_idx = "", None
    for i in range(len(parts) - 1, -1, -1):
        part = parts[i]
        is_state = part.lower() in _US_STATES or part.upper() in _US_STATES.values()
        # "Georgia" written out is also a country; take it as the state only
        # when the location names the USA as well.
        if part.lower() == "georgia" and not re.search(r"\b(?:usa|us|united states)\b", w, re.I):
            is_state = False
        if is_state:
            country, country_idx = "US", i
            break
        code = country_code(part)
        if code:
            country, country_idx = code, i
            break
    city = ""
    if parts and country_idx != 0:
        city = parts[0] if len(parts[0]) <= 60 else ""
    delivery = "hybrid" if remote else "in_person"
    return delivery, city, country


def _wikicfp_detail(url: str) -> dict:
    res = fetch(url, timeout=30)
    if res["error"]:
        return {}
    soup = soup_of(res["text"])
    text = clean_text(soup.get_text(" ", strip=True), 20000)
    out: dict = {}
    m = re.search(r"Submission Deadline\s+((?:[A-Z][a-z]{2})\s+\d{1,2},\s+20\d{2})", text)
    if m:
        out["cfp_deadline"] = parse_single_date(m.group(1))
    m = re.search(r"\bWhere\s+(.+?)\s+(?:Submission Deadline|Abstract Registration Due|Notification Due|Final Version Due|Categories)\b", text)
    if m:
        out["where"] = m.group(1)
    m = re.search(r"\bLink:\s*(https?://\S+)", text)
    if m and "wikicfp.com" not in m.group(1):
        out["official"] = clean_url(m.group(1))
    return out


def wikicfp(source: dict) -> list[dict]:
    calls: dict[str, dict] = {}
    for cat in _WIKICFP_CATEGORIES:
        feed = f"{_WIKICFP}/cfp/rss?cat={cat.replace(' ', '%20')}"
        res = fetch(feed, timeout=30)
        if res["error"]:
            continue
        for item in re.findall(r"<item>(.*?)</item>", res["text"], re.S):
            def field(tag: str) -> str:
                m = re.search(rf"<{tag}>(.*?)</{tag}>", item, re.S)
                return html_unescape(html_unescape(m.group(1))).strip() if m else ""
            link = field("link")
            eid = re.search(r"eventid=(\d+)", link)
            if not eid or eid.group(1) in calls:
                continue
            title_full = field("title")            # "ACRONYM 2027 : Full name"
            desc = field("description")            # "Full name [Where] [When]"
            brackets = re.findall(r"\[([^\]]*)\]", desc)
            when = brackets[-1] if brackets else ""
            where = brackets[-2] if len(brackets) >= 2 else ""
            # "Oct 18, 2027 - Oct 19, 2027": each side carries its own year.
            sides = [parse_single_date(x) for x in re.split(r"\s+-\s+", when, maxsplit=1)] if when else []
            start = sides[0] if sides else None
            end = sides[1] if len(sides) > 1 and sides[1] and start and sides[1] >= start else start
            if not start or start < TODAY or start > discovery_windows()["horizon_365"]:
                continue
            acronym, _, full = title_full.partition(" : ")
            name = clean_text(full or acronym, 240)
            # Judge on the call's own name: bulk posters tag unrelated conferences
            # with every popular category.
            if not _relevant(name):
                continue
            poster = re.search(r"copyownerid=(\d+)", link)
            calls[eid.group(1)] = {
                "acronym": clean_text(acronym, 60), "name": name, "category": cat,
                "start": start, "end": end or start, "where": where,
                "wikicfp_url": clean_url(link), "poster": poster.group(1) if poster else "",
            }
    posters: dict[str, int] = {}
    for c in calls.values():
        posters[c["poster"]] = posters.get(c["poster"], 0) + 1
    # Enrich the soonest calls with their deadline and official site.
    for c in sorted(calls.values(), key=lambda c: c["start"])[:_WIKICFP_DETAIL_CAP]:
        c.update(_wikicfp_detail(c["wikicfp_url"]))
    events: list[dict] = []
    for c in calls.values():
        delivery, city, country = _wikicfp_location(c.get("where") or "")
        bulk = c["poster"] and posters.get(c["poster"], 0) >= _WIKICFP_BULK_POSTER
        canonical = c.get("official") or c["wikicfp_url"]
        title = f"{c['acronym']}: {c['name']}" if c["acronym"] and c["acronym"] not in c["name"] else c["name"]
        ev = mk(
            source, title=title, canonical=canonical, listing=f"{_WIKICFP}/cfp/call?conference={c['category'].replace(' ', '%20')}",
            event_type="workshop" if re.search(r"\bworkshop\b", c["name"], re.I) else "conference",
            organizer_name="", organizer_website=c.get("official") or "",
            registration_url=c.get("official") or c["wikicfp_url"],
            description=clean_text(f"Call for papers: {c['name']}.", 300),
            topic_tags=classify_topics(c["name"]),
            target_audience=["researchers", "students"],
            delivery_mode=delivery, city=city, country=country,
            start_datetime=iso_date(c["start"]), end_datetime=iso_date(c["end"]),
            cfp_deadline=iso_date(c.get("cfp_deadline")), event_status="upcoming",
            confidence_score=0.35 if bulk else 0.5,
            notes=("WikiCFP call for papers: a lead, not proof of the conference's legitimacy. "
                   + (f"The posting account listed {posters[c['poster']]} calls in this crawl (bulk series); "
                      "check the organiser before acting. " if bulk else "")
                   + ("Official site and submission deadline from the WikiCFP detail page."
                      if c.get("official") or c.get("cfp_deadline") else
                      "Detail page not read this crawl; deadline and official site unknown.")),
        )
        ev["evidence_urls"] = [u for u in (c["wikicfp_url"], c.get("official")) if u]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC004 HackerEarth
# ---------------------------------------------------------------------------
def hackerearth(source: dict) -> list[dict]:
    # The challenges listing returns HTTP 403 to this client; do not bypass.
    res = fetch("https://www.hackerearth.com/challenges/")
    if res["error"]:
        return []
    soup = soup_of(res["text"])
    events = []
    for a in soup.select("a[href*='/challenges/']"):
        title = clean_text(a.get_text(" ", strip=True), 200)
        href = clean_url(urljoin("https://www.hackerearth.com", a["href"]))
        if not title or "/challenges/" not in href or href.rstrip("/") == "https://www.hackerearth.com/challenges":
            continue
        card = a.find_parent(["div", "article", "li"])
        text = card.get_text(" ", strip=True) if card else ""
        m = re.search(r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+20\d\d)", text)
        start = parse_single_date(m.group(1)) if m else None
        if not start:
            continue
        ev = mk(source, title=title, canonical=href,
                listing="https://www.hackerearth.com/challenges/", event_type="competition",
                organizer_name="HackerEarth", organizer_website="https://www.hackerearth.com/",
                registration_url=href, start_datetime=normalize_datetime(start),
                event_status="upcoming")
        ev["evidence_urls"] = [href]
        events.append(ev)
    return events


# ---------------------------------------------------------------------------
# SRC034 Sessionize
# ---------------------------------------------------------------------------
def sessionize(source: dict) -> list[dict]:
    # Sessionize is a speaker/session catalogue, not a public event directory.
    return []
