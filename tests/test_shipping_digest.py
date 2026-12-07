"""The monthly shipping digest, on invented labels, units and facilities."""

# pylint: disable=redefined-outer-name

import datetime
import json
import random
import sqlite3
from contextlib import closing
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from ibp import models, shipping_digest
from ibp.shipment_links import rebuild_links
from ibp.shipping_digest import Month, build_digest, start_of

from .shipment_helpers import (
    add_facility,
    add_inmate,
    add_request,
    add_shipment,
    add_unit,
    utc,
)

NOW = utc("2026-12-04T18:00")  # December 4, local
NOVEMBER = Month(2026, 11)
OCTOBER = Month(2026, 10)
DECEMBER = Month(2026, 12)

# Invented facility keys, one per kind of row.
JAIL_KEY = "00000000000000a1"
ICE_KEY = "00000000000000a2"
STATE_KEY = "00000000000000a3"
OTHER_KEY = "00000000000000a4"
HOME_KEY = "00000000000000a5"
TDCJ_KEY = "00000000000000a6"
FEDERAL_KEY = "00000000000000a7"
UNDECIDED_KEY = "00000000000000a8"
ROWLESS_KEY = "00000000000000a9"
FACILITY_ROWS = {
    JAIL_KEY: "county_jail",
    ICE_KEY: "ice",
    STATE_KEY: "state_prison",
    OTHER_KEY: "other_institution",
    HOME_KEY: "private",
    TDCJ_KEY: "tdcj",
    FEDERAL_KEY: "federal",
    UNDECIDED_KEY: "undecided",
}
JAIL_NAME = "Example County Jail"
NO_SESSIONS = {
    "count": 0,
    "packages": 0,
    "avg_packages": None,
    "avg_lb": None,
    "avg_postage": None,
}


@pytest.fixture
def reader(api_db):
    """The digest's own read-only sessions on the test database."""
    engine = shipping_digest.read_only_engine(str(api_db.kw["bind"].url))
    yield sessionmaker(bind=engine)
    engine.dispose()


def digest(
    reader: sessionmaker, month: Month = NOVEMBER, now: datetime.datetime = NOW
) -> dict[str, Any]:
    """The month's digest, read the way ``main`` reads it."""
    with reader() as session:
        return build_digest(session, month, now)


def mailed(session: Session, purchased: str, kind: str = "individual", **columns):
    """Add a label USPS scanned (16 oz, $5.00 unless ``columns`` say)."""
    columns.setdefault("ever_scanned", True)
    columns.setdefault("weight_oz", 16.0)
    columns.setdefault("cost_cents", 500)
    return add_shipment(session, purchased, kind, **columns)


def add_facilities(session: Session) -> None:
    """One facilities row per category; the institutions named."""
    for key, category in FACILITY_ROWS.items():
        named = {"facility_name": JAIL_NAME} if key == JAIL_KEY else {}
        add_facility(session, key, category, **named)


def ints(amount: dict[str, Any]) -> tuple[int, int, int]:
    """An amount's three integers."""
    return amount["packages"], amount["weight_tenths_oz"], amount["postage_cents"]


def total(*amounts: dict[str, Any]) -> tuple[int, int, int]:
    """The sum of amounts' integers."""
    found = [ints(amount) for amount in amounts]
    return tuple(sum(column) for column in zip(*found)) if found else (0, 0, 0)


# --- months ----------------------------------------------------------------------


def test_months():
    """A month parses from YYYY-MM and knows its days and the one before."""
    assert Month.parse("2026-11") == NOVEMBER
    assert str(Month(2026, 1)) == "2026-01"
    assert NOVEMBER.first == datetime.date(2026, 11, 1)
    assert NOVEMBER.last == datetime.date(2026, 11, 30)
    assert DECEMBER.after == datetime.date(2027, 1, 1)
    assert Month(2026, 1).previous() == Month(2025, 12)
    assert Month(2024, 2).last == datetime.date(2024, 2, 29)
    for bad in ("2026-13", "2026-00", "2026-1", "2019-12", "2101-01", "２０２６-11"):
        with pytest.raises(ValueError):
            Month.parse(bad)


def test_local_midnight_in_utc():
    """A local day starts at 05:00 UTC in daylight time, 06:00 in standard."""
    assert start_of(datetime.date(2026, 11, 1)) == utc("2026-11-01T05:00")
    assert start_of(datetime.date(2026, 12, 1)) == utc("2026-12-01T06:00")


