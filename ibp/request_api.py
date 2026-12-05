"""Request endpoints, addressed by request code.

A request's code is the text on its label, e.g. ``TEX-01234567-2``
(jurisdiction, inmate number, request index; see ``labels.parse_request_code``).
A malformed code is a 404, like an unknown one. Requests are created at
``POST /inmates/{jurisdiction}/{inmate_id}/requests`` (``ibp/api.py``), whose
response includes the code, and are edited (postmark date and action) or
deleted here.
"""

import datetime
import io
import logging
from typing import Annotated

import sqlalchemy
from fastapi import Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy.orm import selectinload

from . import clock, models, schemas, warnings
from .addresses import address_request
from .api import address_by_legacy_request_id, get_session, inmate_by_legacy_request_id
from .base import app
from .labels import (
    RequestKey,
    label_package_id,
    parse_request_code,
    render_request_label,
    render_request_label_pdf,
)

logger = logging.getLogger(__name__)

REQUEST_NOT_FOUND = "Request not found."


def request_key(code: str) -> RequestKey:
    """Parse a request code, or 404 "Request not found." if malformed."""
    key = parse_request_code(code)
    if key is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=REQUEST_NOT_FOUND)
    return key


async def load_request(session: AsyncSession, code: str, *options) -> models.Request:
    """Return the request with a request code, or 404 if malformed or unknown."""
    key = request_key(code)
    request = (
        await session.execute(
            select(models.Request)
            .where(
                models.Request.inmate_jurisdiction == key.jurisdiction,
                models.Request.inmate_id == key.inmate_id,
                models.Request.index == key.index,
            )
            .options(*options)
        )
    ).scalar_one_or_none()
    if request is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=REQUEST_NOT_FOUND)
    return request


async def update_contents_revision(
    session: AsyncSession, key: RequestKey, increment: int
) -> None:
    """Add ``increment`` to a request's ``contents_revision``, or 404.

    With ``increment=0`` it changes nothing but still takes SQLite's write
    lock, for a write that only knows later whether the contents change (see
    the module docstring of ``ibp/package_api.py``).
    """
    found = (
        await session.execute(
            sqlalchemy.update(models.Request)
            .where(
                models.Request.inmate_jurisdiction == key.jurisdiction,
                models.Request.inmate_id == key.inmate_id,
                models.Request.index == key.index,
            )
            .values(contents_revision=models.Request.contents_revision + increment)
            .returning(models.Request.index)
            .execution_options(synchronize_session=False)
        )
    ).scalar_one_or_none()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail=REQUEST_NOT_FOUND)


async def load_request_with_unit(session: AsyncSession, code: str) -> models.Request:
    """Return a request with its inmate and the inmate's unit loaded, or 404."""
    return await load_request(
        session,
        code,
        selectinload(models.Request.inmate).selectinload(models.Inmate.unit),
    )


# /requests/legacy/... is declared before /requests/{code}/... so that a
# future /requests/{code}/{suffix} route can never shadow it.
@app.get("/requests/legacy/{legacy_id}/inmate", response_model=schemas.Inmate)
async def get_inmate_by_legacy_id(
    legacy_id: int,
    session: AsyncSession = Depends(get_session),
):
    """Get the inmate of a request by its legacy request ID (``request_id``).

    For labels printed by the old system, which carry that number. Read-only.
    """
    return await inmate_by_legacy_request_id(session, legacy_id)


@app.get("/requests/legacy/{legacy_id}/address", response_model=schemas.RequestAddress)
async def get_address_by_legacy_id(
    legacy_id: int,
    session: AsyncSession = Depends(get_session),
):
    """Get the shipping address of a request by its legacy request ID.

    Behaves like ``GET /requests/{code}/address``.
    """
    return await address_by_legacy_request_id(session, legacy_id)


