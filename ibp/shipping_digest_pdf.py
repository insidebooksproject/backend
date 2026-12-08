"""One month's shipping digest as a PDF, for Beki.

Run as ``python -m ibp.shipping_digest_pdf`` (on ibp-server through
``ibp-shipping-digest pdf``, by the ``/ibp-shipping-digest`` skill): stdin is
the JSON document ``python -m ibp.shipping_digest`` printed, stdout the PDF.
Rendering it from that document, rather than from the database, means the
PDF shows exactly the figures the session checked.

Every figure is copied from the document as it is: the digest has already
rounded and formatted it, so nothing here adds, divides or rounds a value
of the month. A ``null`` figure (its divisor was 0) is written ``n/a``.
The PDF shows less than the document holds: Beki and Janis asked for a
digest simple enough to present to the collective (2026-12-07), so it
leaves out the shipping sessions, the mixed count of boxes and individual
packages, and what the figures leave out.
The output is deterministic (ReportLab's invariant mode): the same document
always gives the same bytes.

The document holds no facility key, address line or recipient, and neither
does the PDF: names appear only for units and decided institutions.

Exit status: 0 ok; 1 a failure while rendering (one line on stderr); 65
stdin is not a digest this renderer knows (bad JSON, another ``schema``, a
missing figure, or over ``MAX_INPUT`` bytes).
"""

import datetime
import io
import json
import sys
from typing import Any, BinaryIO, Optional
from xml.sax.saxutils import escape

