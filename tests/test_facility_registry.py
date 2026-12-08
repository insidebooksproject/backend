"""The facility registry command, against a fake EasyPost (invented names
and addresses; public institutions' names only as decisions)."""

# pylint: disable=redefined-outer-name

import io
import json
import sqlite3
from contextlib import closing
from typing import Any, Optional

import pytest
import sqlalchemy as sa

from ibp import facility_registry, models
from ibp.facilities import facility_key
from ibp.shipment_sync import EasyPost

from .easypost_fake import FakeEasyPost, shipment
from .shipment_helpers import add_facility, add_shipment, utc

NOW = utc("2026-12-04T18:00")
KEY = "EZAK" + "0" * 28
SENTINEL = "Sentinel Q. Personname"

# Invented addresses: a jail, a home, and one whose label EasyPost lacks.
JAIL = {
    "name": SENTINEL,
    "company": "Example County Jail",
    "street1": "500 Sample Ave",
    "street2": None,
    "city": "Sampleville",
    "state": "tx",
    "zip": "78000-0001",
}
HOME = {**JAIL, "company": None, "street1": "742 Secretive Ln", "zip": "78100"}
LOST = {**JAIL, "street1": "9 Nowhere Ct", "zip": "78200"}
JAIL_KEY, HOME_KEY, LOST_KEY = (facility_key(a) for a in (JAIL, HOME, LOST))
ORPHAN_KEY = "00000000000000aa"
DECIDED_KEY = "00000000000000bb"


@pytest.fixture
def registry(api_db):
    """The test database with labels to three undecided keys, an undecided
    key with no label and a decided one; and a fake EasyPost holding the
    jail's and the home's newest labels."""
    with api_db() as session:
        add_facility(session, JAIL_KEY, suggested_category="county_jail")
        add_facility(session, HOME_KEY)
        add_facility(session, LOST_KEY)
        add_facility(session, ORPHAN_KEY)
        add_facility(
            session, DECIDED_KEY, "county_jail", facility_name="Example County Jail"
        )
        scanned = (("2026-11-05T12:00", "in_transit"),)
        # Jail: two mailed (one bought 00:30 UTC on Nov 1, Oct 31 locally),
        # one never scanned; its newest is shp_00000003.
        add_shipment(
            session,
            "2026-11-01T00:30",
            "other",
            scanned,
            easypost_id="shp_00000001",
            weight_oz=16.04,
            cost_cents=557,
            facility_key=JAIL_KEY,
        )
        add_shipment(
            session,
            "2026-11-10T15:00",
            "other",
            scanned,
            easypost_id="shp_00000002",
            weight_oz=32.0,
            cost_cents=600,
            facility_key=JAIL_KEY,
        )
        add_shipment(
            session,
            "2026-11-20T15:00",
            "other",
            easypost_id="shp_00000003",
            weight_oz=8.0,
            cost_cents=400,
            facility_key=JAIL_KEY,
        )
        # Home: one mailed, more postage than the jail's.
        add_shipment(
            session,
            "2026-11-12T15:00",
            "other",
            scanned,
            easypost_id="shp_00000004",
            weight_oz=48.0,
            cost_cents=2000,
            facility_key=HOME_KEY,
        )
        # Lost: never mailed, and EasyPost doesn't have it.
        add_shipment(
            session,
            "2026-11-13T15:00",
            "other",
            easypost_id="shp_00000005",
            weight_oz=None,
            cost_cents=None,
            facility_key=LOST_KEY,
        )
        add_shipment(
            session,
            "2026-11-14T15:00",
            "other",
            scanned,
            easypost_id="shp_00000006",
            facility_key=DECIDED_KEY,
        )
        session.commit()
    fake = FakeEasyPost(
        [shipment(3, utc("2026-11-20T15:00"), **JAIL), shipment(4, NOW, **HOME)]
    )
    return api_db, fake


def run(
    registry, capsys, *argv: str, client: Any = "fake"
) -> tuple[int, Optional[dict], str]:
    """Run the command; return its status, its stdout parsed (None if
    empty) and its stderr."""
    sessions, fake = registry
    if client == "fake":
        client = EasyPost(KEY, urlopen=fake, sleep=lambda _: None)
    status = facility_registry.main(
        list(argv), sessions=sessions, client=client, now=NOW
    )
    out, err = capsys.readouterr()
    if out:
        assert out.endswith("}\n")
        return status, json.loads(out), err
    return status, None, err


