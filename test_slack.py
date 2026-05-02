"""Quick standalone Slack test: sends a hello-world DM to verify your bot
token + scopes work end-to-end. Doesn't touch Aloha or the Google Sheet.

Usage (from PowerShell, in this folder):

    pip install requests
    python test_slack.py

If it works, you'll get a DM from your Slack app within a few seconds.
If it fails, the script prints the exact Slack error and likely cause.
"""
from __future__ import annotations

import os
import sys

# Your Slack member ID (from "Copy member ID" in Slack profile)
USER_ID = "U07JN3S52DS"


def load_env() -> None:
    """Tiny .env parser so we don't need python-dotenv."""
    here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, ".env")
    if not os.path.exists(path):
        print(f"ERROR: no .env file found at {path}")
        sys.exit(1)
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k, v)


def main() -> int:
    try:
        import requests
    except ImportError:
        print("ERROR: 'requests' isn't installed.")
        print("Run this first:   pip install requests")
        return 1

    load_env()

    token = os.environ.get("SLACK_BOT_TOKEN", "")
    if not token or "PASTE" in token:
        print("ERROR: SLACK_BOT_TOKEN is not set in .env.")
        return 1
    if not token.startswith("xoxb-"):
        print("WARNING: your token doesn't start with 'xoxb-'. That usually means")
        print("         you grabbed the User OAuth Token instead of the Bot User one.")

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json; charset=utf-8",
    }

    print(f"Step 1/2: opening DM with {USER_ID}...")
    r = requests.post(
        "https://slack.com/api/conversations.open",
        headers=headers,
        json={"users": USER_ID},
        timeout=20,
    )
    data = r.json()
    if not data.get("ok"):
        err = data.get("error", "unknown")
        print(f"  FAILED: {err}")
        print("  Common causes:")
        print("    - 'missing_scope': add chat:write AND im:write to Bot Token Scopes,")
        print("      then click 'Reinstall App' on OAuth & Permissions in your Slack app.")
        print("    - 'user_not_found': the user ID isn't in the workspace this app is installed in.")
        print("    - 'invalid_auth': the bot token is wrong or revoked.")
        return 2
    channel_id = data["channel"]["id"]
    print(f"  OK - DM channel: {channel_id}")

    print("Step 2/2: posting hello-world message...")
    r = requests.post(
        "https://slack.com/api/chat.postMessage",
        headers=headers,
        json={
            "channel": channel_id,
            "text": (
                "Hello Mark — this is a test DM from the Aloha Daily Report app. "
                "If you got this, your Slack setup is working end-to-end."
            ),
        },
        timeout=20,
    )
    data = r.json()
    if not data.get("ok"):
        print(f"  FAILED: {data.get('error', 'unknown')}")
        return 3

    print("\nSUCCESS - check your Slack DMs for a message from the app.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
