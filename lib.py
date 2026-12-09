"""Shared utilities: HTTP, dates, URL canonicalisation, classification, JSON-LD."""
from __future__ import annotations

import html as html_mod
import json
import os
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, time as dtime, timedelta
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import requests
import warnings

from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning

# clean_text() deliberately parses arbitrary short strings (cities such as
# "Prague/Pilsen", URLs); bs4's guess that they are file paths is spurious.
warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)

from config import BOT_ID, IST, RAW_DIR, TIMEZONE_NAME, USER_AGENT, now_ist

# ---------------------------------------------------------------------------
# HTTP with per-domain rate limiting + robots.txt
# ---------------------------------------------------------------------------
_lock = threading.Lock()
_request_locks_guard = threading.Lock()
_request_locks: dict[str, threading.Lock] = {}
_last_request: dict[str, float] = {}
_robots: dict[str, RobotFileParser | None] = {}
_network_circuits: dict[str, tuple[float, str]] = {}
_active_rate_interval = ContextVar("event_horizon_rate_interval", default=1.0)
_active_source_errors = ContextVar("event_horizon_source_errors", default=None)
_stats = {"requests": 0, "renders": 0}
_stats_lock = threading.Lock()


def bump_stat(kind: str) -> None:
    with _stats_lock:
        _stats[kind] = _stats.get(kind, 0) + 1


def stats_snapshot() -> dict:
    with _stats_lock:
        return dict(_stats)


@contextmanager
def source_rate_policy(source: dict):
    """Apply the registry crawl interval to all requests made for one source."""
    intervals = {"P0": 1.0, "P1": 1.0, "P2": 2.0, "P3": 3.0}
    priority = str(source.get("priority") or "P2").strip().upper()
    rate_token = _active_rate_interval.set(intervals.get(priority, 2.0))
    errors_token = _active_source_errors.set([])
    try:
        yield
    finally:
        _active_source_errors.reset(errors_token)
        _active_rate_interval.reset(rate_token)


def source_request_errors() -> list[str]:
    return list(_active_source_errors.get() or [])


def _record_source_error(error: str) -> None:
    errors = _active_source_errors.get()
    if errors is not None and error and error not in errors and len(errors) < 4:
        errors.append(error[:180])

_session = requests.Session()
_session.headers.update({
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    "Accept-Language": "en-US,en;q=0.9",
    "Cache-Control": "no-cache",
})


