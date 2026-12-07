"""ISBN lookup: normalization, provider parsing, Claude merge fallback, cache."""

# pylint: disable=redefined-outer-name

import asyncio
import json
from types import SimpleNamespace

import anthropic
import httpx
import pytest
import sqlalchemy
from alembic import command

from ibp import books, db_bootstrap, models

from .conftest import DROP_REQUEST_UNIT_COLUMNS, SHIPMENT_TABLES

HOBBIT = "9780547928227"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (HOBBIT, HOBBIT),
        ("978-0-547-92822-7", HOBBIT),
        ("0547928211", "9780547928210"),  # ISBN-10 converted
        ("014044913X".replace("X", "2"), "9780140449136"),
        ("080442957X", "9780804429573"),  # X check digit
        (HOBBIT + "51599", HOBBIT),  # 18-digit EAN with price add-on
        ("9780547928228", None),  # bad check digit
        ("0547928212", None),
        ("1234", None),
        ("TEX-1234-0", None),
        # Copied from a web page: left-to-right marks, no-break spaces,
        # Unicode dashes, an "ISBN-13 :" label.
        ("\u200e978-0547928227", HOBBIT),
        ("\u00a0\u00a0978\u20110547928227\u200f", HOBBIT),
        ("978\u20130\u2014547928227", HOBBIT),
        ("ISBN-13 : 978-0547928227", HOBBIT),
        ("isbn 0547928211", "9780547928210"),
        ("\ufeff9780547928227\u200b", HOBBIT),
        ("ISBN", None),
        # An ISBN-10 starting with 13 or 10 isn't read as an "ISBN-13" label.
        ("1305504917", "9781305504912"),
        ("ISBN 1305504917", "9781305504912"),
        ("ISBN: 1305504917", "9781305504912"),
        ("ISBN-10 1305504917", "9781305504912"),
        ("ISBN13 9780547928227", HOBBIT),
        ("ISBN 1005504911", "9781005504915"),
    ],
)
def test_normalize_isbn(raw, expected):
    """ISBN-10, ISBN-13 and EAN-18 normalize to ISBN-13; junk is rejected."""
    assert books.normalize_isbn(raw) == expected


def test_isbn13_to_isbn10():
    """978 ISBNs have an ISBN-10; 979 ones don't."""
    assert books.isbn13_to_isbn10("9780140449136") == "0140449132"
    assert books.isbn13_to_isbn10("9791032305690") is None


LOC_XML = """<?xml version="1.0"?>
<zs:searchRetrieveResponse xmlns:zs="http://www.loc.gov/zing/srw/">
<zs:records><zs:record><zs:recordData>
<mods xmlns="http://www.loc.gov/mods/v3">
  <titleInfo><nonSort>The </nonSort><title>hobbit</title>
    <subTitle>or, There and back again /</subTitle></titleInfo>
  <titleInfo type="uniform"><title>Ignored uniform title</title></titleInfo>
  <name type="personal" usage="primary">
    <namePart>Tolkien, J. R. R.</namePart><namePart type="date">1892-1973</namePart>
  </name>
  <name type="personal"><namePart>Illustrator, Some,</namePart></name>
  <originInfo><agent><namePart>Houghton Mifflin</namePart></agent>
    <dateIssued>2012</dateIssued></originInfo>
</mods>
</zs:recordData></zs:record></zs:records></zs:searchRetrieveResponse>"""


def test_parse_loc_mods():
    """The main title, its subtitle and the primary name are used."""
    candidate = books.parse_loc_mods(LOC_XML)
    assert candidate == books.Candidate(
        title="The hobbit: or, There and back again",
        author="J. R. R. Tolkien",
        publisher="Houghton Mifflin",
        date="2012",
    )


