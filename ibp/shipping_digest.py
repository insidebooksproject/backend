"""One month's shipping digest: packages, weight and postage, by destination.

Run as ``python -m ibp.shipping_digest --month YYYY-MM`` (on ibp-server
through ``ibp-shipping-digest report``, by the ``/ibp-shipping-digest``
skill). Stdout is one JSON document whose every figure the e-mail needs is
already computed and formatted, so nothing has to be added up or divided
afterwards.

Read-only: works from ``shipments``, ``tracking_events``,
``package_shipments``, ``facilities`` and ``units``, on an engine whose
SQLite connections are ``query_only`` and read in one transaction (one
snapshot, so a sync committing meanwhile is seen entirely or not at all).
Everything is loaded once and every figure computed from that in memory.

The definitions (dates are local, ``clock.TIMEZONE``):

- A label belongs to the month of its local purchase date.
- Mailed: USPS handled it and its postage was not refunded
  (``shipment_links.postage_kept``). Not counted: ``refunded_unscanned`` (a
  refund asked for and never scanned, ``never_mailed``),
  ``refunded_scanned`` (scanned, but its postage refunded all the same) and
  ``unscanned`` (never scanned, no refund asked); ``unscanned_recent`` is
  the part of ``unscanned`` bought less than ``FRESH_BOX`` ago, which may
  still be scanned. A month is ``complete`` once it has ended and has none.
- Weight is each label's ``weight_oz`` rounded to tenths of an ounce, then
  added up; postage is in cents. No weight or postage counts as 0 (and in
  ``data_quality``). Sums are exact integers, so the lines add up to the
  total exactly; display strings are rounded half up at the end
  (``ibp.shipping_amounts``).
- A mailed label's line: its unit's jurisdiction if it has a unit (Texas is
  ``tdcj``, Federal ``federal``); else its facility key's category
  (``facilities.LINE_OF``); a key with no row or an undecided one is
  ``uncategorized.undecided``, a label with no key (stored before keys, or
  with no valid ZIP) ``uncategorized.unkeyed``. TDCJ labels, a registry
  ``tdcj`` key's included, split by ``kind``: ``individual``, ``bulk``
  (``boxes``) and ``other`` (``unsorted``).
- People's packages in the boxes: the distinct requests linked
  (``unit_session``) to the month's mailed TDCJ boxes; a request linked to
  several boxes of its session counts once. Postage per person's package is
  the postage of the boxes with such a link (``linked_boxes`` of them) over
  that count: a box with none (a ``tdcj`` facility key's box, which has no
  unit to link by, or a box no request was linked to) carries nobody
  counted, so its postage would only inflate the figure.
- A shipping session is a local date with at least one mailed label. A
  large one is a session at which a TDCJ box was mailed (a unit session's
  bulk shipping); the others are smaller ones.
- Returns in the month: labels, whenever bought, whose earliest
  ``return_to_sender`` event falls in the month, whether or not a delivery
  came first (a facility that took a package and then refused it). They
  stay in their own month's mailed figures. Each is named by its unit's
  display name (else the unit's name) or its institution's
  ``facility_name``; a private, undecided or unkeyed one is unnamed.
  Institutions are told apart by name, city and state (two keys of one jail
  are one entry), and a name two of them share is followed by its city and
  state.
- The previous month's figures and the year to date (January 1 to the
  month's last day) are the mailed figures, defined the same way.

The output holds no facility key, address line or recipient: names appear
only for units and decided institutions.

Exit status: 0 ok; 1 a database or other failure (one line on stderr, no
values); 64 a bad or future ``--month``.
"""

import argparse
import dataclasses
import datetime
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable
from typing import Any, NamedTuple, Optional

import sqlalchemy as sa
from sqlalchemy import event
from sqlalchemy.orm import Session, selectinload, sessionmaker

from . import clock, models
from .db import build_sync_engine
from .facilities import INSTITUTIONS, LINE_OF, LINES, UNDECIDED
from .facility_registry import Parser, stamp
from .shipment_links import FRESH_BOX, local_date, never_mailed, postage_kept
from .shipment_sync import describe_failure
from .shipping_amounts import TENTHS_PER_POUND, Totals, rounded, signed
from .unit_places import display_name

OK = 0
FAILED = 1
USAGE = 64

