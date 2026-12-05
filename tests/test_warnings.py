"""Tests for inmate warnings."""

import datetime
from types import SimpleNamespace

import pytest

from ibp import clock, warnings


def _inmate(release):
    return SimpleNamespace(
        jurisdiction="Federal",
        id=12345678,
        release=release,
        datetime_fetched=datetime.datetime.now(datetime.timezone.utc),
    )


@pytest.mark.parametrize(
    "release", [None, "UNKNOWN", "LIFE", "NOT AVAILABLE", "DEATH ROW", "DECEASED"]
)
def test_non_date_release_has_no_release_warning(release):
    """A release given as text, not a date, has nothing to warn about."""
    assert "release" not in warnings.inmate(_inmate(release))


def test_past_release_date_warns_released():
    """A release date already passed marks the inmate as released."""
    yesterday = clock.today() - datetime.timedelta(days=1)
    assert "marked as released" in warnings.inmate(_inmate(yesterday))["release"]


def test_far_release_date_has_no_warning():
    """A release date years away has no warning."""
    later = clock.today() + datetime.timedelta(days=3650)
    assert "release" not in warnings.inmate(_inmate(later))


FUTURE_POSTMARK = "The postmark date is in the future."


def _days_ago(days):
    return clock.today() - datetime.timedelta(days=days)


def _inmate_with_requests(*requests):
    """An inmate with requests (action, postmark), indexed from 0 in order."""
    return SimpleNamespace(
        requests=[
            SimpleNamespace(index=index, action=action, date_postmarked=postmarked)
            for index, (action, postmarked) in enumerate(requests)
        ]
    )


def test_future_postmark_warns_with_no_earlier_requests():
    """A future postmark warns even for an inmate with no requests."""
    tomorrow = _days_ago(-1)
    result = warnings.request(_inmate_with_requests(), tomorrow)
    assert result == {"postmarkdate": FUTURE_POSTMARK}


def test_future_postmark_wins_over_spacing_warning():
    """A future postmark replaces the spacing warning sharing its key."""
    # Without the future check this would warn "Only 1 days since last postmark."
    inmate_ = _inmate_with_requests(("Filled", _days_ago(0)))
    result = warnings.request(inmate_, _days_ago(-1))
    assert result == {"postmarkdate": FUTURE_POSTMARK}


def test_future_postmark_uses_the_configured_zones_today(
    monkeypatch: pytest.MonkeyPatch,
):
    """Today comes from clock.today, not the process's local date."""
    pinned = datetime.date(2040, 6, 1)
    monkeypatch.setattr(clock, "today", lambda: pinned)
    inmate_ = _inmate_with_requests()
    assert not warnings.request(inmate_, pinned)
    result = warnings.request(inmate_, pinned + datetime.timedelta(days=1))
    assert result == {"postmarkdate": FUTURE_POSTMARK}


def test_todays_postmark_is_not_in_the_future():
    """Today's date is not a future postmark."""
    assert not warnings.request(_inmate_with_requests(), _days_ago(0))


def test_past_postmark_with_no_earlier_requests_has_no_warning():
    """A past postmark with no filled requests has no warning."""
    assert not warnings.request(_inmate_with_requests(), _days_ago(1))


def test_past_postmark_keeps_spacing_warning():
    """A past postmark soon after the last filled one still warns."""
    inmate_ = _inmate_with_requests(("Filled", _days_ago(31)), ("Tossed", _days_ago(2)))
    result = warnings.request(inmate_, _days_ago(1))
    assert result == {"postmarkdate": "Only 30 days since last postmark."}


def test_past_postmark_before_last_filled_keeps_its_warning():
    """A postmark before the last filled one still warns."""
    inmate_ = _inmate_with_requests(("Filled", _days_ago(1)))
    result = warnings.request(inmate_, _days_ago(5))
    assert result == {
        "postmarkdate": "There is a request with a postmark after this one."
    }


def test_edited_request_is_not_compared_with_itself():
    """An edit leaves the request being edited out of the comparison."""
    inmate_ = _inmate_with_requests(("Filled", _days_ago(10)))
    assert not warnings.request(inmate_, _days_ago(10), editing=0)
    assert not warnings.request(inmate_, _days_ago(12), editing=0)


def test_edited_request_is_compared_with_the_others():
    """An edit still warns against the filled requests recorded before it."""
    inmate_ = _inmate_with_requests(
        ("Filled", _days_ago(40)), ("Filled", _days_ago(10)), ("Tossed", _days_ago(5))
    )
    result = warnings.request(inmate_, _days_ago(30), editing=1)
    assert result == {"postmarkdate": "Only 10 days since last postmark."}
    result = warnings.request(inmate_, _days_ago(45), editing=1)
    assert result == {
        "postmarkdate": "There is a request with a postmark after this one."
    }


def test_edited_request_is_not_compared_with_later_ones():
    """An edit isn't compared with a request recorded after it, so fixing an
    older request doesn't always warn that a later postmark exists."""
    inmate_ = _inmate_with_requests(
        ("Filled", _days_ago(40)), ("Filled", _days_ago(10)), ("Filled", _days_ago(5))
    )
    assert not warnings.request(inmate_, _days_ago(41), editing=0)
    assert not warnings.request(inmate_, _days_ago(7), editing=0)
    result = warnings.request(inmate_, _days_ago(38), editing=1)
    assert result == {"postmarkdate": "Only 2 days since last postmark."}


def test_edit_keeps_the_future_postmark_warning():
    """An edit to a future postmark warns as a new request does."""
    inmate_ = _inmate_with_requests(("Filled", _days_ago(10)))
    result = warnings.request(inmate_, _days_ago(-1), editing=0)
    assert result == {"postmarkdate": FUTURE_POSTMARK}


def test_edit_warns_of_a_postmark_after_processing():
    """An edit's postmark after the processed date it gives is warned about,
    before the spacing checks; on or before that day it isn't."""
    inmate_ = _inmate_with_requests(
        ("Filled", _days_ago(40)), ("Filled", _days_ago(10))
    )
    result = warnings.request(inmate_, _days_ago(5), editing=1, processed=_days_ago(8))
    assert result == {
        "postmarkdate": "The postmark date is after the request was processed "
        f"({_days_ago(8).isoformat()})."
    }
    result = warnings.request(inmate_, _days_ago(8), editing=1, processed=_days_ago(8))
    assert result == {"postmarkdate": "Only 32 days since last postmark."}


def test_edit_future_postmark_says_future_not_processed():
    """A future postmark is after any processed date too; the future warning
    is the more specific one."""
    inmate_ = _inmate_with_requests(("Filled", _days_ago(10)))
    result = warnings.request(
        inmate_, _days_ago(-1), editing=0, processed=_days_ago(10)
    )
    assert result == {"postmarkdate": FUTURE_POSTMARK}


def test_new_request_has_no_processed_check():
    """Creation passes no processed date, so its warnings are unchanged."""
    inmate_ = _inmate_with_requests(("Filled", _days_ago(100)))
    assert not warnings.request(inmate_, _days_ago(5))