def test_fetch_candidates_skips_failures(monkeypatch):
    """A provider that errors or misses is left out; the rest are kept in order."""

    async def found(_client, _isbn):
        return books.Candidate(title="The Hobbit", author="J.R.R. Tolkien")

    async def missing(_client, _isbn):
        return None

    async def broken(_client, _isbn):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(
        books, "PROVIDERS", {"a": broken, "b": found, "c": missing, "d": found}
    )
    candidates = asyncio.run(books.fetch_candidates(HOBBIT))
    assert list(candidates) == ["b", "d"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # httpx's timeouts have no text: the class name is the reason.
        (httpx.ReadTimeout(""), "ReadTimeout"),
        (httpx.ConnectError("down"), "ConnectError: down"),
        (
            httpx.ConnectError("down at https://x/?key=secret&q=1"),
            "ConnectError: down at https://x/?key=<secret>&q=1",
        ),
        (ValueError("bad JSON"), "ValueError: bad JSON"),
        (
            httpx.ConnectError("at 'https://x/?q=a,b&api_key=p1,p2;p3#top'"),
            "ConnectError: at 'https://x/?q=a,b&api_key=<secret>#top'",
        ),
        (
            httpx.ConnectError("at https://x/?q=1&access_token=a,b c"),
            "ConnectError: at https://x/?q=1&access_token=<secret> c",
        ),
        # A quote inside a query value is part of it; the closing one isn't.
        (
            httpx.ConnectError("at 'https://x/?key=p1'p2\"p3&q=1'\nnext"),
            "ConnectError: at 'https://x/?key=<secret>&q=1'\nnext",
        ),
        (
            httpx.ConnectError("at 'https://x/?q=1&key=p1''"),
            "ConnectError: at 'https://x/?q=1&key=<secret>'",
        ),
    ],
)
def test_describe_error(error, expected):
    """A provider failure is its class name, then its text with keys hidden."""
    assert books.describe_error(error) == expected


def test_fetch_candidates_logs_timeout_reason(monkeypatch, caplog):
    """A timeout, whose text is empty, is still logged with a reason."""

    async def slow(_client, _isbn):
        raise httpx.ReadTimeout("")

    # Alembic's fileConfig (run by the migration tests) disables loggers that
    # already exist, this one among them.
    monkeypatch.setattr(books.logger, "disabled", False)
    monkeypatch.setattr(books, "PROVIDERS", {"openlibrary": slow})
    with caplog.at_level("WARNING", logger=books.logger.name):
        assert asyncio.run(books.fetch_candidates(HOBBIT)) == {}
    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert record.getMessage() == (
        f"openlibrary lookup of {HOBBIT} failed: ReadTimeout"
    )


def redirect_error(location, query=f"isbn:{HOBBIT}"):
    """The error httpx raises for a Google Books redirect to ``location``."""
    request = httpx.Request(
        "GET",
        "https://www.googleapis.com/books/v1/volumes",
        params={"q": query, "key": "secret-key"},
    )
    response = httpx.Response(302, headers={"Location": location}, request=request)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        response.raise_for_status()
    return caught.value


def test_fetch_candidates_logs_redirect_without_secrets(monkeypatch, caplog):
    """A redirect is logged with its class, its status and where it went,
    a token there hidden, and not the URL asked for (with our API key); the
    quotes around the URL stay paired, so the digest groups redirects to
    different places as one."""
    messages = []
    for location in ("https://x/s1/a?token=t0k1", "https://x/s2/b?token=t0k2"):

        async def redirected(_client, _isbn, location=location):
            raise redirect_error(location)

        monkeypatch.setattr(books.logger, "disabled", False)
        monkeypatch.setattr(books, "PROVIDERS", {"google": redirected})
        caplog.clear()
        with caplog.at_level("WARNING", logger=books.logger.name):
            assert asyncio.run(books.fetch_candidates(HOBBIT)) == {}
        [record] = caplog.records
        messages.append(record.getMessage())
    assert messages[0] == (
        f"google lookup of {HOBBIT} failed: HTTPStatusError: Redirect response"
        " '302 Found' to 'https://x/s1/a?token=<secret>'"
    )
    assert [m.replace("s1/a", "s2/b") for m in messages[:1]] == messages[1:]
    assert not any("googleapis" in m or "secret-key" in m for m in messages)