def test_a_label_belongs_to_its_local_purchase_month(api_db, reader):
    """2026-11-01T04:30Z is October 31, 05:00Z November 1, 2026-12-01T05:30Z
    November 30 and 06:00Z December 1, in Chicago."""
    with api_db() as session:
        for when in (
            "2026-11-01T04:30",
            "2026-11-01T05:00",
            "2026-12-01T05:30",
            "2026-12-01T06:00",
        ):
            mailed(session, when)
        session.commit()
    assert digest(reader, OCTOBER)["mailed"]["packages"] == 1
    assert digest(reader, NOVEMBER)["mailed"]["packages"] == 2
    assert digest(reader, DECEMBER)["mailed"]["packages"] == 1
    november = digest(reader)
    assert november["mailed"]["shipping_sessions"]["count"] == 2
    assert november["data_starts"] == "2026-10-31"
    assert november["data_ends"] == "2026-12-01"


# --- what counts -------------------------------------------------------------------


def test_only_mailed_labels_count(api_db, reader):
    """A scan by event, status or flag counts, with a refund asked for or
    rejected too; a label refunded (scanned or not) or never scanned is set
    aside."""
    with api_db() as session:
        mailed(
            session,
            "2026-11-02T18:00",
            ever_scanned=False,
            events=(("2026-11-03T12:00", "in_transit"),),
            cost_cents=501,
        )
        mailed(
            session,
            "2026-11-02T18:00",
            ever_scanned=False,
            tracker_status="delivered",
            cost_cents=502,
        )
        mailed(session, "2026-11-02T18:00", refund_status="refunded", cost_cents=503)
        mailed(session, "2026-11-02T18:00", refund_status="submitted", cost_cents=504)
        mailed(session, "2026-11-02T18:00", refund_status="rejected", cost_cents=505)
        for refund, cost in (("submitted", 300), ("refunded", 310), (None, 200)):
            add_shipment(
                session,
                "2026-11-10T18:00",
                tracker_status="pre_transit",
                refund_status=refund,
                cost_cents=cost,
                weight_oz=10.0,
            )
        session.commit()
    found = digest(reader)
    assert ints(found["mailed"]) == (4, 640, 2012)
    assert found["not_counted"] == {
        "refunded_unscanned": {"labels": 2, "postage_cents": 610},
        "refunded_scanned": {"labels": 1, "postage_cents": 503},
        "unscanned": {"labels": 1, "postage_cents": 200},
        "unscanned_recent": 0,
    }
    assert found["month_ended"] is True
    assert found["complete"] is True


def test_a_recent_unscanned_label_leaves_the_month_incomplete(api_db, reader):
    """A label bought under 7 days ago may still be scanned: the month is
    not complete until it is older."""
    with api_db() as session:
        mailed(session, "2026-11-20T18:00")
        add_shipment(session, "2026-11-30T18:00", tracker_status="pre_transit")
        session.commit()
    found = digest(reader)
    assert found["not_counted"]["unscanned"]["labels"] == 1
    assert found["not_counted"]["unscanned_recent"] == 1
    assert (found["month_ended"], found["complete"]) == (True, False)
    later = digest(reader, now=utc("2026-12-08T18:00"))
    assert later["not_counted"]["unscanned_recent"] == 0
    assert later["complete"] is True
    current = digest(reader, DECEMBER)
    assert (current["month_ended"], current["complete"]) == (False, False)


# --- destinations ------------------------------------------------------------------


def seed_destinations(session: Session) -> None:
    """One mailed November label per way of routing it."""
    add_facilities(session)
    day = "2026-11-12T18:00"
    for kind, weight in (("individual", 10.0), ("bulk", 200.0), ("other", 12.0)):
        mailed(
            session,
            day,
            kind,
            unit_jurisdiction="Texas",
            unit_name="ALPHA",
            weight_oz=weight,
        )
    mailed(session, day, unit_jurisdiction="Federal", unit_name="GAMMA")
    for key in FACILITY_ROWS:
        mailed(session, day, "other", facility_key=key)
    mailed(session, day, "bulk", facility_key=TDCJ_KEY, weight_oz=150.0)
    mailed(session, day, "other", facility_key=UNDECIDED_KEY)
    mailed(session, day, "other", facility_key=ROWLESS_KEY)
    mailed(session, day, "other")


