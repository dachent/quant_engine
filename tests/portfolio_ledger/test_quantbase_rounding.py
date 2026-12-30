from __future__ import annotations

from decimal import Decimal

from tools import provider_ledger as ledger

CENT = ledger._QUANTBASE_SNAPSHOT_CENT


def _closes(quantity: str, price: str, value: str) -> bool:
    q, p = Decimal(quantity), Decimal(price)
    return abs(q * p - Decimal(value)) <= CENT * 2 + ledger._quantbase_rounding_slack(
        q, p
    )


def test_two_decimal_quantity_and_price_close_but_a_wrong_share_count_does_not() -> (
    None
):
    assert _closes("1117.34", "54.00", "60330.67")  # as captured 2026-12-29
    assert not _closes("1117.54", "54.00", "60330.67")
    assert not _closes("1117.34", "54.00", "60320.00")
