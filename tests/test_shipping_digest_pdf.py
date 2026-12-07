"""The shipping digest's PDF, rendered from digests of invented labels."""

# pylint: disable=redefined-outer-name,unused-import

import copy
import io
import json
import os
from pathlib import Path
from typing import Any, Iterable

import pytest
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.platypus import Flowable, KeepTogether, Paragraph, Table

from ibp import shipping_digest_pdf
from ibp.shipping_amounts import Totals
from ibp.shipping_digest_pdf import (
    BODY_SIZE,
    BOLD,
    FONT,
    PADDING,
    NotADigest,
    check,
    render,
    story,
)

from .test_shipping_digest import (
    JAIL_KEY,
    digest,
    mailed,
    reader,
    seed_destinations,
)


@pytest.fixture
def november(api_db, reader) -> dict[str, Any]:
    """A digest with a label on every line, a return and an unused label."""
    with api_db() as session:
        seed_destinations(session)
        mailed(
            session,
            "2026-10-20T18:00",
            facility_key=JAIL_KEY,
            events=(("2026-11-20T18:00", "return_to_sender"),),
        )
        mailed(
            session,
            "2026-10-21T18:00",
            facility_key=JAIL_KEY,
            events=(("2026-11-21T18:00", "return_to_sender"),),
        )
        mailed(
            session,
            "2026-11-13T18:00",
            refund_status="refunded",
            ever_scanned=False,
            tracker_status="pre_transit",
        )
        session.commit()
    return digest(reader)


def texts(flowables: Iterable[Any]) -> list[str]:
    """The plain text of every paragraph in ``flowables``, in order, tables
    and kept-together groups included."""
    found: list[str] = []
    for item in flowables:
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, Paragraph):
            found.append(item.getPlainText())
        elif isinstance(item, KeepTogether):
            found += texts(item._content)  # pylint: disable=protected-access
        elif isinstance(item, Table):
            for row in item._cellvalues:  # pylint: disable=protected-access
                found += texts(row)
        elif isinstance(item, (list, tuple)):
            found += texts(item)
    return found


def text(found: dict[str, Any]) -> str:
    """All of the PDF's text, one paragraph a line."""
    return "\n".join(texts(story(found)))


def test_a_digest_renders_to_one_pdf(november):
    """The PDF is a PDF, titled by the month, and the same every time."""
    pdf = render(november)
    assert pdf.startswith(b"%PDF-")
    assert pdf.rstrip().endswith(b"%%EOF")
    assert b"Shipping digest: November 2026" in pdf
    assert render(copy.deepcopy(november)) == pdf


def test_the_figures_are_copied_as_they_are(november):
    """Every figure the PDF shows is the digest's own string."""
    shown = text(november)
    mailed_ = november["mailed"]
    for value in (mailed_["weight_lb"], mailed_["postage"], mailed_["postage_per_lb"]):
        assert value in shown
    for line in ("federal", "county_jail", "ice", "everywhere_else"):
        amount = november["lines"][line]
        assert f"{amount['weight_lb']} lb" in shown
        assert f"${amount['postage']}" in shown
    sessions = mailed_["shipping_sessions"]
    assert f"${sessions['large']['avg_postage']}" in shown
    assert f"{sessions['large']['avg_lb']} lb" in shown
    assert sessions["smaller"]["count"] == 0  # every label was bought on one day
    assert "Smaller sessions\n0\n" in shown
    change = november["previous_month"]["change"]
    assert change["packages"] in shown


def test_the_wording_is_bekis(november):
    """Labels are counted as mailings, sessions are split, and there is no
    average per package in the totals."""
    shown = text(november)
    assert "Mailings (boxes and individual packages)" in shown
    assert "Large sessions" in shown
    assert "Smaller sessions" in shown
    assert "Average per package" not in shown
    assert "Texas state prisons (TDCJ): total" in shown


def test_a_figure_with_no_value_is_n_a(november):
    """A null figure is written n/a, never worked out."""
    november["lines"]["federal"]["postage_per_lb"] = None
    rows = [
        row
        for row in (
            texts(table._cellvalues[i])  # pylint: disable=protected-access
            for table in tables(story(november))
            for i in range(len(table._cellvalues))  # pylint: disable=protected-access
        )
        if row and row[0] == "Federal prisons"
    ]
    assert rows and rows[0][-1] == "n/a"


