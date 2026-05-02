"""Diagnostic script for the 'all zeros' problem AND deep-dives per director.

Run this from the project root:

    python diagnose.py                     # general summary (one month)
    python diagnose.py "Thomas Gavor"      # deep dive on one director (full YTD)

It does NOT send any Slack messages. It just prints what Aloha is returning
and where the data flow is breaking down. Copy the output and share it.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from collections import Counter
from datetime import date, timedelta

# Load .env if present
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("diagnose")

from src.aloha_client import AlohaClient, _parse_appointment
from src.config import load_config
from src.metrics import (
    aggregate_for_director,
    classify_code,
    today_in_tz,
    window_bounds,
)
from src.sheets_client import load_directors


def banner(title: str) -> None:
    print("\n" + "=" * 70)
    print(f"  {title}")
    print("=" * 70)


def deep_dive_director(name_query: str) -> int:
    """Print a full year of data for one director, showing exactly why
    Total / Completed / Incomplete come out the way they do."""
    cfg = load_config()
    today = today_in_tz(cfg.timezone)
    ytd_start, _, _, _ = window_bounds(today)

    banner(f"DEEP DIVE: '{name_query}'")
    print(f"  Window: {ytd_start} -> {today} (YTD)")

    # Find the director
    directors = load_directors(
        cfg.google_service_account_json,
        cfg.google_sheet_id,
        cfg.google_sheet_tab,
    )
    matches = [d for d in directors if name_query.lower() in d.name.lower()]
    if not matches:
        print(f"  No director found matching '{name_query}'.")
        print(f"  Directors loaded: {[d.name for d in directors]}")
        return 1
    if len(matches) > 1:
        print(f"  Multiple matches: {[d.name for d in matches]}. Use a more specific name.")
        return 1
    d = matches[0]
    wanted = {str(c).strip() for c in d.client_ids}
    print(f"  Director: {d.name}")
    print(f"  Slack ID: {d.slack_user_id}")
    print(f"  Include BCBA: {d.include_bcba}")
    print(f"  Caseload ({len(d.client_ids)} clients): {sorted(wanted)}")

    # Fetch the full YTD chunked
    aloha = AlohaClient(
        token_url=cfg.aloha_token_url,
        api_base_url=cfg.aloha_api_base_url,
        client_id=cfg.aloha_client_id,
        secret_key=cfg.aloha_secret_key,
    )
    print("\n  Fetching YTD appointments (monthly chunks)...")
    all_appts = aloha.fetch_appointments_chunked(ytd_start, today)
    print(f"  Total YTD rows from Aloha (all directors): {len(all_appts)}")

    # Filter to this director's clients (no other filter yet)
    his = [a for a in all_appts if a.client_id in wanted]
    print(f"  Rows on this director's caseload: {len(his)}")

    # --- Duplicate appointment-row detection ---
    banner("DUPLICATES")
    appt_id_count = Counter(a.raw.get("appointmentId") for a in his)
    dupes = [(aid, n) for aid, n in appt_id_count.items() if n > 1]
    print(f"  Distinct appointmentIds: {len(appt_id_count)}")
    print(f"  appointmentIds appearing more than once: {len(dupes)}")
    if dupes:
        print(f"  >>> {len(dupes)} appointments are returning multiple rows.")
        print(f"  >>> This DOES inflate the totals. Sample (id, count, billingCodes):")
        for aid, n in sorted(dupes, key=lambda x: -x[1])[:10]:
            codes = [a.billing_code for a in his if a.raw.get("appointmentId") == aid]
            hours = [a.billing_hours for a in his if a.raw.get("appointmentId") == aid]
            print(f"      {aid}: {n} rows, codes={codes}, hours={hours}")
    else:
        print("  No duplicate appointmentIds. (No double-counting from dupes.)")

    # --- Cancellation breakdown ---
    banner("CANCELLATION STATUS")
    canceled_types = Counter(
        (a.raw.get("canceledType") or "").strip() for a in his
    )
    print("  Raw canceledType values on his caseload (count : value):")
    for v, n in canceled_types.most_common():
        excluded = "EXCLUDED" if v.lower() not in ("active", "") else "kept"
        print(f"    {n:5d}  {v!r:20s} -> {excluded}")

    # Drop canceled rows for the rest of the analysis
    his_kept = [a for a in his if not a.is_canceled]
    print(f"\n  After dropping canceled rows: {len(his_kept)} appointments left.")

    # --- Completed vs Incomplete ---
    banner("COMPLETED vs INCOMPLETE")
    print(f"  Completed (will count toward Completed bucket): "
          f"{sum(1 for a in his_kept if a.is_completed)}")
    print(f"  Incomplete (will count toward Incomplete bucket): "
          f"{sum(1 for a in his_kept if not a.is_completed)}")

    incomplete = [a for a in his_kept if not a.is_completed]
    incomplete_total = sum(a.billing_hours for a in incomplete)
    print(f"\n  ALL INCOMPLETE rows (sum = {incomplete_total:.2f} hours):")
    print(f"    {'date':10s}  {'code':6s}  {'hrs':>6s}  "
          f"{'client':12s}  {'staff':25s}  {'raw_completed'}")
    running = 0.0
    incomplete_sorted = sorted(
        incomplete,
        key=lambda a: (a.appointment_date or date(1900, 1, 1), a.client_id),
    )
    for a in incomplete_sorted:
        running += a.billing_hours
        client_label = f"{a.client_id}"
        client_name = a.raw.get("clientName") or ""
        if client_name:
            client_label = f"{a.client_id}/{client_name[:8]}"
        print(
            f"    {str(a.appointment_date):10s}  {a.billing_code:6s}  "
            f"{a.billing_hours:6.2f}  {client_label:12s}  "
            f"{(a.staff_name or '-'):25s}  {a.raw.get('completed')!r}  "
            f"[running: {running:.2f}]"
        )

    # Also write to CSV for easy filtering in Excel.
    # Save next to this script so the file is easy to find regardless of
    # where the terminal's working directory was when you ran it.
    import csv
    here = os.path.dirname(os.path.abspath(__file__))
    csv_filename = f"incomplete_{name_query.replace(' ', '_').lower()}.csv"
    csv_path = os.path.join(here, csv_filename)
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow([
            "appointmentDate", "billingCode", "billingHours",
            "clientId", "clientName", "staffName", "renderingProvider",
            "completed_raw", "canceledType", "appointmentId",
        ])
        for a in incomplete_sorted:
            r = a.raw
            w.writerow([
                a.appointment_date, a.billing_code, a.billing_hours,
                a.client_id, r.get("clientName"), a.staff_name,
                r.get("renderingProvider"),
                r.get("completed"), r.get("canceledType"),
                r.get("appointmentId"),
            ])
    print(f"\n  CSV written ({len(incomplete)} rows):")
    print(f"    {csv_path}")
    print(f"  Open that path in Excel/File Explorer to sort and filter.")

    # --- Breakdown by month and bucket ---
    banner("BY MONTH x BUCKET (after dropping canceled)")
    month_totals: dict = {}
    for a in his_kept:
        if a.appointment_date is None:
            continue
        bucket = classify_code(a.billing_code) or "ignored"
        key = (a.appointment_date.strftime("%Y-%m"), bucket)
        m = month_totals.setdefault(key, {"completed": 0.0, "incomplete": 0.0, "rows": 0})
        m["rows"] += 1
        if a.is_completed:
            m["completed"] += a.billing_hours
        else:
            m["incomplete"] += a.billing_hours

    print(f"  {'Month':9s} {'Bucket':8s} {'Rows':>6s} "
          f"{'Completed':>11s} {'Incomplete':>12s} {'Total':>9s}")
    for key in sorted(month_totals.keys()):
        month, bucket = key
        m = month_totals[key]
        total = m["completed"] + m["incomplete"]
        print(f"  {month:9s} {bucket:8s} {m['rows']:6d} "
              f"{m['completed']:11.2f} {m['incomplete']:12.2f} {total:9.2f}")

    # --- Breakdown by billing code (the 'why are codes ignored' check) ---
    banner("BY BILLING CODE (his caseload, kept rows)")
    by_code: dict = {}
    for a in his_kept:
        c = (a.billing_code or "").strip()
        b = by_code.setdefault(c, {"rows": 0, "hours": 0.0, "bucket": classify_code(c) or "ignored"})
        b["rows"] += 1
        b["hours"] += a.billing_hours
    for c in sorted(by_code.keys(), key=lambda x: -by_code[x]["hours"]):
        b = by_code[c]
        print(f"    {c!r:12s} {b['bucket']:8s}  {b['rows']:5d} rows  "
              f"{b['hours']:8.2f} hrs")

    # --- Final totals (what the DM will show) ---
    banner("FINAL DM TOTALS")
    metrics = aggregate_for_director(all_appts, list(wanted), today)
    print(f"  WTD  BT:   total={metrics.wtd.bt.total:8.2f}  "
          f"completed={metrics.wtd.bt.completed:8.2f}  incomplete={metrics.wtd.bt.incomplete:8.2f}")
    print(f"  WTD  BCBA: total={metrics.wtd.bcba.total:8.2f}  "
          f"completed={metrics.wtd.bcba.completed:8.2f}  incomplete={metrics.wtd.bcba.incomplete:8.2f}")
    print(f"  MTD  BT:   total={metrics.mtd.bt.total:8.2f}  "
          f"completed={metrics.mtd.bt.completed:8.2f}  incomplete={metrics.mtd.bt.incomplete:8.2f}")
    print(f"  MTD  BCBA: total={metrics.mtd.bcba.total:8.2f}  "
          f"completed={metrics.mtd.bcba.completed:8.2f}  incomplete={metrics.mtd.bcba.incomplete:8.2f}")
    print(f"  YTD  BT:   total={metrics.ytd.bt.total:8.2f}  "
          f"completed={metrics.ytd.bt.completed:8.2f}  incomplete={metrics.ytd.bt.incomplete:8.2f}")
    print(f"  YTD  BCBA: total={metrics.ytd.bcba.total:8.2f}  "
          f"completed={metrics.ytd.bcba.completed:8.2f}  incomplete={metrics.ytd.bcba.incomplete:8.2f}")

    return 0


def _import_aggregate_for_director():
    # Forward import so deep_dive_director can see it without breaking the
    # general-purpose main() flow.
    from src.metrics import aggregate_for_director  # noqa: F401
    return aggregate_for_director


def main() -> int:
    # If a director name was passed as an argument, do the deep dive.
    if len(sys.argv) > 1:
        return deep_dive_director(" ".join(sys.argv[1:]))

    cfg = load_config()
    today = today_in_tz(cfg.timezone)
    ytd_start, mtd_start, wtd_start, _ = window_bounds(today)

    banner("STEP 1 - Configuration loaded")
    print(f"  Today (in {cfg.timezone}): {today}")
    print(f"  WTD start: {wtd_start}")
    print(f"  MTD start: {mtd_start}")
    print(f"  YTD start: {ytd_start}")
    print(f"  Aloha API base:  {cfg.aloha_api_base_url}")
    print(f"  Aloha token URL: {cfg.aloha_token_url}")

    banner("STEP 2 - Google Sheet directors")
    directors = load_directors(
        cfg.google_service_account_json,
        cfg.google_sheet_id,
        cfg.google_sheet_tab,
    )
    print(f"  Loaded {len(directors)} active director(s):")
    sheet_client_ids: set[str] = set()
    for d in directors:
        bcba_flag = " [+BCBA]" if d.include_bcba else ""
        print(f"    - {d.name} ({d.slack_user_id}){bcba_flag}")
        print(f"        client_ids: {d.client_ids!r}")
        sheet_client_ids.update(str(c).strip() for c in d.client_ids)
    print(f"\n  Total unique client_ids in sheet: {len(sheet_client_ids)}")
    print(f"  Sample: {sorted(sheet_client_ids)[:10]}")

    banner("STEP 3 - Raw Aloha response (single month: MTD)")
    aloha = AlohaClient(
        token_url=cfg.aloha_token_url,
        api_base_url=cfg.aloha_api_base_url,
        client_id=cfg.aloha_client_id,
        secret_key=cfg.aloha_secret_key,
    )

    # Fetch one month via raw request so we can see the entire response shape
    aloha._ensure_token()  # noqa: SLF001
    import requests
    url = f"{cfg.aloha_api_base_url.rstrip('/')}/report/appointments"
    params = {"startDate": mtd_start.isoformat(), "endDate": today.isoformat()}
    print(f"  GET {url}")
    print(f"  params: {params}")
    r = requests.get(url, params=params, headers=aloha._auth_headers(), timeout=180)  # noqa: SLF001
    print(f"  HTTP status: {r.status_code}")

    try:
        payload = r.json()
    except Exception as e:
        print(f"  Could not decode JSON: {e}")
        print(f"  Raw text: {r.text[:1000]}")
        return 2

    if isinstance(payload, dict):
        items = payload.get("data") or []
        print(f"  Response status: {payload.get('status')}")
        print(f"  Response message: {payload.get('message')!r}")
    else:
        items = payload or []

    print(f"  Number of rows in response: {len(items)}")

    if not items:
        print("\n  >>> Aloha returned 0 rows. That's the source of the zero hours.")
        print("  >>> Check: did the API key get rotated? Is there actually any")
        print("  >>>        appointment data for this date range?")
        return 0

    banner("STEP 4 - First row keys & values")
    first = items[0]
    print(f"  Keys: {sorted(first.keys())}")
    print()
    for k in sorted(first.keys()):
        v = first[k]
        s = str(v)
        if len(s) > 80:
            s = s[:77] + "..."
        print(f"    {k:30s} = {s}")

    banner("STEP 5 - Field distributions across all rows")
    parsed = [_parse_appointment(raw) for raw in items]
    parsed_ok = [p for p in parsed if p is not None]
    print(f"  Parsed OK: {len(parsed_ok)} / {len(items)}")

    aloha_client_ids = Counter(p.client_id for p in parsed_ok)
    print(f"\n  Top 15 clientId values from Aloha (count : id):")
    for cid, n in aloha_client_ids.most_common(15):
        in_sheet = "<-- in sheet" if cid in sheet_client_ids else ""
        print(f"    {n:5d}  {cid}  {in_sheet}")

    billing_codes = Counter(p.billing_code for p in parsed_ok)
    print(f"\n  Billing code distribution:")
    for code, n in billing_codes.most_common():
        cls = classify_code(code) or "ignored"
        print(f"    {n:5d}  {code!r:15s} -> {cls}")

    completed_states = Counter(p.is_completed for p in parsed_ok)
    canceled_states = Counter(p.is_canceled for p in parsed_ok)
    print(f"\n  Completed flag: {dict(completed_states)}")
    print(f"  Canceled flag:  {dict(canceled_states)}")

    dates_parsed = sum(1 for p in parsed_ok if p.appointment_date is not None)
    print(f"  Appointment dates parsed OK: {dates_parsed} / {len(parsed_ok)}")
    if dates_parsed < len(parsed_ok):
        print("    >>> Some appointmentDate values failed to parse. "
              "Look at STEP 4 above for the format.")

    banner("STEP 6 - Director <-> Aloha clientId overlap")
    aloha_id_set = set(aloha_client_ids.keys())
    overlap = sheet_client_ids & aloha_id_set
    only_sheet = sheet_client_ids - aloha_id_set
    only_aloha = aloha_id_set - sheet_client_ids
    print(f"  client_ids in BOTH sheet and Aloha: {len(overlap)}")
    print(f"    {sorted(overlap)[:20]}")
    print(f"\n  client_ids in sheet but NOT in Aloha (these directors will get 0): {len(only_sheet)}")
    print(f"    {sorted(only_sheet)[:20]}")
    print(f"\n  client_ids in Aloha but NOT in any director's row: {len(only_aloha)}")
    print(f"    {sorted(only_aloha)[:20]}")

    if not overlap:
        print("\n  >>> ZERO overlap between sheet client IDs and Aloha client IDs.")
        print("  >>> This is the problem. Look at the IDs above and you'll")
        print("  >>> see if it's a format mismatch (leading zeros, prefixes,")
        print("  >>> client NAMES instead of IDs in the sheet, etc.).")

    banner("STEP 7 - What would each director get this month")
    for d in directors:
        wanted = {str(c).strip() for c in d.client_ids}
        bt_total = bcba_total = 0.0
        for p in parsed_ok:
            if p.is_canceled:
                continue
            if p.client_id not in wanted:
                continue
            bucket = classify_code(p.billing_code)
            if bucket == "BT":
                bt_total += p.billing_hours
            elif bucket == "BCBA":
                bcba_total += p.billing_hours
        bcba_str = f", BCBA={bcba_total:.2f}" if d.include_bcba else ""
        print(f"  {d.name:25s} BT={bt_total:.2f}{bcba_str}")

    banner("DIAGNOSIS")
    if not overlap:
        print("  PROBLEM: The client IDs in your Google Sheet don't match the")
        print("           clientId values Aloha is returning. Compare STEP 2's")
        print("           'client_ids' to STEP 5's 'Top 15 clientId values'.")
        print("           Most likely: sheet has client NAMES, or wrong column.")
        print("  FIX:     Edit the 'Aloha Client ID' column in your sheet to")
        print("           hold the integer IDs Aloha returns.")
    elif not any(classify_code(c) for c in billing_codes):
        print("  PROBLEM: None of the billing codes Aloha returned are in your")
        print("           BT or BCBA buckets. See STEP 5 for the codes Aloha")
        print("           actually uses.")
        print("  FIX:     Edit BT_CODES / BCBA_CODES near the top of")
        print("           src/metrics.py to include the codes you saw above.")
    elif dates_parsed == 0:
        print("  PROBLEM: appointmentDate values failed to parse.")
        print("  FIX:     Look at STEP 4 for the actual date format and add")
        print("           it to _parse_appointment_date in src/aloha_client.py.")
    else:
        print("  Everything looks plausible. If hours are still 0, share this")
        print("  output (redact any PHI/names) and we'll look closer.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
