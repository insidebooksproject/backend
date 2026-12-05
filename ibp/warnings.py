"""Methods for generating warnings for inmates and requests."""

import datetime
import itertools
import typing

from . import clock, models
from .base import config


def _inmate_entry_age_warning(
    inmate_: models.Inmate,
) -> typing.Iterable[typing.Tuple[str, str]]:
    """Yield an entry age warning for an inmate if any."""
    jurisdiction = inmate_.jurisdiction
    id_ = inmate_.id

    key = "entry_age"
    if inmate_.datetime_fetched is None:
        msg = f"Data entry for {jurisdiction} inmate #{id_:08d} has never been verified"
        yield key, msg

    else:
        age = datetime.datetime.now(datetime.timezone.utc) - inmate_.datetime_fetched
        inmates_cache_ttl = config.getint("warnings", "inmates_cache_ttl")
        ttl = datetime.timedelta(hours=inmates_cache_ttl)
        if age > ttl:
            msg = f"Data entry for {jurisdiction} inmate #{id_:08d} is {age.days} day(s) old"
            yield key, msg


def _inmate_release_warning(
    inmate_: models.Inmate,
) -> typing.Iterable[typing.Tuple[str, str]]:
    """Yield a release warning for an inmate if any."""
    # Providers report text such as "UNKNOWN", "LIFE" or "NOT AVAILABLE"
    # instead of a date for many inmates; there is nothing to compare then.
    if not isinstance(inmate_.release, datetime.date):
        return

    days = config.getint("warnings", "min_release_timedelta")
    min_timedelta = datetime.timedelta(days=days)

    jurisdiction = inmate_.jurisdiction
    id_ = inmate_.id

    key = "release"
    to_release = inmate_.release - clock.today()
    if to_release <= datetime.timedelta(0):
        msg = f"{jurisdiction} inmate #{id_:08d} is marked as released"
        yield key, msg

    elif to_release <= min_timedelta:
        msg = (
            f"{jurisdiction} inmate #{id_:08d} is {to_release.days} days from release."
        )
        yield key, msg


def inmate(inmate_: models.Inmate) -> dict[str, str]:
    """Generate warnings about a given inmate."""
    return dict(
        itertools.chain(
            _inmate_entry_age_warning(inmate_), _inmate_release_warning(inmate_)
        )
    )


def _request_postmarkdate_warning(
    inmate_: models.Inmate,
    postmarkdate: datetime.date,
    editing: typing.Optional[int] = None,
    processed: typing.Optional[datetime.date] = None,
) -> typing.Iterable[typing.Tuple[str, str]]:
    """Yield a postmarkdate warning about a request if any.

    The date is compared with the inmate's latest Filled request. For an
    edit (``editing`` is the request's index) that is the latest of the ones
    recorded before it, so the warning is the one it would have had if it
    had been recorded with this date: compared with itself or with a request
    recorded since, every edit of an older request would warn the same way.
    An edit also gives the request's processed date (``processed``), which
    the postmark can't be after.
    """

    key = "postmarkdate"

    # A date in the future is a mistake whatever the earlier requests are, and
    # it says more than the spacing checks below, which share this key. Today
    # is the date in the configured time zone ([server] timezone).
    if postmarkdate > clock.today():
        yield key, "The postmark date is in the future."
        return

    # At intake both dates are at most today, but an edit days later could
    # give a postmark after the day the letter was processed.
    if processed is not None and postmarkdate > processed:
        yield key, (
            "The postmark date is after the request was processed "
            f"({processed.isoformat()})."
        )
        return

    def was_filled(request_):
        return request_.action == "Filled" and (
            editing is None or request_.index < editing
        )

    requests = filter(was_filled, inmate_.requests)

    try:
        last_filled_request = max(requests, key=lambda request: request.date_postmarked)
    except ValueError:
        return

    td = postmarkdate - last_filled_request.date_postmarked
    days = config.getint("warnings", "min_postmark_timedelta")
    min_td = datetime.timedelta(days=days)

    if td.days < 0:
        yield key, "There is a request with a postmark after this one."
    elif td.days == 0:
        yield key, "No time has transpired since the last postmark."
    elif td < min_td:
        yield key, f"Only {td.days} days since last postmark."


def request(
    inmate_: models.Inmate,
    postmarkdate: datetime.date,
    editing: typing.Optional[int] = None,
    processed: typing.Optional[datetime.date] = None,
) -> dict[str, str]:
    """Generate warnings about a given request.

    For a new request ``editing`` and ``processed`` are None; for an edit
    ``editing`` is the index of the request being edited, which is compared
    only with the requests recorded before it, and ``processed`` the
    processed date it will have, which the postmark mustn't be after.
    """
    return dict(
        itertools.chain(
            _request_postmarkdate_warning(inmate_, postmarkdate, editing, processed)
        )
    )
