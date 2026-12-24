from decimal import Decimal
from unittest.mock import Mock
import pytest
from exchange_layer.usdm_market import read_closed_bar, BarUnavailable


def test_closed_bar_exact_minute():
    api = Mock()
    api.futures_klines.return_value = [
        [60000, "100", "105", "99", "104", "1", 119999, "0", 1, "0", "0", "0"]
    ]
    with pytest.raises(BarUnavailable):
        read_closed_bar(api, 60000, 119999)
    api.futures_klines.assert_not_called()
    assert read_closed_bar(api, 60000, 120001).close == Decimal("104")
    api.futures_klines.assert_called_once_with(
        symbol="BTCUSDT", interval="1m", startTime=60000, endTime=119999, limit=1
    )
    with pytest.raises(BarUnavailable):
        read_closed_bar(api, 120000, 180001)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        None,
        [[0]],
        [[0, "1", "0", "1", "1", "0", 59999]],
        [[0, "NaN", "1", "1", "1", "0", 59999]],
    ],
)
def test_invalid_candle(rows):
    with pytest.raises(BarUnavailable):
        read_closed_bar(Mock(futures_klines=Mock(return_value=rows)), 0, 60000)


def test_one_request_per_closed_minute():
    from exchange_layer.usdm_market import MinuteFeed, ExchangeClock
    import time

    api = Mock()
    api.futures_klines.return_value = [[60000, "1", "1", "1", "1", "0", 119999]]
    clock = ExchangeClock()
    clock.sample = (time.monotonic(), 121000)
    publish = Mock()
    feed = MinuteFeed(api, clock, publish)
    feed.poll()
    feed.poll()
    api.futures_klines.assert_called_once()
    publish.assert_called_once()
