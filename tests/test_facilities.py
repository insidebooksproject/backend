"""Facility keys and keyword suggestions (invented people and streets;
public institutions' names only in the rule table)."""

import pytest

from ibp import facilities, label_reading, models
from ibp.facilities import (
    KEY_PATTERN,
    FacilityAddress,
    delivery_point,
    facility_address,
    facility_key,
    suggest_category,
)


def address(**lines):
    """A ``to_address`` as ``label_reading.recipient`` gives it (plus a
    city), at an invented street and ZIP unless overridden."""
    values = {
        "name": "Testy Example",
        "company": None,
        "street1": "100 Example Rd",
        "street2": None,
        "city": "Exampleton",
        "state": "TX",
        "zip": "77000",
    }
    values.update(lines)
    return values


def key(**lines):
    """The facility key of ``address(**lines)``."""
    return facility_key(address(**lines))


@pytest.mark.parametrize(
    "one, other",
    [
        ({"street1": "1604 S. First St."}, {"street1": "1604 South First Street"}),
        ({"street1": "100 Main St Apt 4"}, {"street1": "100 Main St"}),
        ({"street1": "100 Main St #2"}, {"street1": "100 Main Street"}),
        ({"street1": "P.O. Box 9000"}, {"street1": "PO BOX 9000"}),
        (
            {"street1": "PO Box 9000"},
            {"street1": "Example Hall", "street2": "Box 9000"},
        ),
        (
            {"street1": "100 Example Rd", "street2": "PO Box 9000"},
            {"street1": "P.O. Box 9000", "street2": "200 Other Way"},
        ),
        ({"zip": "77000-1234"}, {"zip": "77000"}),
        (
            {"street1": "Example Hall", "street2": "100 Main St"},
            {"street1": "100 Main Street"},
        ),
    ],
)
def test_respellings_give_one_key(one, other):
    """A respelled street or box, ZIP+4 or a unit marker is one point."""
    assert key(**one) == key(**other)
    assert key(**one) is not None


@pytest.mark.parametrize(
    "other",
    [
        {"zip": "77001"},
        {"street1": "101 Example Rd"},
        {"street1": "100 Sample Rd"},
        {"street1": "PO Box 100"},
    ],
)
def test_another_zip_number_or_street_gives_another_key(other):
    """A different ZIP, house number, street or box is another key."""
    assert key(**other) != key()


@pytest.mark.parametrize(
    "one, other",
    [
        ({"street1": "100 N Main St"}, {"street1": "100 S Main St"}),
        ({"street1": "100 Main St NW"}, {"street1": "100 Main St SW"}),
        ({"street1": "100 Main St"}, {"street1": "100 Main Ave"}),
        ({"street1": "100 N Main St"}, {"street1": "100 Main St"}),
        ({"street1": "264 FM 3478"}, {"street1": "264 FM 3478 RD"}),
    ],
)
def test_directionals_and_suffixes_are_kept(one, other):
    """Two streets told apart only by a directional or a suffix can be a
    jail and a home: never one key (one given and one not is two, too)."""
    assert key(**one) != key(**other)


def test_name_and_company_never_change_the_key():
    """Only the street lines and ZIP make the key."""
    assert key() == key(name="Somebody Else #12345678", company="Example County Jail")
    assert key() == key(name=None, company=None, city="Elsewhere", state="NM")


@pytest.mark.parametrize("zipcode", [None, "", "7700", "77-000", "ABCDE", "٧٧٠٠٠"])
def test_no_valid_zip_gives_no_key(zipcode):
    """A missing, malformed or non-ASCII ZIP gives no key."""
    assert key(zip=zipcode) is None
    assert delivery_point(address(zip=zipcode)) is None
    assert facility_address(address(zip=zipcode)) is None


def test_fallbacks_when_no_box_or_street():
    """Street lines that are neither give the line, then nothing."""
    assert delivery_point(address(street1="Example Hall", street2="Rm. 4")) == (
        "77000",
        "line",
        "EXAMPLE HALL RM 4",
    )
    assert delivery_point(address(street1=None, street2="---")) == (
        "77000",
        "none",
        "",
    )
    # A box line without a number is no box.
    assert delivery_point(address(street1="PO Box")) == ("77000", "line", "PO BOX")
    assert key(street1="Example Hall") != key(street1=None)


def test_delivery_points():
    """A box wins over a street on either line; a street is its canonical
    words."""
    assert delivery_point(
        address(street1="1604 S. First St. NW", street2="P.O. Box 77")
    ) == ("77000", "box", "77")
    assert delivery_point(address(street1="1604 S. First St. NW")) == (
        "77000",
        "street",
        "1604 S 1ST ST NW",
    )


@pytest.mark.parametrize(
    "lines",
    [
        {},
        {"street1": "PO Box 9000"},
        {"street1": "Example Hall"},
        {"street1": None, "street2": None},
    ],
)
def test_key_shape(lines):
    """A key is 16 lowercase hex digits."""
    assert KEY_PATTERN.fullmatch(key(**lines) or "")


