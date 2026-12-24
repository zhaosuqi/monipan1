# exchange_layer/usdm_market.py
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


class BarUnavailable(Exception):
    pass


@dataclass(frozen=True)
class Bar:
    start: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


def read_closed_bar(api, start, now_ms):
    end = start + 59999
    if start % 60000 or now_ms <= end:
        raise BarUnavailable("分钟未对齐或尚未收盘")
    rows = api.futures_klines(
        symbol="BTCUSDT", interval="1m", startTime=start, endTime=end, limit=1
    )
    try:
        if not isinstance(rows, list) or len(rows) != 1:
            raise BarUnavailable("K 线缺失")
        r = rows[0]
        if len(r) < 7 or int(r[0]) != start or int(r[6]) != end:
            raise BarUnavailable("K 线时间不匹配")
        o, h, l, c = (Decimal(str(v)) for v in r[1:5])
        if not all(x.is_finite() and x > 0 for x in (o, h, l, c)):
            raise BarUnavailable("价格无效")
        if not l <= min(o, c) <= max(o, c) <= h:
            raise BarUnavailable("OHLC 不一致")
    except (TypeError, ValueError, KeyError, IndexError, InvalidOperation) as exc:
        raise BarUnavailable("K 线解析失败") from exc
    return Bar(start, o, h, l, c)


import time


class ExchangeClock:
    def __init__(self):
        self.sample = None

    def now_ms(self):
        sample = self.sample
        if sample is None or time.monotonic() - sample[0] > 300:
            return 0
        return int(sample[1] + (time.monotonic() - sample[0]) * 1000)

    def sync(self, api):
        t = time.monotonic()
        server = int(api.futures_time()["serverTime"])
        end = time.monotonic()
        if end - t > 2 or server <= 0:
            raise BarUnavailable("校时失败")
        self.sample = ((end + t) / 2, server)


class MinuteFeed:
    """Only the market worker owns the public SDK session."""

    def __init__(self, api, clock, publish):
        self.api, self.clock, self.publish = api, clock, publish
        self.last = -1
        self.retry = 1

    def poll(self):
        if not self.clock.now_ms() or time.monotonic() - self.clock.sample[0] > 120:
            self.clock.sync(self.api)
        now = self.clock.now_ms()
        minute = now // 60000 * 60000 - 60000
        if minute > self.last:
            bar = read_closed_bar(self.api, minute, now)
            if self.clock.now_ms() // 60000 * 60000 - 60000 == minute:
                self.publish(bar)
                self.last = minute
                self.retry = 1
        return min(1.0, max(0.05, (minute + 120000 - self.clock.now_ms()) / 1000))
