"""Facility keys: where a label that matched no unit was delivered.

A label the sync can't match to a TDCJ or federal unit (a county jail, an
ICE center, another state's prison, a home) gets a facility key: a hash of
its delivery address, ZIP plus P.O. box or street (``delivery_point``),
never of its name or company lines, which sometimes hold a person's name.
The ``facilities`` table (``models.Facility``) keeps one row per key with
the kind of place it is (its category), so each address is categorised once
and never asked about again.

The key is computed from the label's ``to_address`` in memory and the
address itself is never stored with it: a facility's plain address and name
are stored only once a decision marks the key as an institution
(``INSTITUTIONS``). A private address is remembered only as its key and the
category ``private``.

The key is pseudonymous, not anonymous: anyone holding the database can
hash a guessed address and look it up. There is no secret salt (or pepper)
on purpose. A salt would only help against someone holding a stolen backup
without the salt, and that database already holds names, inmate numbers,
units and request history, which are far more sensitive. It would cost a
second secret to mount into the sync's one-off container and into every
registry and digest run, a separate backup for it, and, if it were lost,
every key would change and every private address would be asked about
again.

The sha256 hash is cut to 64 bits (``KEY_LENGTH`` hex digits): with a few
thousand keys the chance of two addresses colliding is negligible, and the
key stays short enough to pass on a command line.

The key depends on the ``ibp.unit_places`` helpers that normalise a street
or a P.O. box. A change there that changes a key changes every stored key
and orphans every decision: bump ``KEY_VERSION`` and re-key instead
(``tests/test_facilities.py`` pins keys of fixed addresses to catch it).
"""

import datetime
import hashlib
import re
from collections.abc import Callable
from typing import NamedTuple, Optional

import sqlalchemy as sa
from sqlalchemy.orm import Session

from .models import FACILITY_CATEGORIES, Facility
from .unit_places import is_street, po_box, street_tokens, words, zip5

# --- categories ----------------------------------------------------------------

UNDECIDED = "undecided"
PRIVATE = "private"
# Categories whose name and plain address are stored once decided.
INSTITUTIONS = frozenset(FACILITY_CATEGORIES) - {UNDECIDED, PRIVATE}
# Categories a decision may set.
DECISIONS = FACILITY_CATEGORIES[1:]
# The digest's destination lines, in the e-mail's order.
LINES = ("tdcj", "federal", "county_jail", "ice", "everywhere_else")
# The line each decided category rolls up to.
LINE_OF: dict[str, str] = {
    "tdcj": "tdcj",
    "federal": "federal",
    "county_jail": "county_jail",
    "ice": "ice",
    "state_prison": "everywhere_else",
    "other_institution": "everywhere_else",
    PRIVATE: "everywhere_else",
}

# --- what the registry command accepts (scripts/shipping-digest copies these) --

KEY_VERSION = "ibp-facility-v1"
KEY_LENGTH = 16
KEY_PATTERN = re.compile(rf"[0-9a-f]{{{KEY_LENGTH}}}")
# A facility's name as a decision gives it: no quote, ``$``, backslash, ``#``
# or backtick, so it can be passed inside a remote shell's double quotes.
NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,&()/-]{0,79}")
# Who decided (``claude``, ``jstarr``).
BY_PATTERN = re.compile(r"[a-z][a-z0-9-]{1,19}")
NOTE_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,&()/:;-]{0,199}")

Address = dict[str, Optional[str]]


def normalize(text: Optional[str]) -> str:
    """Uppercase words joined by single spaces: ``label_reading.normalize``,
    which can't be imported here (``label_reading`` imports this module)."""
    return " ".join(words(text))


# --- the key -------------------------------------------------------------------


def _street_lines(address: Address) -> tuple[Optional[str], Optional[str]]:
    return address.get("street1"), address.get("street2")


def _keyed_street(address: Address) -> Optional[list[str]]:
    """``street_tokens`` of the first street line that is a street."""
    for line in _street_lines(address):
        tokens = street_tokens(line)
        if tokens is not None:
            return tokens
    return None


def _box(address: Address) -> Optional[str]:
    """The number of the first numbered P.O. box line."""
    for line in _street_lines(address):
        number = po_box(line)
        if number:
            return number
    return None