def test_every_destination(api_db, reader):
    """Units go by jurisdiction, keys by their category; a TDCJ key splits by
    kind like a unit; an undecided key, a key with no row and a label with
    no key are not sorted."""
    with api_db() as session:
        seed_destinations(session)
        session.commit()
    lines = digest(reader)["lines"]
    tdcj = lines["tdcj"]
    assert [tdcj[part]["packages"] for part in ("individual", "boxes", "unsorted")] == [
        1,
        2,
        2,
    ]
    assert tdcj["boxes"]["weight_tenths_oz"] == 3500
    assert lines["federal"]["packages"] == 2
    assert lines["county_jail"]["packages"] == 1
    assert lines["ice"]["packages"] == 1
    assert lines["everywhere_else"]["packages"] == 3
    assert lines["everywhere_else"]["by_category"] == {
        "state_prison": 1,
        "other_institution": 1,
        "private": 1,
    }
    uncategorized = lines["uncategorized"]
    assert uncategorized["undecided"]["packages"] == 3
    assert uncategorized["undecided"]["keys"] == 2
    assert uncategorized["unkeyed"]["packages"] == 1
    assert uncategorized["packages"] == 4


def test_lines_add_up_to_the_total(api_db, reader):
    """Every integer of the lines adds up to the total, and each line's
    parts to the line."""
    with api_db() as session:
        seed_destinations(session)
        session.commit()
    check_invariants(digest(reader), NOVEMBER)


# --- people's packages -------------------------------------------------------------


def test_a_request_in_two_boxes_counts_once(api_db, reader):
    """Two requests riding in a session of two boxes are two people's
    packages, not four."""
    with api_db() as session:
        add_unit(session, "BETA")
        for inmate in (1001, 1002):
            add_inmate(session, inmate, "BETA")
            add_request(session, inmate, 1, "2026-11-09")
        for cost in (1500, 1700):
            mailed(
                session,
                "2026-11-10T18:00",
                "bulk",
                unit_jurisdiction="Texas",
                unit_name="BETA",
                cost_cents=cost,
            )
        session.commit()
    with api_db() as session, session.begin():
        assert rebuild_links(session, NOW) == 4
    boxes = digest(reader)["lines"]["tdcj"]["boxes"]
    assert boxes["packages"] == 2
    assert (boxes["people_packages"], boxes["linked_boxes"]) == (2, 2)
    assert boxes["postage"] == "32.00"
    assert boxes["postage_per_person_package"] == "16.00"


def test_people_packages_are_session_links_to_mailed_boxes(api_db, reader):
    """Only ``unit_session`` links to the month's mailed TDCJ boxes count."""
    with api_db() as session:
        for inmate in (2001, 2002, 2003, 2004, 2005):
            add_inmate(session, inmate)
            add_request(session, inmate, 1, "2026-10-01")
        texas = {"unit_jurisdiction": "Texas", "unit_name": "BETA"}
        box1 = mailed(session, "2026-11-10T18:00", "bulk", **texas)
        box2 = mailed(session, "2026-11-10T18:00", "bulk", **texas)
        unmailed = add_shipment(session, "2026-11-10T18:00", "bulk", **texas)
        october = mailed(session, "2026-10-10T18:00", "bulk", **texas)
        session.flush()
        for inmate, box, basis in (
            (2001, box1, "unit_session"),
            (2001, box2, "unit_session"),
            (2002, box2, "unit_session"),
            (2003, box1, "reference"),
            (2004, unmailed, "unit_session"),
            (2005, october, "unit_session"),
        ):
            session.add(
                models.PackageShipment(
                    inmate_jurisdiction="Texas",
                    inmate_id=inmate,
                    request_index=1,
                    shipment_id=box.id,
                    basis=basis,
                )
            )
        session.commit()
    boxes = digest(reader)["lines"]["tdcj"]["boxes"]
    assert (boxes["packages"], boxes["people_packages"]) == (2, 2)
    assert boxes["linked_boxes"] == 2
    assert boxes["postage_per_person_package"] == "5.00"


def test_postage_per_person_package_is_over_linked_boxes(api_db, reader):
    """A box no request is linked to (here a ``tdcj`` facility key's, with
    no unit to link by) adds to the boxes' postage but not to the postage
    per person's package."""
    with api_db() as session:
        add_unit(session, "BETA")
        for inmate in (3001, 3002):
            add_inmate(session, inmate, "BETA")
            add_request(session, inmate, 1, "2026-11-09")
        mailed(
            session,
            "2026-11-10T18:00",
            "bulk",
            unit_jurisdiction="Texas",
            unit_name="BETA",
            cost_cents=1000,
        )
        add_facility(session, "00000000000000cc", "tdcj", facility_name="Beta Unit")
        mailed(
            session,
            "2026-11-10T18:00",
            "bulk",
            facility_key="00000000000000cc",
            cost_cents=2000,
        )
        session.commit()
    with api_db() as session, session.begin():
        rebuild_links(session, NOW)
    boxes = digest(reader)["lines"]["tdcj"]["boxes"]
    assert (boxes["packages"], boxes["postage"]) == (2, "30.00")
    assert (boxes["people_packages"], boxes["linked_boxes"]) == (2, 1)
    assert boxes["postage_per_person_package"] == "5.00"


