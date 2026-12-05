"""Editing a request's postmark date and action (``PUT /requests/{code}``) and
the warnings for an edit (``POST /requests/{code}/validate``)."""

# pylint: disable=redefined-outer-name,unused-argument

import datetime

import pytest

from ibp import clock, models

from .shipment_helpers import add_inmate, add_unit

REQUESTS_URL = "/inmates/Texas/12345/requests"
FILLED = "TEX-00012345-0"
TOSSED = "TEX-00012345-1"

FILLED_BODY = {"date_postmarked": "2026-09-01", "action": "Filled"}
TOSSED_BODY = {"date_postmarked": "2026-09-20", "action": "Tossed"}

BOOK = {"title": "War and Peace", "author": "Tolstoy", "source": "manual"}

BOOKS_RECORDED = "Request has books recorded; delete them first."
BOOKS_REGISTERED = "Request has books registered on the portal, so it can't be tossed."


@pytest.fixture
def seeded(api_db, client):
    """A fresh Texas inmate at unit ALPHA with a Filled request (index 0) and
    a Tossed one (index 1), added through the API."""
    with api_db.begin() as session:
        add_unit(session, "ALPHA")
        add_unit(session, "BETA", street1="200 Other Way")
        inmate = add_inmate(session, 12345, "ALPHA")
        inmate.datetime_fetched = datetime.datetime.now(datetime.timezone.utc)
    for body in [FILLED_BODY, TOSSED_BODY]:
        response = client.post(
            REQUESTS_URL, json={**body, "date_processed": "2026-10-02"}
        )
        assert response.status_code == 200
    return api_db


def stored(api_db, code: str) -> tuple:
    """A stored request's postmark, action, unit_name, unit_recorded and
    contents_revision (the unit's name and flag each checked on its own)."""
    index = int(code.rsplit("-", 1)[1])
    with api_db() as session:
        request = session.get(models.Request, ("Texas", 12345, index))
        assert request is not None
        return (
            request.date_postmarked.isoformat(),
            request.action,
            request.unit_name,
            request.unit_recorded,
            request.contents_revision,
        )


def edit(client, code: str, **body):
    """PUT a request edit."""
    return client.put(f"/requests/{code}", json=body)


def transfer(api_db, unit: str) -> None:
    """Move the inmate to ``unit``."""
    with api_db.begin() as session:
        session.get(models.Inmate, ("Texas", 12345)).unit_name = unit


def add_book(client, code: str = FILLED) -> dict:
    """Record a book in a request's package."""
    response = client.post(f"/requests/{code}/items", json=BOOK)
    assert response.status_code == 201, response.text
    return response.json()


# --- Editing ------------------------------------------------------------------


def test_edit_postmark(client, seeded):
    """The postmark changes; the response is the request as POST returns it."""
    response = edit(client, FILLED, date_postmarked="2026-08-30", action="Filled")
    assert response.status_code == 200
    assert response.json() == {
        "date_processed": "2026-10-02",
        "date_postmarked": "2026-08-30",
        "action": "Filled",
        "request_id": None,
        "index": 0,
        "code": FILLED,
        "contents_revision": 0,
    }
    assert stored(seeded, FILLED) == ("2026-08-30", "Filled", "ALPHA", True, 0)
    by_code = {
        request["code"]: request
        for request in client.get("/inmates/Texas/12345").json()["requests"]
    }
    assert by_code[FILLED]["date_postmarked"] == "2026-08-30"


def test_edit_by_lowercase_padded_code(client, seeded):
    """The code is read as the other /requests/{code} routes read it."""
    response = edit(
        client, "tex-12345-1", date_postmarked="2026-09-21", action="Tossed"
    )
    assert response.status_code == 200
    assert response.json()["code"] == TOSSED