def test_fetch_candidates_hides_a_redirect_credential_whole(monkeypatch, caplog):
    """A credential in a redirect's query is hidden to the next ``&``, a
    comma in it included (it is part of a query value, not a separator)."""

    async def redirected(_client, _isbn):
        raise redirect_error("https://example.invalid/?key=public-id,private-part&a=1")

    monkeypatch.setattr(books.logger, "disabled", False)
    monkeypatch.setattr(books, "PROVIDERS", {"google": redirected})
    with caplog.at_level("WARNING", logger=books.logger.name):
        assert asyncio.run(books.fetch_candidates(HOBBIT)) == {}
    [record] = caplog.records
    message = record.getMessage()
    assert "public-id" not in message and "private-part" not in message
    assert "'https://example.invalid/?key=<secret>&a=1'" in message


def test_fetch_candidates_hides_a_redirect_credential_past_a_quote(monkeypatch, caplog):
    """A quote in a redirect's credential (part of the query value, as httpx
    reads it) doesn't end the part hidden, and httpx's own quotes stay paired."""

    async def redirected(_client, _isbn):
        raise redirect_error("https://example.invalid/?key=public-id'private-part&a=1")

    monkeypatch.setattr(books.logger, "disabled", False)
    monkeypatch.setattr(books, "PROVIDERS", {"google": redirected})
    with caplog.at_level("WARNING", logger=books.logger.name):
        assert asyncio.run(books.fetch_candidates(HOBBIT)) == {}
    [record] = caplog.records
    message = record.getMessage()
    assert "public-id" not in message and "private-part" not in message
    assert message.endswith("to 'https://example.invalid/?key=<secret>&a=1'")


def test_redirect_is_one_group_whatever_the_search():
    """The same redirect for a short query and a long one (a Japanese title,
    percent-encoded) is one digest group: the URL asked for is left out, so
    the digest's cut at a length falls in the same place for both."""
    # The digest's fingerprint, as test_error_digest.py loads it.
    from tests.test_error_digest import (  # pylint: disable=import-outside-toplevel
        digest,
    )

    location = "https://www.googleapis.com/books/v1/elsewhere?token=t0k1"
    messages = [
        "google title search failed: "
        + books.describe_error(redirect_error(location, query=query))
        for query in (
            "intitle:Kokoro",
            "intitle:" + "吾輩は猫である、名前はまだ無い。どこで生れたか" * 2,
        )
    ]
    assert messages[0] == messages[1]
    fingerprints = {
        digest.fingerprint("ibp-backend", None, digest.redact(m)) for m in messages
    }
    assert len(fingerprints) == 1


@pytest.mark.parametrize(
    "error",
    [
        anthropic.APITimeoutError(request=httpx.Request("POST", "https://x")),
        anthropic.APIConnectionError(request=httpx.Request("POST", "https://x")),
    ],
)
def test_ask_claude_logs_connection_error_type(monkeypatch, caplog, error):
    """A Claude connection failure names its class as well as its text."""

    class Messages:  # pylint: disable=too-few-public-methods
        """A fake ``messages`` whose ``parse`` fails."""

        async def parse(self, **_kwargs):
            """Fail."""
            raise error

    class Client:  # pylint: disable=too-few-public-methods
        """A fake ``AsyncAnthropic``."""

        def __init__(self, **_kwargs):
            self.messages = Messages()

        async def close(self):
            """Nothing to close."""

    monkeypatch.setattr(books.anthropic, "AsyncAnthropic", Client)
    monkeypatch.setattr(books, "setting", lambda option, fallback="": "sk-test")
    monkeypatch.setattr(books.logger, "disabled", False)
    with caplog.at_level("WARNING", logger=books.logger.name):
        assert asyncio.run(books.merge_with_claude(HOBBIT, {})) is None
    [record] = caplog.records
    assert record.levelname == "WARNING"
    assert record.getMessage() == (
        f"Claude merge of {HOBBIT} failed: {type(error).__name__}: {error}"
    )


