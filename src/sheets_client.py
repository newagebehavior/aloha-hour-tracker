"""Google Sheets reader for the Director -> Client mapping.

Expected sheet shape (one row per (director, client) pair):

    | Director Name | Director Email | Slack User ID | Aloha Client ID | Active | Include BCBA | Aloha Staff Name |
    |---------------|----------------|---------------|-----------------|--------|--------------|------------------|
    | Jane Doe      | jane@x.com     | U01ABCDEFG    | 1234            | TRUE   |              |                  |
    | Jane Doe      | jane@x.com     | U01ABCDEFG    | 1235            | TRUE   |              |                  |
    | TJ Gavor      | tj@x.com       | U02XYZ        | 2001            | TRUE   | TRUE         | Gavor, Thomas    |

Header row is required. Column names are matched case-insensitively and
allow some flexibility (e.g. "Slack ID" or "Slack User ID" both work).

Active column: optional. Rows where Active is FALSE/0/no are skipped.

Include BCBA column: optional. If TRUE/yes/1 on ANY row for a director, that
director's DM will include the BCBA summary in addition to BT. Default is
BT-only. Only set this for the director(s) who supervise BCBA-billed work.

Aloha Staff Name column: optional. If set on ANY row for a director, any
appointment whose `staffName` matches this value (case-insensitive) is
EXCLUDED from that director's totals. Use this when the director also
delivers clinical sessions themselves and shouldn't be paid as a director
on top. Match the spelling Aloha uses (typically "Last, First").
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, List

import gspread
from google.oauth2.service_account import Credentials

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

_TRUTHY = {"true", "1", "yes", "y", "t"}


def _is_truthy(value: str) -> bool:
    return str(value or "").strip().lower() in _TRUTHY


@dataclass
class Director:
    name: str
    email: str
    slack_user_id: str
    client_ids: List[str] = field(default_factory=list)
    include_bcba: bool = False    # default: BT-only DM
    aloha_staff_name: str = ""    # if set, exclude rows where appt.staff_name matches


def load_directors(
    service_account_info: dict,
    spreadsheet_id: str,
    worksheet_name: str = "Directors",
) -> List[Director]:
    """Read the mapping sheet and return one Director per unique slack_user_id."""
    creds = Credentials.from_service_account_info(service_account_info, scopes=SCOPES)
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(spreadsheet_id)
    ws = sh.worksheet(worksheet_name)

    rows = ws.get_all_records()  # list[dict] keyed by header row
    if not rows:
        log.warning("Sheet %s/%s is empty", spreadsheet_id, worksheet_name)
        return []

    # Tolerant header lookup
    def pick(row: dict, *candidates: str) -> str:
        norm = {k.strip().lower(): v for k, v in row.items() if k}
        for c in candidates:
            v = norm.get(c.strip().lower())
            if v is not None and str(v).strip() != "":
                return str(v).strip()
        return ""

    by_slack: Dict[str, Director] = {}
    skipped_inactive = 0
    skipped_invalid = 0

    for row in rows:
        active_raw = pick(row, "Active", "Enabled").lower()
        if active_raw in ("false", "0", "no", "n"):
            skipped_inactive += 1
            continue

        name = pick(row, "Director Name", "Director", "Name")
        email = pick(row, "Director Email", "Email")
        slack_id = pick(row, "Slack User ID", "Slack ID", "Slack")
        client_id = pick(row, "Aloha Client ID", "Client ID", "Client")
        include_bcba_raw = pick(row, "Include BCBA", "BCBA", "Include BCBA Hours")
        staff_name = pick(
            row,
            "Aloha Staff Name",
            "Staff Name",
            "Provider Name",
            "Provider Name in Aloha",
        )

        if not (name and slack_id and client_id):
            skipped_invalid += 1
            log.debug("Skipping incomplete row: %s", row)
            continue

        if slack_id not in by_slack:
            by_slack[slack_id] = Director(
                name=name,
                email=email,
                slack_user_id=slack_id,
                client_ids=[],
                include_bcba=False,
                aloha_staff_name="",
            )
        by_slack[slack_id].client_ids.append(client_id)

        # If ANY row for this director has Include BCBA truthy, flag the director.
        # That way you only need to set it on one of their rows in the sheet.
        if _is_truthy(include_bcba_raw):
            by_slack[slack_id].include_bcba = True

        # First non-empty 'Aloha Staff Name' across this director's rows wins.
        if staff_name and not by_slack[slack_id].aloha_staff_name:
            by_slack[slack_id].aloha_staff_name = staff_name

    log.info(
        "Loaded %d directors covering %d client assignments "
        "(%d include BCBA; %d with self-render exclusion; "
        "skipped: %d inactive, %d invalid)",
        len(by_slack),
        sum(len(d.client_ids) for d in by_slack.values()),
        sum(1 for d in by_slack.values() if d.include_bcba),
        sum(1 for d in by_slack.values() if d.aloha_staff_name),
        skipped_inactive,
        skipped_invalid,
    )
    return list(by_slack.values())