@pytest.mark.parametrize("code, body", [(FILLED, FILLED_BODY), (TOSSED, TOSSED_BODY)])
def test_saving_the_same_values_is_a_noop(client, seeded, code, body):
    """Saving what the request has is a 200 and changes nothing."""
    before = stored(seeded, code)
    response = edit(client, code, **body)
    assert response.status_code == 200
    assert {key: response.json()[key] for key in body} == body
    assert stored(seeded, code) == before


def test_future_postmark_is_accepted(client, seeded):
    """A future postmark is only a warning, as when a request is added."""
    tomorrow = (clock.today() + datetime.timedelta(days=1)).isoformat()
    response = edit(client, FILLED, date_postmarked=tomorrow, action="Filled")
    assert response.status_code == 200
    assert stored(seeded, FILLED)[0] == tomorrow


# --- Action changes and the recorded unit ----------------------------------------


def test_filled_to_tossed_clears_the_unit(client, seeded):
    """A Filled request without books can be tossed; it then has no unit."""
    response = edit(client, FILLED, date_postmarked="2026-09-01", action="Tossed")
    assert response.status_code == 200
    assert response.json()["action"] == "Tossed"
    assert stored(seeded, FILLED) == ("2026-09-01", "Tossed", None, False, 0)
    assert client.get(f"/requests/{FILLED}").status_code == 409


def test_tossed_to_filled_records_the_unit_now(client, seeded):
    """A Tossed request that becomes Filled records the inmate's unit now."""
    transfer(seeded, "BETA")
    response = edit(client, TOSSED, date_postmarked="2026-09-20", action="Filled")
    assert response.status_code == 200
    assert response.json()["action"] == "Filled"
    assert stored(seeded, TOSSED) == ("2026-09-20", "Filled", "BETA", True, 0)
    assert client.get(f"/requests/{TOSSED}/items").json() == []


def test_tossed_to_filled_without_a_unit_records_none(client, seeded):
    """An inmate without a unit gives the newly Filled request none, recorded."""
    transfer(seeded, None)
    edit(client, TOSSED, date_postmarked="2026-09-20", action="Filled")
    assert stored(seeded, TOSSED) == ("2026-09-20", "Filled", None, True, 0)


def test_filled_stays_at_its_recorded_unit(client, seeded):
    """Editing a Filled request after a transfer keeps the unit it recorded."""
    transfer(seeded, "BETA")
    edit(client, FILLED, date_postmarked="2026-08-15", action="Filled")
    assert stored(seeded, FILLED) == ("2026-08-15", "Filled", "ALPHA", True, 0)


def test_tossed_stays_without_a_unit(client, seeded):
    """Editing a Tossed request's postmark leaves it without a unit."""
    edit(client, TOSSED, date_postmarked="2026-09-25", action="Tossed")
    assert stored(seeded, TOSSED) == ("2026-09-25", "Tossed", None, False, 0)


# --- The processed date ------------------------------------------------------------

PROCESSED = datetime.date(2026, 10, 2)
LATER = datetime.date(2026, 11, 15)


def processed(api_db, code: str) -> str:
    """A stored request's processed date."""
    index = int(code.rsplit("-", 1)[1])
    with api_db() as session:
        request = session.get(models.Request, ("Texas", 12345, index))
        assert request is not None
        return request.date_processed.isoformat()


@pytest.mark.parametrize("today", [PROCESSED, LATER])
def test_tossed_to_filled_is_processed_today(client, seeded, monkeypatch, today):
    """A Tossed request that becomes Filled is packed now, so it is processed
    today in the server's zone: on the day it was recorded nothing shows, on
    a later day the date moves so shipment links start from it."""
    monkeypatch.setattr(clock, "today", lambda: today)
    response = edit(client, TOSSED, date_postmarked="2026-09-20", action="Filled")
    assert response.status_code == 200
    assert response.json()["date_processed"] == today.isoformat()
    assert processed(seeded, TOSSED) == today.isoformat()


