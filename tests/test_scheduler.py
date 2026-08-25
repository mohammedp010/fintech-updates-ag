"""Calendar-aware send time.

A 09:00 briefing is useless to someone whose board meeting starts at 08:30 -- a case the
brief does not cover. These tests pin the three ways that adjustment can go wrong: not
happening, happening too aggressively, and happening after it is already pointless.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from agent import scheduler
from agent.scheduler import LEAD_MINUTES, plan_send_time
from agent.tools.gmail import CalendarUnavailable

IST = ZoneInfo("Asia/Kolkata")


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 8, 25, hour, minute, tzinfo=IST)


@pytest.fixture
def calendar(monkeypatch):
    """Swap the Google call for a stub. `set(None)` = clear, `set(exc)` = unreachable."""
    def _set(value):
        def fake(hour, minute=0):
            if isinstance(value, Exception):
                raise value
            return value
        monkeypatch.setattr("agent.tools.gmail.first_meeting_before", fake)
    return _set


def test_clear_morning_sends_at_nine(calendar):
    calendar(None)
    when, why = plan_send_time(now=_at(6))
    assert (when.hour, when.minute) == (9, 0)
    assert "no conflicting meeting" in why


def test_early_meeting_pulls_the_briefing_forward(calendar):
    calendar({"summary": "Board review", "start": _at(8, 30)})
    when, why = plan_send_time(now=_at(6))
    assert when == _at(8, 30) - timedelta(minutes=LEAD_MINUTES)
    assert "Board review" in why


def test_a_dawn_meeting_does_not_drag_the_briefing_to_five_am(calendar):
    """Pulling a 06:15 meeting forward by 45 minutes lands at 05:30. A briefing nobody is
    awake to read is not an improvement on a late one."""
    calendar({"summary": "Call with Singapore", "start": _at(6, 15)})
    when, _ = plan_send_time(now=_at(4))
    assert (when.hour, when.minute) == (9, 0)


def test_sends_immediately_when_already_inside_the_lead_window(calendar):
    """Discovering an 08:20 meeting at 08:00 must not mean delivering *during* it."""
    calendar({"summary": "Audit committee", "start": _at(8, 20)})
    now = _at(8, 0)
    when, why = plan_send_time(now=now)
    assert when == now
    assert "sending now" in why


def test_an_unreachable_calendar_does_not_claim_a_clear_morning(calendar):
    """The fallback behaviour is the same either way, but the log line is a claim about
    the reader's day and must not be invented."""
    calendar(CalendarUnavailable("token expired"))
    when, why = plan_send_time(now=_at(6))
    assert (when.hour, when.minute) == (9, 0)
    assert "unavailable" in why
    assert "no conflicting meeting" not in why