from reportlab.lib import colors  # type: ignore[import]
from reportlab.lib.enums import TA_LEFT  # type: ignore[import]
from reportlab.lib.pagesizes import LETTER  # type: ignore[import]
from reportlab.lib.styles import ParagraphStyle  # type: ignore[import]
from reportlab.lib.units import inch  # type: ignore[import]
from reportlab.pdfbase.pdfmetrics import stringWidth  # type: ignore[import]
from reportlab.platypus import (  # type: ignore[import]
    Flowable,
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from .shipping_digest import SCHEMA

OK = 0
FAILED = 1
DATA_ERROR = 65

# The largest digest accepted on stdin (a real one is a few kilobytes).
MAX_INPUT = 1 << 20
# How many facilities the Returns section names, of those with 2 or more.
TOP_RETURNS = 5

ORGANISATION = "Inside Books Project"
FONT = "Helvetica"
BOLD = "Helvetica-Bold"
# Large print: its readers asked for it.
BODY_SIZE = 14
# A table whose widest cells don't fit the page on one line at BODY_SIZE is
# set smaller, down to this; its cells never wrap.
MIN_TABLE_SIZE = 9
TABLE_SIZE_STEP = 0.5
PADDING = 6
INK = colors.HexColor("#1f2933")
MUTED = colors.HexColor("#5f6b7a")
ACCENT = colors.HexColor("#2f4b6e")
RULE = colors.HexColor("#c8ced6")
SHADE = colors.HexColor("#eef1f5")
MARGIN = 0.75 * inch
WIDTH = LETTER[0] - 2 * MARGIN


class NotADigest(ValueError):
    """Stdin is not a digest this renderer knows."""


# --- text ---------------------------------------------------------------------


STYLES = {
    "org": ParagraphStyle(
        "org", fontName=BOLD, fontSize=11, leading=14, textColor=MUTED
    ),
    "title": ParagraphStyle(
        "title", fontName=BOLD, fontSize=26, leading=32, textColor=INK
    ),
    "subtitle": ParagraphStyle(
        "subtitle", fontName=FONT, fontSize=BODY_SIZE - 1, leading=17, textColor=MUTED
    ),
    "heading": ParagraphStyle(
        "heading",
        fontName=BOLD,
        fontSize=BODY_SIZE + 3,
        leading=BODY_SIZE + 8,
        textColor=ACCENT,
        spaceBefore=18,
        spaceAfter=4,
    ),
    "explain": ParagraphStyle(
        "explain",
        fontName=FONT,
        fontSize=BODY_SIZE - 1,
        leading=BODY_SIZE + 3,
        textColor=MUTED,
        spaceBefore=2,
        spaceAfter=6,
    ),
    "note": ParagraphStyle(
        "note",
        fontName=FONT,
        fontSize=BODY_SIZE - 2,
        leading=BODY_SIZE + 2,
        textColor=MUTED,
        alignment=TA_LEFT,
        spaceBefore=2,
        spaceAfter=3,
    ),
    "callout": ParagraphStyle(
        "callout",
        fontName=FONT,
        fontSize=BODY_SIZE - 1,
        leading=BODY_SIZE + 3,
        textColor=INK,
        backColor=colors.HexColor("#fff4d6"),
        borderPadding=6,
        spaceBefore=10,
        spaceAfter=4,
    ),
}


def para(text: str, style: str) -> Paragraph:
    """A paragraph of plain ``text`` (escaped: a name may hold ``&``)."""
    return Paragraph(escape(text), STYLES[style])


def month_name(month: str) -> str:
    """``2026-11`` as ``November 2026``."""
    return datetime.date.fromisoformat(f"{month}-01").strftime("%B %Y")


def long_date(day: str) -> str:
    """``2026-11-30`` as ``November 30, 2026``."""
    date = datetime.date.fromisoformat(day)
    return f"{date:%B} {date.day}, {date.year}"


def date_range(first: str, last: str) -> str:
    """``January 1 to November 30, 2026`` (each year written if they
    differ)."""
    start = datetime.date.fromisoformat(first)
    end = datetime.date.fromisoformat(last)
    if start.year == end.year:
        return f"{start:%B} {start.day} to {long_date(last)}"
    return f"{long_date(first)} to {long_date(last)}"


def pounds(value: Optional[str]) -> str:
    """``1,234.5 lb``, or ``n/a``."""
    return "n/a" if value is None else f"{value} lb"


def dollars(value: Optional[str]) -> str:
    """``$1,234.56``, or ``n/a``."""
    return "n/a" if value is None else f"${value}"


def signed_dollars(value: str) -> str:
    """A signed change in dollars: ``+$12.34``, ``-$3.40``, ``$0.00``."""
    if value[:1] in "+-":
        return f"{value[0]}${value[1:]}"
    return f"${value}"


# --- tables -------------------------------------------------------------------


def natural_widths(
    head: Optional[list[str]], rows: list[list[str]], size: float
) -> list[float]:
    """Each column's width with its widest cell on one line at ``size``
    (the head in bold), padding included."""
    lines = ([(head, BOLD)] if head else []) + [(row, FONT) for row in rows]
    columns = len(lines[0][0])
    return [
        max(stringWidth(row[i], font, size) for row, font in lines) + 2 * PADDING
        for i in range(columns)
    ]


def fit(head: Optional[list[str]], rows: list[list[str]]) -> tuple[float, list[float]]:
    """The largest size, from ``BODY_SIZE`` down to ``MIN_TABLE_SIZE``, at
    which every cell fits on one line across the page, and the columns'
    widths at it (the smallest size if none fits)."""
    size: float = BODY_SIZE
    while True:
        widths = natural_widths(head, rows, size)
        if sum(widths) <= WIDTH or size <= MIN_TABLE_SIZE:
            return size, widths
        size -= TABLE_SIZE_STEP


def table(
    rows: list[list[str]],
    head: Optional[list[str]] = None,
    total: bool = False,
) -> Table:
    """A table of one-line cells, at the largest size they fit (``fit``).
    With a ``head`` it is a grid: a shaded head row, the first column on
    the left and the others right-aligned, sharing the page's spare width.
    Without, it is two columns of labels and values, both on the left.
    ``total``: the last row is a total, with a rule above it."""
    size, widths = fit(head, rows)
    spare = max(WIDTH - sum(widths), 0)
    if head:
        share = spare / (len(widths) - 1)
        widths = [widths[0]] + [width + share for width in widths[1:]]
    else:
        widths = [widths[0], widths[1] + spare]
    data = ([head] if head else []) + rows
    result = Table(data, colWidths=widths, repeatRows=1 if head else 0)
    style = [
        ("FONTNAME", (0, 0), (-1, -1), FONT),
        ("FONTSIZE", (0, 0), (-1, -1), size),
        ("LEADING", (0, 0), (-1, -1), size * 1.2),
        ("TEXTCOLOR", (0, 0), (-1, -1), INK),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), PADDING),
        ("RIGHTPADDING", (0, 0), (-1, -1), PADDING),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ("LINEBELOW", (0, 0), (-1, -2 if not head else -1), 0.5, RULE),
    ]
    if head:
        style += [
            ("FONTNAME", (0, 0), (-1, 0), BOLD),
            ("BACKGROUND", (0, 0), (-1, 0), SHADE),
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
        ]
    if total:
        style.append(("LINEABOVE", (0, -1), (-1, -1), 1, INK))
    result.setStyle(TableStyle(style))
    result.fitted_size = size
    return result


