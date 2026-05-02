"""Unit tests for date windows, billing-code classification, and aggregation.

Pure-function tests — no network, no API mocking needed.
"""
from __future__ import annotations

from datetime import date

import pytest

from src.aloha_client import Appointment, _is_canceled, _is_completed
from src.metrics import (
    aggregate_for_director,
    aggregate_window,
    classify_code,
    window_bounds,
)


# --- _is_canceled (canceledType parser) ------------------------------------

def test_is_canceled_active_is_not_canceled():
    # Aloha's "Active" status means NOT canceled
    assert _is_canceled("Active") is False
    assert _is_canceled("active") is False
    assert _is_canceled(" ACTIVE ") is False


def test_is_canceled_empty_is_not_canceled():
    assert _is_canceled("") is False
    assert _is_canceled(None) is False
    assert _is_canceled("   ") is False


def test_is_canceled_actual_cancel_values():
    assert _is_canceled("Late Cancel") is True
    assert _is_canceled("No Show") is True
    assert _is_canceled("Client Cancel") is True
    assert _is_canceled("Canceled") is True


# --- _is_completed ---------------------------------------------------------

def test_is_completed_truthy():
    assert _is_completed("Yes") is True
    assert _is_completed("yes") is True
    assert _is_completed("true") is True
    assert _is_completed("1") is True
    assert _is_completed("Completed") is True


def test_is_completed_falsy():
    assert _is_completed("No") is False
    assert _is_completed("") is False
    assert _is_completed(None) is False
    assert _is_completed("Pending") is False


def appt(
    client_id: str,
    appointment_date: date,
    billing_code: str,
    billing_hours: float,
    is_completed: bool = True,
    is_canceled: bool = False,
    staff_name: str = "",
) -> Appointment:
    return Appointment(
        client_id=str(client_id),
        appointment_date=appointment_date,
        billing_code=billing_code,
        billing_hours=billing_hours,
        is_completed=is_completed,
        is_canceled=is_canceled,
        staff_name=staff_name,
        raw={},
    )


# --- classify_code ----------------------------------------------------------

def test_classify_bt_codes():
    assert classify_code("97153") == "BT"
    assert classify_code("BT") == "BT"
    assert classify_code("bt") == "BT"
    assert classify_code(" BT ") == "BT"


def test_classify_bcba_codes():
    assert classify_code("97155") == "BCBA"
    assert classify_code("97156") == "BCBA"
    assert classify_code("97151") == "BCBA"
    assert classify_code("BCBA") == "BCBA"
    assert classify_code("bcba") == "BCBA"


def test_classify_unknown_codes():
    assert classify_code("") is None
    assert classify_code("97154") is None  # not in either bucket
    assert classify_code("H0031") is None
    assert classify_code("RBT") is None


# --- window_bounds ----------------------------------------------------------

def test_window_bounds_midweek_midmonth():
    today = date(2026, 4, 28)  # Tuesday
    ytd, mtd, wtd, t = window_bounds(today)
    assert ytd == date(2026, 1, 1)
    assert mtd == date(2026, 4, 1)
    assert wtd == date(2026, 4, 27)  # Monday of that week
    assert t == today


def test_window_bounds_on_monday():
    today = date(2026, 4, 27)  # Monday
    _, _, wtd, _ = window_bounds(today)
    assert wtd == today


def test_window_bounds_on_sunday():
    today = date(2026, 5, 3)  # Sunday
    _, _, wtd, _ = window_bounds(today)
    assert wtd == date(2026, 4, 27)


# --- aggregate_window -------------------------------------------------------

WTD_START = date(2026, 4, 27)
WTD_END = date(2026, 5, 3)


def test_aggregate_filters_to_directors_clients():
    appts = [
        appt("100", date(2026, 4, 28), "97153", 4.0, is_completed=True),   # her client
        appt("101", date(2026, 4, 29), "97153", 2.0, is_completed=False),  # her client
        appt("999", date(2026, 4, 28), "97153", 99.0, is_completed=True),  # NOT her client
    ]
    bucket = aggregate_window(appts, ["100", "101"], WTD_START, WTD_END)
    assert bucket.bt.completed == pytest.approx(4.0)
    assert bucket.bt.incomplete == pytest.approx(2.0)
    assert bucket.bt.total == pytest.approx(6.0)
    assert bucket.bcba.total == pytest.approx(0.0)