def rows(sessions) -> dict[str, tuple]:
    """Every facilities row's values."""
    with sessions() as session:
        return {
            row.facility_key: (
                row.category,
                row.suggested_category,
                row.facility_name,
                row.address_line,
                row.city,
                row.state,
                row.zip5,
                row.decided_by,
                row.decided_at,
                row.note,
            )
            for row in session.scalars(sa.select(models.Facility))
        }


def test_undecided_lists_by_mailed_postage_with_addresses(registry, capsys):
    """Undecided keys with labels, most mailed postage first, each with its
    amounts and its newest label's address; no name line."""
    status, out, _ = run(registry, capsys, "undecided")
    assert status == 0 and out is not None
    assert (
        out["total_undecided"],
        out["shown"],
        out["orphaned_undecided"],
        out["address_errors"],
    ) == (3, 3, 1, 1)
    assert [entry["key"] for entry in out["undecided"]] == [
        HOME_KEY,
        JAIL_KEY,
        LOST_KEY,
    ]
    jail = out["undecided"][1]
    assert jail == {
        "key": JAIL_KEY,
        "suggested_category": "county_jail",
        "first_seen_at": "2026-01-01T12:00:00Z",
        "labels": 3,
        "first_purchased": "2026-10-31",
        "last_purchased": "2026-11-20",
        "mailed": {
            "packages": 2,
            "weight_tenths_oz": 480,
            "postage_cents": 1157,
            "weight_lb": "3.0",
            "postage": "11.57",
        },
        "representative": "shp_00000003",
        "address": {
            "company": "Example County Jail",
            "street1": "500 Sample Ave",
            "street2": None,
            "city": "Sampleville",
            "state": "tx",
            "zip": "78000-0001",
        },
        "address_error": None,
    }
    lost = out["undecided"][2]
    assert lost["address"] is None
    assert lost["address_error"].startswith("GET shipment: HTTP 404")
    assert lost["mailed"]["packages"] == 0


def test_undecided_never_shows_the_name_line(registry, capsys):
    """The addressee's name is never read, so never output."""
    _, out, err = run(registry, capsys, "undecided")
    assert SENTINEL.upper() not in (json.dumps(out) + err).upper()


def test_undecided_limit_and_no_address(registry, capsys):
    """--limit shows the first keys; --no-address asks EasyPost nothing and
    needs no key."""
    sessions, fake = registry
    status, out, _ = run(registry, capsys, "undecided", "--limit", "1", "--no-address")
    assert status == 0 and out is not None
    assert (out["total_undecided"], out["shown"]) == (3, 1)
    assert out["undecided"][0]["address"] is None
    assert out["undecided"][0]["address_error"] is None
    assert fake.calls == []
    status, out, _ = run(
        (sessions, fake), capsys, "undecided", "--no-address", client=None
    )
    assert status == 0


def test_address_control_characters_are_stripped(registry, capsys):
    """An address line shown has no control or invisible characters."""
    _, fake = registry
    fake.shipments[0]["to_address"]["company"] = "Example\x07 County‮Jail\r\n"
    fake.shipments[0]["to_address"]["street2"] = "\x1b[2J"
    _, out, _ = run(registry, capsys, "undecided")
    assert out is not None
    address = out["undecided"][1]["address"]
    assert address["company"] == "Example  County Jail"
    assert address["street2"] == "[2J"


def test_decide_private_stores_nothing_and_asks_nothing(registry, capsys):
    """A private decision keeps no name or address and needs no EasyPost."""
    sessions, fake = registry
    status, out, _ = run(
        registry, capsys, "decide", HOME_KEY, "private", "--by", "claude", client=None
    )
    assert status == 0 and out is not None
    assert out["decided"] == {
        "key": HOME_KEY,
        "category": "private",
        "suggested_category": None,
        "facility_name": None,
        "address_line": None,
        "city": None,
        "state": None,
        "zip5": None,
        "decided_by": "claude",
        "decided_at": "2026-12-04T18:00:00Z",
        "note": None,
        "first_seen_at": "2026-01-01T12:00:00Z",
        "labels": 1,
    }
    assert rows(sessions)[HOME_KEY][2:7] == (None,) * 5
    assert fake.calls == []


def test_decide_institution_stores_name_and_address(registry, capsys):
    """An institution keeps its decided name and the plain address of its
    newest label, read from EasyPost."""
    sessions, fake = registry
    status, out, _ = run(
        registry,
        capsys,
        "decide",
        JAIL_KEY,
        "county_jail",
        "--by",
        "claude",
        "--name",
        "Example County Jail",
        "--note",
        "named on the label; checked: county site",
    )
    assert status == 0 and out is not None
    assert rows(sessions)[JAIL_KEY] == (
        "county_jail",
        "county_jail",
        "Example County Jail",
        "500 SAMPLE AVE",
        "SAMPLEVILLE",
        "TX",
        "78000",
        "claude",
        NOW,
        "named on the label; checked: county site",
    )
    assert out["decided"]["facility_name"] == "Example County Jail"
    assert out["decided"]["labels"] == 3
    assert [path for path, _ in fake.calls] == ["shipments/shp_00000003"]