@pytest.mark.parametrize(
    "code, body",
    [
        (FILLED, {"date_postmarked": "2026-08-30", "action": "Filled"}),
        (FILLED, {"date_postmarked": "2026-09-01", "action": "Tossed"}),
        (TOSSED, {"date_postmarked": "2026-09-21", "action": "Tossed"}),
    ],
)
def test_other_edits_keep_the_processed_date(client, seeded, monkeypatch, code, body):
    """Only a Tossed request becoming Filled is processed again: Filled ->
    Filled, Filled -> Tossed and Tossed -> Tossed keep the date."""
    monkeypatch.setattr(clock, "today", lambda: LATER)
    response = edit(client, code, **body)
    assert response.status_code == 200
    assert response.json()["date_processed"] == PROCESSED.isoformat()
    assert processed(seeded, code) == PROCESSED.isoformat()


# --- Books ----------------------------------------------------------------------


def test_request_with_books_cant_be_tossed(client, seeded):
    """A request with books recorded stays Filled until they are deleted."""
    item = add_book(client)
    response = edit(client, FILLED, date_postmarked="2026-08-30", action="Tossed")
    assert response.status_code == 409
    assert response.json() == {"detail": BOOKS_RECORDED}
    assert stored(seeded, FILLED) == ("2026-09-01", "Filled", "ALPHA", True, 1)

    deleted = client.delete(f"/requests/{FILLED}/items/{item['id']}")
    assert deleted.status_code == 204
    response = edit(client, FILLED, date_postmarked="2026-08-30", action="Tossed")
    assert response.status_code == 200
    assert stored(seeded, FILLED) == ("2026-08-30", "Tossed", None, False, 2)


def test_request_with_registered_books_cant_be_tossed(client, seeded):
    """A request with a book registered on the portal is never tossed, even
    once the book is deleted; the registration is named first."""
    item = add_book(client)
    registered = client.post(
        f"/requests/{FILLED}/items/{item['id']}/registrations",
        json={"revision": item["revision"]},
    )
    assert registered.status_code == 201
    response = edit(client, FILLED, **{**FILLED_BODY, "action": "Tossed"})
    assert response.status_code == 409
    assert response.json() == {"detail": BOOKS_REGISTERED}

    deleted = client.delete(
        f"/requests/{FILLED}/items/{item['id']}", params={"confirm_registered": "true"}
    )
    assert deleted.status_code == 204
    assert client.get(f"/requests/{FILLED}/items").json() == []
    response = edit(client, FILLED, **{**FILLED_BODY, "action": "Tossed"})
    assert response.status_code == 409
    assert response.json() == {"detail": BOOKS_REGISTERED}
    assert stored(seeded, FILLED)[1:4] == ("Filled", "ALPHA", True)


def test_request_with_books_can_change_its_postmark(client, seeded):
    """Books only stop a Filled request becoming Tossed; contents_revision
    stays, as the books didn't change."""
    add_book(client)
    add_book(client)
    response = edit(client, FILLED, date_postmarked="2026-08-30", action="Filled")
    assert response.status_code == 200
    assert response.json()["contents_revision"] == 2
    assert stored(seeded, FILLED) == ("2026-08-30", "Filled", "ALPHA", True, 2)
    assert len(client.get(f"/requests/{FILLED}/items").json()) == 2