SCHEMA = 2
MONTH_PATTERN = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
FIRST_YEAR = 2020
LAST_YEAR = 2100
RETURN_TO_SENDER = "return_to_sender"
UNCATEGORIZED = "uncategorized"
UNKEYED = "unkeyed"
# The line of a label with a unit, by the unit's jurisdiction.
UNIT_LINE = {"Texas": "tdcj", "Federal": "federal"}
# The part of the TDCJ line each label kind goes to.
TDCJ_PART = {"individual": "individual", "bulk": "boxes", "other": "unsorted"}
# The categories the "everywhere else" line is made of, in their order.
ELSEWHERE = tuple(
    category
    for category in models.FACILITY_CATEGORIES
    if LINE_OF.get(category) == "everywhere_else"
)

PROG = "python -m ibp.shipping_digest"


# --- months --------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Month:
    """A calendar month."""

    year: int
    number: int

    @classmethod
    def parse(cls, text: str) -> "Month":
        """``YYYY-MM`` as a month (``MONTH_PATTERN``, from ``FIRST_YEAR`` to
        ``LAST_YEAR``); else ``ValueError``."""
        if not MONTH_PATTERN.fullmatch(text):
            raise ValueError("not a month as YYYY-MM")
        year, number = (int(part) for part in text.split("-"))
        if not FIRST_YEAR <= year <= LAST_YEAR:
            raise ValueError(f"not a year from {FIRST_YEAR} to {LAST_YEAR}")
        return cls(year, number)

    def __str__(self) -> str:
        return f"{self.year:04d}-{self.number:02d}"

    @property
    def first(self) -> datetime.date:
        """The month's first day."""
        return datetime.date(self.year, self.number, 1)

    @property
    def after(self) -> datetime.date:
        """The first day of the next month."""
        if self.number == 12:
            return datetime.date(self.year + 1, 1, 1)
        return datetime.date(self.year, self.number + 1, 1)

    @property
    def last(self) -> datetime.date:
        """The month's last day."""
        return self.after - datetime.timedelta(days=1)

    def previous(self) -> "Month":
        """The month before."""
        if self.number == 1:
            return Month(self.year - 1, 12)
        return Month(self.year, self.number - 1)


def start_of(day: datetime.date) -> datetime.datetime:
    """The UTC time local midnight starts ``day``."""
    return datetime.datetime(
        day.year, day.month, day.day, tzinfo=clock.TIMEZONE
    ).astimezone(datetime.timezone.utc)


def within(
    labels: Iterable[models.Shipment], first: datetime.date, last: datetime.date
) -> list[models.Shipment]:
    """The labels bought from local date ``first`` through ``last``."""
    return [s for s in labels if first <= local_date(s.purchased_at) <= last]


# --- reading -------------------------------------------------------------------


class Stored(NamedTuple):
    """What the digest reads, once."""

    labels: list[models.Shipment]  # bought from the load's first day on
    returned: list[models.Shipment]  # with a return event in the month
    facilities: dict[str, models.Facility]
    units: dict[tuple[str, str], models.Unit]
    data_range: tuple[Optional[datetime.datetime], Optional[datetime.datetime]]


def load(session: Session, month: Month, since: datetime.date) -> Stored:
    """The labels bought from ``since`` to the month's end and those with a
    return event in the month (each with its events), every facility and
    unit, and the oldest and newest purchase time stored."""
    shipment = models.Shipment
    events = selectinload(shipment.events)
    labels = session.scalars(
        sa.select(shipment)
        .where(
            shipment.purchased_at >= start_of(since),
            shipment.purchased_at < start_of(month.after),
        )
        .options(events)
        .order_by(shipment.purchased_at, shipment.id)
    ).all()
    returned = session.scalars(
        sa.select(shipment)
        .where(
            shipment.events.any(
                sa.and_(
                    models.TrackingEvent.status == RETURN_TO_SENDER,
                    models.TrackingEvent.occurred_at >= start_of(month.first),
                    models.TrackingEvent.occurred_at < start_of(month.after),
                )
            )
        )
        .options(events)
        .order_by(shipment.id)
    ).all()
    oldest, newest = session.execute(
        sa.select(
            sa.func.min(shipment.purchased_at), sa.func.max(shipment.purchased_at)
        )
    ).one()
    return Stored(
        labels=list(labels),
        returned=[s for s in returned if returned_in(s, month)],
        facilities={
            f.facility_key: f for f in session.scalars(sa.select(models.Facility))
        },
        units={
            (u.jurisdiction, u.name): u for u in session.scalars(sa.select(models.Unit))
        },
        data_range=(oldest, newest),
    )