def _domain(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _retry_after_seconds(value: str) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return None


def _network_circuit_error(domain: str) -> str:
    with _lock:
        state = _network_circuits.get(domain)
        if not state:
            return ""
        until, cause = state
        remaining = until - time.monotonic()
        if remaining <= 0:
            _network_circuits.pop(domain, None)
            return ""
    return f"network circuit open for {remaining:.0f}s after {cause}"


def _trip_network_circuit(domain: str, cause: str) -> None:
    if not domain:
        return
    with _lock:
        _network_circuits[domain] = (time.monotonic() + 60.0, cause[:100])


def _reset_network_circuit(domain: str) -> None:
    with _lock:
        _network_circuits.pop(domain, None)


@contextmanager
def _rate_limited(domain: str):
    """Serialize requests per host and enforce the active start interval.

    The interval is the source's priority pacing or the site's robots.txt
    Crawl-delay, whichever is longer (robots.txt is read before this runs).
    """
    with _request_locks_guard:
        domain_lock = _request_locks.setdefault(domain, threading.Lock())
    interval = _active_rate_interval.get()
    rp = _robots.get(domain)
    if rp is not None:
        try:
            interval = max(interval, float(rp.crawl_delay("*") or 0))
        except (TypeError, ValueError):
            pass
    with domain_lock:
        with _lock:
            last = _last_request.get(domain, 0.0)
        wait = interval - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        with _lock:
            _last_request[domain] = time.monotonic()
        yield


def robots_allowed(url: str) -> tuple[bool, str]:
    """Check robots.txt. Fail-open only when robots.txt itself is unreachable."""
    domain = _domain(url)
    if not domain:
        return False, "invalid domain"
    if domain in _robots:
        rp = _robots[domain]
        if rp is None:
            return True, "robots unavailable"
        return rp.can_fetch("*", url), "robots"
    scheme = urlsplit(url).scheme or "https"
    robots_url = f"{scheme}://{domain}/robots.txt"
    rp = RobotFileParser()
    try:
        with _rate_limited(domain):
            r = _session.get(robots_url, timeout=12)
        if r.status_code == 200 and r.text.strip():
            rp.parse(r.text.splitlines())
            _robots[domain] = rp
            return rp.can_fetch("*", url), "robots"
        if r.status_code in (401, 403) or r.status_code >= 500:
            _record_source_error(f"robots HTTP {r.status_code}")
        _robots[domain] = None
        return True, f"robots HTTP {r.status_code}"
    except Exception as exc:
        _robots[domain] = None
        _record_source_error(f"robots unavailable: {str(exc)[:100]}")
        return True, f"robots unavailable: {str(exc)[:60]}"


def fetch(url: str, *, timeout: int = 25, retries: int = 1,
          headers: dict | None = None, check_robots: bool = True,
          allow_status: Iterable[int] = (200,)) -> dict:
    """Fetch a URL politely. Returns dict(status, text, url, error, headers)."""
    domain = _domain(url)
    circuit_error = _network_circuit_error(domain)
    if circuit_error:
        _record_source_error(circuit_error)
        return {"status": 0, "text": "", "url": url,
                "error": circuit_error, "headers": {}}
    bump_stat("requests")
    if check_robots:
        ok, why = robots_allowed(url)
        if not ok:
            _record_source_error(f"blocked by robots.txt ({why})")
            return {"status": 0, "text": "", "url": url,
                    "error": f"blocked by robots.txt ({why})", "headers": {}}
    last_err = ""
    for attempt in range(retries + 1):
        try:
            with _rate_limited(domain):
                r = _session.get(url, timeout=timeout, allow_redirects=True,
                                 headers=headers or {})
            _reset_network_circuit(domain)
            if r.status_code in allow_status:
                return {"status": r.status_code, "text": r.text, "url": str(r.url),
                        "error": "", "headers": dict(r.headers)}
            if r.status_code in (403, 429, 503):
                retry_after = r.headers.get("Retry-After", "")
                last_err = f"HTTP {r.status_code}" + (f" Retry-After={retry_after}" if retry_after else "")
                if r.status_code == 429 and attempt < retries:
                    delay = _retry_after_seconds(retry_after)
                    if delay is None:
                        delay = 4.0
                    if delay <= 120:
                        time.sleep(delay)
                        continue
                _record_source_error(last_err)
                return {"status": r.status_code, "text": r.text[:500], "url": str(r.url),
                        "error": last_err, "headers": dict(r.headers)}
            last_err = f"HTTP {r.status_code}"
            _record_source_error(last_err)
            return {"status": r.status_code, "text": r.text[:500], "url": str(r.url),
                    "error": last_err, "headers": dict(r.headers)}
        except requests.exceptions.Timeout:
            last_err = "timeout"
        except requests.exceptions.SSLError as exc:
            last_err = f"ssl: {str(exc)[:80]}"
        except requests.exceptions.ConnectionError as exc:
            last_err = f"connection: {str(exc)[:100]}"
        except Exception as exc:
            last_err = f"fetch error: {str(exc)[:100]}"
        if attempt < retries:
            time.sleep(2 * (attempt + 1))
    if last_err.startswith(("timeout", "ssl:", "connection:")):
        _trip_network_circuit(domain, last_err)
    _record_source_error(last_err)
    return {"status": 0, "text": "", "url": url, "error": last_err, "headers": {}}


def fetch_json(url: str, **kw) -> tuple[Any | None, dict]:
    kw.setdefault("headers", {})
    kw["headers"] = {**kw["headers"], "Accept": "application/json"}
    res = fetch(url, **kw)
    if res["error"]:
        return None, res
    try:
        return json.loads(res["text"]), res
    except Exception as exc:
        res["error"] = f"invalid JSON: {str(exc)[:80]}"
        _record_source_error(res["error"])
        return None, res


_CHROME = (os.environ.get("EVENT_HORIZON_CHROME_BIN") or
           shutil.which("google-chrome") or shutil.which("chromium") or
           "/usr/bin/google-chrome")


def render(url: str, *, wait_ms: int = 8000, timeout: int = 90,
           check_robots: bool = True) -> dict:
    """Render a public page with headless Chrome (no auth, no CAPTCHA bypass)."""
    domain = _domain(url)
    circuit_error = _network_circuit_error(domain)
    if circuit_error:
        _record_source_error(circuit_error)
        return {"status": 0, "text": "", "url": url,
                "error": circuit_error, "headers": {}}
    bump_stat("renders")
    if check_robots:
        ok, why = robots_allowed(url)
        if not ok:
            _record_source_error(f"blocked by robots.txt ({why})")
            return {"status": 0, "text": "", "url": url,
                    "error": f"blocked by robots.txt ({why})", "headers": {}}
    cmd = [
        _CHROME, "--headless=new", "--no-sandbox", "--disable-gpu",
        "--disable-dev-shm-usage", "--hide-scrollbars", "--mute-audio",
        "--window-size=1400,2200", f"--virtual-time-budget={wait_ms}",
        "--dump-dom", url,
    ]
    try:
        with _rate_limited(domain):
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        body = p.stdout or ""
        if body.strip():
            _reset_network_circuit(domain)
            return {"status": 200, "text": body, "url": url, "error": "", "headers": {}}
        err = (p.stderr or "")[:300]
        _record_source_error(f"render empty: {err}")
        return {"status": 0, "text": "", "url": url, "error": f"render empty: {err}", "headers": {}}
    except subprocess.TimeoutExpired:
        _record_source_error("render timeout")
        return {"status": 0, "text": "", "url": url, "error": "render timeout", "headers": {}}
    except Exception as exc:
        _record_source_error(f"render error: {str(exc)[:100]}")
        return {"status": 0, "text": "", "url": url, "error": f"render error: {str(exc)[:120]}", "headers": {}}


def save_raw(source_id: str, label: str, content: str) -> str:
    """Store a listing snapshot for evidence (public listing pages only)."""
    if not content:
        return ""
    day = now_ist().strftime("%Y-%m-%d")
    folder = os.path.join(RAW_DIR, day)
    os.makedirs(folder, exist_ok=True)
    safe = re.sub(r"[^a-zA-Z0-9_-]+", "_", label)[:60]
    path = os.path.join(folder, f"{source_id}_{safe}.html")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content[:2_000_000])
        return os.path.relpath(path, os.path.dirname(RAW_DIR))
    except Exception:
        return ""