def delivery_point(address: Address) -> Optional[tuple[str, str, str]]:
    """Where a label was delivered, as (5-digit ZIP, kind, value), or None
    without a valid ZIP.

    The first that applies: a numbered P.O. box on either street line
    (``box``, its number: a box number is stable, a street can be
    respelled); the first street line that is a house number and street
    (``street``, its ``street_tokens``: every word in one spelling, so
    ``1604 S. First St.`` is ``1604 South First Street``, and a trailing
    ``Apt 4`` or ``#2`` is dropped); the normalised street lines
    (``line``); else nothing (``none``). ``name`` and ``company`` play no
    part.

    A street's directionals and type suffix are kept: ``100 N Main St`` and
    ``100 S Main St`` (or ``100 Main Ave``) in one ZIP can be a jail and a
    home, and one decision must never cover both. A label that adds or
    drops one (``264 FM 3478`` and ``264 FM 3478 RD``) is another key, so
    such an address is asked about once more; on a year of labels that was
    2 keys in 140.
    """
    zipcode = zip5(address.get("zip"))
    if zipcode is None or not zipcode.isascii():
        return None
    box = _box(address)
    if box:
        return (zipcode, "box", box)
    tokens = _keyed_street(address)
    if tokens is not None:
        return (zipcode, "street", " ".join(tokens))
    text = " ".join(
        normalize(line) for line in _street_lines(address) if normalize(line)
    )
    if text:
        return (zipcode, "line", text)
    return (zipcode, "none", "")


def facility_key(address: Address) -> Optional[str]:
    """The label's facility key (``KEY_LENGTH`` hex digits), or None
    without a delivery point (``delivery_point``)."""
    point = delivery_point(address)
    if point is None:
        return None
    zipcode, kind, value = point
    material = f"{KEY_VERSION}|{zipcode}|{kind}|{value}"
    return hashlib.sha256(material.encode("ascii")).hexdigest()[:KEY_LENGTH]


class FacilityAddress(NamedTuple):
    """A facility's address as the registry stores it for an institution."""

    key: str
    address_line: Optional[str]
    city: Optional[str]
    state: Optional[str]
    zip5: str


def facility_address(address: Address) -> Optional[FacilityAddress]:
    """The key and plain address of a label's delivery point, or None
    without one.

    ``address_line`` is ``PO BOX <n>`` for a box, the keyed street line in
    its canonical words (suffix and directionals kept) for a street, and
    None otherwise; ``city`` is normalised; ``state`` is two letters or
    None. Only the registry calls this, when deciding an institution.
    """
    point = delivery_point(address)
    key = facility_key(address)
    if point is None or key is None:
        return None
    zipcode, kind, value = point
    line: Optional[str] = None
    if kind == "box":
        line = f"PO BOX {value}"
    elif kind == "street":
        line = " ".join(_keyed_street(address) or [])[:100]
    city = normalize(address.get("city"))[:50] or None
    state = (address.get("state") or "").strip().upper()
    return FacilityAddress(
        key=key,
        address_line=line,
        city=city,
        state=state if re.fullmatch(r"[A-Z]{2}", state) else None,
        zip5=zipcode,
    )


# --- keyword suggestions -------------------------------------------------------

# An ICE alien number (``A123-456-789``) and a BOP register number
# (``12345-678``) on the name or company line.
A_NUMBER = re.compile(r"\bA\s*#?\s*\d{3}[-\s]?\d{3}[-\s]?\d{3}\b")
REGISTER = re.compile(r"\b\d{5}-\d{3}\b")
# Another state's ID number ending the addressee line.
STATE_ID = re.compile(r"#\s*\d{4,7}\s*$")
# Phrases that name a road, not a county: taken out of the text.
COUNTY_ROADS = (" COUNTY ROAD ", " COUNTY RD ", " CO RD ")

# BOP facility acronyms (``FCI Example``), then words naming a BOP facility.
FEDERAL_WORDS = (
    *"FCI USP FPC FMC FDC MCC MDC FCC FTC SFF".split(),
    "FEDERAL CORRECTIONAL",
    "FEDERAL PRISON",
    "FEDERAL MEDICAL",
    "FEDERAL DETENTION",
    "BUREAU OF PRISONS",
)
PLACE_WORDS = ("COUNTY", "PARISH", "CITY")
LOCAL_FACILITY_WORDS = (
    "DETENTION",
    "CORRECTIONAL",
    "CORRECTIONS",
    "JUSTICE",
    "LAW ENFORCEMENT",
    "CENTER",
    "FACILITY",
    "COMPLEX",
    "ADULT",
)
PRISON_WORDS = (
    "PRISON",
    "PENITENTIARY",
    "CORRECTIONAL",
    "CORRECTIONS",
    "REFORMATORY",
    "DOC",
    "CDCR",
    "SCI",
    "CI",
    "UNIT",
)


class RuleText(NamedTuple):
    """What the keyword rules read of a label, built in memory only.

    ``text`` is the normalised name, company and any street line that is
    neither a delivery point nor a street, padded with spaces, with county
    roads taken out; ``state`` is the uppercased state; ``raw`` is the name
    and company lines uppercased but not normalised (for the number
    patterns); ``name`` is the name line.
    """

    text: str
    state: str
    raw: str
    name: str


