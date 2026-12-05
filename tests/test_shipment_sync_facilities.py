"""Facility keys recorded by the shipment sync (invented names and
addresses)."""

# pylint: disable=redefined-outer-name,unused-import

import datetime
import logging

import sqlalchemy as sa

from ibp import models, shipment_sync
from ibp.facilities import facility_key
from ibp.shipment_sync import EasyPost

from .easypost_fake import FakeEasyPost, shipment
from .shipment_helpers import add_facility, add_unit, utc
from .test_shipment_sync import (
    KEY,
    NOW,
    ago,
    logs,
    sessions,
    snapshot,
    stored,
    sync,
)

# An invented county jail (by its company line) and an invented home.
JAIL = {
    "name": "Sentinel Q. Personname",
    "company": "Example County Jail",
    "street1": "500 Sample Ave",
    "street2": None,
    "city": "SAMPLEVILLE",
    "state": "TX",
    "zip": "78000-0001",
}
HOME = {
    "name": "Sentinel Q. Personname",
    "company": "Hiddenco Holdings",
    "street1": "742 Secretive Ln",
    "street2": "Apt 9",
    "city": "HIDDENVILLE",
    "state": "TX",
    "zip": "78100",
}
JAIL_KEY = facility_key(JAIL)
HOME_KEY = facility_key(HOME)


def facilities(sessions) -> dict[str, tuple]:
    """Each facilities row's (category, suggestion, decided_by, name)."""
    with sessions() as session:
        return {
            row.facility_key: (
                row.category,
                row.suggested_category,
                row.decided_by,
                row.facility_name,
            )
            for row in session.scalars(sa.select(models.Facility))
        }


def test_unmatched_label_gets_a_key_and_an_undecided_row(sessions):
    """A label with no unit gets its key and an undecided row with the
    rules' suggestion; a label to a unit gets neither."""
    fake = FakeEasyPost([shipment(1, ago(3), **JAIL), shipment(2, ago(3))])
    summary = sync(fake, sessions)
    assert stored(sessions, "shp_00000001").facility_key == JAIL_KEY
    assert stored(sessions, "shp_00000002").unit_name == "ALPHA"
    assert stored(sessions, "shp_00000002").facility_key is None
    assert facilities(sessions) == {JAIL_KEY: ("undecided", "county_jail", None, None)}
    assert summary.facilities_new == 1
    with sessions() as session:
        row = session.get(models.Facility, JAIL_KEY)
        assert row is not None and row.first_seen_at == NOW


def test_two_labels_to_one_address_share_a_row(sessions):
    """A respelled address is the same key and the same row."""
    respelled = {**JAIL, "street1": "500 Sample Avenue", "zip": "78000"}
    fake = FakeEasyPost([shipment(1, ago(3), **JAIL), shipment(2, ago(2), **respelled)])
    summary = sync(fake, sessions)
    assert stored(sessions, "shp_00000002").facility_key == JAIL_KEY
    assert list(facilities(sessions)) == [JAIL_KEY]
    assert summary.facilities_new == 1


def test_no_name_or_address_is_stored(sessions):
    """No name, company, street or city of a label reaches any table, the
    facilities table included."""
    fake = FakeEasyPost([shipment(1, ago(3), **JAIL), shipment(2, ago(3), **HOME)])
    sync(fake, sessions)
    text = repr(snapshot(sessions)).upper()
    for secret in [*JAIL.values(), *HOME.values(), "SECRETIVE", "SAMPLE AVE"]:
        if secret and secret not in ("TX",):
            assert secret.upper() not in text
    assert set(facilities(sessions)) == {JAIL_KEY, HOME_KEY}


def test_second_identical_run_writes_nothing(sessions):
    """An identical run changes no row and counts no new key."""
    fake = FakeEasyPost([shipment(1, ago(3), **JAIL), shipment(2, ago(3), **HOME)])
    first = sync(fake, sessions)
    assert first.line().endswith(", 2 new facility keys")
    before = snapshot(sessions)
    second = sync(fake, sessions, now=NOW + datetime.timedelta(hours=1))
    assert snapshot(sessions) == before
    assert second.updated == 0
    assert second.line().endswith(", 0 new facility keys")


def test_decided_row_is_never_written(sessions):
    """A decided row stays as decided whatever later labels suggest."""
    with sessions() as session:
        add_facility(session, JAIL_KEY, "ice", facility_name="Example Center")
        add_facility(session, HOME_KEY, "private")
        session.commit()
    before = facilities(sessions)
    fake = FakeEasyPost([shipment(1, ago(3), **JAIL), shipment(2, ago(3), **HOME)])
    summary = sync(fake, sessions)
    assert facilities(sessions) == before
    assert summary.facilities_new == 0