def returned_in(shipment: models.Shipment, month: Month) -> bool:
    """Whether the label's earliest ``return_to_sender`` event falls in
    ``month`` (local date)."""
    times = [e.occurred_at for e in shipment.events if e.status == RETURN_TO_SENDER]
    return bool(times) and month.first <= local_date(min(times)) <= month.last


class People(NamedTuple):
    """The requests linked to some boxes, and the boxes linked to any."""

    packages: int
    boxes: frozenset[int]


def people_packages(session: Session, box_ids: Iterable[int]) -> People:
    """How many distinct requests are linked (``unit_session``) to the
    boxes ``box_ids``, and which of those boxes have such a link."""
    ids = sorted(set(box_ids))
    if not ids:
        return People(0, frozenset())
    link = models.PackageShipment
    rows = session.execute(
        sa.select(
            link.inmate_jurisdiction,
            link.inmate_id,
            link.request_index,
            link.shipment_id,
        ).where(link.basis == "unit_session", link.shipment_id.in_(ids))
    ).all()
    return People(
        packages=len({tuple(row[:3]) for row in rows}),
        boxes=frozenset(row[3] for row in rows),
    )


# --- routing -------------------------------------------------------------------


def destination(
    shipment: models.Shipment, facilities: dict[str, models.Facility]
) -> tuple[str, str]:
    """A mailed label's line and part: ``("tdcj", "boxes")``,
    ``("everywhere_else", "private")``, ``("uncategorized", "unkeyed")``;
    the part is ``""`` for a line with no parts."""
    if shipment.unit_jurisdiction is not None:
        line = UNIT_LINE[shipment.unit_jurisdiction]
    elif shipment.facility_key is None:
        return UNCATEGORIZED, UNKEYED
    else:
        facility = facilities.get(shipment.facility_key)
        if facility is None or facility.category == UNDECIDED:
            return UNCATEGORIZED, UNDECIDED
        if LINE_OF[facility.category] == "everywhere_else":
            return "everywhere_else", facility.category
        line = LINE_OF[facility.category]
    return line, TDCJ_PART[shipment.kind] if line == "tdcj" else ""


class Place(NamedTuple):
    """Where a returned label went: its line, its name and, for an
    institution, its city and state (told apart by all four)."""

    line: str
    name: str
    city: Optional[str] = None
    state: Optional[str] = None

    def town(self) -> str:
        """``City, ST`` (what is known of it), or ``""``."""
        city = self.city.title() if self.city else None
        return ", ".join(part for part in (city, self.state) if part)


def return_place(shipment: models.Shipment, stored: Stored) -> Optional[Place]:
    """Where a returned label went: its unit's display name (else its
    name), or its institution's name and town; None if it has neither."""
    if shipment.unit_jurisdiction is not None and shipment.unit_name is not None:
        unit = stored.units.get((shipment.unit_jurisdiction, shipment.unit_name))
        name = (unit and display_name(unit)) or shipment.unit_name
        return Place(UNIT_LINE[shipment.unit_jurisdiction], name)
    facility = stored.facilities.get(shipment.facility_key or "")
    if (
        facility is not None
        and facility.category in INSTITUTIONS
        and facility.facility_name
    ):
        return Place(
            LINE_OF[facility.category],
            facility.facility_name,
            facility.city,
            facility.state,
        )
    return None


# --- the figures ---------------------------------------------------------------


def per_session(totals: Totals, count: int) -> dict[str, Any]:
    """``count`` sessions of ``totals``: how many, their packages, and the
    packages, pounds and postage each."""
    return {
        "count": count,
        "packages": totals.packages,
        "avg_packages": rounded(totals.packages, count, 1),
        "avg_lb": rounded(totals.weight_tenths_oz, TENTHS_PER_POUND * count, 1),
        "avg_postage": rounded(totals.postage_cents, 100 * count, 2),
    }


