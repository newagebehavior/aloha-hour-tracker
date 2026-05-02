"""Aloha ABA API client.

Auth: OAuth client_credentials. We POST {clientId, secretKey} to the token
endpoint, receive a Bearer access token, and use it on subsequent requests.
The token is cached and refreshed automatically.

Primary endpoint we use:
    GET /customer/v1/report/appointments?startDate=...&endDate=...

Returns one row per appointment. We pull just the fields we need for the
director hour report:

    clientId       (int)    -> match against the director's caseload
    appointmentDate (string, mm-dd-yyyy) -> bucket into WTD / MTD / YTD windows
    billingCode    (string) -> classify into BT vs BCBA bucket
    billingHours   (number) -> sum
    completed      (string) -> Completed vs Incomplete split
    canceledType   (string) -> drop the row if it's not "Active" / empty.
                               Aloha uses this as a status field: "Active"
                               (or blank/null) means the appointment is NOT
                               canceled. Other values like "Late Cancel",
                               "No Show", "Client Cancel" mark cancellations.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

import requests

log = logging.getLogger(__name__)


# Strings that mean "the appointment was completed". Anything else (including
# blanks, "no", "false", "pending", etc.) is treated as not-yet-completed.
_COMPLETED_TRUTHY = {"true", "yes", "y", "1", "completed", "complete", "t"}


@dataclass
class Appointment:
    """One row from /report/appointments, with just the fields we use."""
    client_id: str
    appointment_date: Optional[date]   # parsed from mm-dd-yyyy
    billing_code: str                  # e.g. "97153", "BT", "97155", "BCBA"
    billing_hours: float
    is_completed: bool                 # True iff `completed` is truthy AND not canceled
    is_canceled: bool                  # True iff canceledType is set to a cancel reason
    staff_name: str                    # who actually conducted the session
    raw: dict                          # keep original payload for debugging


class AlohaClient:
    """OAuth client_credentials client for the Aloha ABA reporting API."""

    # Refresh the token a bit before its real expiry to avoid races.
    _EARLY_REFRESH_SECONDS = 60

    def __init__(
        self,
        token_url: str,
        api_base_url: str,
        client_id: str,
        secret_key: str,
        timeout: int = 180,
    ):
        self.token_url = token_url.rstrip("/")
        self.api_base_url = api_base_url.rstrip("/")
        self._client_id = client_id
        self._secret_key = secret_key
        self.timeout = timeout

        self._session = requests.Session()
        self._access_token: Optional[str] = None
        self._token_expires_at: float = 0.0  # epoch seconds

    # --- Auth --------------------------------------------------------------

    def _fetch_token(self) -> None:
        """Exchange clientId + secretKey for an access token.

        We try a couple of common request body shapes since the docs we have
        don't spell it out. Once you've confirmed which one Aloha accepts,
        you can delete the others.
        """
        attempts = [
            # 1. JSON body with camelCase fields (most common given the
            #    field names Aloha uses elsewhere)
            {
                "kind": "json",
                "json": {
                    "clientId": self._client_id,
                    "secretKey": self._secret_key,
                },
                "headers": {
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
            },
            # 2. Standard OAuth form-encoded body
            {
                "kind": "form",
                "data": {
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._secret_key,
                },
                "headers": {"Accept": "application/json"},
            },
        ]

        last_error: Optional[Exception] = None
        for attempt in attempts:
            try:
                if attempt["kind"] == "json":
                    r = requests.post(
                        self.token_url,
                        json=attempt["json"],
                        headers=attempt["headers"],
                        timeout=self.timeout,
                    )
                else:
                    r = requests.post(
                        self.token_url,
                        data=attempt["data"],
                        headers=attempt["headers"],
                        timeout=self.timeout,
                    )
                if r.status_code >= 400:
                    log.debug(
                        "Token attempt %s failed: %s %s",
                        attempt["kind"], r.status_code, r.text[:300],
                    )
                    last_error = requests.HTTPError(
                        f"{r.status_code} {r.text[:300]}"
                    )
                    continue

                payload = r.json()
                # Try common envelopes:
                #   {"data": {"access_token": "...", "expires_in": 3600}}
                #   {"access_token": "...", "expires_in": 3600}
                #   {"data": {"accessToken": "...", "expiresIn": 3600}}
                inner = payload.get("data") if isinstance(payload, dict) else None
                source = inner if isinstance(inner, dict) else payload

                token = (
                    source.get("access_token")
                    or source.get("accessToken")
                    or source.get("token")
                )
                expires_in = (
                    source.get("expires_in")
                    or source.get("expiresIn")
                    or 3600
                )

                if not token:
                    log.debug(
                        "Token attempt %s returned no token field: %s",
                        attempt["kind"], payload,
                    )
                    last_error = RuntimeError(
                        f"No access_token in response: {payload}"
                    )
                    continue

                self._access_token = token
                self._token_expires_at = (
                    time.time() + float(expires_in) - self._EARLY_REFRESH_SECONDS
                )
                log.info("Got Aloha access token (expires in %ss)", expires_in)
                return
            except Exception as e:  # pragma: no cover
                last_error = e
                log.debug("Token attempt %s exception: %s", attempt["kind"], e)
                continue

        raise RuntimeError(
            f"Could not obtain Aloha access token. Last error: {last_error}. "
            f"Check ALOHA_CLIENT_ID and ALOHA_SECRET_KEY, and confirm the "
            f"request body shape with Aloha's auth docs."
        )

    def _ensure_token(self) -> str:
        if not self._access_token or time.time() >= self._token_expires_at:
            self._fetch_token()
        assert self._access_token  # narrow for type-checkers
        return self._access_token

    def _auth_headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self._ensure_token()}",
            "Accept": "application/json",
        }

    # --- Reports -----------------------------------------------------------

    def fetch_appointments(
        self,
        start_date: date,
        end_date: date,
        max_retries: int = 2,
    ) -> list[Appointment]:
        """Single call to /report/appointments for one date range.

        For wide ranges (YTD), prefer fetch_appointments_chunked() which
        breaks the work into monthly chunks so individual requests stay
        fast and a single bad month doesn't kill the whole run.
        """
        url = f"{self.api_base_url}/report/appointments"
        params = {
            "startDate": start_date.isoformat(),
            "endDate": end_date.isoformat(),
        }
        log.debug("GET %s params=%s", url, params)

        last_error: Optional[Exception] = None
        for attempt in range(max_retries + 1):
            try:
                r = self._session.get(
                    url,
                    params=params,
                    headers=self._auth_headers(),
                    timeout=self.timeout,
                )
                r.raise_for_status()
                payload = r.json()
                break
            except (requests.Timeout, requests.ConnectionError) as e:
                last_error = e
                if attempt < max_retries:
                    backoff = 2 ** attempt  # 1s, 2s
                    log.warning(
                        "Aloha request timed out for %s -> %s (attempt %d/%d). "
                        "Retrying in %ds...",
                        start_date, end_date, attempt + 1, max_retries + 1, backoff,
                    )
                    time.sleep(backoff)
                    continue
                raise
        else:  # pragma: no cover
            raise last_error  # type: ignore[misc]

        items = payload.get("data") if isinstance(payload, dict) else payload
        if items is None:
            items = []

        rows: list[Appointment] = []
        for raw in items:
            row = _parse_appointment(raw)
            if row is not None:
                rows.append(row)

        log.info(
            "Fetched %d appointments for %s -> %s",
            len(rows), start_date, end_date,
        )
        return rows

    def fetch_appointments_chunked(
        self,
        start_date: date,
        end_date: date,
    ) -> list[Appointment]:
        """Fetch a wide date range in monthly chunks and concatenate.

        Each chunk is a single /report/appointments call covering at most
        one calendar month. If one chunk fails after retries, we log the
        error and continue with the others rather than failing the whole run.
        """
        all_rows: list[Appointment] = []
        failures: list[str] = []

        for chunk_start, chunk_end in _month_chunks(start_date, end_date):
            try:
                rows = self.fetch_appointments(chunk_start, chunk_end)
                all_rows.extend(rows)
            except Exception as e:
                msg = f"{chunk_start}..{chunk_end}: {e}"
                log.error("Chunk failed for %s", msg)
                failures.append(msg)

        if failures:
            log.warning(
                "fetch_appointments_chunked: %d chunk(s) failed; continuing "
                "with %d appointments from successful chunks. Failures: %s",
                len(failures), len(all_rows), failures,
            )

        log.info(
            "Total fetched (chunked): %d appointments for %s -> %s",
            len(all_rows), start_date, end_date,
        )
        return all_rows


# --- Helpers ---------------------------------------------------------------

def _month_chunks(start: date, end: date) -> list[tuple[date, date]]:
    """Yield (chunk_start, chunk_end) pairs covering [start, end] one
    calendar month at a time. Each chunk's end is the last day of its
    month (or `end` for the final chunk)."""
    if end < start:
        return []
    chunks: list[tuple[date, date]] = []
    cursor = start
    while cursor <= end:
        # Last day of cursor's month
        if cursor.month == 12:
            next_month_first = date(cursor.year + 1, 1, 1)
        else:
            next_month_first = date(cursor.year, cursor.month + 1, 1)
        month_last = next_month_first - timedelta(days=1)
        chunk_end = min(month_last, end)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return chunks


def _parse_appointment_date(value) -> Optional[date]:
    """Aloha gives dates as 'mm-dd-yyyy'. Accept a couple of fallbacks too."""
    if not value:
        return None
    s = str(value).strip()
    for fmt in ("%m-%d-%Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    log.warning("Could not parse appointmentDate %r", value)
    return None


def _is_completed(value) -> bool:
    if value is None:
        return False
    return str(value).strip().lower() in _COMPLETED_TRUTHY


def _is_canceled(value) -> bool:
    """Return True iff the appointment was canceled.

    Aloha uses `canceledType` as a status field, NOT a cancellation flag:
      - "Active"  -> not canceled (the appointment is on the books)
      - "" / None -> not canceled (no status given)
      - anything else (e.g. "Late Cancel", "No Show", "Client Cancel")
        -> canceled, drop from hour totals
    """
    if value is None:
        return False
    s = str(value).strip()
    if not s:
        return False
    if s.lower() == "active":
        return False
    return True


def _parse_appointment(raw: dict) -> Optional[Appointment]:
    try:
        client_id_raw = raw.get("clientId")
        if client_id_raw is None or str(client_id_raw).strip() == "":
            log.warning(
                "Appointment row has no clientId; row keys: %s",
                list(raw.keys()),
            )
            return None

        billing_code = str(raw.get("billingCode") or "").strip()
        billing_hours_raw = raw.get("billingHours")
        try:
            billing_hours = float(billing_hours_raw) if billing_hours_raw is not None else 0.0
        except (TypeError, ValueError):
            billing_hours = 0.0

        return Appointment(
            client_id=str(client_id_raw),
            appointment_date=_parse_appointment_date(raw.get("appointmentDate")),
            billing_code=billing_code,
            billing_hours=billing_hours,
            is_completed=_is_completed(raw.get("completed")),
            is_canceled=_is_canceled(raw.get("canceledType")),
            staff_name=str(raw.get("staffName") or "").strip(),
            raw=raw,
        )
    except Exception as e:  # pragma: no cover
        log.warning("Failed to parse appointment row %s: %s", raw, e)
        return None