CANDIDATES = {
    "isbndb": books.Candidate(title="The Hobbit (Paperback)", author="Tolkien, J.R.R."),
    "google": books.Candidate(title="The Hobbit", author="J. R. R. Tolkien"),
}


def stub_lookup(monkeypatch, merged, api_key="sk-test"):
    """Stub the providers, the Claude merge and the configured API key."""

    async def fetch(_isbn):
        return CANDIDATES

    async def merge(_isbn, _candidates):
        return merged

    monkeypatch.setattr(books, "fetch_candidates", fetch)
    monkeypatch.setattr(books, "merge_with_claude", merge)
    real_setting = books.setting
    monkeypatch.setattr(
        books,
        "setting",
        lambda option, fallback="": (
            api_key if option == "anthropic_api_key" else real_setting(option, fallback)
        ),
    )


def test_lookup_uses_claude_merge(monkeypatch):
    """Claude's merge wins and is cacheable; candidates are kept as JSON."""
    stub_lookup(
        monkeypatch,
        books.Merged(
            title="The Hobbit", author="J.R.R. Tolkien", confidence="high", notes=""
        ),
    )
    result = asyncio.run(books.lookup(HOBBIT))
    assert (result.title, result.author, result.source) == (
        "The Hobbit",
        "J.R.R. Tolkien",
        "claude",
    )
    assert result.confidence == "high" and result.cacheable
    assert set(json.loads(result.candidates)["sources"]) == {"isbndb", "google"}


def test_lookup_falls_back_uncached_when_claude_fails(monkeypatch):
    """With a key but no merge, the first provider is used and not cached."""
    stub_lookup(monkeypatch, None)
    result = asyncio.run(books.lookup(HOBBIT))
    assert (result.title, result.source, result.confidence) == (
        "The Hobbit (Paperback)",
        "isbndb",
        None,
    )
    assert not result.cacheable


def test_lookup_without_key_caches_fallback(monkeypatch):
    """Without Claude configured, the provider answer is final and cached."""
    stub_lookup(monkeypatch, None, api_key="")
    assert asyncio.run(books.lookup(HOBBIT)).cacheable


@pytest.mark.parametrize(("title", "merged"), [("The Hobbit", True), (" ", False)])
def test_merge_with_claude(monkeypatch, title, merged):
    """The merge asks Claude with the ISBN prompt; an empty title is no merge."""
    answer = books.Merged(title=title, author="", confidence="high", notes="")
    calls = []

    class Messages:  # pylint: disable=too-few-public-methods
        """A fake ``messages`` with ``parse``."""

        async def parse(self, **kwargs):
            """Record the call and answer."""
            calls.append(kwargs)
            return SimpleNamespace(parsed_output=answer, stop_reason="end_turn")

    class Client:  # pylint: disable=too-few-public-methods
        """A fake ``AsyncAnthropic``."""

        def __init__(self, **_kwargs):
            self.messages = Messages()

        async def close(self):
            """Nothing to close."""

    monkeypatch.setattr(books.anthropic, "AsyncAnthropic", Client)
    monkeypatch.setattr(books, "setting", lambda option, fallback="": "sk-test")
    result = asyncio.run(books.merge_with_claude(HOBBIT, CANDIDATES))
    assert (result == answer) is merged
    assert calls[0]["system"] == books.SYSTEM_PROMPT
    assert calls[0]["output_format"] is books.Merged


def test_clip_enforces_portal_limit():
    """Whitespace and control characters are cleaned; 100 characters max."""
    assert books.clip(" a\tb\n c ") == "a b c"
    assert len(books.clip("x" * 150)) == books.PORTAL_MAX_LENGTH


# --- Endpoint ----------------------------------------------------------------


def stub_endpoint_lookup(monkeypatch, result):
    """Make books.lookup return ``result`` and count its calls."""
    calls = []

    async def lookup(isbn):
        calls.append(isbn)
        return result

    monkeypatch.setattr(books, "lookup", lookup)
    return calls


