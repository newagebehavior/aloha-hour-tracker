"""Centralized configuration loaded from environment variables.

All secrets (Aloha credentials, Slack bot token, Google service account JSON)
are pulled from env vars so we never commit them to git.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass


def _required(name: str) -> str:
    val = os.environ.get(name)
    if not val:
        raise RuntimeError(
            f"Missing required environment variable: {name}. "
            f"Set it in your .env file (local) or in Render's Environment tab."
        )
    return val


def _optional(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


@dataclass(frozen=True)
class Config:
    # Aloha ABA - OAuth client_credentials flow
    aloha_token_url: str        # e.g. https://api.alohaaba.com/customer/v1/token
    aloha_api_base_url: str     # e.g. https://api.alohaaba.com/customer/v1
    aloha_client_id: str        # e.g. Aloha.Client.NABCLLC
    aloha_secret_key: str       # the secret key

    # Google Sheets
    google_service_account_json: dict
    google_sheet_id: str
    google_sheet_tab: str

    # Slack
    slack_bot_token: str

    # Behavior
    timezone: str               # IANA, e.g. "America/New_York"
    dry_run: bool               # if True, log messages instead of sending
    test_recipient_override: str  # if set, all DMs go to this Slack user ID


def load_config() -> Config:
    """Load and validate config. Raises RuntimeError on missing required vars."""
    sa_raw = _required("GOOGLE_SERVICE_ACCOUNT_JSON")
    try:
        sa_dict = json.loads(sa_raw)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            "GOOGLE_SERVICE_ACCOUNT_JSON must be valid JSON. "
            "Paste the full service account JSON file as one env var."
        ) from e

    return Config(
        aloha_token_url=_optional(
            "ALOHA_TOKEN_URL",
            "https://api.alohaaba.com/customer/v1/token",
        ).rstrip("/"),
        aloha_api_base_url=_optional(
            "ALOHA_API_BASE_URL",
            "https://api.alohaaba.com/customer/v1",
        ).rstrip("/"),
        aloha_client_id=_required("ALOHA_CLIENT_ID"),
        aloha_secret_key=_required("ALOHA_SECRET_KEY"),
        google_service_account_json=sa_dict,
        google_sheet_id=_required("GOOGLE_SHEET_ID"),
        google_sheet_tab=_optional("GOOGLE_SHEET_TAB", "Directors"),
        slack_bot_token=_required("SLACK_BOT_TOKEN"),
        timezone=_optional("TIMEZONE", "America/New_York"),
        dry_run=_optional("DRY_RUN", "false").lower() in ("1", "true", "yes"),
        test_recipient_override=_optional("TEST_RECIPIENT_OVERRIDE", "").strip(),
    )