# --- rounding ----------------------------------------------------------------------


def test_amounts_are_rounded_half_up(api_db, reader):
    """Each weight to tenths first, then every string from the exact sums,
    halves up."""
    with api_db() as session:
        mailed(session, "2026-11-05T18:00", weight_oz=10.05, cost_cents=1000)
        mailed(session, "2026-11-05T18:00", weight_oz=9.94, cost_cents=1001)
        session.commit()
    amount = digest(reader)["mailed"]
    assert ints(amount) == (2, 200, 2001)
    assert amount["weight_lb"] == "1.3"  # 1.25
    assert amount["postage"] == "20.01"
    assert amount["avg_lb"] == "0.6"  # 0.625
    assert amount["avg_postage"] == "10.01"  # 10.005
    assert amount["postage_per_lb"] == "16.01"  # 16.008
    sessions = amount["shipping_sessions"]
    assert {key: sessions[key] for key in ("count", "avg_packages", "avg_lb")} == {
        "count": 1,
        "avg_packages": "2.0",
        "avg_lb": "1.3",
    }
    assert sessions["avg_postage"] == "20.01"  # 20.01
    assert sessions["smaller"]["avg_lb"] == "1.3"


def test_large_amounts_have_thousands_separators(api_db, reader):
    """Pounds and dollars over a thousand are written with commas."""
    with api_db() as session:
        mailed(session, "2026-11-05T18:00", weight_oz=20000.0, cost_cents=123456)
        session.commit()
    amount = digest(reader)["mailed"]
    assert (amount["weight_lb"], amount["postage"]) == ("1,250.0", "1,234.56")
    assert amount["avg_postage"] == "1,234.56"


def test_missing_weight_and_postage_count_as_zero(api_db, reader):
    """A label with no weight or no postage adds 0 and is counted."""
    with api_db() as session:
        mailed(session, "2026-11-05T18:00", weight_oz=None)
        mailed(session, "2026-11-05T18:00", cost_cents=None)
        mailed(session, "2026-10-05T18:00", weight_oz=None)
        session.commit()
    found = digest(reader)
    assert ints(found["mailed"]) == (2, 160, 500)
    assert found["data_quality"] == {
        "labels_without_weight": 1,
        "labels_without_postage": 1,
    }


def test_an_empty_month(api_db, reader):
    """A month with no labels is all zeros, with no averages."""
    del api_db
    found = digest(reader)
    empty = {
        "packages": 0,
        "weight_tenths_oz": 0,
        "postage_cents": 0,
        "weight_lb": "0.0",
        "postage": "0.00",
        "avg_lb": None,
        "avg_postage": None,
        "postage_per_lb": None,
    }
    assert found["mailed"] == {
        **empty,
        "shipping_sessions": {
            **NO_SESSIONS,
            "large": NO_SESSIONS,
            "smaller": NO_SESSIONS,
        },
    }
    assert found["lines"]["tdcj"]["boxes"] == {
        **empty,
        "people_packages": 0,
        "linked_boxes": 0,
        "postage_per_person_package": None,
    }
    assert found["lines"]["ice"] == empty
    assert found["lines"]["everywhere_else"]["by_category"] == {
        "state_prison": 0,
        "other_institution": 0,
        "private": 0,
    }
    assert found["returns"] == {**empty, "by_facility": [], "unnamed": 0}
    assert found["previous_month"]["change"] == {
        "packages": "0",
        "weight_lb": "0.0",
        "postage": "0.00",
    }
    assert (found["data_starts"], found["data_ends"]) == (None, None)
    assert found["complete"] is True
    check_invariants(found, NOVEMBER)


# --- comparisons -------------------------------------------------------------------