@app.delete("/requests/{code}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_request(
    code: str,
    contents_revision: Annotated[int | None, Query(ge=0, le=schemas.MAX_DB_INT)] = None,
    session: AsyncSession = Depends(get_session),
):
    """Delete a request. Its index is never reused.

    Without ``contents_revision``, a request with books recorded can't be
    deleted (409; delete them first). With it, the request is deleted with its
    books, but only if its ``contents_revision`` still matches (409 if the books
    changed since the caller showed them), so no book the volunteer didn't see
    is deleted. Either way, a request with any book ever registered on the
    portal (409, even after the items are deleted) can't be deleted: IBP
    can't undo a TDCJ registration. The refusals are ``books_conflict``'s,
    the registration first. A deleted request's shipment links
    (``package_shipments``) are deleted with it.

    Concurrency: the transaction's first statement is a write conditional on
    the same checks (the books' delete, or without ``contents_revision`` the
    request's), so it holds SQLite's write lock before it checks (see
    ``ibp/package_api.py``) and a concurrent item add or registration can't
    slip in between check and delete.
    """
    key = request_key(code)
    is_request = [
        models.Request.inmate_jurisdiction == key.jurisdiction,
        models.Request.inmate_id == key.inmate_id,
        models.Request.index == key.index,
    ]
    shown = (
        []
        if contents_revision is None
        else [models.Request.contents_revision == contents_revision]
    )
    async with session.begin():
        if contents_revision is not None:
            # Books first (the items reference the request), and only while
            # the request is unregistered and as shown; this is the
            # transaction's first write. If the request's delete below
            # doesn't happen, raising rolls this back.
            await session.execute(
                sqlalchemy.delete(models.PackageItem)
                .where(
                    models.PackageItem.inmate_jurisdiction == key.jurisdiction,
                    models.PackageItem.inmate_id == key.inmate_id,
                    models.PackageItem.request_index == key.index,
                    sqlalchemy.exists().where(
                        *is_request, ~has_rows(models.Registration, key), *shown
                    ),
                )
                .execution_options(synchronize_session=False)
            )
        deleted = (
            await session.execute(
                sqlalchemy.delete(models.Request)
                .where(*is_request, ~has_books(key), *shown)
                .returning(models.Request.index)
                .execution_options(synchronize_session=False)
            )
        ).scalar_one_or_none()

        if deleted is None:
            await load_request(session, code)
            raise await books_conflict(
                session, key, "deleted", shown=contents_revision is not None
            )
        # Its shipment links go with it: their ON DELETE CASCADE needs SQLite's
        # foreign keys, which are off. A link rebuild can't bring them back:
        # it copies only links whose request still exists, under the write
        # lock (``shipment_links.write_links``).
        await session.execute(
            sqlalchemy.delete(models.PackageShipment)
            .where(
                models.PackageShipment.inmate_jurisdiction == key.jurisdiction,
                models.PackageShipment.inmate_id == key.inmate_id,
                models.PackageShipment.request_index == key.index,
            )
            .execution_options(synchronize_session=False)
        )
        logger.debug("deleted request")


def has_books(key: RequestKey) -> sqlalchemy.ColumnElement[bool]:
    """Whether the request with ``key`` has books recorded, or ever had one
    registered on the portal (its ``registrations`` rows outlive the items)."""
    return sqlalchemy.or_(
        has_rows(models.PackageItem, key), has_rows(models.Registration, key)
    )


async def books_conflict(
    session: AsyncSession, key: RequestKey, refused: str, *, shown: bool = False
) -> HTTPException:
    """The 409 for a request that has books (``has_books``) and so can't be
    ``refused`` (e.g. "deleted").

    A registration is named first: deleting the items doesn't remove it, so
    "delete them first" would not help. With ``shown``, the caller offered
    to take the books it had shown along (``delete_request`` with a
    ``contents_revision``), so a refusal for any other reason means the
    books changed since they were shown.
    """
    if await session.scalar(sqlalchemy.select(has_rows(models.Registration, key))):
        return HTTPException(
            status.HTTP_409_CONFLICT,
            detail="Request has books registered on the portal, "
            f"so it can't be {refused}.",
        )
    if shown:
        return HTTPException(
            status.HTTP_409_CONFLICT,
            detail="The package's books changed since they were shown; "
            "check them and try again.",
        )
    return HTTPException(
        status.HTTP_409_CONFLICT,
        detail="Request has books recorded; delete them first.",
    )


def has_rows(
    model: type[models.PackageItem] | type[models.Registration], key: RequestKey
) -> sqlalchemy.Exists:
    """Whether ``model`` has rows for the request with ``key``."""
    return sqlalchemy.exists().where(
        model.inmate_jurisdiction == key.jurisdiction,
        model.inmate_id == key.inmate_id,
        model.request_index == key.index,
    )


def processed_after_edit(request: models.Request, action: str) -> datetime.date:
    """The processed date ``request`` has once edited to ``action``.

    A Tossed request that becomes Filled is packed now, so it gets today
    (``clock.today``, the server's zone): the derived shipment links
    (``ibp/shipment_links.py``) and the delivery latency start from the
    processed date, and the old one could link it to a box that shipped
    before it was filled. Any other edit keeps the date. Only edits use
    this: a new request's processed date comes from the client.
    """
    if (
        action == schemas.ActionEnum.FILLED.value
        and request.action != schemas.ActionEnum.FILLED.value
    ):
        return clock.today()
    return request.date_processed


