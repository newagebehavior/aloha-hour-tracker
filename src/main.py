"""Entry point. Render's cron job runs `python -m src.main` every weekday morning.

Flow:
  1. Load config (env vars).
  2. Read director -> client mapping from Google Sheets.
  3. Fetch the Aloha appointments report ONCE for the YTD window.
  4. For each director, bucket their clients' appointments into BT/BCBA
     and WTD/MTD/YTD, then DM them.

The script exits 0 on full success and non-zero if any director's DM failed,
so Render will surface failures in its logs/notifications.
"""
from __future__ import annotations

import logging
import sys
import traceback
from datetime import date

from .aloha_client import AlohaClient
from .config import load_config
from .metrics import (
    aggregate_for_director,
    today_in_tz,
    window_bounds,
)
from .sheets_client import load_directors
from .slack_client import SlackNotifier


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def _load_dotenv_if_present() -> None:
    """Load .env when running locally. On Render the env vars come from the
    UI and there is no .env file, so this is a no-op there."""
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv()


def run() -> int:
    _load_dotenv_if_present()
    _setup_logging()
    log = logging.getLogger("aloha-daily-report")

    cfg = load_config()
    today: date = today_in_tz(cfg.timezone)
    ytd_start, mtd_start, wtd_start, _ = window_bounds(today)
    log.info(
        "Run date: %s (tz=%s). Windows: WTD %s, MTD %s, YTD %s",
        today, cfg.timezone, wtd_start, mtd_start, ytd_start,
    )

    # 1. Director -> client mapping
    directors = load_directors(
        cfg.google_service_account_json,
        cfg.google_sheet_id,
        cfg.google_sheet_tab,
    )
    if not directors:
        log.warning("No directors found in sheet. Exiting cleanly.")
        return 0

    # 2. Build clients
    aloha = AlohaClient(
        token_url=cfg.aloha_token_url,
        api_base_url=cfg.aloha_api_base_url,
        client_id=cfg.aloha_client_id,
        secret_key=cfg.aloha_secret_key,
    )
    slack = SlackNotifier(
        cfg.slack_bot_token,
        dry_run=cfg.dry_run,
        test_recipient_override=cfg.test_recipient_override,
    )

    # 3. Fetch Aloha appointments for the full YTD window, one month at a
    #    time, so any single slow/failing month doesn't kill the run.
    log.info("Fetching Aloha appointments for the YTD window (monthly chunks)...")
    try:
        appointments = aloha.fetch_appointments_chunked(ytd_start, today)
    except Exception as e:
        log.error("Failed to fetch Aloha appointments: %s", e)
        log.debug(traceback.format_exc())
        return 2

    if not appointments:
        log.error(
            "Got 0 appointments for the YTD window. "
            "Aloha may have rejected the request or been unreachable. "
            "Check the lines above for chunk failures."
        )
        return 2

    log.info("Fetched %d appointments total.", len(appointments))

    # 4. Per-director aggregation + DM
    failures: list[str] = []
    for d in directors:
        try:
            log.info(
                "Processing director %s (%s) with %d clients%s%s",
                d.name,
                d.slack_user_id,
                len(d.client_ids),
                " [+BCBA]" if d.include_bcba else "",
                f" [excl. staff={d.aloha_staff_name!r}]" if d.aloha_staff_name else "",
            )
            metrics = aggregate_for_director(
                appointments=appointments,
                director_client_ids=d.client_ids,
                today=today,
                exclude_staff_name=d.aloha_staff_name,
            )
            slack.dm_director(
                slack_user_id=d.slack_user_id,
                director_name=d.name,
                metrics=metrics,
                as_of=today,
                num_clients=len(d.client_ids),
                include_bcba=d.include_bcba,
            )
        except Exception as e:
            failures.append(f"{d.name} ({d.slack_user_id}): {e}")
            log.error("Failed for director %s: %s", d.name, e)
            log.debug(traceback.format_exc())

    if failures:
        log.error("Run completed with %d failure(s):", len(failures))
        for f in failures:
            log.error("  - %s", f)
        return 1

    log.info("Run completed successfully for %d director(s).", len(directors))
    return 0


if __name__ == "__main__":
    sys.exit(run())