def test_change_from_the_previous_month(api_db, reader):
    """The change is signed, from the exact sums; no change is unsigned."""
    with api_db() as session:
        for _ in range(3):
            mailed(session, "2026-10-05T18:00", weight_oz=32.0, cost_cents=700)
        mailed(session, "2026-11-05T18:00", weight_oz=40.0, cost_cents=1000)
        mailed(session, "2026-11-05T18:00", weight_oz=56.0, cost_cents=1100)
        mailed(session, "2026-12-02T18:00", weight_oz=40.0, cost_cents=1000)
        mailed(session, "2026-12-02T18:00", weight_oz=56.0, cost_cents=1100)
        session.commit()
    november = digest(reader)["previous_month"]
    assert november["month"] == "2026-10"
    assert ints(november["mailed"]) == (3, 960, 2100)
    assert november["change"] == {
        "packages": "-1",
        "weight_lb": "0.0",
        "postage": "0.00",
    }
    october = digest(reader, OCTOBER)["previous_month"]["change"]
    assert october == {"packages": "+3", "weight_lb": "+6.0", "postage": "+21.00"}
    december = digest(reader, DECEMBER)["previous_month"]["change"]
    assert december == {"packages": "0", "weight_lb": "0.0", "postage": "0.00"}


def test_year_to_date(api_db, reader):
    """The year runs from local January 1 through the month's last day; in
    January it is the month itself."""
    with api_db() as session:
        mailed(session, "2026-01-01T05:30")  # December 31, 2025
        mailed(session, "2026-01-01T06:00")
        mailed(session, "2026-06-15T18:00")
        mailed(session, "2026-11-05T18:00")
        mailed(session, "2026-12-02T18:00")
        session.commit()
    year = digest(reader)["year_to_date"]
    assert (year["from"], year["through"]) == ("2026-01-01", "2026-11-30")
    assert year["mailed"]["packages"] == 3
    assert year["shipping_sessions"]["count"] == 3
    january = digest(reader, Month(2026, 1))
    assert january["year_to_date"]["mailed"] == {
        key: value
        for key, value in january["mailed"].items()
        if key != "shipping_sessions"
    }
    assert january["year_to_date"]["through"] == "2026-01-31"
    assert january["previous_month"]["month"] == "2025-12"
    assert january["previous_month"]["mailed"]["packages"] == 1


def test_shipping_sessions(api_db, reader):
    """A session is a local date with a mailed label."""
    with api_db() as session:
        for when in ("2026-11-03T18:00", "2026-11-04T03:00", "2026-11-04T18:00"):
            mailed(session, when, weight_oz=20.0)
        for when in ("2026-11-17T18:00", "2026-11-24T18:00"):
            mailed(session, when, weight_oz=20.0)
        add_shipment(session, "2026-11-26T18:00", tracker_status="pre_transit")
        session.commit()
    sessions = digest(reader)["mailed"]["shipping_sessions"]
    # 2026-11-04T03:00Z is still November 3 locally.
    assert sessions == {
        "count": 4,
        "packages": 5,
        "avg_packages": "1.3",
        "avg_lb": "1.6",
        "avg_postage": "6.25",
        "large": {
            "count": 0,
            "packages": 0,
            "avg_packages": None,
            "avg_lb": None,
            "avg_postage": None,
        },
        "smaller": {
            "count": 4,
            "packages": 5,
            "avg_packages": "1.3",
            "avg_lb": "1.6",
            "avg_postage": "6.25",
        },
    }


def test_a_session_with_a_tdcj_box_is_large(api_db, reader):
    """A session at which a TDCJ box was mailed is large, whatever else was
    mailed that day; the others are smaller. A box to a ``tdcj`` facility
    key counts; an unmailed box doesn't."""
    with api_db() as session:
        add_unit(session, "Example")
        add_facility(session, TDCJ_KEY, "tdcj")
        add_facility(session, JAIL_KEY, "county_jail")
        # November 3: a box and two individual packages.
        mailed(
            session,
            "2026-11-03T16:00",
            "bulk",
            weight_oz=320.0,
            cost_cents=2000,
            unit_jurisdiction="Texas",
            unit_name="Example",
        )
        mailed(
            session, "2026-11-03T17:00", unit_jurisdiction="Texas", unit_name="Example"
        )
        mailed(session, "2026-11-03T18:00", facility_key=JAIL_KEY)
        # November 10: a box to a tdcj key.
        mailed(
            session,
            "2026-11-10T18:00",
            "bulk",
            weight_oz=160.0,
            cost_cents=1500,
            facility_key=TDCJ_KEY,
        )
        # November 12: one package, and a box that was never scanned.
        mailed(session, "2026-11-12T18:00", facility_key=JAIL_KEY)
        add_shipment(
            session,
            "2026-11-12T19:00",
            "bulk",
            unit_jurisdiction="Texas",
            unit_name="Example",
        )
        # November 20: two packages.
        mailed(session, "2026-11-20T17:00", facility_key=JAIL_KEY)
        mailed(session, "2026-11-20T18:00", facility_key=JAIL_KEY, weight_oz=48.0)
        session.commit()
    sessions = digest(reader)["mailed"]["shipping_sessions"]
    assert sessions["count"] == 4
    assert sessions["large"] == {
        "count": 2,
        "packages": 4,
        "avg_packages": "2.0",
        "avg_lb": "16.0",
        "avg_postage": "22.50",
    }
    assert sessions["smaller"] == {
        "count": 2,
        "packages": 3,
        "avg_packages": "1.5",
        "avg_lb": "2.5",
        "avg_postage": "7.50",
    }