@app.put("/requests/{code}", response_model=schemas.Request)
async def update_request(
    code: str,
    request_data: schemas.RequestUpdate,
    session: AsyncSession = Depends(get_session),
):
    """Edit a request's postmark date and action, e.g. to fix a mistake at
    intake without deleting it (which would orphan its printed label: its
    index is never reused). The label shows neither, so it stays valid.

    The action goes through ``models.Request.set_action`` with the inmate's
    unit now: a Tossed request that becomes Filled records it, a Filled one
    keeps what it recorded, a Tossed one has none. A Tossed request that
    becomes Filled is also processed today (``processed_after_edit``); no
    other edit changes the processed date. A Filled request with
    books can't become Tossed, under the same rules as ``delete_request``
    without a ``contents_revision`` (409: books recorded, or any ever
    registered on the portal). Saving the
    values it has changes nothing. ``contents_revision`` doesn't change: the
    package's books don't.

    Concurrency: the transaction's first statement is the request's
    ``contents_revision`` update by 0 (see ``ibp/package_api.py``), so it
    holds SQLite's write lock before it checks for books. A book added at
    once (which takes the same lock first, then checks that the request is
    Filled) either commits before the check, and the edit is refused, or
    waits and then finds the request Tossed.
    """
    key = request_key(code)
    async with session.begin():
        await update_contents_revision(session, key, 0)
        request = await load_request(session, code, selectinload(models.Request.inmate))
        action = request_data.action.value
        if (
            request.action == schemas.ActionEnum.FILLED.value
            and action != schemas.ActionEnum.FILLED.value
            and await session.scalar(sqlalchemy.select(has_books(key)))
        ):
            raise await books_conflict(session, key, "tossed")

        request.date_postmarked = request_data.date_postmarked
        request.date_processed = processed_after_edit(request, action)
        request.set_action(action, request.inmate.unit_name)
        await session.flush()
        logger.debug("updated request")
        return schemas.Request.model_validate(request)


@app.post("/requests/{code}/validate", response_model=schemas.RequestValidationWarnings)
async def validate_request_update(
    code: str,
    request_data: schemas.RequestUpdate,
    session: AsyncSession = Depends(get_session),
):
    """Warnings for an edit of a request, before it is saved. Writes nothing.

    Like ``POST /inmates/{jurisdiction}/{inmate_id}/requests/validate``, but
    the postmark date is compared only with the inmate's requests recorded
    before this one (``warnings.request``): the warning is the one the
    request would have had if it had been recorded with this date. It also
    warns of a postmark after the processed date the edit would leave
    (``processed_after_edit``).
    """
    request = await load_request(
        session,
        code,
        selectinload(models.Request.inmate).selectinload(models.Inmate.requests),
    )
    inmate = request.inmate
    return schemas.RequestValidationWarnings(
        **warnings.inmate(inmate),
        **warnings.request(
            inmate,
            request_data.date_postmarked,
            editing=request.index,
            processed=processed_after_edit(request, request_data.action.value),
        ),
    )


@app.get("/requests/{code}/address", response_model=schemas.RequestAddress)
async def get_request_address(code: str, session: AsyncSession = Depends(get_session)):
    """Get the shipping address for a request, as shippy prints it.

    Records no lookup. If the inmate's data is stale (older than ``[warnings]
    inmates_cache_ttl``), the inmate's own provider (TDCJ or FBOP) is queried
    first and the inmate updated, so the address follows a transfer.
    ``inmate_status`` reports the outcome: ``current`` (fresh, or refreshed
    and listed), ``not_listed`` (the provider answered but has no such
    inmate, e.g. released; the stored address is returned and the inmate left
    unchanged) or ``unverified`` (the provider query failed; the stored
    address is returned). An inmate without a unit, including one the
    provider lists at a unit IBP doesn't know, cannot be addressed (409).
    """

    async def load(session: AsyncSession) -> models.Request:
        return await load_request_with_unit(session, code)

    return await address_request(session, load)


@app.get("/requests/{code}/label", response_class=Response)
async def get_request_label(code: str, session: AsyncSession = Depends(get_session)):
    """Return a PNG label image for a request (for the print server)."""
    request = await load_request_with_unit(session, code)
    image = render_request_label(request)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return Response(content=buffer.getvalue(), media_type="image/png")


@app.get("/requests/{code}/label.pdf", response_class=Response)
async def get_request_label_pdf(
    code: str, session: AsyncSession = Depends(get_session)
):
    """Return a request label as a one-page PDF sized exactly to the label.

    Browsers print a PDF at its own page size, so this is the reliable
    fallback when the print server is unavailable.
    """
    request = await load_request_with_unit(session, code)
    filename = f"{label_package_id(request)}.pdf"
    return Response(
        content=render_request_label_pdf(request),
        media_type="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )
