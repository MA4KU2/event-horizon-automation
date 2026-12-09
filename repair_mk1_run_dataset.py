#!/usr/bin/env python3
"""Create a conservative corrected export from EH-20261129-034719.

This repair intentionally does not infer Unstop event dates from its browse
feed.  Those values represent opportunity/round timing for many listings and
the raw run does not retain a detail-page capture from which dates can be
proved.  The next crawl resolves dates from the public AMP detail page.
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import date
from pathlib import Path
from urllib.parse import urljoin

from config import discovery_windows
from lib import clean_text, dt_of
from pipeline import dedupe_events, score_band, score_event


RUN_ID = "EH-20261129-034719"
RUN_DATE = date(2026, 11, 29)


def registration_state(event: dict) -> str:
    deadline = dt_of(event.get("registration_deadline"))
    if deadline and deadline.date() < RUN_DATE:
        return "closed"
    # The successful run's notes are direct evidence only where they say so.
    if "registrations open" in (event.get("notes") or "").lower():
        return "open"
    return "unknown"


def strip_generated_notes(notes: str) -> str:
    parts = (notes or "").split(" Needs Verification:", 1)[0]
    if parts.startswith("Score: "):
        parts = parts.split(". ", 1)[1] if ". " in parts else ""
    parts = re.sub(r"\s*Canonical page opened but title mismatch \([^)]*\)", "", parts)
    return parts.strip()


def repair(events: list[dict]) -> tuple[list[dict], dict]:
    stats = {"input": len(events), "closed_removed": 0, "unstop_dates_suppressed": 0}
    prepared = []
    for original in events:
        event = dict(original)
        event["city"] = clean_text(event.get("city") or "", 120)
        event["region"] = clean_text(event.get("region") or "", 120)
        event["registration_status"] = registration_state(event)
        if event["registration_status"] == "closed":
            stats["closed_removed"] += 1
            continue
        event["notes"] = strip_generated_notes(event.get("notes") or "")
        if event.get("source_id") == "SRC002":
            website = str(event.get("organizer_website") or "").strip()
            if website and not website.startswith(("https://", "http://")):
                event["organizer_website"] = urljoin("https://unstop.com/", website.lstrip("/"))
            # No AMP/detail response was saved with this run.  Retaining these
            # browse-feed values would falsely present registration timing as
            # event timing, so suppress them until the next crawl rehydrates.
            if event.get("start_datetime") or event.get("end_datetime"):
                event["start_datetime"] = None
                event["end_datetime"] = None
                stats["unstop_dates_suppressed"] += 1
            event["event_status"] = "upcoming"
            suffix = "Unstop browse-feed dates suppressed: require public detail-page extraction."
            event["notes"] = " ".join(x for x in (event["notes"], suffix) if x)
        prepared.append(event)

    deduped = dedupe_events(prepared)
    stats["duplicates_merged"] = len(prepared) - len(deduped)
    # merge_events can fill the blank Unstop dates from a duplicate's
    # submission window.  That is still not proof of the in-person/event
    # schedule, so retain the conservative policy after merging as well.
    for event in deduped:
        if event.get("source_id") == "SRC002":
            event["start_datetime"] = None
            event["end_datetime"] = None
            event["event_status"] = "upcoming"
    windows = discovery_windows(RUN_DATE)
    for event in deduped:
        score, parts = score_event(event, windows)
        event["score"] = score
        event["score_label"] = score_band(score)
        event["score_parts"] = parts
        event["notes"] = " ".join(x for x in (
            f"Score: {score}/100 ({score_band(score)}).", event.get("notes")
        ) if x)
    deduped.sort(key=lambda e: (-e["score"], e.get("start_datetime") or "9999", e.get("title") or ""))
    stats["output"] = len(deduped)
    return deduped, stats


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--audit", type=Path)
    args = parser.parse_args()
    document = json.loads(args.input.read_text(encoding="utf-8"))
    if document.get("run", {}).get("run_id") != RUN_ID:
        raise SystemExit(f"Expected {RUN_ID}; got {document.get('run', {}).get('run_id')}")
    repaired, stats = repair(document["events"])
    document["run"] = dict(document["run"], corrected_from=RUN_ID,
                           correction_policy="conservative-unstop-date-suppression-v1")
    document["events"] = repaired
    args.output.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.audit:
        args.audit.write_text(
            "# EH-20261129-034719 conservative data repair\n\n"
            f"- Input events: {stats['input']}\n"
            f"- Closed registrations removed: {stats['closed_removed']}\n"
            f"- Unstop date pairs suppressed: {stats['unstop_dates_suppressed']}\n"
            f"- Duplicate records merged: {stats['duplicates_merged']}\n"
            f"- Corrected actionable events: {stats['output']}\n\n"
            "Unstop browse-feed dates were not retained because the run did not save each public detail page. "
            "The next crawl uses the public AMP detail page and only stores event dates it can parse from that page.\n",
            encoding="utf-8")
    print(json.dumps(stats, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