@pytest.mark.parametrize(
    "key, message",
    [
        (DECIDED_KEY, "already decided; use change"),
        ("0123456789abcdef", "unknown facility key"),
    ],
)
def test_decide_refuses_a_decided_or_unknown_key(registry, capsys, key, message):
    """Only an undecided key can be decided."""
    sessions, fake = registry
    before = rows(sessions)
    status, out, err = run(
        registry, capsys, "decide", key, "county_jail", "--by", "claude", "--name", "X"
    )
    assert (status, out) == (3, None)
    assert message in err and err.count("\n") == 1
    assert rows(sessions) == before and fake.calls == []


def test_decide_institution_without_a_label_is_refused(registry, capsys):
    """An institution's address comes from a stored label."""
    status, _, err = run(
        registry, capsys, "decide", ORPHAN_KEY, "ice", "--by", "claude", "--name", "X"
    )
    assert status == 3 and "no stored label" in err


def no_sessions():
    """A sessionmaker that must not be used."""
    raise AssertionError("the database must not be touched")


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["nonsense"],
        ["undecided", "--limit", "0"],
        ["undecided", "--limit", "501"],
        ["undecided", "--limit", "ten"],
        ["show", "0123456789ABCDEF"],
        ["show", "0123456789abcde"],
        ["show", "0123456789abcdef0"],
        ["show", "$(reboot)"],
        ["decide", "0123456789abcdef", "undecided", "--by", "claude"],
        ["decide", "0123456789abcdef", "jail", "--by", "claude", "--name", "X"],
        ["decide", "0123456789abcdef", "private"],
        ["decide", "0123456789abcdef", "private", "--by", "Claude"],
        ["decide", "0123456789abcdef", "private", "--by", "c"],
        ["decide", "0123456789abcdef", "private", "--by", "claude; rm"],
        ["decide", "0123456789abcdef", "county_jail", "--by", "claude"],
        ["decide", "0123456789abcdef", "private", "--by", "claude", "--name", "X"],
        ["change", "0123456789abcdef", "undecided", "--by", "claude", "--name", "X"],
        ["decide", "0123456789abcdef", "ice", "--by", "claude", "--name", 'A "B"'],
        ["decide", "0123456789abcdef", "ice", "--by", "claude", "--name", "A $B"],
        ["decide", "0123456789abcdef", "ice", "--by", "claude", "--name", "A `b`"],
        ["decide", "0123456789abcdef", "ice", "--by", "claude", "--name", "A\\B"],
        ["decide", "0123456789abcdef", "ice", "--by", "claude", "--name", "A #1"],
        ["decide", "0123456789abcdef", "ice", "--by", "claude", "--name", "A'B"],
        ["decide", "0123456789abcdef", "ice", "--by", "claude", "--name", " A"],
        ["decide", "0123456789abcdef", "ice", "--by", "claude", "--name", "A" * 81],
        [
            "decide",
            "0123456789abcdef",
            "ice",
            "--by",
            "claude",
            "--name",
            "A",
            "--note",
            "x$y",
        ],
        [
            "decide",
            "0123456789abcdef",
            "ice",
            "--by",
            "claude",
            "--name",
            "A",
            "--note",
            "x\ny",
        ],
        [
            "decide",
            "0123456789abcdef",
            "private",
            "--by",
            "claude",
            "--note",
            "100 Example Rd",
        ],
        ["change", "0123456789abcdef", "private", "--by", "jstarr", "--note", "x"],
        ["change", "0123456789abcdef", "undecided", "--by", "jstarr", "--note", "x"],
        ["list", "--category", "undecided"],
        ["list", "--category", "jail"],
    ],
)
def test_bad_arguments_exit_64_touching_nothing(capsys, argv):
    """Every argument is checked before the database or EasyPost."""
    fake = FakeEasyPost()
    client = EasyPost(KEY, urlopen=fake, sleep=lambda _: None)
    status = facility_registry.main(argv, sessions=no_sessions, client=client, now=NOW)  # type: ignore[arg-type]
    out, err = capsys.readouterr()
    assert status == 64
    assert out == "" and "usage:" in err
    assert fake.calls == []