# ---------------------------------------------------------------------------
# Text / URL helpers
# ---------------------------------------------------------------------------
def clean_text(value: Any, limit: int | None = None) -> str:
    if value is None:
        return ""
    text = BeautifulSoup(str(value), "lxml").get_text(" ", strip=True)
    text = html_mod.unescape(text)
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


def strip_html(value: Any, limit: int | None = None) -> str:
    return clean_text(value, limit)


TRACKING = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_name", "utm_cid", "utm_reader", "utm_referrer",
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid",
    "ref_src", "ref_url", "source", "campaign", "igshid", "mkt_tok",
}


def clean_url(url: str, base: str | None = None) -> str:
    if not url:
        return ""
    if base:
        url = urljoin(base, url)
    try:
        parts = urlsplit(url.strip())
    except Exception:
        return ""
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return ""
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in TRACKING and not k.lower().startswith("utm_")]
    path = re.sub(r"/{2,}", "/", parts.path)
    if path != "/":
        path = path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path,
                       urlencode(query), ""))


def dedupe_url(url: str) -> str:
    u = clean_url(url)
    if not u:
        return ""
    p = urlsplit(u)
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if host.endswith(":80"):
        host = host[:-3]
    if host.endswith(":443"):
        host = host[:-4]
    return urlunsplit((p.scheme, host, p.path, p.query, ""))


def domain_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower().removeprefix("www.")