# --- returns -----------------------------------------------------------------------


def test_returns_count_in_the_month_they_came_back(api_db, reader):
    """A return counts in the month of its earliest return event, whenever
    the label was bought and whether or not it was delivered first."""
    with api_db() as session:
        add_facilities(session)
        add_unit(session, "ALPHA", street1="Alpha Unit", street2="100 Example Rd")
        back = "return_to_sender"
        mailed(
            session,
            "2026-10-20T18:00",
            unit_jurisdiction="Texas",
            unit_name="ALPHA",
            weight_oz=24.0,
            events=(("2026-10-25T15:00", "delivered"), ("2026-11-05T15:00", back)),
        )
        mailed(
            session,
            "2026-10-01T18:00",
            events=(("2026-10-30T15:00", back), ("2026-11-03T15:00", back)),
        )
        for when in ("2026-12-01T05:30", "2026-11-20T15:00"):
            mailed(
                session,
                "2026-11-02T18:00",
                "other",
                facility_key=JAIL_KEY,
                events=((when, back),),
            )
        mailed(
            session,
            "2026-11-02T18:00",
            facility_key=HOME_KEY,
            events=(("2026-11-10T15:00", back),),
        )
        mailed(session, "2026-11-02T18:00", events=(("2026-11-11T15:00", back),))
        mailed(
            session,
            "2026-11-02T18:00",
            unit_jurisdiction="Federal",
            unit_name="GAMMA",
            events=(("2026-11-12T15:00", back),),
        )
        mailed(
            session,
            "2026-11-02T18:00",
            facility_key=UNDECIDED_KEY,
            events=(("2026-12-01T06:00", back),),
        )
        session.commit()
    returns = digest(reader)["returns"]
    assert ints(returns) == (6, 5 * 160 + 240, 3000)
    assert returns["by_facility"] == [
        {"name": JAIL_NAME, "line": "county_jail", "returns": 2},
        {"name": "Alpha Unit", "line": "tdcj", "returns": 1},
        {"name": "GAMMA", "line": "federal", "returns": 1},
    ]
    assert returns["unnamed"] == 2
    october = digest(reader, OCTOBER)
    assert october["returns"]["packages"] == 1
    assert october["mailed"]["packages"] == 2  # returns stay mailed
    assert digest(reader, DECEMBER)["returns"]["unnamed"] == 1


def test_returns_tell_apart_institutions_of_one_name(api_db, reader):
    """Two jails of one name in two towns are two entries, each with its
    town; two keys of one jail (a box and a street) are one."""
    back = (("2026-11-20T15:00", "return_to_sender"),)
    with api_db() as session:
        for key, city, state in (
            ("00000000000000d1", "SAMPLEVILLE", "TX"),
            ("00000000000000d2", "SAMPLEVILLE", "TX"),
            ("00000000000000d3", "OTHERTON", "NM"),
        ):
            add_facility(
                session,
                key,
                "county_jail",
                facility_name="Lincoln County Jail",
                city=city,
                state=state,
            )
            mailed(session, "2026-11-02T18:00", facility_key=key, events=back)
        add_facility(session, "00000000000000d4", "ice", facility_name="Example Center")
        mailed(
            session, "2026-11-02T18:00", facility_key="00000000000000d4", events=back
        )
        session.commit()
    assert digest(reader)["returns"]["by_facility"] == [
        {
            "name": "Lincoln County Jail (Sampleville, TX)",
            "line": "county_jail",
            "returns": 2,
        },
        {"name": "Example Center", "line": "ice", "returns": 1},
        {
            "name": "Lincoln County Jail (Otherton, NM)",
            "line": "county_jail",
            "returns": 1,
        },
    ]


# --- invariants on random data -----------------------------------------------------


def check_sessions(sessions: dict[str, Any], packages: int) -> None:
    """The large and smaller sessions add up to all of them."""
    large, smaller = sessions["large"], sessions["smaller"]
    assert large["count"] + smaller["count"] == sessions["count"]
    assert large["packages"] + smaller["packages"] == packages == sessions["packages"]
    for part in (large, smaller):
        assert part["count"] <= part["packages"]
        assert (part["count"] == 0) == (part["packages"] == 0)