@dataclasses.dataclass
class Tally:
    """Mailed labels: their totals, by the date they were bought, and the
    dates a TDCJ box was bought (the large sessions)."""

    totals: Totals = dataclasses.field(default_factory=Totals)
    days: dict[datetime.date, Totals] = dataclasses.field(default_factory=dict)
    box_days: set[datetime.date] = dataclasses.field(default_factory=set)

    def add(self, shipment: models.Shipment, box: bool) -> None:
        """Count one mailed label (``box``: a TDCJ box)."""
        self.totals.add(shipment.weight_oz, shipment.cost_cents)
        day = local_date(shipment.purchased_at)
        self.days.setdefault(day, Totals()).add(shipment.weight_oz, shipment.cost_cents)
        if box:
            self.box_days.add(day)

    def sessions(self) -> dict[str, Any]:
        """The shipping sessions, all of them, the large ones and the
        smaller ones: how many, and packages, pounds and postage each."""
        large = Totals()
        smaller = Totals()
        for day, totals in self.days.items():
            if day in self.box_days:
                large += totals
            else:
                smaller += totals
        return {
            **per_session(self.totals, len(self.days)),
            "large": per_session(large, len(self.box_days)),
            "smaller": per_session(smaller, len(self.days) - len(self.box_days)),
        }


def is_box(shipment: models.Shipment, facilities: dict[str, models.Facility]) -> bool:
    """Whether a mailed label is a TDCJ box (``destination``'s part)."""
    return destination(shipment, facilities) == ("tdcj", "boxes")


def mailed_tally(
    labels: Iterable[models.Shipment], facilities: dict[str, models.Facility]
) -> Tally:
    """The tally of the mailed ones of ``labels``."""
    tally = Tally()
    for shipment in labels:
        if postage_kept(shipment):
            tally.add(shipment, is_box(shipment, facilities))
    return tally


@dataclasses.dataclass
class MonthFigures:
    """The month's labels, counted."""

    mailed: Tally = dataclasses.field(default_factory=Tally)
    # (line, part) -> totals of the mailed labels (see ``destination``)
    parts: dict[tuple[str, str], Totals] = dataclasses.field(default_factory=dict)
    undecided_keys: set[str] = dataclasses.field(default_factory=set)
    # the mailed TDCJ boxes' ids and postage (None if unknown)
    boxes: dict[int, Optional[int]] = dataclasses.field(default_factory=dict)
    # refunded_unscanned, refunded_scanned, unscanned, unscanned_recent
    not_counted: dict[str, Totals] = dataclasses.field(default_factory=dict)
    quality: Counter[str] = dataclasses.field(default_factory=Counter)

    def part(self, line: str, name: str = "") -> Totals:
        """One part's totals (empty if none)."""
        return self.parts.get((line, name), Totals())

    def line(self, line: str) -> Totals:
        """A line's totals: the sum of its parts."""
        return sum(
            (totals for (of, _), totals in self.parts.items() if of == line),
            Totals(),
        )


def count_unmailed(
    figures: MonthFigures, shipment: models.Shipment, now: datetime.datetime
) -> None:
    """Count a label that was not mailed where it belongs."""
    if never_mailed(shipment):
        names = ["refunded_unscanned"]
    elif shipment.refund_status == "refunded":
        names = ["refunded_scanned"]
    else:
        names = ["unscanned"]
        if now - shipment.purchased_at < FRESH_BOX:
            names.append("unscanned_recent")
    for name in names:
        figures.not_counted.setdefault(name, Totals()).add(None, shipment.cost_cents)


def month_figures(
    labels: Iterable[models.Shipment],
    facilities: dict[str, models.Facility],
    now: datetime.datetime,
) -> MonthFigures:
    """Count the month's labels: mailed ones by line and part, the rest by
    why they don't count."""
    figures = MonthFigures()
    for shipment in labels:
        if not postage_kept(shipment):
            count_unmailed(figures, shipment, now)
            continue
        line, part = destination(shipment, facilities)
        figures.mailed.add(shipment, (line, part) == ("tdcj", "boxes"))
        figures.quality["labels_without_weight"] += int(shipment.weight_oz is None)
        figures.quality["labels_without_postage"] += int(shipment.cost_cents is None)
        figures.parts.setdefault((line, part), Totals()).add(
            shipment.weight_oz, shipment.cost_cents
        )
        if (line, part) == (UNCATEGORIZED, UNDECIDED):
            figures.undecided_keys.add(shipment.facility_key or "")
        if (line, part) == ("tdcj", "boxes"):
            figures.boxes[shipment.id] = shipment.cost_cents
    return figures