def section(
    title: str, *body: Flowable, explain: Optional[str] = None
) -> list[Flowable]:
    """A heading, an optional line saying what it counts, and its body,
    kept on one page."""
    flow: list[Flowable] = [para(title, "heading")]
    if explain:
        flow.append(para(explain, "explain"))
    for part in body:
        # A KeepTogether inside another one breaks the page before it.
        if isinstance(part, KeepTogether):
            flow += part._content  # pylint: disable=protected-access
        else:
            flow.append(part)
    return [KeepTogether(flow)]


# --- the sections -------------------------------------------------------------


def header(digest: dict[str, Any]) -> list[Flowable]:
    """The organisation, the title and what the digest covers."""
    month = month_name(digest["month"])
    generated = datetime.datetime.fromisoformat(
        digest["generated_at"].replace("Z", "+00:00")
    )
    flow: list[Flowable] = [
        para(ORGANISATION.upper(), "org"),
        para(f"Shipping digest: {month}", "title"),
        para(
            f"Postage labels bought in {month}, from IBP's shipping records "
            f"(prepared {long_date(generated.date().isoformat())}).",
            "subtitle",
        ),
    ]
    if not digest["complete"]:
        flow.append(
            para(
                "Some of this month's labels had not been scanned by the post "
                "office yet when this was prepared, so its figures may still "
                "grow a little.",
                "callout",
            )
        )
    return flow


def facts(rows: list[tuple[str, str]]) -> Table:
    """Labels and their values, two columns."""
    return table([list(row) for row in rows])


def everything(digest: dict[str, Any]) -> list[Flowable]:
    """Everything mailed: weight and postage (no count: it would add boxes
    to individual packages)."""
    mailed = digest["mailed"]
    totals = facts(
        [
            ("Weight", pounds(mailed["weight_lb"])),
            ("Postage", dollars(mailed["postage"])),
            ("Postage per pound", dollars(mailed["postage_per_lb"])),
        ]
    )
    return section("Everything we mailed", totals)