def check_invariants(found: dict[str, Any], month: Month) -> None:
    """Every invariant of the digest (README, Shipping digest)."""
    lines = found["lines"]
    mailed_ints = ints(found["mailed"])
    assert total(*(lines[line] for line in lines)) == mailed_ints
    assert list(lines) == [
        "tdcj",
        "federal",
        "county_jail",
        "ice",
        "everywhere_else",
        "uncategorized",
    ]
    tdcj = lines["tdcj"]
    assert ints(tdcj) == total(tdcj["individual"], tdcj["boxes"], tdcj["unsorted"])
    other = lines["uncategorized"]
    assert ints(other) == total(other["undecided"], other["unkeyed"])
    assert (other["undecided"]["keys"] == 0) == (other["undecided"]["packages"] == 0)
    assert other["undecided"]["keys"] <= other["undecided"]["packages"]
    elsewhere = lines["everywhere_else"]
    assert sum(elsewhere["by_category"].values()) == elsewhere["packages"]
    returns = found["returns"]
    assert (
        sum(entry["returns"] for entry in returns["by_facility"]) + returns["unnamed"]
        == returns["packages"]
    )
    year = ints(found["year_to_date"]["mailed"])
    assert all(y >= m for y, m in zip(year, mailed_ints))
    if month.number == 1:
        assert year == mailed_ints
    for block in (found["mailed"], found["year_to_date"]):
        count = block["shipping_sessions"]["count"]
        packages = (
            block["packages"] if "packages" in block else block["mailed"]["packages"]
        )
        assert count <= packages
        assert (count == 0) == (packages == 0)
        check_sessions(block["shipping_sessions"], packages)
    large = found["mailed"]["shipping_sessions"]["large"]
    assert large["count"] <= lines["tdcj"]["boxes"]["packages"] <= large["packages"]
    assert (
        found["not_counted"]["unscanned_recent"]
        <= found["not_counted"]["unscanned"]["labels"]
    )


def seed_random(session: Session, seed: int, count: int = 300) -> dict[str, int]:
    """``count`` random labels from September to December 3; return how
    many were bought in each local month."""
    rng = random.Random(seed)
    add_facilities(session)
    add_unit(session, "ALPHA", street1="Alpha Unit")
    keys = [*FACILITY_ROWS, ROWLESS_KEY, None]
    per_month: dict[str, int] = {}
    start = utc("2026-09-01T00:00")
    for _ in range(count):
        bought = start + datetime.timedelta(minutes=rng.randrange(0, 94 * 24 * 60))
        local = bought.astimezone(shipping_digest.clock.TIMEZONE)
        per_month[local.strftime("%Y-%m")] = (
            per_month.get(local.strftime("%Y-%m"), 0) + 1
        )
        columns: dict[str, Any] = {
            "weight_oz": rng.choice([None, round(rng.uniform(0.1, 400.0), 2)]),
            "cost_cents": rng.choice([None, rng.randrange(100, 9000)]),
            "refund_status": rng.choice([None, None, "submitted", "refunded"]),
            "ever_scanned": rng.random() < 0.7,
        }
        where = rng.random()
        if where < 0.4:
            columns.update(unit_jurisdiction="Texas", unit_name="ALPHA")
        elif where < 0.5:
            columns.update(unit_jurisdiction="Federal", unit_name="GAMMA")
        else:
            columns["facility_key"] = rng.choice(keys)
        events = []
        if rng.random() < 0.2:
            back = bought + datetime.timedelta(days=rng.randrange(1, 40))
            events.append((back.strftime("%Y-%m-%dT%H:%M"), "return_to_sender"))
        add_shipment(
            session,
            bought.strftime("%Y-%m-%dT%H:%M"),
            rng.choice(["individual", "bulk", "other"]),
            events=tuple(events),
            **columns,
        )
    return per_month


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_invariants_hold_on_random_labels(api_db, reader, seed):
    """On 300 random labels, every month's figures add up, every label of
    the month is counted exactly once, and no key leaves the database."""
    with api_db() as session:
        per_month = seed_random(session, seed)
        session.commit()
    for month in (Month(2026, 9), OCTOBER, NOVEMBER, DECEMBER):
        found = digest(reader, month)
        check_invariants(found, month)
        not_counted = found["not_counted"]
        assert found["mailed"]["packages"] + sum(
            not_counted[name]["labels"]
            for name in ("refunded_unscanned", "refunded_scanned", "unscanned")
        ) == per_month.get(str(month), 0)
        text = json.dumps(found)
        assert not any(key in text for key in (*FACILITY_ROWS, ROWLESS_KEY))
        names = {entry["name"] for entry in found["returns"]["by_facility"]}
        assert names <= {"Alpha Unit", "GAMMA", JAIL_NAME} | {
            f"Example {category}" for category in FACILITY_ROWS.values()
        }
    previous = digest(reader, OCTOBER)["mailed"]
    assert ints(digest(reader)["previous_month"]["mailed"]) == ints(previous)