def test_easypost_failure_writes_nothing(registry, capsys):
    """A failed address read exits 1 with nothing written."""
    sessions, fake = registry
    fake.failures = [400]
    before = rows(sessions)
    status, out, err = run(
        registry, capsys, "decide", JAIL_KEY, "ice", "--by", "claude", "--name", "X"
    )
    assert (status, out) == (1, None)
    assert "GET shipment: HTTP 400" in err
    assert rows(sessions) == before


class StubClient:  # pylint: disable=too-few-public-methods
    """Answers every GET with ``answer``, after running ``meanwhile``."""

    def __init__(self, answer: dict, meanwhile=None):
        self.answer = answer
        self.meanwhile = meanwhile
        self.paths: list[str] = []

    def get(self, path: str, _params=None) -> dict:
        """The fixed answer."""
        self.paths.append(path)
        if self.meanwhile is not None:
            self.meanwhile()
        return self.answer


@pytest.mark.parametrize(
    "answer, message",
    [
        (shipment(9, NOW, **JAIL), "answer is another shipment"),
        (
            shipment(3, NOW, **{**JAIL, "street1": "501 Sample Ave"}),
            "label's address no longer gives this key",
        ),
        (shipment(3, NOW, **{**JAIL, "city": ["x"]}), "answer not of EasyPost's shape"),
    ],
)
def test_unusable_answer_writes_nothing(registry, capsys, answer, message):
    """Another label, an address that no longer gives the key, or an answer
    of the wrong shape exits 1 with nothing written."""
    sessions, _ = registry
    before = rows(sessions)
    status, _, err = run(
        registry,
        capsys,
        "decide",
        JAIL_KEY,
        "ice",
        "--by",
        "claude",
        "--name",
        "X",
        client=StubClient(answer),
    )
    assert status == 1 and message in err
    assert rows(sessions) == before


def test_decision_made_meanwhile_is_refused(registry, capsys):
    """A key decided while the address was read is not overwritten."""
    sessions, _ = registry

    def decide_meanwhile():
        with sessions() as session:
            row = session.get(models.Facility, JAIL_KEY)
            row.category, row.decided_by, row.decided_at = "private", "other", NOW
            session.commit()

    client = StubClient(shipment(3, NOW, **JAIL), decide_meanwhile)
    status, _, err = run(
        registry,
        capsys,
        "decide",
        JAIL_KEY,
        "ice",
        "--by",
        "claude",
        "--name",
        "X",
        client=client,
    )
    assert status == 3 and "decided meanwhile" in err
    assert rows(sessions)[JAIL_KEY][0] == "private"


@pytest.mark.parametrize(
    "argv",
    [
        ["decide", HOME_KEY, "private", "--by", "claude"],
        ["change", DECIDED_KEY, "private", "--by", "jstarr"],
    ],
)
def test_a_decision_committed_just_before_the_write_stands(registry, capsys, argv):
    """Another process (the module run directly, without the wrapper's lock)
    committing a decision after this one's checks and just before its write
    is refused, never overwritten."""
    sessions, _ = registry
    engine = sessions.kw["bind"]
    fired: list[str] = []

    def meanwhile(_connection, _cursor, statement, *_args):
        if fired or not statement.lstrip().upper().startswith("UPDATE FACILITIES"):
            return
        fired.append(statement)
        with closing(sqlite3.connect(engine.url.database)) as other:
            other.execute(
                "UPDATE facilities SET category = 'private', facility_name = NULL,"
                " zip5 = NULL, decided_by = 'other',"
                " decided_at = '2026-12-04 17:00:00.000000' WHERE facility_key = ?",
                (argv[1],),
            )
            other.commit()

    sa.event.listen(engine, "before_cursor_execute", meanwhile)
    try:
        status, out, err = run(registry, capsys, *argv, client=None)
    finally:
        sa.event.remove(engine, "before_cursor_execute", meanwhile)
    assert fired
    assert (status, out) == (3, None) and "meanwhile; nothing written" in err
    with closing(sqlite3.connect(engine.url.database)) as other:
        assert other.execute(
            "SELECT decided_by FROM facilities WHERE facility_key = ?", (argv[1],)
        ).fetchone() == ("other",)


def decide_jail(registry, capsys) -> None:
    """Decide the jail's key as a county jail."""
    status, _, _ = run(
        registry, capsys, "decide", JAIL_KEY, "county_jail", "--by", "claude",
        "--name", "Example County Jail", "--note", "first",
    )  # fmt: skip
    assert status == 0


