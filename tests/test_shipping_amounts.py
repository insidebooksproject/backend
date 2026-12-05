"""Packages, weight and postage sums and their display strings."""

import pytest

from ibp.shipping_amounts import (
    Totals,
    round_half_up,
    rounded,
    signed,
    tenths_of_ounce,
)


@pytest.mark.parametrize(
    "weight, tenths",
    [
        (None, 0),
        (0, 0),
        (16.04, 160),
        (16.05, 161),
        (16.15, 162),
        (2.25, 23),
        (48, 480),
    ],
)
def test_weight_is_rounded_to_tenths_half_up(weight, tenths):
    """Each label's weight is whole tenths, half up from its decimal text."""
    assert tenths_of_ounce(weight) == tenths


@pytest.mark.parametrize(
    "numerator, denominator, places, units",
    [
        (1, 8, 2, 13),  # 0.125
        (1, 3, 2, 33),
        (2, 3, 2, 67),
        (-1, 8, 2, -13),
        (-1, 3, 2, -33),
        (5, 10, 0, 1),
        (-5, 10, 0, -1),
        (4, 10, 0, 0),
        (0, 7, 1, 0),
    ],
)
def test_round_half_up_is_exact(numerator, denominator, places, units):
    """Halves round away from zero; nothing else is affected."""
    assert round_half_up(numerator, denominator, places) == units


def test_round_half_up_needs_a_divisor():
    """A zero divisor is an error, not a silent zero."""
    with pytest.raises(ValueError):
        round_half_up(1, 0, 1)


@pytest.mark.parametrize(
    "numerator, denominator, places, text",
    [
        (123456789, 100, 2, "1,234,567.89"),
        (197528, 160, 1, "1,234.6"),  # 1234.55
        (8, 160, 1, "0.1"),  # 0.05
        (7, 160, 1, "0.0"),
        (0, 160, 1, "0.0"),
        (5, 0, 2, None),
    ],
)
def test_rounded_text(numerator, denominator, places, text):
    """Rounded half up, with thousands separators; None without a divisor."""
    assert rounded(numerator, denominator, places) == text


@pytest.mark.parametrize(
    "numerator, denominator, places, text",
    [
        (12, 1, 0, "+12"),
        (-3, 1, 0, "-3"),
        (0, 1, 0, "0"),
        (-544, 160, 1, "-3.4"),
        (7, 160, 1, "0.0"),
        (-7, 160, 1, "0.0"),
        (123400, 100, 2, "+1,234.00"),
        (-1, 1000, 2, "0.00"),
    ],
)
def test_signed_text(numerator, denominator, places, text):
    """A change has an explicit sign unless it rounds to zero."""
    assert signed(numerator, denominator, places) == text


def test_totals_amounts():
    """Sums are integers; strings come from them, None on a zero divisor."""
    totals = Totals()
    assert totals.amount() == {
        "packages": 0,
        "weight_tenths_oz": 0,
        "postage_cents": 0,
        "weight_lb": "0.0",
        "postage": "0.00",
        "avg_lb": None,
        "avg_postage": None,
        "postage_per_lb": None,
    }
    totals.add(48.0, 557)
    totals.add(16.04, None)
    totals.add(None, 600)
    assert (totals.packages, totals.weight_tenths_oz, totals.postage_cents) == (
        3,
        640,
        1157,
    )
    assert totals.amount() == {
        "packages": 3,
        "weight_tenths_oz": 640,
        "postage_cents": 1157,
        "weight_lb": "4.0",
        "postage": "11.57",
        "avg_lb": "1.3",
        "avg_postage": "3.86",
        "postage_per_lb": "2.89",
    }
    assert set(totals.lite()) == {
        "packages",
        "weight_tenths_oz",
        "postage_cents",
        "weight_lb",
        "postage",
    }
    both = totals + Totals(1, 10, 3)
    assert (both.packages, both.weight_tenths_oz, both.postage_cents) == (4, 650, 1160)