def test_aggregate_buckets_bt_vs_bcba():
    appts = [
        appt("1", date(2026, 4, 28), "97153", 4.0),     # BT
        appt("1", date(2026, 4, 28), "BT", 1.5),        # BT (textual code)
        appt("1", date(2026, 4, 28), "97155", 2.0),     # BCBA
        appt("1", date(2026, 4, 28), "BCBA", 1.0),      # BCBA (textual code)
        appt("1", date(2026, 4, 28), "97154", 99.0),    # ignored
    ]
    bucket = aggregate_window(appts, ["1"], WTD_START, WTD_END)
    assert bucket.bt.total == pytest.approx(5.5)
    assert bucket.bcba.total == pytest.approx(3.0)


def test_aggregate_excludes_canceled():
    appts = [
        appt("1", date(2026, 4, 28), "97153", 4.0, is_completed=True),
        appt("1", date(2026, 4, 28), "97153", 5.0, is_completed=False, is_canceled=True),
    ]
    bucket = aggregate_window(appts, ["1"], WTD_START, WTD_END)
    assert bucket.bt.completed == pytest.approx(4.0)
    assert bucket.bt.incomplete == pytest.approx(0.0)


def test_aggregate_filters_by_date_window():
    appts = [
        appt("1", date(2026, 4, 26), "97153", 1.0),  # before window
        appt("1", date(2026, 4, 28), "97153", 2.0),  # in window
        appt("1", date(2026, 5, 4),  "97153", 3.0),  # after window
    ]
    bucket = aggregate_window(appts, ["1"], WTD_START, WTD_END)
    assert bucket.bt.total == pytest.approx(2.0)


def test_aggregate_completed_vs_incomplete_split():
    appts = [
        appt("1", date(2026, 4, 28), "97153", 4.0, is_completed=True),
        appt("1", date(2026, 4, 29), "97153", 1.5, is_completed=False),
        appt("1", date(2026, 4, 30), "97155", 2.0, is_completed=True),
        appt("1", date(2026, 5, 1),  "97155", 1.0, is_completed=False),
    ]
    bucket = aggregate_window(appts, ["1"], WTD_START, WTD_END)
    assert bucket.bt.completed == pytest.approx(4.0)
    assert bucket.bt.incomplete == pytest.approx(1.5)
    assert bucket.bcba.completed == pytest.approx(2.0)
    assert bucket.bcba.incomplete == pytest.approx(1.0)


def test_aggregate_empty():
    bucket = aggregate_window([], ["1"], WTD_START, WTD_END)
    assert bucket.bt.total == 0.0
    assert bucket.bcba.total == 0.0


# --- aggregate_for_director (full pipeline) --------------------------------

def test_aggregate_excludes_self_rendered_sessions():
    """If exclude_staff_name is set, drop rows where the director delivered the session."""
    appts = [
        appt("1", date(2026, 4, 28), "97155", 3.0, staff_name="Gavor, Thomas"),  # excluded
        appt("1", date(2026, 4, 28), "97155", 2.0, staff_name="Smith, Jane"),    # kept
        appt("1", date(2026, 4, 28), "97153", 4.0, staff_name="Doe, Tech"),      # kept (BT)
    ]
    bucket = aggregate_window(
        appts, ["1"], WTD_START, WTD_END,
        exclude_staff_name="Gavor, Thomas",
    )
    assert bucket.bt.total == pytest.approx(4.0)
    assert bucket.bcba.total == pytest.approx(2.0)


def test_aggregate_self_render_exclusion_case_insensitive():
    appts = [
        appt("1", date(2026, 4, 28), "97155", 5.0, staff_name="GAVOR, thomas"),
    ]
    bucket = aggregate_window(
        appts, ["1"], WTD_START, WTD_END,
        exclude_staff_name="gavor, Thomas",
    )
    assert bucket.bcba.total == pytest.approx(0.0)


def test_aggregate_no_self_render_exclusion_when_blank():
    """When exclude_staff_name is empty, no rows are excluded on that basis."""
    appts = [
        appt("1", date(2026, 4, 28), "97155", 5.0, staff_name="Gavor, Thomas"),
    ]
    bucket = aggregate_window(appts, ["1"], WTD_START, WTD_END)
    assert bucket.bcba.total == pytest.approx(5.0)


def test_aggregate_for_director_three_windows():
    today = date(2026, 4, 29)  # Wednesday
    appts = [
        appt("1", date(2026, 1, 15), "97153", 100.0),  # YTD only
        appt("1", date(2026, 4, 5),  "97153", 50.0),   # YTD + MTD only
        appt("1", date(2026, 4, 28), "97153", 5.0),    # YTD + MTD + WTD
    ]
    metrics = aggregate_for_director(appts, ["1"], today)
    assert metrics.wtd.bt.total == pytest.approx(5.0)
    assert metrics.mtd.bt.total == pytest.approx(55.0)
    assert metrics.ytd.bt.total == pytest.approx(155.0)
