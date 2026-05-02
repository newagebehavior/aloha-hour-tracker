"""Before/after sanity check for the client-19675 (TJ) CPT-exclusion fix.

Run locally from the project root (where .env lives):

    python verify_19675.py

It does NOT send Slack messages. It hits the real Aloha API for the YTD
window, filters down to client 19675, and prints:

  1. A per-billing-code breakdown of TJ's active rows (counts + hours).
  2. The aggregate_window result for him computed two ways:
       BEFORE - exclusion temporarily disabled (what production sees today)
       AFTER  - the new logic with insurance-billed CPTs excluded
  3. The delta, and a cross-check against the raw breakdown.
"""
from __future__ import annotations

import collections
import logging
import os
import sys

# Load .env (handle the dotenv-in-script edge case)
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    env_path = os.path.join(os.path.dirname(__file__), ".env")
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# Make `src` importable regardless of cwd
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from src.aloha_client import AlohaClient
from src.config import load_config
from src import metrics
from src.metrics import (
    INSURANCE_BILLED_CPT_CODES,
    aggregate_window,
    classify_code,
    today_in_tz,
    window_bounds,
)


CLIENT_ID = "19675"


def main() -> int:
    cfg = load_config()
    today = today_in_tz(cfg.timezone)
    ytd_start, _, _, end = window_bounds(today)

    print(f"Today (TZ={cfg.timezone}): {today}")
    print(f"YTD window: {ytd_start} -> {end}")
    print()

    client = AlohaClient(
        token_url=cfg.aloha_token_url,
        api_base_url=cfg.aloha_api_base_url,
        client_id=cfg.aloha_client_id,
        secret_key=cfg.aloha_secret_key,
    )
    all_appts = client.fetch_appointments_chunked(ytd_start, end)
    print(f"Total Aloha rows fetched (YTD): {len(all_appts)}")

    tj = [a for a in all_appts if str(a.client_id).strip() == CLIENT_ID]
    tj_active = [a for a in tj if not a.is_canceled]
    print(f"Rows for client {CLIENT_ID}:        "
          f"{len(tj)}  (active, not canceled: {len(tj_active)})")
    print()

    # --- Raw per-code breakdown ---------------------------------------
    print(f"RAW per-code breakdown for client {CLIENT_ID} (active rows, YTD):")
    by_code: dict[str, list] = collections.defaultdict(lambda: [0, 0.0])
    for a in tj_active:
        code = (a.billing_code or "").strip()
        by_code[code][0] += 1
        by_code[code][1] += a.billing_hours
    total_rows = sum(c for c, _ in by_code.values())
    total_hours = sum(h for _, h in by_code.values())
    excluded_set = {c.upper() for c in INSURANCE_BILLED_CPT_CODES}
    for code, (cnt, hrs) in sorted(by_code.items()):
        bucket = classify_code(code) or "(ignored)"
        flag = "EXCLUDED" if code.strip().upper() in excluded_set else ""
        print(f"  {code!r:>10}  {bucket:>9}  {cnt:>3} rows  {hrs:>8.2f} hrs  {flag}")
    print(f"  {'TOTAL':>10}  {'':>9}  {total_rows:>3} rows  {total_hours:>8.2f} hrs")
    print()

    # --- AFTER (current code) -----------------------------------------
    after = aggregate_window(all_appts, [CLIENT_ID], ytd_start, end)
    # --- BEFORE (simulate by disabling exclusion) ---------------------
    saved = metrics.EXCLUDE_INSURANCE_CPT_CLIENT_IDS
    metrics.EXCLUDE_INSURANCE_CPT_CLIENT_IDS = frozenset()
    try:
        before = aggregate_window(all_appts, [CLIENT_ID], ytd_start, end)
    finally:
        metrics.EXCLUDE_INSURANCE_CPT_CLIENT_IDS = saved

    def fmt(label, w):
        return (f"  {label:<7}  BT done={w.bt.completed:>7.2f}  "
                f"BT inc={w.bt.incomplete:>6.2f}  | "
                f"BCBA done={w.bcba.completed:>7.2f}  "
                f"BCBA inc={w.bcba.incomplete:>6.2f}")

    print(f"aggregate_window for client {CLIENT_ID} (YTD):")
    print(fmt("BEFORE", before))
    print(fmt("AFTER ", after))
    print()

    bt_before = before.bt.completed + before.bt.incomplete
    bt_after = after.bt.completed + after.bt.incomplete
    bcba_before = before.bcba.completed + before.bcba.incomplete
    bcba_after = after.bcba.completed + after.bcba.incomplete
    bt_drop = round(bt_before - bt_after, 2)
    bcba_drop = round(bcba_before - bcba_after, 2)
    print(f"DELTA: BT total dropped {bt_drop:.2f} hrs, "
          f"BCBA total dropped {bcba_drop:.2f} hrs")

    expected_bt_drop = sum(h for code, (_, h) in by_code.items()
                           if code.strip() == "97153")
    expected_bcba_drop = sum(
        h for code, (_, h) in by_code.items()
        if code.strip() in {"97155", "97156", "97151"}
    )
    print(f"Expected drop from raw breakdown: "
          f"BT {expected_bt_drop:.2f} hrs, BCBA {expected_bcba_drop:.2f} hrs")
    ok = (
        abs(bt_drop - expected_bt_drop) < 0.01
        and abs(bcba_drop - expected_bcba_drop) < 0.01
    )
    print("MATCH" if ok else "MISMATCH")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