def tdcj(digest: dict[str, Any]) -> list[Flowable]:
    """TDCJ: the total, then individual packages and boxes side by side."""
    line = digest["lines"]["tdcj"]
    individual, boxes, unsorted = line["individual"], line["boxes"], line["unsorted"]
    totals = facts(
        [
            ("Weight", pounds(line["weight_lb"])),
            ("Postage", dollars(line["postage"])),
            ("Postage per pound", dollars(line["postage_per_lb"])),
        ]
    )

    def blank(part: dict[str, Any], value: str) -> str:
        return value if part["packages"] else ""

    parts = [individual, boxes]
    columns = ["", "Individual packages", "Boxes"]
    rows = [
        [
            "Mailing labels created",
            f"{individual['packages']:,}",
            f"{boxes['packages']:,}",
        ],
        [
            "Number of individual inmate packages",
            f"{individual['packages']:,}",
            f"{boxes['people_packages']:,}",
        ],
        ["Weight"] + [blank(p, pounds(p["weight_lb"])) for p in parts],
        ["Average weight each"] + [blank(p, pounds(p["avg_lb"])) for p in parts],
        ["Postage"] + [blank(p, dollars(p["postage"])) for p in parts],
        ["Average postage each"] + [blank(p, dollars(p["avg_postage"])) for p in parts],
        [
            "Postage per individual inmate package",
            blank(individual, dollars(individual["avg_postage"])),
            blank(boxes, dollars(boxes["postage_per_person_package"])),
        ],
        ["Postage per pound"] + [blank(p, dollars(p["postage_per_lb"])) for p in parts],
    ]
    explain = (
        "Individual packages: one package mailed to one person. Boxes: one "
        "box mailed to a unit, holding several individual inmate packages."
    )
    if unsorted["packages"]:
        columns.append("Not marked")
        explain += " Not marked: labels marked as neither."
        rows[0].append(f"{unsorted['packages']:,}")
        rows[1].append("")
        rows[2].append(pounds(unsorted["weight_lb"]))
        rows[3].append(pounds(unsorted["avg_lb"]))
        rows[4].append(dollars(unsorted["postage"]))
        rows[5].append(dollars(unsorted["avg_postage"]))
        rows[6].append("")
        rows[7].append(dollars(unsorted["postage_per_lb"]))
    split = KeepTogether([para(explain, "explain"), table(rows, columns)])
    return section("Texas state prisons (TDCJ): total", totals, split)


OTHER_LINES = (
    ("federal", "Federal prisons"),
    ("county_jail", "County jails"),
    ("ice", "ICE detention centers"),
    ("everywhere_else", "Everywhere else"),
)


def others(digest: dict[str, Any]) -> list[Flowable]:
    """The other destination lines (and Not yet sorted, if any)."""
    lines = digest["lines"]
    shown = list(OTHER_LINES)
    if lines["uncategorized"]["packages"]:
        shown.append(("uncategorized", "Not yet sorted"))
    rows = []
    for key, name in shown:
        line = lines[key]
        if line["packages"] == 0:
            rows.append([name, "0", "", "", ""])
            continue
        rows.append(
            [
                name,
                f"{line['packages']:,}",
                pounds(line["weight_lb"]),
                dollars(line["postage"]),
                dollars(line["postage_per_lb"]),
            ]
        )
    return section(
        "Other facilities",
        KeepTogether(
            [
                table(rows, ["", "Mailings", "Weight", "Postage", "Per pound"]),
                para("Everywhere else is mostly other states' prisons.", "note"),
            ]
        ),
    )


def returns(digest: dict[str, Any]) -> list[Flowable]:
    """The month's returns, and the places with the most."""
    found = digest["returns"]
    rows = [
        ("Mailings returned", f"{found['packages']:,}"),
    ]
    if found["packages"]:
        rows += [
            ("Weight", pounds(found["weight_lb"])),
            ("Postage we had paid on them", dollars(found["postage"])),
        ]
    body: list[Flowable] = [facts(rows)]
    top = [entry for entry in found["by_facility"] if entry["returns"] >= 2]
    if top:
        body.append(
            KeepTogether(
                [
                    Spacer(1, 10),
                    table(
                        [[e["name"], f"{e['returns']:,}"] for e in top[:TOP_RETURNS]],
                        ["Facilities with the most returns", "Returned"],
                    ),
                ]
            )
        )
    elif found["packages"]:
        body.append(para("No facility returned more than one.", "note"))
    return section(
        "Returns",
        *body,
        explain="Mailings the post office sent back to us this month, "
        "whenever we mailed them.",
    )


