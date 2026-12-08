"""The facility registry: list, decide and correct what kind of place each
facility key is.

Run as ``python -m ibp.facility_registry <command>`` (on ibp-server through
``ibp-shipping-digest``, by the ``/ibp-shipping-digest`` skill):

- ``undecided [--limit N] [--no-address] [--key-file F]``: the undecided
  keys with stored labels, most mailed postage first, each with the address
  of its newest label as EasyPost has it now (GET only, never the name
  line), unless ``--no-address``;
- ``decide KEY CATEGORY --by BY [--name NAME] [--note NOTE] [--key-file F]``:
  decide an undecided key;
- ``decide-batch --by BY [--key-file F]``: decide many undecided keys in
  one run, from a JSON list on stdin (``read_batch``), each as ``decide``
  would;
- ``change KEY CATEGORY --by BY [--name NAME] [--note NOTE] [--key-file F]``:
  correct a decided one (``undecided`` puts it back);
- ``show KEY`` and ``list [--category C]``: what is decided.

Stdout is one JSON document. Every argument is checked against the fixed
patterns of ``ibp.facilities`` before the database or EasyPost is touched;
a bad one exits 64. An address read from EasyPost is shown, and stored only
when a decision makes the key an institution (``facilities.INSTITUTIONS``):
then the facility's name (as the decision gives it) and plain address
(``facilities.facility_address``) are kept. A ``private`` key keeps no name,
no address and no note: ``--name`` and ``--note`` are for an institution
only, since free text about a home could hold its address.

Exit status: 0 ok; 1 an EasyPost, database or other failure; 2 no usable
EasyPost key (only when one is needed); 3 refused (an unknown key, a key
not in the state the command needs, or a decision made meanwhile); 64 bad
arguments. Errors are one line on stderr, with no address or value.

``decide-batch`` checks its whole stdin first: if it isn't a list of 1 to
``LIMIT_MAX`` valid decisions with no key twice, it exits 64 with nothing
written. Else it decides each key in turn, independently (one refused or
failed doesn't stop the rest), and prints its document whatever their
outcomes: 0 if every key was decided, 3 if any was refused and none failed,
1 if any failed. A missing EasyPost key (2) stops it before any decision.
"""

import argparse
import datetime
import json
import logging
import re
import sys
import urllib.parse
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any, BinaryIO, NoReturn, Optional

import sqlalchemy as sa
from sqlalchemy.orm import Session, selectinload, sessionmaker

from . import models
from .easypost_client import ApiError, EasyPost
from .facilities import (
    BY_PATTERN,
    DECISIONS,
    INSTITUTIONS,
    KEY_PATTERN,
    NAME_PATTERN,
    NOTE_PATTERN,
    UNDECIDED,
    FacilityAddress,
    facility_address,
    facility_key,
)
from .label_reading import SHIPMENT_ID, Malformed, as_text, mapping
from .shipment_links import local_date, postage_kept
from .shipment_sync import MissingKey, build_sessions, describe_failure, read_key
from .shipping_amounts import Totals

OK = 0
FAILED = 1
NO_KEY = 2
REFUSED = 3
USAGE = 64

LIMIT_MAX = 500
DEFAULT_LIMIT = 100
# The largest stdin ``decide-batch`` reads, and the fields of one decision.
MAX_BATCH_INPUT = 1 << 20
BATCH_FIELDS = frozenset({"key", "category", "name", "note"})
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# The address fields shown for an undecided key; the name line is never read.
ADDRESS_FIELDS = ("company", "street1", "street2", "city", "state", "zip")
# Control characters (C0, DEL, C1) and invisible formatting (zero-width,
# bidirectional) are made a space in an address shown.
_UNPRINTABLE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]+"
)

PROG = "python -m ibp.facility_registry"


class Refused(RuntimeError):
    """The registry refused: its message is fixed text (exit 3)."""


class BadAnswer(RuntimeError):
    """EasyPost's answer can't be used for this key: fixed text (exit 1)."""


class BadBatch(ValueError):
    """``decide-batch``'s stdin is not a valid batch: fixed text and a
    decision's number, never a value (exit 64)."""


# --- the command line ----------------------------------------------------------