def test_change_to_private_clears_the_address(registry, capsys):
    """An institution made private loses its name and address."""
    sessions, fake = registry
    decide_jail(registry, capsys)
    calls = len(fake.calls)
    status, out, _ = run(
        registry, capsys, "change", JAIL_KEY, "private", "--by", "jstarr", client=None
    )
    assert status == 0 and out is not None
    assert (out["changed"], out["from"]) == (True, "county_jail")
    assert rows(sessions)[JAIL_KEY] == (
        "private",
        "county_jail",
        None,
        None,
        None,
        None,
        None,
        "jstarr",
        NOW,
        None,
    )
    assert len(fake.calls) == calls


def test_change_to_undecided_resets_everything(registry, capsys):
    """Put back to undecided, a key keeps only its suggestion."""
    sessions, _ = registry
    decide_jail(registry, capsys)
    status, out, _ = run(
        registry, capsys, "change", JAIL_KEY, "undecided", "--by", "jstarr"
    )
    assert status == 0 and out is not None
    assert rows(sessions)[JAIL_KEY] == ("undecided", "county_jail") + (None,) * 8
    assert out["facility"]["category"] == "undecided"


def test_change_to_another_institution_reads_the_address_again(registry, capsys):
    """A private key made an institution gets its name and address."""
    sessions, fake = registry
    run(registry, capsys, "decide", JAIL_KEY, "private", "--by", "claude")
    status, out, _ = run(
        registry,
        capsys,
        "change",
        JAIL_KEY,
        "ice",
        "--by",
        "jstarr",
        "--name",
        "Example Processing Center",
    )
    assert status == 0 and out is not None
    assert out["from"] == "private"
    assert rows(sessions)[JAIL_KEY][:7] == (
        "ice",
        "county_jail",
        "Example Processing Center",
        "500 SAMPLE AVE",
        "SAMPLEVILLE",
        "TX",
        "78000",
    )
    assert fake.calls[-1][0] == "shipments/shp_00000003"


def test_identical_change_writes_nothing(registry, capsys):
    """The same category and name is no change."""
    sessions, fake = registry
    decide_jail(registry, capsys)
    before, calls = rows(sessions), len(fake.calls)
    status, out, _ = run(
        registry, capsys, "change", JAIL_KEY, "county_jail", "--by", "jstarr",
        "--name", "Example County Jail",
    )  # fmt: skip
    assert status == 0 and out is not None
    assert out["changed"] is False
    assert out["facility"]["decided_by"] == "claude"
    assert rows(sessions) == before and len(fake.calls) == calls


def test_change_refuses_an_undecided_or_unknown_key(registry, capsys):
    """Only a decided key can be changed."""
    status, _, err = run(
        registry, capsys, "change", HOME_KEY, "private", "--by", "claude"
    )
    assert status == 3 and "not decided; use decide" in err
    status, _, err = run(
        registry, capsys, "change", "0123456789abcdef", "private", "--by", "claude"
    )
    assert status == 3 and "unknown facility key" in err


def test_show_and_list(registry, capsys):
    """show gives one row with what its labels mailed; list the decided
    rows by category, then name (none last), then key."""
    sessions, fake = registry
    decide_jail(registry, capsys)
    run(registry, capsys, "decide", HOME_KEY, "private", "--by", "claude")
    calls = len(fake.calls)
    status, out, _ = run(registry, capsys, "show", JAIL_KEY)
    assert status == 0 and out is not None
    assert out["facility"]["facility_name"] == "Example County Jail"
    assert out["facility"]["labels"] == 3
    assert out["facility"]["mailed"]["postage_cents"] == 1157
    status, _, err = run(registry, capsys, "show", "0123456789abcdef")
    assert status == 3 and "unknown facility key" in err

    with sessions() as session:
        add_facility(session, "00000000000000cc", "county_jail", facility_name="Aaa")
        add_facility(session, "00000000000000dd", "private")
        session.commit()
    status, out, _ = run(registry, capsys, "list")
    assert status == 0 and out is not None
    assert out["count"] == 5
    assert [(f["category"], f["facility_name"]) for f in out["facilities"]] == [
        ("county_jail", "Aaa"),
        ("county_jail", "Example County Jail"),
        ("county_jail", "Example County Jail"),
        ("private", None),
        ("private", None),
    ]
    assert [f["key"] for f in out["facilities"]][1:3] == [DECIDED_KEY, JAIL_KEY]
    assert [f["key"] for f in out["facilities"]][3:] == sorted(
        ["00000000000000dd", HOME_KEY]
    )
    status, out, _ = run(registry, capsys, "list", "--category", "private")
    assert out is not None and out["count"] == 2
    assert len(fake.calls) == calls