def tables(flowables: Iterable[Flowable]) -> list[Table]:
    """Every table in ``flowables``."""
    found: list[Table] = []
    for item in flowables:
        if isinstance(item, Table):
            found.append(item)
        elif isinstance(item, KeepTogether):
            found += tables(item._content)  # pylint: disable=protected-access
    return found


def test_an_empty_line_shows_0_and_nothing_else(november):
    """A line with no packages is just 0."""
    zero = Totals().amount()
    november["lines"]["ice"] = dict(zero)
    shown = text(november)
    assert "ICE detention centers\n0\n\n\n\n" in shown


def test_not_yet_sorted_appears_only_with_uncategorized_labels(november):
    """The seeded month has undecided and unkeyed labels: a Not yet sorted
    row; a month with none has no such row."""
    assert november["lines"]["uncategorized"]["packages"] > 0
    assert "Not yet sorted" in text(november)
    november["lines"]["uncategorized"]["packages"] = 0
    assert "Not yet sorted" not in text(november)


def test_unmarked_tdcj_labels_get_their_own_column(november):
    """TDCJ labels marked neither individual nor box are shown, so the
    parts add up to the total."""
    assert november["lines"]["tdcj"]["unsorted"]["packages"] > 0
    assert "Not marked" in text(november)
    november["lines"]["tdcj"]["unsorted"]["packages"] = 0
    assert "Not marked" not in text(november)


def test_per_person_postage_says_when_some_boxes_had_no_requests(november):
    """A footnote says how many boxes the per-person postage is over."""
    boxes = november["lines"]["tdcj"]["boxes"]
    boxes.update(packages=5, linked_boxes=4, postage_per_person_package="2.11")
    shown = text(november)
    assert "$2.11 *" in shown
    assert "* Over the 4 boxes with requests matched to them, of 5." in shown
    boxes.update(linked_boxes=5)
    assert "Over the" not in text(november)


def test_returns_name_only_facilities_with_two_or_more(november):
    """The returns table lists facilities with 2 or more returns."""
    found = november["returns"]
    assert found["by_facility"][0]["returns"] == 2
    assert found["by_facility"][0]["name"] in text(november)
    found["by_facility"] = [
        {"name": "Smith & Jones Unit", "line": "tdcj", "returns": 3},
        {"name": "Lone Unit", "line": "tdcj", "returns": 1},
    ]
    shown = text(november)
    assert "Smith & Jones Unit" in shown
    assert "Lone Unit" not in shown
    found["by_facility"] = [found["by_facility"][1]]
    assert "No facility returned more than one." in text(november)


def test_an_incomplete_month_says_so(november):
    """A month that may still grow says so at the top."""
    assert "may still" not in text(november)
    november["complete"] = False
    assert "may still grow" in text(november)


def test_unused_labels_are_noted(november):
    """The refunded unused labels are counted in the notes, in dollars."""
    assert "Not counted: 1 unused label refunded ($5.00)." in text(november)


def test_the_year_starts_with_the_data(november):
    """A year so far that starts after January 1 says when."""
    november["data_starts"] = "2026-03-02"
    shown = text(november)
    assert "Year so far: March 2 to November 30, 2026" in shown
    assert "The year so far starts on March 2, 2026" in shown


def test_no_table_cell_wraps(november):
    """Every table cell is one line: its column is at least as wide as the
    cell's text at the table's size, the table fits the page, and the size
    is BODY_SIZE unless that wouldn't fit."""
    november["returns"]["by_facility"] = [
        {
            "name": "Example County Sheriffs Office Detention and Corrections Center",
            "line": "county_jail",
            "returns": 2,
        }
    ]
    found = tables(story(november))
    assert len(found) >= 7
    for item in found:
        size = item.fitted_size
        cells = item._cellvalues  # pylint: disable=protected-access
        widths = item._colWidths  # pylint: disable=protected-access
        assert sum(widths) <= shipping_digest_pdf.WIDTH + 0.01
        assert shipping_digest_pdf.MIN_TABLE_SIZE <= size <= BODY_SIZE
        for number, row in enumerate(cells):
            font = BOLD if number == 0 and item.repeatRows else FONT
            assert all(isinstance(cell, str) and "\n" not in cell for cell in row)
            for cell, width in zip(row, widths):
                assert stringWidth(cell, font, size) + 2 * PADDING <= width + 0.01
    assert found[0].fitted_size == BODY_SIZE