# --- the document --------------------------------------------------------------


def lines_json(figures: MonthFigures, people: People) -> dict[str, Any]:
    """The ``lines`` block: every destination line and its parts."""
    linked_postage = sum(figures.boxes[box] or 0 for box in people.boxes)
    lines: dict[str, Any] = {
        "tdcj": {
            **figures.line("tdcj").amount(),
            "individual": figures.part("tdcj", "individual").amount(),
            "boxes": {
                **figures.part("tdcj", "boxes").amount(),
                "people_packages": people.packages,
                "linked_boxes": len(people.boxes),
                "postage_per_person_package": rounded(
                    linked_postage, 100 * people.packages, 2
                ),
            },
            "unsorted": figures.part("tdcj", "unsorted").amount(),
        }
    }
    for line in LINES[1:]:
        lines[line] = figures.line(line).amount()
    lines["everywhere_else"]["by_category"] = {
        category: figures.part("everywhere_else", category).packages
        for category in ELSEWHERE
    }
    lines[UNCATEGORIZED] = {
        **figures.line(UNCATEGORIZED).amount(),
        UNDECIDED: {
            **figures.part(UNCATEGORIZED, UNDECIDED).amount(),
            "keys": len(figures.undecided_keys),
        },
        UNKEYED: figures.part(UNCATEGORIZED, UNKEYED).amount(),
    }
    return lines


def returns_json(stored: Stored) -> dict[str, Any]:
    """The ``returns`` block: the month's returns, by facility."""
    totals = Totals()
    named: Counter[Place] = Counter()
    unnamed = 0
    for shipment in stored.returned:
        totals.add(shipment.weight_oz, shipment.cost_cents)
        place = return_place(shipment, stored)
        if place is None:
            unnamed += 1
        else:
            named[place] += 1
    # A name two places of one line share is followed by each one's town.
    shared = Counter((place.line, place.name) for place in named)

    def shown(place: Place) -> str:
        town = place.town()
        if shared[place.line, place.name] > 1 and town:
            return f"{place.name} ({town})"
        return place.name

    ranked = sorted(
        ((shown(place), place.line, count) for place, count in named.items()),
        key=lambda item: (-item[2], item[0], item[1]),
    )
    return {
        **totals.amount(),
        "by_facility": [
            {"name": name, "line": line, "returns": count}
            for name, line, count in ranked
        ],
        "unnamed": unnamed,
    }


def change_json(now: Totals, before: Totals) -> dict[str, str]:
    """The change from ``before`` to ``now``, signed."""
    return {
        "packages": signed(now.packages - before.packages, 1, 0),
        "weight_lb": signed(
            now.weight_tenths_oz - before.weight_tenths_oz, TENTHS_PER_POUND, 1
        ),
        "postage": signed(now.postage_cents - before.postage_cents, 100, 2),
    }


def not_counted_json(figures: MonthFigures) -> dict[str, Any]:
    """The ``not_counted`` block."""
    found = figures.not_counted

    def labels(name: str) -> dict[str, int]:
        totals = found.get(name, Totals())
        return {"labels": totals.packages, "postage_cents": totals.postage_cents}

    return {
        "refunded_unscanned": labels("refunded_unscanned"),
        "refunded_scanned": labels("refunded_scanned"),
        "unscanned": labels("unscanned"),
        "unscanned_recent": found.get("unscanned_recent", Totals()).packages,
    }


def local_day(moment: Optional[datetime.datetime]) -> Optional[str]:
    """A time's local date as ``YYYY-MM-DD``, or None."""
    return None if moment is None else local_date(moment).isoformat()