def has(text: str, *phrases: str) -> bool:
    """Whether the padded ``text`` holds any of ``phrases`` as whole words."""
    return any(f" {phrase} " in text for phrase in phrases)


def rule_text(address: Address) -> RuleText:
    """Build the rules' text from a label's ``to_address``."""
    parts = [address.get("name"), address.get("company")]
    for line in _street_lines(address):
        tokens = words(line)
        if (
            not tokens
            or po_box(line) is not None
            or street_tokens(line) is not None
            or is_street(tokens)
        ):
            continue
        parts.append(line)
    text = " " + " ".join(normalize(part) for part in parts if normalize(part)) + " "
    for road in COUNTY_ROADS:
        text = text.replace(road, " ")
    name = address.get("name") or ""
    raw = f"{name} {address.get('company') or ''}".upper()
    return RuleText(text, (address.get("state") or "").strip().upper(), raw, name)


class Rule(NamedTuple):
    """One keyword rule: if ``applies``, suggest ``category`` (None: stop,
    with no suggestion)."""

    category: Optional[str]
    applies: Callable[[RuleText], bool]
    why: str


def _local_jail(t: RuleText) -> bool:
    if has(t.text, "JAIL", "SHERIFF", "SHERIFFS"):
        return True
    return (
        has(t.text, *PLACE_WORDS)
        and has(t.text, *LOCAL_FACILITY_WORDS)
        and not has(t.text, "HOSPITAL", "LIBRARY")
    )


# The rules, first match wins. Measured on a year of labels (aggregate
# counts only) before they were written; change them only after measuring
# again.
RULES: tuple[Rule, ...] = (
    Rule(
        "ice",
        lambda t: has(t.text, "PROCESSING CENTER", "ICE", "IMMIGRATION")
        or bool(A_NUMBER.search(t.raw)),
        "an ICE word, or an alien number; a processing center beats a county "
        "name (a county processing center is ICE's)",
    ),
    Rule(
        "federal",
        lambda t: has(t.text, *FEDERAL_WORDS) or bool(REGISTER.search(t.raw)),
        "a BOP facility word, or a register number",
    ),
    Rule(
        "tdcj",
        lambda t: has(t.text, "STATE JAIL") and t.state == "TX",
        "a Texas state jail",
    ),
    Rule(
        "county_jail",
        _local_jail,
        "a jail or sheriff, or a county, parish or city with a facility word "
        "(not a hospital or library)",
    ),
    Rule(
        None,
        lambda t: has(t.text, "DETENTION"),
        "a detention center without a place word can be a county's or ICE's: "
        "left to the decision",
    ),
    Rule(
        "other_institution",
        lambda t: has(t.text, "HOSPITAL", "LIBRARY", "BOOKS", "JUVENILE"),
        "a hospital, library, book group or juvenile facility",
    ),
    Rule(
        "tdcj",
        lambda t: has(t.text, *PRISON_WORDS) and t.state == "TX",
        "a prison word in Texas",
    ),
    Rule(
        "state_prison",
        lambda t: has(t.text, *PRISON_WORDS),
        "a prison word in another state",
    ),
    Rule(
        "state_prison",
        lambda t: t.state != "TX" and bool(STATE_ID.search(t.name)),
        "another state's ID number ending the addressee line",
    ),
)


def suggest_category(address: Address) -> Optional[str]:
    """The category the keyword rules (``RULES``) suggest for a label's
    ``to_address``, or None.

    Only a suggestion: a decision confirms or corrects it. EasyPost's
    ``residential`` flag is not used (it marks many county jails).
    """
    text = rule_text(address)
    for rule in RULES:
        if rule.applies(text):
            return rule.category
    return None


# --- the registry rows the sync keeps ------------------------------------------


def ensure_facility(
    session: Session,
    key: str,
    suggestion: Optional[str],
    now: datetime.datetime,
) -> bool:
    """Make sure a label's facility key has its ``facilities`` row; return
    whether anything was written.

    An unseen key gets an ``undecided`` row with ``suggestion``. An
    undecided row without a suggestion gets this one (the first suggestion
    is kept). Anything else is left alone: the sync never writes a decided
    row, and never deletes one. Runs in the caller's transaction, so the
    label and its row commit together; the lookup autoflushes, so a row
    added earlier in the same transaction is found.
    """
    row = session.scalar(sa.select(Facility).where(Facility.facility_key == key))
    if row is None:
        session.add(
            Facility(
                facility_key=key,
                category=UNDECIDED,
                suggested_category=suggestion,
                first_seen_at=now,
            )
        )
        session.flush()
        return True
    if (
        row.category == UNDECIDED
        and row.suggested_category is None
        and suggestion is not None
    ):
        row.suggested_category = suggestion
        return True
    return False
