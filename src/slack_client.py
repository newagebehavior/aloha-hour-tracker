"""Slack DM sender using a Bot Token.

The bot needs the following OAuth scopes:
    - chat:write
    - im:write          (to open DMs to users)
    - users:read        (optional, for prettier names; not required if you
                         already store Slack user IDs in the sheet)

Install the app to your workspace, then store xoxb-... in SLACK_BOT_TOKEN.
"""
from __future__ import annotations

import logging
from datetime import date

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from .metrics import DirectorMetrics, HoursBucket, WindowBuckets

log = logging.getLogger(__name__)


def _row(label: str, b: HoursBucket) -> str:
    return (
        f"*{label}* — total `{b.total:.2f}` "
        f"(completed `{b.completed:.2f}` • incomplete `{b.incomplete:.2f}`)"
    )


def build_blocks(
    director_name: str,
    metrics: DirectorMetrics,
    as_of: date,
    num_clients: int,
    include_bcba: bool,
) -> list[dict]:
    """Slack Block Kit message.

    BT is the primary section (full Total/Completed/Incomplete breakdown for
    each window). If the director has Include BCBA = TRUE, a condensed
    one-line BCBA summary appears at the bottom in smaller text.
    """

    blocks: list[dict] = [
        {
            "type": "header",
            "text": {
                "type": "plain_text",
                "text": f"Daily Hours Report \u2014 {director_name}",
                "emoji": True,
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        f"As of {as_of.strftime('%a %b %d, %Y')} \u2022 "
                        f"{num_clients} client{'s' if num_clients != 1 else ''} on caseload"
                    ),
                }
            ],
        },
        {"type": "divider"},
    ]

    # --- BT section (always, prominent) ---
    blocks.append(
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*BT Hours*  _\u2009billing codes 97153 + BT\u2009_",
            },
        }
    )
    blocks.append(
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": (
                    f"{_row('Week-to-date', metrics.wtd.bt)}\n"
                    f"{_row('Month-to-date', metrics.mtd.bt)}\n"
                    f"{_row('Year-to-date', metrics.ytd.bt)}"
                ),
            },
        }
    )

    # --- BCBA condensed summary (only if flagged), in smaller context text ---
    if include_bcba:
        blocks.append({"type": "divider"})
        blocks.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "mrkdwn",
                        "text": (
                            "*BCBA hours (summary)*  \u2022  "
                            f"WTD `{metrics.wtd.bcba.total:.2f}h`  \u2022  "
                            f"MTD `{metrics.mtd.bcba.total:.2f}h`  \u2022  "
                            f"YTD `{metrics.ytd.bcba.total:.2f}h`"
                        ),
                    }
                ],
            }
        )

    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": (
                        ":information_source: _Completed_ = rendered hours. "
                        "_Incomplete_ = scheduled but not yet rendered. "
                        "Cancellations and your own delivered sessions are excluded."
                    ),
                }
            ],
        }
    )
    return blocks


def _fallback_text(
    director_name: str,
    metrics: DirectorMetrics,
    include_bcba: bool,
) -> str:
    parts = [
        f"Daily hours for {director_name} \u2014 BT: "
        f"WTD {metrics.wtd.bt.total:.1f}, "
        f"MTD {metrics.mtd.bt.total:.1f}, "
        f"YTD {metrics.ytd.bt.total:.1f}"
    ]
    if include_bcba:
        parts.append(
            "  |  BCBA: "
            f"WTD {metrics.wtd.bcba.total:.1f}, "
            f"MTD {metrics.mtd.bcba.total:.1f}, "
            f"YTD {metrics.ytd.bcba.total:.1f}"
        )
    return "".join(parts)


class SlackNotifier:
    def __init__(
        self,
        bot_token: str,
        dry_run: bool = False,
        test_recipient_override: str = "",
    ):
        self._client = WebClient(token=bot_token)
        self._dry_run = dry_run
        self._override = (test_recipient_override or "").strip()
        if self._override:
            log.warning(
                "TEST_RECIPIENT_OVERRIDE is set: every director DM will be "
                "redirected to Slack user %s. Unset this env var to send to "
                "real directors.",
                self._override,
            )

    def dm_director(
        self,
        slack_user_id: str,
        director_name: str,
        metrics: DirectorMetrics,
        as_of: date,
        num_clients: int,
        include_bcba: bool = False,
    ) -> None:
        blocks = build_blocks(
            director_name=director_name,
            metrics=metrics,
            as_of=as_of,
            num_clients=num_clients,
            include_bcba=include_bcba,
        )
        fallback = _fallback_text(director_name, metrics, include_bcba)

        # Redirect to the test recipient if set. The Block Kit header still
        # shows the real director's name so the test reader can see who each
        # DM was originally meant for.
        target_user_id = self._override or slack_user_id
        if self._override and self._override != slack_user_id:
            log.info(
                "Redirecting DM for %s (%s) -> %s (TEST_RECIPIENT_OVERRIDE)",
                director_name, slack_user_id, self._override,
            )

        if self._dry_run:
            log.info(
                "[DRY RUN] Would DM %s (originally for %s / %s): %s",
                target_user_id, director_name, slack_user_id, fallback,
            )
            return

        try:
            opened = self._client.conversations_open(users=target_user_id)
            channel_id = opened["channel"]["id"]
            self._client.chat_postMessage(
                channel=channel_id,
                text=fallback,
                blocks=blocks,
            )
            log.info(
                "Sent DM to %s (intended for %s / %s)",
                target_user_id, director_name, slack_user_id,
            )
        except SlackApiError as e:
            log.error(
                "Slack API error sending to %s: %s",
                target_user_id, e.response.get("error"),
            )
            raise