class Parser(argparse.ArgumentParser):
    """An argument parser that exits 64 on bad arguments."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(USAGE, f"{self.prog}: error: {message}\n")


def matching(pattern: re.Pattern, what: str) -> Callable[[str], str]:
    """An argparse type: the value, if it fullmatches ``pattern``."""

    def check(value: str) -> str:
        if not pattern.fullmatch(value):
            raise argparse.ArgumentTypeError(f"not {what}")
        return value

    return check


def limit(value: str) -> int:
    """An argparse type: a whole number from 1 to ``LIMIT_MAX``."""
    if not re.fullmatch(r"[0-9]{1,3}", value) or not 1 <= int(value) <= LIMIT_MAX:
        raise argparse.ArgumentTypeError(f"not a number from 1 to {LIMIT_MAX}")
    return int(value)


def key_arg(value: str) -> str:
    """An argparse type: a facility key (``KEY_PATTERN``)."""
    return matching(KEY_PATTERN, "a facility key (16 hex digits)")(value)


def add_decision(parser: argparse.ArgumentParser, categories: Iterable[str]) -> None:
    """The arguments ``decide`` and ``change`` share."""
    parser.add_argument("key", type=key_arg, metavar="KEY")
    parser.add_argument("category", choices=tuple(categories), metavar="CATEGORY")
    parser.add_argument(
        "--by", required=True, type=matching(BY_PATTERN, "a decider's name")
    )
    parser.add_argument(
        "--name", type=matching(NAME_PATTERN, "a facility name of plain characters")
    )
    parser.add_argument("--note", type=matching(NOTE_PATTERN, "a plain note"))
    parser.add_argument("--key-file", help="the EasyPost production key's file")


def decision_problem(
    category: str, name: Optional[str], note: Optional[str]
) -> Optional[str]:
    """What is wrong with a decision's name and note for its category, if
    anything: an institution needs a name, and only an institution takes a
    name or a note."""
    if category in INSTITUTIONS and name is None:
        return f"--name is required for {category}"
    if category not in INSTITUTIONS and name is not None:
        return f"--name is only for an institution, not {category}"
    if category not in INSTITUTIONS and note is not None:
        return f"--note is only for an institution, not {category}"
    return None


def build_parser() -> Parser:
    """The command line's parser."""
    parser = Parser(
        prog=PROG,
        description="List, decide and correct what kind of place each "
        "facility key is (EasyPost GET only).",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("undecided", help="undecided keys to decide")
    listing.add_argument("--limit", type=limit, default=DEFAULT_LIMIT)
    listing.add_argument(
        "--no-address", action="store_true", help="no EasyPost requests"
    )
    listing.add_argument("--key-file", help="the EasyPost production key's file")
    add_decision(
        commands.add_parser("decide", help="decide an undecided key"), DECISIONS
    )
    batch = commands.add_parser(
        "decide-batch", help="decide undecided keys (a JSON list on stdin)"
    )
    batch.add_argument(
        "--by", required=True, type=matching(BY_PATTERN, "a decider's name")
    )
    batch.add_argument("--key-file", help="the EasyPost production key's file")
    add_decision(
        commands.add_parser("change", help="correct a decided key"),
        models.FACILITY_CATEGORIES,
    )
    one = commands.add_parser("show", help="one key's row")
    one.add_argument("key", type=key_arg, metavar="KEY")
    decided = commands.add_parser("list", help="every decided key")
    decided.add_argument("--category", choices=DECISIONS)
    return parser


def parse_args(argv: Optional[list[str]]) -> argparse.Namespace:
    """Parse and check the command line (exit 64 if it is bad)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in ("decide", "change"):
        problem = decision_problem(args.category, args.name, args.note)
        if problem is not None:
            parser.error(problem)
    return args


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object's fields, refusing one given twice."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise BadBatch("a field given twice in one object")
    return fields


def batch_entry(entry: Any, by: str, number: int) -> argparse.Namespace:
    """One decision of a batch, checked as ``decide``'s arguments are, as
    ``decide``'s parsed arguments; else ``BadBatch``."""
    where = f"decision {number}"
    if not isinstance(entry, dict) or not set(entry) <= BATCH_FIELDS:
        raise BadBatch(f"{where}: not an object of key, category, name and note")
    key, category = entry.get("key"), entry.get("category")
    name, note = entry.get("name"), entry.get("note")
    if not isinstance(key, str) or not KEY_PATTERN.fullmatch(key):
        raise BadBatch(f"{where}: not a facility key (16 hex digits)")
    if not isinstance(category, str) or category not in DECISIONS:
        raise BadBatch(f"{where}: not a category decide takes")
    if name is not None and not (
        isinstance(name, str) and NAME_PATTERN.fullmatch(name)
    ):
        raise BadBatch(f"{where}: not a facility name of plain characters")
    if note is not None and not (
        isinstance(note, str) and NOTE_PATTERN.fullmatch(note)
    ):
        raise BadBatch(f"{where}: not a plain note")
    problem = decision_problem(category, name, note)
    if problem is not None:
        raise BadBatch(f"{where}: {problem.replace('--', '')}")
    return argparse.Namespace(
        command="decide", key=key, category=category, by=by, name=name, note=note
    )


def read_batch(data: bytes, by: str) -> list[argparse.Namespace]:
    """``decide-batch``'s stdin, a JSON list of 1 to ``LIMIT_MAX`` decisions
    (``{"key": KEY, "category": CATEGORY, "name": NAME, "note": NOTE}``,
    name and note left out or null when there is none), each checked as
    ``decide``'s arguments are and no key twice; else ``BadBatch``."""
    if len(data) > MAX_BATCH_INPUT:
        raise BadBatch(f"stdin is over {MAX_BATCH_INPUT} bytes")
    try:
        entries = json.loads(data.decode("utf-8"), object_pairs_hook=unique_fields)
    except BadBatch:
        raise
    except (ValueError, RecursionError) as error:
        raise BadBatch("stdin is not JSON") from error
    if not isinstance(entries, list) or not 1 <= len(entries) <= LIMIT_MAX:
        raise BadBatch(f"stdin is not a list of 1 to {LIMIT_MAX} decisions")
    decisions = [batch_entry(entry, by, n) for n, entry in enumerate(entries, 1)]
    seen: set[str] = set()
    for number, entry in enumerate(decisions, 1):
        if entry.key in seen:
            raise BadBatch(f"decision {number}: a key given twice")
        seen.add(entry.key)
    return decisions


def read_decisions(args: argparse.Namespace, stream: BinaryIO) -> None:
    """Read ``decide-batch``'s decisions from ``stream`` into ``args``;
    exit 64 (``SystemExit``) if they are bad."""
    try:
        args.decisions = read_batch(stream.read(MAX_BATCH_INPUT + 1), args.by)
    except BadBatch as error:
        print(f"facility registry: decide-batch: {error}", file=sys.stderr)
        raise SystemExit(USAGE) from error


def needs_key(args: argparse.Namespace) -> bool:
    """Whether the command reads addresses from EasyPost."""
    if args.command == "undecided":
        return not args.no_address
    if args.command == "decide-batch":
        return any(entry.category in INSTITUTIONS for entry in args.decisions)
    return args.command in ("decide", "change") and args.category in INSTITUTIONS


# --- reading ---------------------------------------------------------------------


def stamp(moment: Optional[datetime.datetime]) -> Optional[str]:
    """A UTC time as ``2026-12-05T13:30:12Z``."""
    if moment is None:
        return None
    return moment.astimezone(datetime.timezone.utc).strftime(TIMESTAMP_FORMAT)


def labels_by_key(
    session: Session, keys: Optional[Iterable[str]] = None
) -> dict[str, list[models.Shipment]]:
    """The stored labels of each key (of every key if ``keys`` is None),
    with their events, newest first."""
    query = (
        sa.select(models.Shipment)
        .where(models.Shipment.facility_key.is_not(None))
        .options(selectinload(models.Shipment.events))
        .order_by(models.Shipment.purchased_at.desc(), models.Shipment.id.desc())
    )
    if keys is not None:
        query = query.where(models.Shipment.facility_key.in_(sorted(set(keys))))
    found: dict[str, list[models.Shipment]] = defaultdict(list)
    for shipment in session.scalars(query):
        found[shipment.facility_key or ""].append(shipment)
    return found


def label_counts(session: Session) -> dict[str, int]:
    """How many stored labels each key has."""
    query = (
        sa.select(
            models.Shipment.facility_key,
            sa.func.count(),  # pylint: disable=not-callable
        )
        .where(models.Shipment.facility_key.is_not(None))
        .group_by(models.Shipment.facility_key)
    )
    return {key: count for key, count in session.execute(query).tuples() if key}


def representative(labels: list[models.Shipment]) -> Optional[str]:
    """The EasyPost id of the newest of ``labels`` (newest first) whose id is
    of EasyPost's shape: the label a key's address is read from."""
    for shipment in labels:
        if SHIPMENT_ID.fullmatch(shipment.easypost_id or ""):
            return shipment.easypost_id
    return None


def mailed(labels: Iterable[models.Shipment]) -> Totals:
    """Packages, weight and postage of the labels mailed, as the digest
    counts them (``postage_kept``)."""
    totals = Totals()
    for shipment in labels:
        if postage_kept(shipment):
            totals.add(shipment.weight_oz, shipment.cost_cents)
    return totals


def sanitized(value: Optional[str]) -> Optional[str]:
    """An address line fit to show: no control or invisible characters, at
    most 100 characters, None if nothing is left."""
    if value is None:
        return None
    return _UNPRINTABLE.sub(" ", value).strip()[:100] or None


def read_address(
    client: EasyPost, easypost_id: str, key: str
) -> tuple[dict[str, Optional[str]], FacilityAddress]:
    """Read a label's address from EasyPost (GET), never its name line:
    the lines to show and the facility's address to store.

    The answer must be the label asked for, of EasyPost's shape, and its
    address must still give ``key``; else ``BadAnswer``.
    """
    data = client.get(f"shipments/{urllib.parse.quote(easypost_id, safe='')}")
    if data.get("id") != easypost_id:
        raise BadAnswer("answer is another shipment")
    try:
        to_address = mapping(data.get("to_address"), "to_address")
        lines = {
            field: as_text(to_address.get(field), field) for field in ADDRESS_FIELDS
        }
    except Malformed as error:
        raise BadAnswer("answer not of EasyPost's shape") from error
    found = facility_address(lines)
    if facility_key(lines) != key or found is None:
        raise BadAnswer("label's address no longer gives this key")
    return {field: sanitized(value) for field, value in lines.items()}, found


def row_json(facility: models.Facility, labels: int) -> dict[str, Any]:
    """A facilities row as the commands print it."""
    return {
        "key": facility.facility_key,
        "category": facility.category,
        "suggested_category": facility.suggested_category,
        "facility_name": facility.facility_name,
        "address_line": facility.address_line,
        "city": facility.city,
        "state": facility.state,
        "zip5": facility.zip5,
        "decided_by": facility.decided_by,
        "decided_at": stamp(facility.decided_at),
        "note": facility.note,
        "first_seen_at": stamp(facility.first_seen_at),
        "labels": labels,
    }


def get_row(session: Session, key: str) -> models.Facility:
    """The key's row; an unknown key is refused."""
    row = session.get(models.Facility, key)
    if row is None:
        raise Refused("unknown facility key")
    return row


# --- the commands ----------------------------------------------------------------


def undecided(
    args: argparse.Namespace, sessions: sessionmaker, client: Optional[EasyPost]
) -> dict[str, Any]:
    """The undecided keys with stored labels, most mailed postage first."""
    entries: list[dict[str, Any]] = []
    orphaned = 0
    with sessions() as session:
        rows = session.scalars(
            sa.select(models.Facility).where(models.Facility.category == UNDECIDED)
        ).all()
        labels = labels_by_key(session, [row.facility_key for row in rows])
        for row in rows:
            found = labels.get(row.facility_key, [])
            if not found:
                orphaned += 1
                continue
            dates = [local_date(shipment.purchased_at) for shipment in found]
            entries.append(
                {
                    "key": row.facility_key,
                    "suggested_category": row.suggested_category,
                    "first_seen_at": stamp(row.first_seen_at),
                    "labels": len(found),
                    "first_purchased": min(dates).isoformat(),
                    "last_purchased": max(dates).isoformat(),
                    "mailed": mailed(found).lite(),
                    "representative": representative(found),
                    "address": None,
                    "address_error": None,
                }
            )
    entries.sort(key=lambda e: (-e["mailed"]["postage_cents"], -e["labels"], e["key"]))
    shown = entries[: args.limit]
    errors = 0
    for entry in shown:
        if client is None:
            continue
        if entry["representative"] is None:
            entry["address_error"] = "no stored label with an EasyPost id"
            errors += 1
            continue
        try:
            entry["address"], _ = read_address(
                client, entry["representative"], entry["key"]
            )
        except (ApiError, BadAnswer) as error:
            entry["address_error"] = str(error)
            errors += 1
    return {
        "total_undecided": len(entries),
        "shown": len(shown),
        "orphaned_undecided": orphaned,
        "address_errors": errors,
        "undecided": shown,
    }


def institution_address(
    sessions: sessionmaker, client: Optional[EasyPost], key: str
) -> FacilityAddress:
    """Read the key's facility address from its newest label (outside any
    transaction)."""
    with sessions() as session:
        easypost_id = representative(labels_by_key(session, [key]).get(key, []))
    if easypost_id is None:
        raise Refused("no stored label with this key to read its address from")
    if client is None:
        raise MissingKey("no EasyPost key")
    _, found = read_address(client, easypost_id, key)
    return found


def decision(
    args: argparse.Namespace,
    found: Optional[FacilityAddress],
    now: datetime.datetime,
) -> dict[str, Any]:
    """The columns a decision writes: an institution gets its name, address
    and note, anything else none; ``undecided`` clears the decision too."""
    institution = args.category in INSTITUTIONS and found is not None
    decided = args.category != UNDECIDED
    return {
        "category": args.category,
        "facility_name": args.name if institution else None,
        "address_line": found.address_line if institution and found else None,
        "city": found.city if institution and found else None,
        "state": found.state if institution and found else None,
        "zip5": found.zip5 if institution and found else None,
        "decided_by": args.by if decided else None,
        "decided_at": now if decided else None,
        "note": args.note if institution else None,
    }


def write_if(
    session: Session, key: str, unchanged: list[Any], values: dict[str, Any]
) -> models.Facility:
    """Write ``values`` into the key's row only if it still matches
    ``unchanged`` (in the same statement, so a decision another process
    committed meanwhile is never overwritten); else refuse. Return the row
    as written."""
    written = session.execute(
        sa.update(models.Facility)
        .where(models.Facility.facility_key == key, *unchanged)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if written.rowcount != 1:  # type: ignore[attr-defined]
        raise Refused("decided meanwhile; nothing written")
    return get_row(session, key)


def decide(
    args: argparse.Namespace,
    sessions: sessionmaker,
    client: Optional[EasyPost],
    now: datetime.datetime,
) -> dict[str, Any]:
    """Decide an undecided key."""
    with sessions() as session:
        if get_row(session, args.key).category != UNDECIDED:
            raise Refused("already decided; use change")
    found = None
    if args.category in INSTITUTIONS:
        found = institution_address(sessions, client, args.key)
    with sessions() as session, session.begin():
        row = write_if(
            session,
            args.key,
            [models.Facility.category == UNDECIDED],
            decision(args, found, now),
        )
        return {"decided": row_json(row, label_counts(session).get(args.key, 0))}


def decide_batch(
    args: argparse.Namespace,
    sessions: sessionmaker,
    client: Optional[EasyPost],
    now: datetime.datetime,
) -> dict[str, Any]:
    """Decide each of the batch's keys in turn, as ``decide`` does, each on
    its own: a key refused or failed is reported and the rest go on."""
    results: list[dict[str, Any]] = []
    for entry in args.decisions:
        result: dict[str, Any] = {"key": entry.key}
        try:
            result.update(outcome="decided", **decide(entry, sessions, client, now))
        except Refused as error:
            result.update(outcome="refused", error=str(error))
        except (BadAnswer, MissingKey) as error:
            result.update(outcome="failed", error=str(error))
        except Exception as error:  # pylint: disable=broad-exception-caught
            result.update(outcome="failed", error=describe_failure(error))
        results.append(result)
    counts = {
        outcome: sum(result["outcome"] == outcome for result in results)
        for outcome in ("decided", "refused", "failed")
    }
    return {"counts": counts, "results": results}


def batch_status(result: dict[str, Any]) -> int:
    """``decide-batch``'s exit status: 1 if any key failed, else 3 if any
    was refused, else 0; the counts on stderr unless 0."""
    counts = result["counts"]
    if not counts["failed"] and not counts["refused"]:
        return OK
    print(
        f"facility registry: decide-batch: {counts['refused']} refused, "
        f"{counts['failed']} failed",
        file=sys.stderr,
    )
    return FAILED if counts["failed"] else REFUSED


def change(
    args: argparse.Namespace,
    sessions: sessionmaker,
    client: Optional[EasyPost],
    now: datetime.datetime,
) -> dict[str, Any]:
    """Correct a decided key, or put it back to undecided."""
    with sessions() as session:
        row = get_row(session, args.key)
        if row.category == UNDECIDED:
            raise Refused("not decided; use decide")
        if (row.category, row.facility_name) == (args.category, args.name):
            return {
                "changed": False,
                "facility": row_json(row, label_counts(session).get(args.key, 0)),
            }
        before = (row.category, row.facility_name, row.decided_at)
    found = None
    if args.category in INSTITUTIONS:
        found = institution_address(sessions, client, args.key)
    facility = models.Facility
    with sessions() as session, session.begin():
        try:
            row = write_if(
                session,
                args.key,
                [
                    facility.category == before[0],
                    facility.facility_name.is_not_distinct_from(before[1]),
                    facility.decided_at == before[2],
                ],
                decision(args, found, now),
            )
        except Refused as error:
            raise Refused("changed meanwhile; nothing written") from error
        return {
            "changed": True,
            "from": before[0],
            "facility": row_json(row, label_counts(session).get(args.key, 0)),
        }


def show(args: argparse.Namespace, sessions: sessionmaker) -> dict[str, Any]:
    """One key's row and what its labels mailed."""
    with sessions() as session:
        row = get_row(session, args.key)
        labels = labels_by_key(session, [args.key]).get(args.key, [])
        return {
            "facility": {
                **row_json(row, len(labels)),
                "mailed": mailed(labels).lite(),
            }
        }


def list_decided(args: argparse.Namespace, sessions: sessionmaker) -> dict[str, Any]:
    """Every decided row, by category (in ``DECISIONS`` order), then name
    (none last), then key."""
    with sessions() as session:
        query = sa.select(models.Facility).where(models.Facility.category != UNDECIDED)
        if args.category is not None:
            query = query.where(models.Facility.category == args.category)
        counts = label_counts(session)
        rows = sorted(
            session.scalars(query),
            key=lambda row: (
                DECISIONS.index(row.category),
                row.facility_name is None,
                row.facility_name or "",
                row.facility_key,
            ),
        )
        found = [row_json(row, counts.get(row.facility_key, 0)) for row in rows]
    return {"count": len(found), "facilities": found}


def run(
    args: argparse.Namespace,
    sessions: sessionmaker,
    client: Optional[EasyPost],
    now: datetime.datetime,
) -> dict[str, Any]:
    """Run the parsed command; return its JSON document."""
    if args.command == "undecided":
        return undecided(args, sessions, client)
    if args.command == "decide":
        return decide(args, sessions, client, now)
    if args.command == "decide-batch":
        return decide_batch(args, sessions, client, now)
    if args.command == "change":
        return change(args, sessions, client, now)
    if args.command == "show":
        return show(args, sessions)
    return list_decided(args, sessions)


def main(
    argv: Optional[list[str]] = None,
    sessions: Optional[sessionmaker] = None,
    client: Optional[EasyPost] = None,
    now: Optional[datetime.datetime] = None,
    stdin: Optional[BinaryIO] = None,
) -> int:
    """Run a registry command; return its exit status (see the module
    docstring). ``sessions``, ``client``, ``now`` and ``stdin`` (binary,
    read only by ``decide-batch``) are for tests."""
    try:
        args = parse_args(argv)
        if args.command == "decide-batch":
            read_decisions(args, stdin if stdin is not None else sys.stdin.buffer)
    except SystemExit as stop:
        return stop.code if isinstance(stop.code, int) else USAGE
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    if not needs_key(args):
        client = None
    try:
        if client is None and needs_key(args):
            client = EasyPost(read_key(args.key_file))
        if sessions is None:
            sessions = build_sessions()
        result = run(args, sessions, client, now)
    except MissingKey as error:
        print(f"facility registry: {error}", file=sys.stderr)
        return NO_KEY
    except Refused as error:
        print(f"facility registry: refused: {error}", file=sys.stderr)
        return REFUSED
    except BadAnswer as error:
        print(f"facility registry failed: {error}", file=sys.stderr)
        return FAILED
    except Exception as error:  # pylint: disable=broad-exception-caught
        print(f"facility registry failed: {describe_failure(error)}", file=sys.stderr)
        return FAILED
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return batch_status(result) if args.command == "decide-batch" else OK


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    sys.exit(main())
