#!/usr/bin/env python3
"""Synchronise the local Event Horizon workbook to Google Sheets.

The local workbook is authoritative. Cloud sync is optional and deliberately
refuses to delete cloud-only event records: Discovered_Events inserts only
event_ids absent from the cloud, Run_Log is deduplicated by (run_id, source_id),
Source_Observations appends, and registry/config sheets are replaced only with
the explicit --replace-config flag.

Credentials: a Google service-account JSON key with the Sheets API enabled,
and the target spreadsheet shared with the service-account email as Editor.

Usage:
  python3 sync_sheets.py --spreadsheet-id <ID> --credentials service-account.json
  GOOGLE_SHEETS_SPREADSHEET_ID=<ID> GOOGLE_APPLICATION_CREDENTIALS=key.json python3 sync_sheets.py
  python3 sync_sheets.py --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from typing import Any

import openpyxl
import requests

try:
    import jwt  # PyJWT
except Exception:  # pragma: no cover
    jwt = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_WORKBOOK = os.path.join(BASE_DIR, "data", "Event_Horizon_Registry.xlsx")
SCOPES = "https://www.googleapis.com/auth/spreadsheets"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://sheets.googleapis.com/v4/spreadsheets"


class SyncBlocked(RuntimeError):
    pass


class SheetsClient:
    def __init__(self, spreadsheet_id: str, credentials_path: str):
        self.spreadsheet_id = spreadsheet_id
        self.credentials_path = credentials_path
        self._token: str | None = None
        self._token_expiry = 0.0
        self.session = requests.Session()

    # -- auth -------------------------------------------------------------
    def _load_credentials(self) -> dict:
        if not os.path.exists(self.credentials_path):
            raise SyncBlocked(f"credentials file not found: {self.credentials_path}")
        with open(self.credentials_path, encoding="utf-8") as fh:
            creds = json.load(fh)
        if creds.get("type") != "service_account" or not creds.get("client_email") or not creds.get("private_key"):
            raise SyncBlocked("credentials must be a Google service-account JSON key "
                              "(type=service_account, client_email, private_key)")
        return creds

    def token(self) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        if jwt is None:
            raise SyncBlocked("PyJWT is required for service-account auth: pip install PyJWT cryptography")
        creds = self._load_credentials()
        now = int(time.time())
        assertion = jwt.encode(
            {"iss": creds["client_email"], "scope": SCOPES, "aud": TOKEN_URL,
             "iat": now, "exp": now + 3600},
            creds["private_key"], algorithm="RS256",
            headers={"alg": "RS256", "typ": "JWT"},
        )
        resp = self.session.post(TOKEN_URL, data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        }, timeout=30)
        if resp.status_code != 200:
            raise SyncBlocked(f"Google token exchange failed HTTP {resp.status_code}: {resp.text[:300]}")
        payload = resp.json()
        self._token = payload["access_token"]
        self._token_expiry = time.time() + int(payload.get("expires_in", 3600))
        return self._token

    def _request(self, method: str, url: str, **kw) -> dict:
        headers = {"Authorization": f"Bearer {self.token()}", "Content-Type": "application/json"}
        resp = self.session.request(method, url, headers=headers, timeout=60, **kw)
        if resp.status_code >= 400:
            detail = resp.text[:500]
            if resp.status_code == 403:
                raise SyncBlocked("Google Sheets returned 403. Enable the Google Sheets API, share the "
                                  f"spreadsheet with the service-account email as Editor, and check the ID. {detail}")
            if resp.status_code == 404:
                raise SyncBlocked(f"Spreadsheet or sheet not found (404). Check --spreadsheet-id. {detail}")
            raise SyncBlocked(f"Sheets API HTTP {resp.status_code}: {detail}")
        return resp.json() if resp.text else {}

    # -- API --------------------------------------------------------------
    def metadata(self) -> dict:
        return self._request("GET", f"{API}/{self.spreadsheet_id}?fields=sheets.properties")

    def ensure_sheet(self, title: str) -> None:
        names = {s["properties"]["title"] for s in self.metadata().get("sheets", [])}
        if title in names:
            return
        body = {"requests": [{"addSheet": {"properties": {"title": title}}}]}
        self._request("POST", f"{API}/{self.spreadsheet_id}:batchUpdate", json=body)

    def get_values(self, range_: str) -> list[list[Any]]:
        data = self._request("GET", f"{API}/{self.spreadsheet_id}/values/{range_}?majorDimension=ROWS")
        return data.get("values", [])

    def update_values(self, range_: str, values: list[list[Any]]) -> None:
        self._request("PUT", f"{API}/{self.spreadsheet_id}/values/{range_}?valueInputOption=RAW",
                      json={"range": range_, "majorDimension": "ROWS", "values": values})

    def append_values(self, range_: str, values: list[list[Any]]) -> None:
        self._request("POST",
                      f"{API}/{self.spreadsheet_id}/values/{range_}:append"
                      "?valueInputOption=RAW&insertDataOption=INSERT_ROWS",
                      json={"range": range_, "majorDimension": "ROWS", "values": values})


def rows_from_sheet(ws, start_row: int = 2) -> list[list[Any]]:
    rows = []
    for r in range(start_row, ws.max_row + 1):
        vals = [ws.cell(r, c).value for c in range(1, ws.max_column + 1)]
        if any(v not in (None, "") for v in vals):
            rows.append(["" if v is None else str(v) if isinstance(v, datetime) else v for v in vals])
    return rows


def trim_trailing_blank(row: list[Any]) -> list[Any]:
    while row and row[-1] in (None, ""):
        row.pop()
    return row


def sync(workbook: str, spreadsheet_id: str, credentials: str, dry_run: bool,
         replace_config: bool) -> dict:
    wb = openpyxl.load_workbook(workbook, data_only=True)
    if "Discovered_Events" not in wb.sheetnames or "Run_Log" not in wb.sheetnames:
        raise SyncBlocked("workbook is missing Discovered_Events or Run_Log")
    client = None if dry_run else SheetsClient(spreadsheet_id, credentials)

    summary = {"mode": "dry-run" if dry_run else "sync", "spreadsheet_id": spreadsheet_id,
               "sheets": {}, "blocked": None}
    # Discovered_Events: append only events whose event_id is absent in the cloud.
    ws = wb["Discovered_Events"]
    headers = [c.value for c in ws[1]]
    local_rows = rows_from_sheet(ws)
    if dry_run:
        summary["sheets"]["Discovered_Events"] = {"local_rows": len(local_rows), "would_append": len(local_rows)}
    else:
        client.ensure_sheet("Discovered_Events")
        existing = client.get_values("Discovered_Events!A2:A")
        existing_ids = {str(r[0]) for r in existing if r and r[0]}
        new_rows = [r for r in local_rows if str(r[0]) not in existing_ids]
        if not existing:
            client.update_values("Discovered_Events!A1", [headers])
        if new_rows:
            client.append_values("Discovered_Events!A1", new_rows)
        summary["sheets"]["Discovered_Events"] = {"local_rows": len(local_rows),
                                                  "cloud_existing": len(existing_ids),
                                                  "appended": len(new_rows)}

    # Run_Log: append rows whose (run_id, source_id) pair is absent.
    ws = wb["Run_Log"]
    headers = [c.value for c in ws[1]]
    local_rows = rows_from_sheet(ws)
    if dry_run:
        summary["sheets"]["Run_Log"] = {"local_rows": len(local_rows), "would_append": len(local_rows)}
    else:
        client.ensure_sheet("Run_Log")
        existing = client.get_values("Run_Log!A2:D")
        existing_keys = {f"{r[0]}|{r[3]}" for r in existing if len(r) >= 4}
        new_rows = [r for r in local_rows if f"{r[0]}|{r[3]}" not in existing_keys]
        if not existing:
            client.update_values("Run_Log!A1", [headers])
        if new_rows:
            client.append_values("Run_Log!A1", new_rows)
        summary["sheets"]["Run_Log"] = {"local_rows": len(local_rows), "appended": len(new_rows)}

    # Source_Observations: append this run's rows once; retries must be idempotent.
    if "Source_Observations" in wb.sheetnames:
        ws = wb["Source_Observations"]
        headers = [c.value for c in ws[1]]
        local_rows = rows_from_sheet(ws)
        if dry_run:
            summary["sheets"]["Source_Observations"] = {"local_rows": len(local_rows), "would_append": len(local_rows)}
        else:
            client.ensure_sheet("Source_Observations")
            existing = client.get_values("Source_Observations!A1:H")
            if not existing:
                client.update_values("Source_Observations!A1", [headers])
            existing_keys = {(str(r[0]), str(r[7])) for r in existing[1:] if len(r) >= 8}
            new_rows = [r for r in local_rows
                        if len(r) >= 8 and (str(r[0]), str(r[7])) not in existing_keys]
            if new_rows:
                client.append_values("Source_Observations!A1", new_rows)
            summary["sheets"]["Source_Observations"] = {
                "local_rows": len(local_rows), "appended": len(new_rows)}

    # Config/registry sheets: only with explicit opt-in because they overwrite cloud edits.
    if replace_config:
        for title in ("Source_Registry", "Overview"):
            if title not in wb.sheetnames:
                continue
            ws = wb[title]
            headers = [c.value for c in ws[1]]
            rows = rows_from_sheet(ws, start_row=2)
            if dry_run:
                summary["sheets"][title] = {"local_rows": len(rows), "would_replace": True}
            else:
                client.ensure_sheet(title)
                client.update_values(f"{title}!A1", [headers] + rows)
                summary["sheets"][title] = {"local_rows": len(rows), "replaced": True}
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Sync Event Horizon workbook to Google Sheets")
    ap.add_argument("--workbook", default=DEFAULT_WORKBOOK)
    ap.add_argument("--spreadsheet-id", default=os.environ.get("GOOGLE_SHEETS_SPREADSHEET_ID", ""))
    ap.add_argument("--credentials", default=os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", ""))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--replace-config", action="store_true",
                    help="also replace Source_Registry and Overview (overwrites cloud edits)")
    args = ap.parse_args()

    if not os.path.exists(args.workbook):
        print(f"BLOCKED: workbook not found: {args.workbook}", file=sys.stderr)
        return 2
    if not args.dry_run:
        if not args.spreadsheet_id:
            print("BLOCKED: no spreadsheet ID. Set GOOGLE_SHEETS_SPREADSHEET_ID or pass "
                  "--spreadsheet-id. No cloud update was attempted.", file=sys.stderr)
            return 2
        if not args.credentials:
            print("BLOCKED: no service-account credentials. Set GOOGLE_APPLICATION_CREDENTIALS or "
                  "pass --credentials. No cloud update was attempted.", file=sys.stderr)
            return 2
    try:
        summary = sync(args.workbook, args.spreadsheet_id, args.credentials,
                       args.dry_run, args.replace_config)
    except SyncBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