def test_a_table_too_wide_for_the_page_is_set_smaller():
    """Cells too wide at BODY_SIZE shrink the whole table, not wrap."""
    rows = [["Example County Sheriffs Office Detention Center", "1,234.5 lb"]] * 2
    head = ["", "Mailings each", "Weight each", "Postage each", "Per pound"]
    rows = [row + ["$1,234.56"] * 3 for row in rows]
    size, widths = shipping_digest_pdf.fit(head, rows)
    assert shipping_digest_pdf.MIN_TABLE_SIZE <= size < BODY_SIZE
    assert sum(widths) <= shipping_digest_pdf.WIDTH
    assert sum(shipping_digest_pdf.natural_widths(head, rows, size + 0.5)) > (
        shipping_digest_pdf.WIDTH
    )


def test_the_pdf_holds_no_key_or_address(november):
    """Nothing but names and figures: no facility key."""
    shown = text(november)
    assert JAIL_KEY not in shown
    assert JAIL_KEY.encode() not in render(november)


# --- the command line --------------------------------------------------------------


def run(data: bytes) -> tuple[int, bytes]:
    """Run ``main`` on ``data``; its status and stdout."""
    out = io.BytesIO()
    status = shipping_digest_pdf.main(io.BytesIO(data), out)
    return status, out.getvalue()


def test_main_writes_the_pdf(november):
    """Stdin a digest, stdout its PDF."""
    status, out = run(json.dumps(november).encode())
    assert status == 0
    assert out == render(november)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not json",
        b"\xff\xfe",
        b"[]",
        b'{"schema": 1, "month": "2026-11"}',
        b'{"schema": 2}',
        b" " * (shipping_digest_pdf.MAX_INPUT + 1),
    ],
)
def test_main_refuses_what_is_not_a_digest(capsys, data):
    """Not a digest of this schema: exit 65, nothing on stdout."""
    status, out = run(data)
    assert (status, out) == (65, b"")
    assert "shipping digest pdf:" in capsys.readouterr().err


def test_a_missing_figure_is_not_a_digest(november):
    """A digest missing a figure the PDF needs is refused, not half drawn."""
    del november["lines"]["ice"]
    with pytest.raises(NotADigest):
        render(check(november))
    assert run(json.dumps(november).encode()) == (65, b"")


# --- the fixed format --------------------------------------------------------------

DATA = Path(__file__).resolve().parent / "data"
EXAMPLE = DATA / "shipping_digest_example.json"
LAYOUT = DATA / "shipping_digest_pdf_layout.txt"


def layout(flowables: Iterable[Any], depth: int = 0) -> list[str]:
    """Every paragraph (its style and text) and table (its size and cells)
    of ``flowables``, in order, a kept-together group indented."""
    lines: list[str] = []
    pad = "  " * depth
    for item in flowables:
        if isinstance(item, KeepTogether):
            lines.append(f"{pad}keep together:")
            content = item._content  # pylint: disable=protected-access
            lines += layout(content, depth + 1)
        elif isinstance(item, Paragraph):
            lines.append(
                f"{pad}{item.style.name} {item.style.fontSize}pt: {item.getPlainText()}"
            )
        elif isinstance(item, Table):
            cells = item._cellvalues  # pylint: disable=protected-access
            lines.append(
                f"{pad}table {item.fitted_size}pt, head {bool(item.repeatRows)}:"
            )
            lines += [f"{pad}  | " + " | ".join(row) for row in cells]
        else:
            lines.append(f"{pad}{type(item).__name__}")
    return lines


def test_the_format_is_fixed():
    """The PDF of a fixed, invented digest is laid out exactly as recorded
    in tests/data/shipping_digest_pdf_layout.txt: wording, order, styles,
    sizes, every cell, and its page count. The format is fixed on purpose
    (Beki's markup, 2026-12-07): change it only when asked, and then record
    the new layout with IBP_UPDATE_LAYOUT=1 and review its diff."""
    found = check(json.loads(EXAMPLE.read_text()))
    pages = render(found).count(b"/Type /Page\n")
    text = "\n".join([f"pages: {pages}", *layout(story(found))]) + "\n"
    if os.environ.get("IBP_UPDATE_LAYOUT") == "1":
        LAYOUT.write_text(text)
    assert text == LAYOUT.read_text()