def title_key(title: str) -> str:
    t = unicodedata.normalize("NFKD", (title or "").lower())
    t = re.sub(r"&", " and ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t).strip()
    for noise in ("the ", "a ", "an "):
        if t.startswith(noise):
            t = t[len(noise):]
    return re.sub(r"\s+", " ", t)


def compact_title_key(title: str) -> str:
    """A punctuation and spacing insensitive key used only for duplicate candidates."""
    return title_key(title).replace(" ", "")


def similarity(a: str, b: str) -> float:
    a, b = title_key(a), title_key(b)
    if not a or not b:
        return 0.0
    ratio = SequenceMatcher(None, a, b).ratio()
    ta, tb = set(a.split()), set(b.split())
    jacc = len(ta & tb) / max(1, len(ta | tb))
    return max(ratio, (ratio + jacc) / 2)


# ---------------------------------------------------------------------------
# Date parsing
# ---------------------------------------------------------------------------
MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
MONTH_RE = r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"


def _norm_date_text(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "")
    t = t.replace("–", "-").replace("—", "-").replace("−", "-")
    # Only the standalone word: replacing every "to" turned "October" into "Oc - ber".
    t = re.sub(r"\bto\b", " - ", t, flags=re.I)
    t = re.sub(r"\s+", " ", t)
    return t.strip(" ,.;|")


def _mk_date(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _infer_year(month: int, day: int, base: date | None = None) -> int:
    base = base or now_ist().date()
    candidate = _mk_date(base.year, month, day)
    if candidate and candidate < base - timedelta(days=45):
        return base.year + 1
    return base.year


def parse_single_date(text: str, base: date | None = None) -> date | None:
    """Parse one date from a short string. Does not invent times."""
    t = _norm_date_text(text)
    if not t:
        return None
    m = re.search(r"\b(20\d{2})-(\d{2})-(\d{2})(?:T|\b)", t)
    if m:
        return _mk_date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(rf"\b(\d{{1,2}})\s+{MONTH_RE}\.?,?\s+(20\d{{2}})\b", t, re.I)
    if m:
        return _mk_date(int(m.group(3)), MONTHS[m.group(2).lower()], int(m.group(1)))
    m = re.search(rf"\b{MONTH_RE}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(20\d{{2}})\b", t, re.I)
    if m:
        return _mk_date(int(m.group(3)), MONTHS[m.group(1).lower()], int(m.group(2)))
    m = re.search(rf"\b{MONTH_RE}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", t, re.I)
    if m:
        mo, d = MONTHS[m.group(1).lower()], int(m.group(2))
        return _mk_date(_infer_year(mo, d, base), mo, d)
    m = re.search(rf"\b(\d{{1,2}})\s+{MONTH_RE}\.?\b", t, re.I)
    if m:
        mo, d = MONTHS[m.group(2).lower()], int(m.group(1))
        return _mk_date(_infer_year(mo, d, base), mo, d)
    return None


def parse_range(text: str, base: date | None = None) -> tuple[date | None, date | None]:
    """Parse common event date ranges, including cross-month and cross-year."""
    t = _norm_date_text(text)
    if not t:
        return None, None
    base = base or now_ist().date()

    # ISO start / ISO end
    m = re.search(r"\b(20\d{2}-\d{2}-\d{2})\b\s*(?:-|/|until)?\s*(20\d{2}-\d{2}-\d{2})\b", t)
    if m:
        return parse_single_date(m.group(1), base), parse_single_date(m.group(2), base)

    # MONTH d1 - d2, year   (also NOV 06 - 08)
    m = re.search(rf"\b{MONTH_RE}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*-\s*(\d{{1,2}})(?:st|nd|rd|th)?,?\s*(20\d{{2}})?", t, re.I)
    if m:
        mo = MONTHS[m.group(1).lower()]
        d1, d2 = int(m.group(2)), int(m.group(3))
        year = int(m.group(4)) if m.group(4) else _infer_year(mo, d1, base)
        return _mk_date(year, mo, d1), _mk_date(year, mo, d2)

    # MONTH d1 - MONTH d2, year
    m = re.search(rf"\b{MONTH_RE}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\s*-\s*{MONTH_RE}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s*(20\d{{2}})?", t, re.I)
    if m:
        mo1, mo2 = MONTHS[m.group(1).lower()], MONTHS[m.group(3).lower()]
        d1, d2 = int(m.group(2)), int(m.group(4))
        year = int(m.group(5)) if m.group(5) else _infer_year(mo1, d1, base)
        end_year = year + (1 if mo2 < mo1 else 0)
        return _mk_date(year, mo1, d1), _mk_date(end_year, mo2, d2)

    # d1 & d2 MONTH year (common India conference format)
    m = re.search(rf"\b(\d{{1,2}})\s*&\s*(\d{{1,2}})\s+{MONTH_RE}\.?,?\s*(20\d{{2}})?", t, re.I)
    if m:
        mo = MONTHS[m.group(3).lower()]
        d1, d2 = int(m.group(1)), int(m.group(2))
        year = int(m.group(4)) if m.group(4) else _infer_year(mo, d1, base)
        return _mk_date(year, mo, d1), _mk_date(year, mo, d2)

    # d1 - d2 MONTH year
    m = re.search(rf"\b(\d{{1,2}})\s*-\s*(\d{{1,2}})\s+{MONTH_RE}\.?,?\s*(20\d{{2}})?", t, re.I)
    if m:
        mo = MONTHS[m.group(3).lower()]
        d1, d2 = int(m.group(1)), int(m.group(2))
        year = int(m.group(4)) if m.group(4) else _infer_year(mo, d1, base)
        return _mk_date(year, mo, d1), _mk_date(year, mo, d2)

    # d1 MONTH - d2 MONTH year
    m = re.search(rf"\b(\d{{1,2}})\s+{MONTH_RE}\.?\s*-\s*(\d{{1,2}})\s+{MONTH_RE}\.?,?\s*(20\d{{2}})?", t, re.I)
    if m:
        mo1, mo2 = MONTHS[m.group(2).lower()], MONTHS[m.group(4).lower()]
        d1, d2 = int(m.group(1)), int(m.group(3))
        year = int(m.group(5)) if m.group(5) else _infer_year(mo1, d1, base)
        end_year = year + (1 if mo2 < mo1 else 0)
        return _mk_date(year, mo1, d1), _mk_date(end_year, mo2, d2)

    # Single date
    d = parse_single_date(t, base)
    return d, d


def iso_date(d: date | None) -> str | None:
    return d.isoformat() if d else None


def normalize_datetime(value: Any, fallback_tz: str = TIMEZONE_NAME) -> str | None:
    """Return ISO 8601 with an explicit offset where a time is available.
    Date-only values stay date-only (policy: do not invent midnight)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(IST).isoformat(timespec="minutes")
    if isinstance(value, date):
        return value.isoformat()
    s = str(value).strip()
    if not s:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=IST)
        return dt.astimezone(IST).isoformat(timespec="minutes")
    except Exception:
        d = parse_single_date(s)
        return d.isoformat() if d else None


def dt_of(value: Any) -> datetime | None:
    """Best-effort datetime for filtering/scoring; date-only becomes 00:00 IST."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=IST)
    s = str(value)
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            return datetime.fromisoformat(s).replace(tzinfo=IST)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=IST)
    except Exception:
        d = parse_single_date(s)
        return datetime.combine(d, dtime.min, tzinfo=IST) if d else None


def days_until(value: Any) -> int | None:
    dt = dt_of(value)
    if not dt:
        return None
    return (dt.astimezone(IST).date() - now_ist().date()).days


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
TOPIC_MAP = {
    "AI": [r"\bai\b", r"artificial intelligence", r"\bgenai\b", r"generative ai", r"\bllm\b", r"agentic", r"\bagent(s)?\b", r"prompt"],
    "ML": [r"\bml\b", r"machine learning", r"deep learning", r"\bnlp\b", r"computer vision", r"neural", r"model(s)?\b"],
    "Data Science": [r"data science", r"data scientist", r"analytics", r"datathon", r"data engineering", r"big data"],
    "Cybersecurity": [r"cyber", r"security", r"infosec", r"\bctf\b", r"capture the flag", r"ethical hacking", r"malware", r"privacy", r"pentest"],
    "Cloud": [r"\bcloud\b", r"\baws\b", r"azure", r"\bgcp\b", r"google cloud", r"serverless"],
    "DevOps": [r"devops", r"kubernetes", r"k8s", r"docker", r"\bsre\b", r"platform engineering", r"terraform", r"gitops", r"ci/cd"],
    "Open Source": [r"open source", r"\bfoss\b", r"\blinux\b", r"cncf", r"apache", r"maintainer"],
    "Robotics": [r"robot", r"autonomous", r"ros\b", r"drone"],
    "Hardware": [r"hardware", r"embedded", r"\biot\b", r"fpga", r"silicon", r"electronics", r"arduino", r"raspberry pi", r"chip"],
    "Blockchain": [r"blockchain", r"web3", r"ethereum", r"crypto", r"smart contract", r"solidity", r"defi"],
    "Startups": [r"startup", r"founder", r"venture", r"entrepreneur", r"incubator"],
    "Software Engineering": [r"software", r"developer", r"engineering", r"programming", r"full stack", r"web dev", r"mobile", r"\bapi\b", r"frontend", r"backend"],
    "Quantum": [r"quantum"],
    "AR/VR": [r"\bar\b", r"\bvr\b", r"augmented reality", r"virtual reality", r"xr\b"],
    "Gaming": [r"gaming", r"game dev", r"esports"],
}


def classify_topics(*texts: Any) -> list[str]:
    text = " ".join(clean_text(t).lower() for t in texts if t)
    tags = []
    for tag, patterns in TOPIC_MAP.items():
        if any(re.search(p, text, re.I) for p in patterns):
            tags.append(tag)
    if not tags:
        tags = ["Technology"]
    return tags


def classify_type(title: str, desc: str = "", source_family: str = "", categories: str = "") -> str:
    t = f"{title} {desc} {categories}".lower()
    if re.search(r"\bctf\b|capture the flag", t):
        return "competition"
    if re.search(r"call for (papers|speakers|proposals)|cfp\b", t):
        return "cfp"
    if re.search(r"hackathon|hackathon|buildathon|hack ?day|code sprint", t):
        return "hackathon"
    if re.search(r"bootcamp|boot camp", t):
        return "bootcamp"
    if re.search(r"webinar|livestream|online talk|virtual session", t):
        return "webinar"
    if re.search(r"workshop|training|masterclass", t):
        return "workshop"
    if re.search(r"conference|summit|symposium|congress|convention|forum|\bconf\b", t):
        return "conference"
    if re.search(r"meetup|meet-up|user group|community meet", t):
        return "meetup"
    if re.search(r"competition|contest|challenge|datathon|cup\b|olympiad|prize", t):
        return "competition"
    fam = (source_family or "").lower()
    if "hackathon" in fam:
        return "hackathon"
    if "competition" in fam:
        return "competition"
    if "cfp" in fam:
        return "cfp"
    if "community" in fam:
        return "meetup"
    if "organizer" in fam or "conference" in fam or "calendar" in fam:
        return "conference"
    if "marketplace" in fam or "event" in fam:
        return "meetup"
    return "competition"


def infer_delivery(text: str = "", location: str = "", default: str = "unknown") -> str:
    t = f"{text} {location}".lower()
    if re.search(r"\bhybrid\b", t):
        return "hybrid"
    if re.search(r"\b(online|virtual|remote|livestream|streamed|anywhere|worldwide)\b", t):
        return "online"
    if re.search(r"\b(in[- ]person|on[- ]site|venue|auditorium|campus|conference cent(er|re))\b", t):
        return "in_person"
    return default


COUNTRY_NAMES = {
    "india": "IN", "in": "IN", "singapore": "SG", "japan": "JP", "south korea": "KR",
    "korea": "KR", "china": "CN", "taiwan": "TW", "hong kong": "HK", "indonesia": "ID",
    "malaysia": "MY", "thailand": "TH", "vietnam": "VN", "philippines": "PH",
    "australia": "AU", "new zealand": "NZ", "united states": "US", "usa": "US",
    "us": "US", "canada": "CA", "united kingdom": "GB", "uk": "GB", "germany": "DE",
    "france": "FR", "spain": "ES", "italy": "IT", "netherlands": "NL", "belgium": "BE",
    "switzerland": "CH", "austria": "AT", "sweden": "SE", "finland": "FI",
    "norway": "NO", "denmark": "DK", "poland": "PL", "portugal": "PT", "ireland": "IE",
    "israel": "IL", "turkey": "TR", "uae": "AE", "united arab emirates": "AE",
    "saudi arabia": "SA", "qatar": "QA", "brazil": "BR", "mexico": "MX",
    "argentina": "AR", "chile": "CL", "colombia": "CO", "south africa": "ZA",
    "nigeria": "NG", "kenya": "KE", "egypt": "EG", "russia": "RU", "ukraine": "UA",
    "romania": "RO", "hungary": "HU", "czech republic": "CZ", "czechia": "CZ",
    "greece": "GR", "serbia": "RS", "croatia": "HR", "bulgaria": "BG",
    "slovenia": "SI", "slovakia": "SK", "estonia": "EE", "latvia": "LV", "lithuania": "LT",
    "luxembourg": "LU", "iceland": "IS", "cyprus": "CY", "malta": "MT", "algeria": "DZ",
    "morocco": "MA", "tunisia": "TN", "ghana": "GH", "ethiopia": "ET", "rwanda": "RW",
    "tanzania": "TZ", "uganda": "UG", "sri lanka": "LK", "bangladesh": "BD", "nepal": "NP",
    "pakistan": "PK", "peru": "PE", "uruguay": "UY", "ecuador": "EC",
    "oman": "OM", "bahrain": "BH", "kuwait": "KW", "macau": "MO",
    "macao": "MO", "kazakhstan": "KZ", "mongolia": "MN", "united states of america": "US",
}


def country_code(text: str) -> str:
    raw = clean_text(text).strip()
    t = raw.lower()
    if not t:
        return ""
    aliases = {"uk": "GB", "usa": "US", "uae": "AE"}
    iso_codes = set(COUNTRY_NAMES.values())
    if re.fullmatch(r"[a-z]{2}", t):
        return aliases.get(t, t.upper() if t.upper() in iso_codes else "")

    # ISO codes are accepted at the end of a location only when separated by
    # punctuation. In particular, never interpret ordinary words like "in"
    # or "us" as country names (for example, "Boston in November").
    suffix = re.search(r"(?:,|\()\s*([A-Z]{2})\)?\s*$", raw)
    if suffix:
        code = suffix.group(1)
        if code in iso_codes:
            return code
        if code.lower() in aliases:
            return aliases[code.lower()]

    for name, code in sorted(COUNTRY_NAMES.items(), key=lambda x: -len(x[0])):
        if len(name) == 2:
            continue
        if re.search(rf"\b{re.escape(name)}\b", t):
            return code
    return ""


def parse_prize(text: Any) -> tuple[float | None, str | None, str]:
    """Extract a numeric cash prize and currency from text. Never guesses currency."""
    raw = clean_text(text, 500)
    if not raw:
        return None, None, ""
    currency = None
    if re.search(r"₹|\binr\b|rupee", raw, re.I):
        currency = "INR"
    elif re.search(r"€|\beur\b|euro", raw, re.I):
        currency = "EUR"
    elif re.search(r"£|\bgbp\b|pound", raw, re.I):
        currency = "GBP"
    elif re.search(r"\$|\busd\b|dollar", raw, re.I):
        currency = "USD"
    m = re.search(r"(?:₹|€|£|\$)?\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*(k|m|lakh|lac|crore)?", raw, re.I)
    if not m:
        return None, currency, raw
    try:
        val = float(m.group(1).replace(",", ""))
        suffix = (m.group(2) or "").lower()
        if suffix == "k":
            val *= 1_000
        elif suffix == "m":
            val *= 1_000_000
        elif suffix in ("lakh", "lac"):
            val *= 100_000
        elif suffix == "crore":
            val *= 10_000_000
        return val, currency, raw
    except Exception:
        return None, currency, raw


# ---------------------------------------------------------------------------
# HTML extraction helpers
# ---------------------------------------------------------------------------
def soup_of(html: str) -> BeautifulSoup:
    return BeautifulSoup(html or "", "lxml")


def jsonld_objects(html: str) -> list[Any]:
    out = []
    s = soup_of(html)
    for sc in s.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(sc.string or "")
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            obj = stack.pop()
            if isinstance(obj, list):
                stack.extend(obj)
            elif isinstance(obj, dict):
                if "@graph" in obj and isinstance(obj["@graph"], list):
                    stack.extend(obj["@graph"])
                out.append(obj)
    return out


def jsonld_events(html: str) -> list[dict]:
    events = []
    for obj in jsonld_objects(html):
        if obj.get("@type") == "Event" or (isinstance(obj.get("@type"), list) and "Event" in obj["@type"]):
            events.append(obj)
        if obj.get("@type") == "ItemList":
            for el in obj.get("itemListElement", []) or []:
                item = el.get("item", el) if isinstance(el, dict) else {}
                if isinstance(item, dict) and (item.get("@type") == "Event" or "Event" in (item.get("@type") or [])):
                    events.append(item)
    return events


def meta_content(html: str, *names: str) -> str:
    s = soup_of(html)
    for name in names:
        tag = s.find("meta", attrs={"property": name}) or s.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            return clean_text(tag["content"])
    if s.title:
        return clean_text(s.title.get_text())
    return ""


def page_title(html: str) -> str:
    s = soup_of(html)
    if s.title:
        return clean_text(s.title.get_text())
    h1 = s.find("h1")
    return clean_text(h1.get_text()) if h1 else ""