# Frozen keys of fixed invented addresses. A failing test means every stored
# key and decision would change: bump facilities.KEY_VERSION and plan a
# re-key instead of updating these. Each is sha256("ibp-facility-v1|<zip>|<kind>|<value>")
# cut to 16 digits, e.g. "77000|street|100 EXAMPLE RD" and "79501|box|9000".
STABLE_KEYS = [
    ({"street1": "100 Example Rd", "zip": "77000"}, "9c20f62471a1ac8b"),
    ({"street1": "1604 S. First St.", "zip": "78701-1234"}, "e8bd9bc8957e339f"),
    ({"street1": "264 FM 3478", "zip": "77320"}, "27a4749643b8a5e5"),
    ({"street1": "P.O. Box 9000", "zip": "79501"}, "c74f922814cc630b"),
    (
        {"street1": "Example Hall", "street2": "Box 12", "zip": "10001"},
        "0a0830fd4d8dbc85",
    ),
    (
        {"street1": "100 Martin Luther King Jr Blvd Ste 4", "zip": "30301"},
        "872d6e6f3bbaa539",
    ),
    (
        {"street1": "Example Hall", "street2": "Rm 4", "zip": "60601"},
        "3cd4d502c4d5da46",
    ),
    ({"street1": None, "street2": None, "zip": "94101"}, "30cc6bd29e248d63"),
]


@pytest.mark.parametrize("lines, expected", STABLE_KEYS)
def test_keys_are_stable(lines, expected):
    """Keys never change for the same address (see STABLE_KEYS)."""
    assert key(**lines) == expected


def test_normalize_is_label_readings():
    """The local normalize is label_reading's."""
    for text in [None, "", " P.O. Box 9,000 ", "O'Sample--Unit #4", "a\tb\nc"]:
        assert facilities.normalize(text) == label_reading.normalize(text)


def test_facility_address():
    """A box, a canonical street, None for the fallbacks; city and state
    cleaned up."""
    found = facility_address(
        address(street1="P.O. Box 9000", city=" Example-ton ", state="tx ")
    )
    assert found == FacilityAddress(
        key(street1="P.O. Box 9000"),
        "PO BOX 9000",
        "EXAMPLE TON",
        "TX",
        "77000",
    )
    street = facility_address(
        address(street1="Example Hall", street2="1604 S. First Street Apt 4")
    )
    assert street is not None
    assert street.address_line == "1604 S 1ST ST"
    assert street.key == key(street1="1604 South First St")
    line = facility_address(address(street1="Example Hall", city=None, state="Tex"))
    assert line is not None
    assert (line.address_line, line.city, line.state) == (None, None, None)
    long_city = facility_address(address(city="X" * 80))
    assert long_city is not None and long_city.city == "X" * 50


def test_categories_roll_up_to_lines():
    """Every decision has a line; undecided has none; institutions are
    every decision but private."""
    assert facilities.DECISIONS == models.FACILITY_CATEGORIES[1:]
    assert set(facilities.LINE_OF) == set(facilities.DECISIONS)
    assert set(facilities.LINE_OF.values()) == set(facilities.LINES)
    assert facilities.INSTITUTIONS == set(facilities.DECISIONS) - {"private"}


@pytest.mark.parametrize(
    "lines, category",
    [
        ({"company": "Example County Jail"}, "county_jail"),
        ({"company": "Example County Detention Center"}, "county_jail"),
        ({"company": "Example Parish Correctional Center"}, "county_jail"),
        ({"company": "Example County Sheriff's Office"}, "county_jail"),
        ({"street1": "Example City Jail", "street2": "100 Main St"}, "county_jail"),
        ({"company": "Example Detention Center"}, None),
        ({"street1": "100 County Road 45"}, None),
        ({"street1": "County Road 45", "company": "Example Correctional"}, "tdcj"),
        ({"company": "Example Co Rd Facility"}, None),
        ({"company": "Otero County Processing Center", "state": "NM"}, "ice"),
        ({"company": "South Texas ICE Processing Center"}, "ice"),
        ({"company": "Example Immigration Center"}, "ice"),
        ({"name": "Pat Example A123-456-789"}, "ice"),
        ({"name": "Pat Example A# 123456789"}, "ice"),
        ({"company": "FCI Example"}, "federal"),
        ({"name": "Pat Example 12345-678"}, "federal"),
        ({"company": "Federal Medical Center Example"}, "federal"),
        ({"company": "Example State Jail"}, "tdcj"),
        ({"company": "Example State Jail", "state": "LA"}, "county_jail"),
        ({"company": "Example Correctional Facility", "state": "NY"}, "state_prison"),
        ({"company": "Example Correctional Facility"}, "tdcj"),
        ({"company": "Example Unit"}, "tdcj"),
        ({"company": "SCI Example", "state": "PA"}, "state_prison"),
        ({"name": "Pat Example #123456", "state": "CA"}, "state_prison"),
        ({"name": "Pat Example #123456"}, None),
        ({"company": "Example State Hospital"}, "other_institution"),
        ({"company": "Example County Hospital Center"}, "other_institution"),
        ({"company": "Example Books Collective"}, "other_institution"),
        ({}, None),
        ({"state": None}, None),
    ],
)
def test_suggestions(lines, category):
    """The keyword rules, first match wins."""
    assert suggest_category(address(**lines)) == category


def test_street_lines_are_not_rule_text():
    """A street, box or road line is never read by the rules, so a street
    named like a facility (or a person) suggests nothing."""
    assert suggest_category(address(street1="100 Jail Rd")) is None
    assert suggest_category(address(street1="100 Prison Road")) is None
    assert suggest_category(address(street1="Unit Rd")) is None
    assert suggest_category(address(street1="PO Box 9 Jail")) is None
    assert suggest_category(address(street1="PO Box", street2="200 Unit Rd")) is None
    # A line that is neither is read: a facility's name on street1.
    assert suggest_category(address(street1="Example County Jail")) == "county_jail"


def test_rules_are_a_table():
    """The rules are a module-level table, each with its reason."""
    assert all(rule.why for rule in facilities.RULES)
    assert {rule.category for rule in facilities.RULES} - {None} <= set(
        facilities.DECISIONS
    )