def test_book_added_while_tossing_waits_for_the_toss(client, seeded):
    """A book added between the toss's books check and its commit waits for
    the toss, then is refused: the request never ends up Tossed with a book.

    The toss is held just after its books check while the add runs (for up
    to a second). The toss's first statement took SQLite's write lock, so the
    add's own first statement waits for it; without that lock the add would
    commit in the pause and the toss would then go through.
    """
    # pylint: disable=import-outside-toplevel
    import asyncio

    import httpx
    from sqlalchemy import Engine, event
    from sqlalchemy.util import await_only

    from ibp.base import app

    async def run() -> tuple[httpx.Response, httpx.Response]:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as http:
            adds: list[asyncio.Task] = []

            async def add_during_the_pause() -> None:
                adds.append(
                    asyncio.create_task(
                        http.post(f"/requests/{FILLED}/items", json=BOOK)
                    )
                )
                await asyncio.wait(adds, timeout=1)

            def after_execute(_connection, _cursor, statement, *_args):
                # The books check is the toss's only statement on registrations.
                if "registrations" in statement and not adds:
                    await_only(add_during_the_pause())

            event.listen(Engine, "after_cursor_execute", after_execute)
            try:
                tossed = await http.put(
                    f"/requests/{FILLED}", json={**FILLED_BODY, "action": "Tossed"}
                )
            finally:
                event.remove(Engine, "after_cursor_execute", after_execute)
            assert len(adds) == 1
            return tossed, await adds[0]

    tossed, added = asyncio.run(run())
    assert tossed.status_code == 200
    assert added.status_code == 409
    assert added.json() == {"detail": "Only filled requests can have books recorded."}
    assert stored(seeded, FILLED) == ("2026-09-01", "Tossed", None, False, 0)
    with seeded() as session:
        assert session.query(models.PackageItem).count() == 0


# --- Refused edits ----------------------------------------------------------------


@pytest.mark.parametrize("method", ["put", "post"])
@pytest.mark.parametrize(
    "code", ["TEX-00012345-5", "TEX-00099999-0", "FED-00012345-0", "TEX-12345", "0"]
)
def test_unknown_request(client, seeded, method, code):
    """Unknown and malformed codes are 404s, for the edit and its warnings."""
    suffix = "/validate" if method == "post" else ""
    response = client.request(method, f"/requests/{code}{suffix}", json=FILLED_BODY)
    assert response.status_code == 404
    assert response.json() == {"detail": "Request not found."}


@pytest.mark.parametrize(
    "body",
    [
        {**FILLED_BODY, "date_processed": "2026-10-01"},
        {**FILLED_BODY, "request_id": 7},
        {**FILLED_BODY, "note": "typo"},
        {"date_postmarked": "2026-09-02"},
        {"action": "Tossed"},
        {**FILLED_BODY, "action": "Lost"},
        {**FILLED_BODY, "date_postmarked": "not a date"},
        {**FILLED_BODY, "date_postmarked": None},
        {**FILLED_BODY, "date_postmarked": 0},
        {**FILLED_BODY, "date_postmarked": 1788220800},
        {**FILLED_BODY, "date_postmarked": "1788220800"},
        {**FILLED_BODY, "date_postmarked": "2026-09-01T00:00:00"},
        {**FILLED_BODY, "date_postmarked": "2026-9-1"},
        {**FILLED_BODY, "date_postmarked": "2026-09-31"},
    ],
)
@pytest.mark.parametrize("suffix", ["", "/validate"])
def test_invalid_bodies(client, seeded, body, suffix):
    """Unknown fields (the processed date included), missing and invalid ones
    are a 422, and nothing is written. The postmark must be a YYYY-MM-DD
    string: pydantic alone would take a number or a numeric string as a Unix
    time and a timestamp as its date."""
    before = stored(seeded, FILLED)
    response = client.request(
        "put" if not suffix else "post", f"/requests/{FILLED}{suffix}", json=body
    )
    assert response.status_code == 422
    assert stored(seeded, FILLED) == before


@pytest.mark.parametrize("suffix", ["", "/validate"])
def test_iso_date_is_accepted(client, seeded, suffix):
    """A YYYY-MM-DD postmark still goes through the strict check."""
    response = client.request(
        "put" if not suffix else "post",
        f"/requests/{FILLED}{suffix}",
        json={**FILLED_BODY, "date_postmarked": "2026-08-31"},
    )
    assert response.status_code == 200
    if not suffix:
        assert stored(seeded, FILLED)[0] == "2026-08-31"


# --- Warnings for an edit ------------------------------------------------------


