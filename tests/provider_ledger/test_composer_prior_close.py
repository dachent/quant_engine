from datetime import date
from decimal import Decimal

from tools.statement_nav_generation import composer_prior_close

PAGE = "Individual\n$802.91\n-0.87%\n($7.06)\ntoday\nSep 22, 2025\n\u2192\nDec 28, 2026\nDec 17, 2026\n"


def test_the_next_session_gives_the_cutoff_close() -> None:
    assert composer_prior_close(PAGE, date(2026, 12, 24)) == Decimal("809.97")
    gain = PAGE.replace("-0.87%", "+0.87%")
    assert composer_prior_close(gain, date(2026, 12, 24)) == Decimal("795.85")


def test_refused_when_a_session_or_a_trade_is_in_between() -> None:
    assert composer_prior_close(PAGE, date(2026, 12, 23)) is None
    traded = PAGE.replace("Dec 17, 2026", "Dec 28, 2026")
    assert composer_prior_close(traded, date(2026, 12, 24)) is None
