# Aloha ABA Daily Hours Report

A small Python service that runs every weekday morning, pulls a pre-aggregated
authorization report from the Aloha ABA API, and DMs each Clinical Director a
Slack message with their **Week-to-date / Month-to-date / Year-to-date**
totals — broken into **completed** vs **scheduled (open)** hours.

## Architecture

```
Render Cron (Mon-Fri 8am ET)
        │
        ▼
   src/main.py
   ├── reads Director ↔ Client mapping ──▶ Google Sheet
   ├── calls 3x: GET /report/client-authorizations  ──▶  Aloha ABA API
   │       (one per WTD/MTD/YTD window — pre-aggregated)
   ├── per director: sums their clients' rows  (src/metrics.py)
   └── DMs each director  ──▶  Slack (Bot Token)
```

Aloha's `/customer/v1/report/client-authorizations` endpoint already returns
`scheduledHours` and `completedHours` per client per date range, so the script
just sums rows for each director's clients — no per-appointment math needed.

## Project layout

```
Hour Tracker/
├── src/
│   ├── main.py            # Entry point, orchestrates the run
│   ├── config.py          # Env-var loader
│   ├── aloha_client.py    # OAuth + report endpoint
│   ├── sheets_client.py   # Google Sheets reader
│   ├── metrics.py         # Date windows + per-director aggregation
│   └── slack_client.py    # Slack DM sender + Block Kit formatting
├── tests/
│   └── test_metrics.py
├── requirements.txt
├── render.yaml            # Render Blueprint (cron job)
├── .env.example
└── .gitignore
```

---

## Setup (the order matters)

### 1. Google Sheet — Director → Client mapping

Create a Google Sheet with one tab named **`Directors`** and these columns:

| Director Name | Director Email | Slack User ID | Aloha Client ID | Active |
|---------------|----------------|---------------|-----------------|--------|
| Jane Doe      | jane@x.com     | U01ABCDEFG    | 1234            | TRUE   |
| Jane Doe      | jane@x.com     | U01ABCDEFG    | 1235            | TRUE   |
| John Smith    | john@x.com     | U01HIJKLMN    | 2001            | TRUE   |

**One row per (director, client) pair.** Header row is required; columns are
matched case-insensitively. Rows where `Active` is `FALSE` are skipped.

The "Aloha Client ID" must match whichever identifier Aloha returns on each
row of the `/report/client-authorizations` response (see step 4).

**Finding Slack user IDs:** In Slack, click a user's profile → "..." → "Copy
member ID". (It looks like `U01ABCDEFG`.)

### 2. Google service account

1. Go to [Google Cloud Console](https://console.cloud.google.com/) → create a
   project (or reuse an existing one).
2. Enable the **Google Sheets API**.
3. **IAM & Admin → Service Accounts** → Create service account → no roles needed.
4. Open the new service account → Keys → Add Key → JSON. Download it.
5. **Share your sheet** with the service account's email
   (`...@....iam.gserviceaccount.com`) — Viewer is enough.
6. The contents of the JSON file go into the `GOOGLE_SERVICE_ACCOUNT_JSON`
   env var (entire file as one string).
7. Grab the sheet ID from the URL:
   `https://docs.google.com/spreadsheets/d/`**`<this-part>`**`/edit#...`

### 3. Slack app

1. Go to <https://api.slack.com/apps> → **Create New App** → From scratch.
2. **OAuth & Permissions** → add Bot Token Scopes:
   - `chat:write`
   - `im:write`
3. Install to workspace. Copy the **Bot User OAuth Token** (`xoxb-...`).
4. Make sure each Clinical Director is in the workspace.

### 4. Aloha ABA API (OAuth client_credentials)

You'll need two values from Aloha:
- **`ALOHA_CLIENT_ID`** — looks like `Aloha.Client.YOURORG`
- **`ALOHA_SECRET_KEY`** — long random string

The flow:
1. The script POSTs to `https://api.alohaaba.com/customer/v1/token` with your
   `clientId` + `secretKey` and receives a Bearer access token.
2. The token is used on `GET /customer/v1/report/client-authorizations?startDate=...&endDate=...`.

**One thing to confirm on first run:** the field name in the response that
identifies which client each row belongs to. The script tries the most likely
candidates (`clientId`, `client_id`, `patientId`, `authorizationId`, ...) until
one matches. If it can't find any, it logs a warning showing the actual keys
in the response — at that point, set `CLIENT_ID_FIELD` at the top of
[`src/aloha_client.py`](src/aloha_client.py) to the correct field name.

---

## Local development (optional — you can also just deploy to Render)

```bash
# 1. Set up a virtual env
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 2. Configure secrets
cp .env.example .env
# ...edit .env with real values...

# 3. Always start with a dry run. This logs what would be sent without DMing.
set -a && source .env && set +a    # Windows PowerShell: see note below
python -m src.main

# 4. Run tests
pytest -q
```

> **Windows users:** instead of `source .env`, install [`python-dotenv`](https://pypi.org/project/python-dotenv/)
> or just paste each line into PowerShell as `$env:KEY="value"`. Or skip
> local dev entirely and use Render's "Trigger run" button to test.

---

## Deploying to Render

1. Push this directory to a new GitHub repo.
2. In Render → **New** → **Blueprint** → connect the repo. Render reads
   `render.yaml` and creates the cron job.
3. In the new service's **Environment** tab, paste in the secret env vars
   (`ALOHA_CLIENT_ID`, `ALOHA_SECRET_KEY`, `GOOGLE_SERVICE_ACCOUNT_JSON`,
   `GOOGLE_SHEET_ID`, `SLACK_BOT_TOKEN`).
4. **First deploy:** set `DRY_RUN=true` and trigger the job manually
   ("Trigger run" button). Confirm the logs show what it _would_ send.
5. Flip `DRY_RUN` to `false`. The job will run automatically Mon–Fri at
   8 AM ET (12:00 UTC). You can change the schedule in `render.yaml`.

> **Heads up on DST:** `12:00 UTC` is 8 AM ET during EDT (Mar–Nov) but 7 AM ET
> during EST (Nov–Mar). If you'd rather have a permanent 8 AM EST (and 9 AM
> EDT), use `0 13 * * 1-5`.

---

## Adjusting the report

- **Different time windows?** Edit `window_bounds()` in `src/metrics.py`.
- **Per-client breakdown later?** The summary-only blocks are in
  `build_blocks()` in `src/slack_client.py` — easy to add a per-client section.
- **Weekly digest in addition to daily?** Add a second cron service in
  `render.yaml` with `schedule: "0 13 * * 1"` and a different `name`.

---

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `Missing required environment variable: ...` | Set the var in Render → Environment, then redeploy. |
| `Could not obtain Aloha access token` | Wrong `ALOHA_CLIENT_ID` / `ALOHA_SECRET_KEY`, or token endpoint expects a body shape we don't try yet. Check the log for the exact error. |
| `Authorization row has no recognizable client identifier` | Aloha uses a field name we didn't anticipate. Set `CLIENT_ID_FIELD` in `src/aloha_client.py` to the correct name (the log shows the available keys). |
| Sheet rows skipped as "invalid" | Header row must include `Director Name`, `Slack User ID`, `Aloha Client ID`. |
| Slack `not_in_channel` / `channel_not_found` | Bot needs `im:write` scope; reinstall the app after adding it. |
| Wrong day's data | Confirm `TIMEZONE` env var matches your clinic's local time. |
