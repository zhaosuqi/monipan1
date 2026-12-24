from unittest.mock import Mock
import pandas as pd
from types import SimpleNamespace
from data.db_driven_trading import DBDrivenTrader


def test_candidate_history_is_coin_only():
    def fake(um):
        t = DBDrivenTrader.__new__(DBDrivenTrader)
        t.__dict__.update(
            um=um,
            trade_engine=Mock(),
            signal_calculator=Mock(),
            logger=Mock(),
            prev_row=None,
            price_history=[],
            max_price_history=3000,
            rowList=[],
            _params_reported=True,
        )
        t.signal_calculator.calculate_open_signal.return_value = SimpleNamespace(
            action="open", side="long", reason="V5", details={}
        )
        return t

    cm, um = fake(None), fake(Mock())
    for i in range(3):
        for t in [cm, um]:
            t.process_new_data(dict(open_time=f"2026-01-01 00:0{i}:00+00:00", close=80000 + i))
    assert cm.price_history == um.price_history == [80000, 80001, 80002]
    assert cm.rowList == um.rowList and um.um.offer_signal.call_count == 3
    assert not um.trade_engine.process_tick.called
    assert cm.trade_engine.process_tick.call_count == 3
    assert um.um.offer_signal.call_args.kwargs["start"] == int(
        pd.Timestamp("2026-01-01T00:02:00Z").timestamp() * 1000
    )


def test_shadow_constructor_has_no_private_calls(monkeypatch, tmp_path):
    from core.config import config
    from data import db_driven_trading as db
    from trade_module import usdm_runtime as runtime

    monkeypatch.setattr(config, "data_dir", tmp_path)
    for k, v in dict(
        TRADE_MARKET="USD_M", TRADE_SYMBOL="BTCUSDT", MARGIN_ASSET="USDT", UM_MODE="shadow"
    ).items():
        monkeypatch.setenv(k, v)
    bad = Mock(side_effect=AssertionError("unexpected private API"))
    monkeypatch.setattr(runtime, "create_usdm_exchange", bad)
    monkeypatch.setattr(db, "TradeEngine", bad)
    t = DBDrivenTrader()
    try:
        assert t.mode == "shadow"
        assert t.config_reloader.feishu_bot is None
        t._export_params()
        assert not (tmp_path / "running_signal_params.json").exists()
        assert not bad.called
    finally:
        t.um.stop()


def test_real_v5_with_controlled_thresholds(monkeypatch):
    """Exercise a positive V5 candidate with the project's permissive fixture."""
    from test_signal_v5_new_filters import _permissive_config
    from signal_module.signal_calculator import SignalCalculator
    from signal_module import time_rolling_mean

    _permissive_config(monkeypatch)

    def run(um):
        monkeypatch.setattr(time_rolling_mean, "_tracker_instance", None)
        t = DBDrivenTrader.__new__(DBDrivenTrader)
        t.__dict__.update(
            um=um,
            trade_engine=Mock(),
            signal_calculator=SignalCalculator(),
            logger=Mock(),
            prev_row=None,
            price_history=[],
            max_price_history=3000,
            rowList=[],
            _params_reported=True,
        )
        for minute in range(3):
            row = dict(
                open_time=f"2026-01-01 00:0{minute}:00+00:00",
                close_time=f"2026-01-01 00:0{minute}:59+00:00",
                close=80100,
                high=80130,
                low=80070,
                open=80100,
                volume=1,
            )
            for period in ("15m", "1h", "4h", "1d"):
                for name in ("macd", "dif", "dea", "j_"):
                    row[name + period] = 0.0
            t.process_new_data(row)
        return t

    coin = run(None)
    um = run(Mock())
    expected = []
    for c in coin.trade_engine.process_tick.call_args_list:
        sig = c.kwargs["signal"]
        if sig:
            expected.append((c.kwargs["ts"].value // 1_000_000, sig.side, sig.reason))
    actual = [
        (c.kwargs["start"], c.kwargs["side"], c.kwargs["reason"])
        for c in um.um.offer_signal.call_args_list
    ]
    assert actual == expected and len(actual) > 0