def merged_result(cacheable=True):
    """A BookResult like a Claude merge returns."""
    return books.BookResult(
        title="The Hobbit",
        author="J.R.R. Tolkien",
        source="claude" if cacheable else "isbndb",
        confidence="high" if cacheable else None,
        candidates="{}",
        cacheable=cacheable,
    )


def test_get_book_rejects_invalid_isbn(client):
    """A bad ISBN is a 422 and never reaches the providers."""
    response = client.get("/books/9780547928228")
    assert response.status_code == 422
    assert response.json()["detail"] == "Not a valid ISBN."


def test_get_book_looks_up_and_caches(client, api_db, monkeypatch):
    """A miss is looked up (by ISBN-13) and cached; the next hit uses the cache."""
    calls = stub_endpoint_lookup(monkeypatch, merged_result())
    response = client.get("/books/0547928211")
    assert response.status_code == 200
    assert response.json() == {
        "isbn": "9780547928210",
        "title": "The Hobbit",
        "author": "J.R.R. Tolkien",
        "source": "claude",
        "confidence": "high",
    }
    assert client.get("/books/9780547928210").json()["title"] == "The Hobbit"
    assert calls == ["9780547928210"]
    with api_db() as session:
        assert session.get(models.Book, "9780547928210").source == "claude"


def test_get_book_does_not_cache_fallback(client, api_db, monkeypatch):
    """An uncacheable fallback is returned but looked up again next time."""
    calls = stub_endpoint_lookup(monkeypatch, merged_result(cacheable=False))
    assert client.get(f"/books/{HOBBIT}").json()["source"] == "isbndb"
    assert client.get(f"/books/{HOBBIT}").status_code == 200
    assert calls == [HOBBIT, HOBBIT]
    with api_db() as session:
        assert session.get(models.Book, HOBBIT) is None


def test_get_book_not_found(client, monkeypatch):
    """No provider knows the ISBN: 404."""
    stub_endpoint_lookup(monkeypatch, None)
    response = client.get(f"/books/{HOBBIT}")
    assert response.status_code == 404
    assert response.json()["detail"] == "Book not found."


# --- Migration ---------------------------------------------------------------


def table_names(url):
    """Tables in the database at ``url``."""
    engine = sqlalchemy.create_engine(url)
    try:
        return set(sqlalchemy.inspect(engine).get_table_names())
    finally:
        engine.dispose()


def test_books_migration_up_and_down(tmp_path):
    """The books migration creates the table and its downgrade drops it."""
    url = f"sqlite:///{tmp_path / 'books.db'}"
    config = db_bootstrap.build_alembic_config(url)
    command.upgrade(config, db_bootstrap.PRE_BOOKS_REVISION)
    assert "books" not in table_names(url)
    command.upgrade(config, "head")
    assert "books" in table_names(url)
    command.downgrade(config, db_bootstrap.PRE_BOOKS_REVISION)
    assert "books" not in table_names(url)


def test_bootstrap_adopts_pre_books_create_all_schema(tmp_path, monkeypatch):
    """A create_all schema from before books gets the books migration."""
    url = f"sqlite:///{tmp_path / 'prebooks.db'}"
    engine = sqlalchemy.create_engine(url)
    later = ("books", "package_items", "registrations", "upcs", *SHIPMENT_TABLES)
    tables = [t for name, t in models.Base.metadata.tables.items() if name not in later]
    models.Base.metadata.create_all(engine, tables=tables)
    with engine.begin() as connection:
        # Added after this schema's era.
        for statement in DROP_REQUEST_UNIT_COLUMNS:
            connection.execute(sqlalchemy.text(statement))
        for column in [
            "inmates.next_request_index",
            "requests.contents_revision",
            "inmates.pronouns",
            "inmates.pronouns_set_by",
            "inmates.pronouns_set_at",
        ]:
            table, name = column.split(".")
            connection.execute(
                sqlalchemy.text(f"ALTER TABLE {table} DROP COLUMN {name}")  # nosec
            )
    engine.dispose()

    monkeypatch.setattr(db_bootstrap, "get_sync_database_url", lambda: url)
    db_bootstrap.bootstrap()
    assert "books" in table_names(url)