def compare(digest: dict[str, Any]) -> list[Flowable]:
    """This month next to the previous one, and the year so far."""
    mailed = digest["mailed"]
    before = digest["previous_month"]
    change = before["change"]
    year = digest["year_to_date"]
    start = year["from"]
    if digest["data_starts"] and digest["data_starts"] > start:
        start = digest["data_starts"]
    rows = [
        [
            month_name(digest["month"]),
            pounds(mailed["weight_lb"]),
            dollars(mailed["postage"]),
        ],
        [
            month_name(before["month"]),
            pounds(before["mailed"]["weight_lb"]),
            dollars(before["mailed"]["postage"]),
        ],
        [
            "Change",
            f"{change['weight_lb']} lb",
            signed_dollars(change["postage"]),
        ],
        [
            "Year so far",
            pounds(year["mailed"]["weight_lb"]),
            dollars(year["mailed"]["postage"]),
        ],
    ]
    return section(
        "How this month compares",
        KeepTogether(
            [
                table(rows, ["", "Weight", "Postage"], total=True),
                para(f"Year so far: {date_range(start, year['through'])}.", "note"),
            ]
        ),
    )


def notes(_digest: dict[str, Any]) -> list[Flowable]:
    """One line on how far the figures can be trusted, in Beki's words."""
    return section(
        "About these figures",
        para(
            "This data is compiled in good faith and reflects our mailing "
            "numbers as accurately as we can determine within the limits of "
            "our mailing program.",
            "note",
        ),
    )


def story(digest: dict[str, Any]) -> list[Flowable]:
    """Every flowable of the PDF, in order."""
    return [
        *header(digest),
        *everything(digest),
        *compare(digest),
        *tdcj(digest),
        *others(digest),
        *returns(digest),
        *notes(digest),
    ]


# --- the document -------------------------------------------------------------


def check(digest: Any) -> dict[str, Any]:
    """``digest`` if it is a digest of the schema this renderer knows."""
    if not isinstance(digest, dict):
        raise NotADigest("not a JSON object")
    if digest.get("schema") != SCHEMA:
        raise NotADigest(f"not a shipping digest of schema {SCHEMA}")
    return digest


def render(digest: dict[str, Any]) -> bytes:
    """The PDF of a digest (see the module docstring); ``NotADigest`` if a
    figure it needs is missing or malformed."""
    try:
        return _render(digest)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise NotADigest(f"a figure is missing or malformed ({error!r})") from error


def _render(digest: dict[str, Any]) -> bytes:
    """``render``, letting a missing figure's error through."""
    title = f"Shipping digest: {month_name(digest['month'])}"
    footer = f"{ORGANISATION} · {title}"

    def decorate(canvas, doc) -> None:
        canvas.saveState()
        canvas.setFont(FONT, 9)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 0.5 * inch, footer)
        canvas.drawRightString(LETTER[0] - MARGIN, 0.5 * inch, f"Page {doc.page}")
        canvas.restoreState()

    out = io.BytesIO()
    doc = SimpleDocTemplate(
        out,
        pagesize=LETTER,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=MARGIN,
        bottomMargin=MARGIN,
        title=title,
        author=ORGANISATION,
        subject=f"Packages, weight and postage mailed in {month_name(digest['month'])}",
        creator=ORGANISATION,
        invariant=1,
    )
    doc.build(story(digest), onFirstPage=decorate, onLaterPages=decorate)
    return out.getvalue()


def main(stdin: Optional[BinaryIO] = None, stdout: Optional[BinaryIO] = None) -> int:
    """Read a digest on stdin, write its PDF to stdout; return the exit
    status (see the module docstring). ``stdin`` and ``stdout`` (binary)
    are for tests."""
    source = stdin if stdin is not None else sys.stdin.buffer
    sink = stdout if stdout is not None else sys.stdout.buffer
    try:
        data = source.read(MAX_INPUT + 1)
        if len(data) > MAX_INPUT:
            raise NotADigest(f"over {MAX_INPUT} bytes")
        try:
            digest = json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise NotADigest("not JSON") from error
        pdf = render(check(digest))
    except NotADigest as error:
        print(f"shipping digest pdf: {error}", file=sys.stderr)
        return DATA_ERROR
    except Exception as error:  # pylint: disable=broad-exception-caught
        print(f"shipping digest pdf failed: {type(error).__name__}", file=sys.stderr)
        return FAILED
    sink.write(pdf)
    sink.flush()
    return OK


if __name__ == "__main__":
    sys.exit(main())
