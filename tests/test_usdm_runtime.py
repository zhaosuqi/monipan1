from types import SimpleNamespace
from trade_module.usdm_runtime import eligible


def test_match():
    signal = SimpleNamespace(start=60000, side="long")
    bar = SimpleNamespace(start=60000)

    def ok(now):
        return eligible(
            bar, signal, now, 10000, risk_done=True, blocked=False, flat=True, ready=True
        )

    assert not ok(119999) and ok(120000) and ok(129999) and not ok(130000)
    signal.start = 0
    assert not ok(120000)


def test_shadow_exact_match_once(tmp_path):
    from unittest.mock import Mock
    from core.execution_settings import Settings
    from core.usdm_ledger import report
    from trade_module.usdm_runtime import build_um_runtime
    from exchange_layer.usdm_market import Bar
    from decimal import Decimal as D

    cfg = SimpleNamespace(
        data_dir=tmp_path,
        OPEN_TAKER_OR_MAKER="MAKER",
        OPEN_MAKER_PRICE_OFFSET=5,
        OPEN_MAKER_PRICE_RATIO=0,
    )
    rt = build_um_runtime(
        "shadow", cfg, dict(TRADE_MARKET="USD_M", TRADE_SYMBOL="BTCUSDT", MARGIN_ASSET="USDT")
    )
    rt.clock.now_ms = lambda: 121000
    rt.engine.api = Mock()
    rt.engine.api.futures_exchange_info.return_value = {
        "symbols": [
            dict(
                symbol="BTCUSDT",
                status="TRADING",
                contractType="PERPETUAL",
                marginAsset="USDT",
                baseAsset="BTC",
                filters=[
                    dict(filterType="PRICE_FILTER", tickSize=".1", minPrice="0", maxPrice="1000000")
                ],
            )
        ]
    }
    rt.warmed.set()
    rt.publish(Bar(60000, *map(D, [80035] * 4)))
    rt.advance()
    for _ in range(2):
        rt.offer_signal(60000, "long", "V5", "80000", {})
        rt.advance()
    result = report(rt.settings.path, "signals")
    assert (
        len(result) == 1
        and result[0]["limit_price"] == "80030"
        and result[0]["signal_close"] == "80000"
    )
    rt.stop()
