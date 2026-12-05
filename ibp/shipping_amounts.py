"""Packages, weight and postage of a set of labels, and how they are shown.

Sums are exact integers (tenths of an ounce, cents), so the sums of parts
equal their totals exactly; display strings are computed from them only at
the end, rounded half up (``rounded``), with thousands separators. A
string whose divisor would be 0 (an average of no packages) is None.
"""

import dataclasses
import decimal
from typing import Any, Optional

TENTHS_PER_POUND = 160


def tenths_of_ounce(weight_oz: Optional[float]) -> int:
    """A label's weight in whole tenths of an ounce, rounded half up; no
    weight counts as 0."""
    if weight_oz is None:
        return 0
    return int(
        (decimal.Decimal(str(weight_oz)) * 10).quantize(
            decimal.Decimal(1), rounding=decimal.ROUND_HALF_UP
        )
    )


def round_half_up(numerator: int, denominator: int, places: int) -> int:
    """``numerator / denominator`` in units of ``10 ** -places``, rounded
    half away from zero, exactly (no float or decimal division)."""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    scaled = numerator * 10**places
    quotient, remainder = divmod(abs(scaled), denominator)
    if 2 * remainder >= denominator:
        quotient += 1
    return -quotient if scaled < 0 else quotient


def _text(units: int, places: int) -> str:
    """``units`` of ``10 ** -places`` as text with thousands separators."""
    return f"{decimal.Decimal(units).scaleb(-places):,.{places}f}"


def rounded(numerator: int, denominator: int, places: int) -> Optional[str]:
    """``numerator / denominator`` rounded half up to ``places`` decimals
    (``"1,234.5"``), or None if ``denominator`` is 0."""
    if denominator == 0:
        return None
    return _text(round_half_up(numerator, denominator, places), places)


def signed(numerator: int, denominator: int, places: int) -> str:
    """A change, rounded like ``rounded``, with an explicit ``+`` or ``-``;
    one that rounds to zero is unsigned (``"0"``, ``"0.0"``, ``"0.00"``)."""
    units = round_half_up(numerator, denominator, places)
    if units == 0:
        return _text(0, places)
    return f"+{_text(units, places)}" if units > 0 else _text(units, places)


@dataclasses.dataclass
class Totals:
    """Packages, weight (tenths of an ounce) and postage (cents)."""

    packages: int = 0
    weight_tenths_oz: int = 0
    postage_cents: int = 0

    def add(self, weight_oz: Optional[float], cost_cents: Optional[int]) -> None:
        """Count one label (no weight or postage counts as 0)."""
        self.packages += 1
        self.weight_tenths_oz += tenths_of_ounce(weight_oz)
        self.postage_cents += cost_cents or 0

    def __add__(self, other: "Totals") -> "Totals":
        return Totals(
            self.packages + other.packages,
            self.weight_tenths_oz + other.weight_tenths_oz,
            self.postage_cents + other.postage_cents,
        )

    def lite(self) -> dict[str, Any]:
        """The integers with the total weight in pounds and postage in
        dollars."""
        return {
            "packages": self.packages,
            "weight_tenths_oz": self.weight_tenths_oz,
            "postage_cents": self.postage_cents,
            "weight_lb": rounded(self.weight_tenths_oz, TENTHS_PER_POUND, 1),
            "postage": rounded(self.postage_cents, 100, 2),
        }

    def amount(self) -> dict[str, Any]:
        """``lite`` with the averages per package and the postage per pound."""
        return {
            **self.lite(),
            "avg_lb": rounded(
                self.weight_tenths_oz, TENTHS_PER_POUND * self.packages, 1
            ),
            "avg_postage": rounded(self.postage_cents, 100 * self.packages, 2),
            "postage_per_lb": rounded(
                self.postage_cents * TENTHS_PER_POUND, 100 * self.weight_tenths_oz, 2
            ),
        }