def test_no_key_exits_2_only_when_needed(registry, capsys, monkeypatch, tmp_path):
    """Reading addresses needs a production key; deciding private doesn't."""
    for name in ("EASYPOST_API_KEY", "EASYPOST_API_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    status, out, err = run(registry, capsys, "undecided", client=None)
    assert (status, out) == (2, None) and "no EasyPost key" in err
    empty = tmp_path / "key"
    empty.write_text("", encoding="utf-8")
    status, _, err = run(
        registry, capsys, "decide", JAIL_KEY, "ice", "--by", "claude", "--name",
        "X", "--key-file", str(empty), client=None,
    )  # fmt: skip
    assert status == 2 and "is empty" in err
    status, _, _ = run(
        registry, capsys, "decide", JAIL_KEY, "private", "--by", "claude", client=None
    )
    assert status == 0


def test_database_failure_exits_1_without_values(registry, capsys):
    """A database error is its class and code, on one line."""
    sessions, _ = registry
    with sessions() as session:
        session.execute(sa.text("DROP TABLE facilities"))
        session.commit()
    status, out, err = run(registry, capsys, "list")
    assert (status, out) == (1, None)
    assert err == "facility registry failed: OperationalError: SQLITE_ERROR\n"


# --- decide-batch ------------------------------------------------------------------


def run_batch(
    registry, capsys, decisions: Any, *argv: str, client: Any = "fake"
) -> tuple[int, Optional[dict], str]:
    """Run decide-batch with ``decisions`` (JSON-encoded unless bytes) on
    stdin; return as ``run`` does."""
    sessions, fake = registry
    if client == "fake":
        client = EasyPost(KEY, urlopen=fake, sleep=lambda _: None)
    data = decisions if isinstance(decisions, bytes) else json.dumps(decisions).encode()
    status = facility_registry.main(
        ["decide-batch", "--by", "claude", *argv],
        sessions=sessions,
        client=client,
        now=NOW,
        stdin=io.BytesIO(data),
    )
    out, err = capsys.readouterr()
    return status, (json.loads(out) if out else None), err


JAIL_DECISION = {
    "key": JAIL_KEY,
    "category": "county_jail",
    "name": "Example County Jail",
    "note": "named on the label",
}


def test_decide_batch_decides_each_key_as_decide_does(registry, capsys):
    """Every key decided in one run: each row as decide writes it, a private
    one with no name, address or note and no EasyPost read; exit 0."""
    sessions, fake = registry
    status, out, err = run_batch(
        registry,
        capsys,
        [JAIL_DECISION, {"key": HOME_KEY, "category": "private", "note": None}],
    )
    assert (status, err) == (0, "")
    assert out is not None
    assert out["counts"] == {"decided": 2, "refused": 0, "failed": 0}
    jail, home = out["results"]
    assert (jail["key"], jail["outcome"]) == (JAIL_KEY, "decided")
    assert jail["decided"]["facility_name"] == "Example County Jail"
    assert jail["decided"]["labels"] == 3
    assert home == {
        "key": HOME_KEY,
        "outcome": "decided",
        "decided": {
            "key": HOME_KEY,
            "category": "private",
            "suggested_category": None,
            "facility_name": None,
            "address_line": None,
            "city": None,
            "state": None,
            "zip5": None,
            "decided_by": "claude",
            "decided_at": "2026-12-04T18:00:00Z",
            "note": None,
            "first_seen_at": "2026-01-01T12:00:00Z",
            "labels": 1,
        },
    }
    assert rows(sessions)[JAIL_KEY] == (
        "county_jail",
        "county_jail",
        "Example County Jail",
        "500 SAMPLE AVE",
        "SAMPLEVILLE",
        "TX",
        "78000",
        "claude",
        NOW,
        "named on the label",
    )
    assert rows(sessions)[HOME_KEY] == (
        "private",
        None,
        None,
        None,
        None,
        None,
        None,
        "claude",
        NOW,
        None,
    )
    assert [path for path, _ in fake.calls] == ["shipments/shp_00000003"]


def test_decide_batch_reports_each_outcome(registry, capsys):
    """A key refused or failed doesn't stop the rest; each is reported, and
    the exit status is 1 when any failed."""
    sessions, _ = registry
    before = rows(sessions)
    status, out, err = run_batch(
        registry,
        capsys,
        [
            {"key": DECIDED_KEY, "category": "private"},
            {"key": LOST_KEY, "category": "ice", "name": "X"},
            {"key": ORPHAN_KEY, "category": "ice", "name": "X"},
            {"key": "0123456789abcdef", "category": "private"},
            JAIL_DECISION,
        ],
    )
    assert status == 1
    assert err == "facility registry: decide-batch: 3 refused, 1 failed\n"
    assert out is not None
    assert out["counts"] == {"decided": 1, "refused": 3, "failed": 1}
    results = out["results"]
    assert [(r["key"], r["outcome"]) for r in results] == [
        (DECIDED_KEY, "refused"),
        (LOST_KEY, "failed"),
        (ORPHAN_KEY, "refused"),
        ("0123456789abcdef", "refused"),
        (JAIL_KEY, "decided"),
    ]
    assert results[0]["error"] == "already decided; use change"
    assert results[1]["error"].startswith("GET shipment: HTTP 404")
    assert "no stored label" in results[2]["error"]
    assert results[3]["error"] == "unknown facility key"
    after = rows(sessions)
    assert after[JAIL_KEY][0] == "county_jail"
    assert {k: v for k, v in after.items() if k != JAIL_KEY} == {
        k: v for k, v in before.items() if k != JAIL_KEY
    }


def test_a_database_failure_fails_only_its_key(registry, capsys):
    """A database error after one key's row is updated rolls that decision
    back, is reported without values, and the next key is still decided."""
    sessions, _ = registry
    engine = sessions.kw["bind"]

    def fail_home(_connection, _cursor, statement, parameters, *_args):
        if statement.lstrip().upper().startswith("UPDATE FACILITIES") and (
            HOME_KEY in str(parameters)
        ):
            raise sqlite3.OperationalError("disk I/O error near 742 Secretive Ln")

    sa.event.listen(engine, "after_cursor_execute", fail_home)
    try:
        status, out, _ = run_batch(
            registry,
            capsys,
            [
                {"key": HOME_KEY, "category": "private"},
                {"key": LOST_KEY, "category": "private"},
            ],
            client=None,
        )
    finally:
        sa.event.remove(engine, "after_cursor_execute", fail_home)
    assert status == 1 and out is not None
    home, lost = out["results"]
    assert home["outcome"] == "failed"
    assert home["error"].startswith("OperationalError")
    assert "Secretive" not in json.dumps(out)
    assert lost["outcome"] == "decided"
    assert rows(sessions)[HOME_KEY][0] == "undecided"
    assert rows(sessions)[LOST_KEY][0] == "private"


def test_decide_batch_refused_without_a_failure_exits_3(registry, capsys):
    """Refused keys and no failure: exit 3, the others decided."""
    sessions, _ = registry
    status, out, err = run_batch(
        registry,
        capsys,
        [
            {"key": HOME_KEY, "category": "private"},
            {"key": DECIDED_KEY, "category": "private"},
        ],
        client=None,
    )
    assert status == 3 and "1 refused, 0 failed" in err
    assert out is not None
    assert out["counts"] == {"decided": 1, "refused": 1, "failed": 0}
    assert rows(sessions)[HOME_KEY][0] == "private"


def test_decide_batch_never_overwrites_a_decision_made_meanwhile(registry, capsys):
    """A key decided while its address was read is refused, as with decide."""
    sessions, _ = registry

    def decide_meanwhile():
        with sessions() as session:
            row = session.get(models.Facility, JAIL_KEY)
            row.category, row.decided_by, row.decided_at = "private", "other", NOW
            session.commit()

    client = StubClient(shipment(3, NOW, **JAIL), decide_meanwhile)
    status, out, _ = run_batch(registry, capsys, [JAIL_DECISION], client=client)
    assert status == 3 and out is not None
    assert out["results"][0]["error"] == "decided meanwhile; nothing written"
    assert rows(sessions)[JAIL_KEY][0] == "private"


def test_decide_batch_needs_a_key_only_for_an_institution(
    registry, capsys, monkeypatch, tmp_path
):
    """No usable key and an institution in the batch: exit 2 before any
    decision, the private ones too; a batch of private keys needs none."""
    sessions, _ = registry
    for name in ("EASYPOST_API_KEY", "EASYPOST_API_KEY_FILE"):
        monkeypatch.delenv(name, raising=False)
    before = rows(sessions)
    empty = tmp_path / "key"
    empty.write_text("", encoding="utf-8")
    batch = [{"key": HOME_KEY, "category": "private"}, JAIL_DECISION]
    status, out, err = run_batch(
        registry, capsys, batch, "--key-file", str(empty), client=None
    )
    assert (status, out) == (2, None) and "is empty" in err
    assert rows(sessions) == before
    status, _, _ = run_batch(registry, capsys, batch[:1], client=None)
    assert status == 0


BAD_BATCHES: list[Any] = [
    b"",
    b"not json",
    b"\xff",
    b"[" * 100000,
    b'{"key": "0123456789abcdef", "category": "private"}',
    b'[{"key": "0123456789abcdef", "category": ' + b"1" * 5000 + b"}]",
    [],
    [{"key": f"{n:016x}", "category": "private"} for n in range(501)],
    ["0123456789abcdef private"],
    [{"key": "0123456789ABCDEF", "category": "private"}],
    [{"key": "0123456789abcde", "category": "private"}],
    [{"key": "$(reboot)", "category": "private"}],
    [{"key": 123, "category": "private"}],
    [{"category": "private"}],
    [{"key": "0123456789abcdef"}],
    [{"key": "0123456789abcdef", "category": "undecided"}],
    [{"key": "0123456789abcdef", "category": "jail", "name": "X"}],
    [{"key": "0123456789abcdef", "category": ["private"]}],
    [{"key": "0123456789abcdef", "category": "county_jail"}],
    [{"key": "0123456789abcdef", "category": "county_jail", "name": None}],
    [{"key": "0123456789abcdef", "category": "county_jail", "name": ""}],
    [{"key": "0123456789abcdef", "category": "ice", "name": 'A "B"'}],
    [{"key": "0123456789abcdef", "category": "ice", "name": "A $B"}],
    [{"key": "0123456789abcdef", "category": "ice", "name": "A `b`"}],
    [{"key": "0123456789abcdef", "category": "ice", "name": "A'B"}],
    [{"key": "0123456789abcdef", "category": "ice", "name": "A" * 81}],
    [{"key": "0123456789abcdef", "category": "ice", "name": ["A"]}],
    [{"key": "0123456789abcdef", "category": "ice", "name": "A", "note": "x$y"}],
    [{"key": "0123456789abcdef", "category": "ice", "name": "A", "note": "x\ny"}],
    [{"key": "0123456789abcdef", "category": "ice", "name": "A", "note": ""}],
    [{"key": "0123456789abcdef", "category": "private", "name": "Somebody"}],
    [{"key": "0123456789abcdef", "category": "private", "note": "100 Example Rd"}],
    [{"key": "0123456789abcdef", "category": "private", "by": "jstarr"}],
    b'[{"key": "0123456789abcdef", "category": "ice", "category": "private"}]',
    [
        {"key": "0123456789abcdef", "category": "private"},
        {"key": "0123456789abcdef", "category": "private"},
    ],
]


@pytest.mark.parametrize("data", BAD_BATCHES)
def test_a_bad_batch_exits_64_touching_nothing(capsys, data):
    """Every decision is checked, as decide's arguments are, before the
    database or EasyPost; one bad one refuses the batch."""
    fake = FakeEasyPost()
    client = EasyPost(KEY, urlopen=fake, sleep=lambda _: None)
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    status = facility_registry.main(
        ["decide-batch", "--by", "claude"],
        sessions=no_sessions,  # type: ignore[arg-type]
        client=client,
        now=NOW,
        stdin=io.BytesIO(raw),
    )
    out, err = capsys.readouterr()
    assert (status, out) == (64, "")
    assert err.startswith("facility registry: decide-batch: ")
    assert err.count("\n") == 1 and "Somebody" not in err and "Example" not in err
    assert fake.calls == []


@pytest.mark.parametrize(
    "argv",
    [["decide-batch"], ["decide-batch", "--by", "Claude"], ["decide-batch", "x"]],
)
def test_decide_batch_bad_arguments_exit_64(capsys, argv):
    """``--by`` is required and checked; nothing else is taken."""
    status = facility_registry.main(
        argv, sessions=no_sessions, stdin=io.BytesIO(b"[]")  # type: ignore[arg-type]
    )
    assert status == 64 and "usage:" in capsys.readouterr().err


def test_one_bad_decision_writes_none_of_the_batch(registry, capsys):
    """Valid decisions before a bad one (a private key with a name) are not
    written either."""
    sessions, fake = registry
    before = rows(sessions)
    status, out, err = run_batch(
        registry,
        capsys,
        [
            {"key": HOME_KEY, "category": "private"},
            JAIL_DECISION,
            {"key": LOST_KEY, "category": "private", "name": "Somebody"},
        ],
    )
    assert (status, out) == (64, None)
    assert err == (
        "facility registry: decide-batch: decision 3: "
        "name is only for an institution, not private\n"
    )
    assert rows(sessions) == before and fake.calls == []