def validate(client, code: str, **body) -> dict:
    """The warnings for an edit."""
    response = client.post(f"/requests/{code}/validate", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_validate_leaves_the_edited_request_out(client, seeded):
    """The request isn't compared with itself, though a new request with its
    postmark would be."""
    assert validate(client, FILLED, **FILLED_BODY) == {
        "entry_age": None,
        "release": None,
        "postmarkdate": None,
    }
    new = client.post(
        f"{REQUESTS_URL}/validate", json={**FILLED_BODY, "date_processed": "2026-10-02"}
    ).json()
    assert new["postmarkdate"] == "No time has transpired since the last postmark."


def test_validate_compares_with_the_requests_recorded_before(client, seeded):
    """The edited postmark is compared with the Filled requests recorded
    before the edited one, not with itself or with a later one."""
    response = client.post(
        REQUESTS_URL,
        json={
            "date_processed": "2026-10-03",
            "date_postmarked": "2026-09-25",
            "action": "Filled",
        },
    )
    newer = response.json()["code"]
    warnings = validate(client, newer, date_postmarked="2026-09-15", action="Filled")
    assert warnings["postmarkdate"] == "Only 14 days since last postmark."
    # Nothing was recorded before the first request, so the later postmark
    # of ``newer`` doesn't make every edit of it warn.
    warnings = validate(client, FILLED, date_postmarked="2026-09-10", action="Filled")
    assert warnings["postmarkdate"] is None
    # Compared with the first request, not with ``newer`` (the same day).
    warnings = validate(client, TOSSED, date_postmarked="2026-09-25", action="Filled")
    assert warnings["postmarkdate"] == "Only 24 days since last postmark."
    warnings = validate(client, TOSSED, date_postmarked="2026-08-20", action="Filled")
    assert warnings["postmarkdate"] == (
        "There is a request with a postmark after this one."
    )


def test_validate_warns_of_a_future_postmark_and_the_inmate(client, seeded):
    """A future postmark and stale inmate data are warned about."""
    with seeded.begin() as session:
        session.get(models.Inmate, ("Texas", 12345)).datetime_fetched = None
    tomorrow = (clock.today() + datetime.timedelta(days=1)).isoformat()
    warnings = validate(client, FILLED, date_postmarked=tomorrow, action="Filled")
    assert warnings["postmarkdate"] == "The postmark date is in the future."
    assert warnings["entry_age"].startswith("Data entry for Texas inmate #00012345")


def test_validate_warns_of_a_postmark_after_processing(client, seeded, monkeypatch):
    """An edit's postmark after the request's processed date is warned about;
    a Tossed request becoming Filled is compared with today, the processed
    date the edit gives it, and a future postmark keeps its own warning."""
    monkeypatch.setattr(clock, "today", lambda: LATER)
    warnings = validate(client, FILLED, date_postmarked="2026-10-05", action="Filled")
    assert warnings["postmarkdate"] == (
        "The postmark date is after the request was processed (2026-10-02)."
    )
    warnings = validate(client, FILLED, date_postmarked="2026-10-02", action="Tossed")
    assert warnings["postmarkdate"] is None
    warnings = validate(client, TOSSED, date_postmarked="2026-10-05", action="Tossed")
    assert warnings["postmarkdate"] == (
        "The postmark date is after the request was processed (2026-10-02)."
    )
    warnings = validate(client, TOSSED, date_postmarked="2026-10-05", action="Filled")
    assert warnings["postmarkdate"] == "Only 34 days since last postmark."
    warnings = validate(client, FILLED, date_postmarked="2026-11-16", action="Filled")
    assert warnings["postmarkdate"] == "The postmark date is in the future."


def test_validate_writes_nothing(client, seeded):
    """Validating an edit doesn't make it."""
    validate(client, FILLED, date_postmarked="2026-08-01", action="Tossed")
    assert stored(seeded, FILLED) == ("2026-09-01", "Filled", "ALPHA", True, 0)