def build_digest(
    session: Session, month: Month, now: datetime.datetime
) -> dict[str, Any]:
    """The month's digest as a JSON-ready dict (see the module docstring and
    the README's Shipping digest section). Reads only."""
    year_start = datetime.date(month.year, 1, 1)
    previous = month.previous()
    stored = load(session, month, min(year_start, previous.first))
    figures = month_figures(
        within(stored.labels, month.first, month.last), stored.facilities, now
    )
    people = people_packages(session, figures.boxes)
    before = mailed_tally(
        within(stored.labels, previous.first, previous.last), stored.facilities
    )
    year = mailed_tally(
        within(stored.labels, year_start, month.last), stored.facilities
    )
    month_ended = clock.today(now) > month.last
    return {
        "schema": SCHEMA,
        "month": str(month),
        "timezone": clock.TIMEZONE.key,
        "generated_at": stamp(now),
        "month_ended": month_ended,
        "complete": month_ended
        and figures.not_counted.get("unscanned_recent", Totals()).packages == 0,
        "data_starts": local_day(stored.data_range[0]),
        "data_ends": local_day(stored.data_range[1]),
        "mailed": {
            **figures.mailed.totals.amount(),
            "shipping_sessions": figures.mailed.sessions(),
        },
        "lines": lines_json(figures, people),
        "returns": returns_json(stored),
        "previous_month": {
            "month": str(previous),
            "mailed": before.totals.amount(),
            "change": change_json(figures.mailed.totals, before.totals),
        },
        "year_to_date": {
            "from": year_start.isoformat(),
            "through": month.last.isoformat(),
            "mailed": year.totals.amount(),
            "shipping_sessions": year.sessions(),
        },
        "not_counted": not_counted_json(figures),
        "data_quality": {
            "labels_without_weight": figures.quality["labels_without_weight"],
            "labels_without_postage": figures.quality["labels_without_postage"],
        },
    }


# --- the database --------------------------------------------------------------


def _read_only(dbapi_connection, _connection_record) -> None:
    """Make a new SQLite connection refuse writes, and leave transactions
    to the ``begin`` listener (the driver would start none for a SELECT)."""
    dbapi_connection.isolation_level = None
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA query_only = ON")
    finally:
        cursor.close()


def _begin(connection: sa.Connection) -> None:
    """Start a real transaction, so every read until the end sees one
    snapshot of the database."""
    connection.exec_driver_sql("BEGIN")


def read_only_engine(url: str) -> sa.Engine:
    """A synchronous engine on ``url`` that only reads: on SQLite each
    connection is ``query_only`` and each session's reads are one
    transaction."""
    engine = build_sync_engine(url, hide_parameters=True)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", _read_only)
        event.listen(engine, "begin", _begin)
    return engine


def build_sessions() -> sessionmaker:
    """Read-only sessions on the configured database."""
    # pylint: disable=import-outside-toplevel
    from .db_bootstrap import get_sync_database_url

    return sessionmaker(bind=read_only_engine(get_sync_database_url()))


# --- the command line ----------------------------------------------------------


def parse_args(argv: Optional[list[str]], today: datetime.date) -> Month:
    """The month asked for; exits 64 if it is bad or after ``today``'s."""
    parser = Parser(
        prog=PROG,
        description="Print one month's shipping digest as JSON (reads only).",
    )

    def month_arg(value: str) -> Month:
        try:
            return Month.parse(value)
        except ValueError as error:
            raise argparse.ArgumentTypeError(str(error)) from error

    parser.add_argument("--month", required=True, type=month_arg, metavar="YYYY-MM")
    month: Month = parser.parse_args(argv).month
    if month.first > today:
        parser.error(f"{month} has not started yet")
    return month


def main(
    argv: Optional[list[str]] = None,
    sessions: Optional[sessionmaker] = None,
    now: Optional[datetime.datetime] = None,
) -> int:
    """Print the digest; return its exit status (see the module docstring).
    ``sessions`` and ``now`` are for tests."""
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    try:
        month = parse_args(argv, clock.today(now))
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else USAGE
    try:
        if sessions is None:
            sessions = build_sessions()
        with sessions() as session:
            digest = build_digest(session, month, now)
    except Exception as error:  # pylint: disable=broad-exception-caught
        print(f"shipping digest failed: {describe_failure(error)}", file=sys.stderr)
        return FAILED
    sys.stdout.write(json.dumps(digest, indent=2) + "\n")
    return OK


if __name__ == "__main__":
    # The digest logs nothing itself; a library's warning reaches stderr
    # through logging's last-resort handler, never stdout.
    sys.exit(main())
