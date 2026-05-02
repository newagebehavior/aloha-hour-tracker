"""Pure functions for date windows, billing-code bucketing, and aggregation.

Workflow (one API call per run):

  1. Fetch ALL appointments for the YTD window in one shot.
  2. Compute three date sub-windows (WTD, MTD, YTD).
  3. For each director:
       a. Filter appointments to those for clients on their caseload.
       b. Bucket each appointment by billingCode -> BT or BCBA (or skip).
       c. Within each bucket, split by completed status.
       d. Sum billingHours for each (window, bucket, state) cell.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Optional, Sequence, Tuple

from zoneinfo import ZoneInfo

from .aloha_client import Appointment


# --- Billing-code -> bucket mapping ---------------------------------------
#
# Anything not in either set is ignored. Codes are matched case-insensitively
# with whitespace stripped.

BT_CODES = frozenset({"97153", "BT"})
BCBA_CODES = frozenset({"97155", "97156", "97151", "BCBA"})

# --- Per-client overrides --------------------------------------------------
#
# Some clients are billed partly through insurance (numeric CPT codes) and
# partly as private-pay / contract hours (textual "BT"/"BCBA" entries). For
# profit-sharing purposes we only want the private-pay rows, so we exclude
# the numeric CPT codes for these clients. Their textual "BT"/"BCBA" rows
# still count.
#
# Add a client_id here to apply the same rule to another client.
INSURANCE_BILLED_CPT_CODES = frozenset({"97153", "97155", "97156", "97151"})
EXCLUDE_INSURANCE_CPT_CLIENT_IDS = frozenset({"19675"})


def _normalize_code(raw: str) -> str:
    return (raw or "").strip().upper()


def _is_insurance_excluded(client_id: str, billing_code: str) -> bool:
    """True iff this (client, billing-code) pair is an insurance-billed
    CPT row that should be excluded from profit-sharing aggregation."""
    cid = str(client_id or "").strip()
    if cid not in EXCLUDE_INSURANCE_CPT_CLIENT_IDS:
        return False
    return _normalize_code(billing_code) in INSURANCE_BILLED_CPT_CODES


def classify_code(billing_code: str) -> Optional[str]:
    """Return 'BT', 'BCBA', or None if the code should be ignored."""
    code = _normalize_code(billing_code)
    # Compare case-insensitively. The CPT codes are digits so casing doesn't
    # matter for them; the textual codes "BT"/"BCBA" need the upper().
    bt = {c.upper() for c in BT_CODES}
    bcba = {c.upper() for c in BCBA_CODES}
    if code in bt:
        return "BT"
    if code in bcba:
        return "BCBA"
    return None


# --- Data classes --------------------------------------------------------

@dataclass(frozen=True)
class HoursBucket:
    """Hours for one (window, billing-code-bucket) cell."""
    completed: float   # rendered hours
    incomplete: float  # scheduled but not completed (and not canceled)

    @property
    def total(self) -> float:
        return round(self.completed + self.incomplete, 2)

    def rounded(self, ndigits: int = 2) -> "HoursBucket":
        return HoursBucket(
            round(self.completed, ndigits),
            round(self.incomplete, ndigits),
        )


@dataclass(frozen=True)
class WindowBuckets:
    """One window's BT and BCBA hour totals."""
    bt: HoursBucket
    bcba: HoursBucket


@dataclass(frozen=True)
class DirectorMetrics:
    wtd: WindowBuckets
    mtd: WindowBuckets
    ytd: WindowBuckets


# --- Date windows --------------------------------------------------------

def window_bounds(today: date) -> Tuple[date, date, date, date]:
    """Return (ytd_start, mtd_start, wtd_start, today).

    WTD starts Monday (ISO week). Adjust if your org runs Sunday weeks.
    """
    ytd_start = date(today.year, 1, 1)
    mtd_start = date(today.year, today.month, 1)
    wtd_start = today - timedelta(days=today.weekday())
    return ytd_start, mtd_start, wtd_start, today


def today_in_tz(tz_name: str) -> date:
    return datetime.now(ZoneInfo(tz_name)).date()


# --- Aggregation ---------------------------------------------------------

def _add_to_bucket(
    appt: Appointment,
    completed_total: dict,
    incomplete_total: dict,
    bucket: str,
) -> None:
    if appt.is_completed:
        completed_total[bucket] = completed_total.get(bucket, 0.0) + appt.billing_hours
    else:
        incomplete_total[bucket] = incomplete_total.get(bucket, 0.0) + appt.billing_hours


def aggregate_window(
    appointments: Iterable[Appointment],
    director_client_ids: Sequence[str],
    window_start: date,
    window_end: date,
    exclude_staff_name: str = "",
) -> WindowBuckets:
    """Aggregate one director's hours for one date window.

    Filters:
      - drops canceled rows
      - drops rows for clients not on this director's caseload
      - drops rows whose appointmentDate is outside [window_start, window_end]
      - drops rows whose billingCode isn't in BT_CODES or BCBA_CODES
      - if exclude_staff_name is set, drops rows where appt.staff_name
        matches it (case-insensitive). Use this to exclude sessions the
        director delivered themselves.
    """
    wanted = {str(cid).strip() for cid in director_client_ids}
    excluded_staff = (exclude_staff_name or "").strip().lower()
    completed: dict = {"BT": 0.0, "BCBA": 0.0}
    incomplete: dict = {"BT": 0.0, "BCBA": 0.0}

    for appt in appointments:
        if appt.is_canceled:
            continue
        if str(appt.client_id).strip() not in wanted:
            continue
        if appt.appointment_date is None:
            continue
        if not (window_start <= appt.appointment_date <= window_end):
            continue
        if excluded_staff and appt.staff_name.strip().lower() == excluded_staff:
            continue
        if _is_insurance_excluded(appt.client_id, appt.billing_code):
            # Per-client rule: drop insurance-billed numeric CPT rows for
            # specific clients (e.g. client 19675). Their textual
            # "BT"/"BCBA" rows still flow through below.
            continue
        bucket = classify_code(appt.billing_code)
        if bucket is None:
            continue
        _add_to_bucket(appt, completed, incomplete, bucket)

    return WindowBuckets(
        bt=HoursBucket(completed["BT"], incomplete["BT"]).rounded(),
        bcba=HoursBucket(completed["BCBA"], incomplete["BCBA"]).rounded(),
    )


def aggregate_for_director(
    appointments: Iterable[Appointment],
    director_client_ids: Sequence[str],
    today: date,
    exclude_staff_name: str = "",
) -> DirectorMetrics:
    """Compute WTD/MTD/YTD WindowBuckets for one director from one fetched
    list of appointments (covering at least the YTD window)."""
    appts = list(appointments)
    ytd_start, mtd_start, wtd_start, end = window_bounds(today)
    return DirectorMetrics(
        wtd=aggregate_window(appts, director_client_ids, wtd_start, end, exclude_staff_name),
        mtd=aggregate_window(appts, director_client_ids, mtd_start, end, exclude_staff_name),
        ytd=aggregate_window(appts, director_client_ids, ytd_start, end, exclude_staff_name),
    )