# --- reading only ------------------------------------------------------------------


def dump(api_db: sessionmaker) -> list[str]:
    """Every row of the test database, as SQL."""
    path = api_db.kw["bind"].url.database
    with closing(sqlite3.connect(path)) as connection:
        return list(connection.iterdump())


def test_the_digest_writes_nothing(api_db, reader, capsys):
    """The database is the same before and after a digest."""
    with api_db() as session:
        seed_destinations(session)
        session.commit()
    before = dump(api_db)
    assert shipping_digest.main(["--month", "2026-11"], reader, NOW) == 0
    capsys.readouterr()
    assert dump(api_db) == before


def test_the_digest_engine_refuses_writes(api_db, reader):
    """Its connections are query_only."""
    del api_db
    with reader() as session, pytest.raises(sa.exc.OperationalError):
        session.execute(
            sa.text(
                "INSERT INTO facilities (facility_key, category, first_seen_at) "
                "VALUES ('00000000000000ff', 'undecided', '2026-01-01 00:00:00')"
            )
        )


def test_the_digest_reads_one_snapshot(api_db, reader):
    """A commit made while a digest session reads is not seen by it."""
    with api_db() as session:
        mailed(session, "2026-11-05T18:00")
        session.commit()
    count = sa.select(sa.func.count()).select_from(models.Shipment)
    with reader() as session:
        assert session.scalar(count) == 1
        with api_db() as writer:
            mailed(writer, "2026-11-06T18:00")
            writer.commit()
        assert session.scalar(count) == 1
    with reader() as session:
        assert session.scalar(count) == 2


# --- the command line --------------------------------------------------------------


def test_main_prints_one_json_document(api_db, reader, capsys):
    """Stdout is the digest as one JSON document."""
    with api_db() as session:
        seed_destinations(session)
        session.commit()
    assert shipping_digest.main(["--month", "2026-11"], reader, NOW) == 0
    out = capsys.readouterr().out
    assert out.endswith("}\n")
    found = json.loads(out)
    assert found == digest(reader)
    assert list(found) == [
        "schema",
        "month",
        "timezone",
        "generated_at",
        "month_ended",
        "complete",
        "data_starts",
        "data_ends",
        "mailed",
        "lines",
        "returns",
        "previous_month",
        "year_to_date",
        "not_counted",
        "data_quality",
    ]
    assert (found["schema"], found["month"]) == (2, "2026-11")
    assert (found["timezone"], found["generated_at"]) == (
        "America/Chicago",
        "2026-12-04T18:00:00Z",
    )


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--month"],
        ["--month", "2026-13"],
        ["--month", "2026-1"],
        ["--month", "26-11"],
        ["--month", "2026-11-01"],
        ["--month", "2019-12"],
        ["--month", "2101-01"],
        ["--month", "２０２６-11"],
        ["--month", "2027-01"],
        ["--month", "2026-11", "--extra"],
    ],
)
def test_main_refuses_a_bad_or_future_month(reader, capsys, argv):
    """A bad month, or one not started yet, exits 64 with nothing on stdout."""
    assert shipping_digest.main(argv, reader, NOW) == 64
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "usage:" in captured.err


def test_main_takes_the_current_month(reader, capsys):
    """The month in progress can be asked for (it is not complete)."""
    assert shipping_digest.main(["--month", "2026-12"], reader, NOW) == 0
    assert json.loads(capsys.readouterr().out)["complete"] is False


def test_main_reports_a_database_failure(tmp_path, capsys):
    """A database it can't read exits 1 with one line naming the error's
    class."""
    engine = shipping_digest.read_only_engine(f"sqlite:///{tmp_path / 'empty.db'}")
    try:
        code = shipping_digest.main(["--month", "2026-11"], sessionmaker(engine), NOW)
    finally:
        engine.dispose()
    assert code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "shipping digest failed: OperationalError: SQLITE_ERROR\n"