def test_missing_suggestion_is_filled_only_while_undecided(sessions):
    """A row first seen without a suggestion takes the first later one, but
    not once decided."""
    plain = {**JAIL, "company": None}
    sync(FakeEasyPost([shipment(1, ago(5), **plain)]), sessions)
    assert facilities(sessions)[JAIL_KEY][:2] == ("undecided", None)
    summary = sync(
        FakeEasyPost([shipment(1, ago(5), **plain), shipment(2, ago(3), **JAIL)]),
        sessions,
    )
    assert facilities(sessions)[JAIL_KEY][:2] == ("undecided", "county_jail")
    assert summary.facilities_new == 1
    # A suggestion already there is kept.
    other = {**JAIL, "company": "FCI Example"}
    sync(
        FakeEasyPost([shipment(3, ago(2), **other)]),
        sessions,
    )
    assert facilities(sessions)[JAIL_KEY][1] == "county_jail"

    sync(FakeEasyPost([shipment(4, ago(5), **HOME)]), sessions)
    with sessions() as session:
        row = session.get(models.Facility, HOME_KEY)
        assert row is not None and row.suggested_category is None
        row.category, row.decided_by, row.decided_at = "private", "test", NOW
        session.commit()
    sync(
        FakeEasyPost([shipment(5, ago(2), **{**HOME, "company": "Example Jail"})]),
        sessions,
    )
    assert facilities(sessions)[HOME_KEY] == ("private", None, "test", None)


def test_since_run_fills_keys_of_labels_stored_without_one(sessions):
    """Labels stored before keys existed get theirs (counted as updated)
    and their rows from a --since re-sync."""
    fake = FakeEasyPost([shipment(1, ago(20), **JAIL), shipment(2, ago(20))])
    sync(fake, sessions)
    with sessions() as session:
        session.execute(sa.text("UPDATE shipments SET facility_key = NULL"))
        session.execute(sa.text("DELETE FROM facilities"))
        session.commit()
    summary = sync(fake, sessions, since=ago(30).date())
    assert summary.updated == 1
    assert summary.facilities_new == 1
    assert stored(sessions, "shp_00000001").facility_key == JAIL_KEY
    assert stored(sessions, "shp_00000002").facility_key is None
    assert list(facilities(sessions)) == [JAIL_KEY]


def test_label_that_gains_a_unit_loses_its_key_and_keeps_the_row(sessions):
    """Once a unit is told, the key is cleared; its row stays."""
    gamma = {
        "name": "ATTN: MAILROOM STAFF",
        "street1": "300 New Rd",
        "street2": "GAMMA UNIT",
        "zip": "77002",
    }
    fake = FakeEasyPost([shipment(1, ago(3), **gamma)])
    sync(fake, sessions)
    key = stored(sessions, "shp_00000001").facility_key
    assert key is not None and key == facility_key(gamma)
    assert facilities(sessions)[key] == ("undecided", "tdcj", None, None)
    with sessions() as session:
        add_unit(session, "GAMMA CODE", street1="Gamma Unit", zipcode="77002")
        session.commit()
    summary = sync(fake, sessions)
    assert summary.updated == 1
    row = stored(sessions, "shp_00000001")
    assert (row.unit_name, row.facility_key) == ("GAMMA CODE", None)
    assert key in facilities(sessions)


def test_label_with_a_state_not_text_is_skipped(sessions):
    """The state is read now, so a state of the wrong type is malformed."""
    summary = sync(FakeEasyPost([shipment(1, ago(3), state=48)]), sessions)
    assert summary.skipped == 1
    assert facilities(sessions) == {}


def test_summary_line_counts_new_keys():
    """The summary line ends with the new facility keys."""
    line = shipment_sync.Summary(facilities_new=3).line()
    assert line.endswith("0 links built, 3 new facility keys")


def test_no_key_or_suggestion_is_logged(sessions, logs):
    """The run's log carries counts only."""
    now = datetime.datetime.now(datetime.timezone.utc)
    fake = FakeEasyPost([shipment(1, now - datetime.timedelta(days=1), **JAIL)])
    client = EasyPost(KEY, urlopen=fake, sleep=lambda _: None)
    with logs.at_level(logging.DEBUG, logger="ibp"):
        assert shipment_sync.main([], sessions=sessions, client=client) == 0
    assert ", 1 new facility keys" in logs.text
    assert JAIL_KEY not in logs.text
    assert "county_jail" not in logs.text and "SAMPLE" not in logs.text.upper()
