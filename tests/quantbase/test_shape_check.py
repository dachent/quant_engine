from tools.quantbase_shape_check import problems


def test_empty_or_gone_price_data_is_refused() -> None:
    good = {"pageProps": {"fundPriceData": {"a": [1]}, "fundStatsData": {"a": 1}}}
    empty = {"props": {"pageProps": {"fundPriceData": None, "fundStatsData": {"a": 1}}}}
    moved = {"pageProps": {"netPerformance": {"funds": [1]}}}
    assert problems([good]) == []
    assert problems([empty]) == ["fundPriceData: EMPTY"]
    assert problems([moved]) == ["fundPriceData: GONE", "fundStatsData: GONE"]
