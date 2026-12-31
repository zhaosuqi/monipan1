"""币本位平仓盈亏计算 + U 本位飞书通知回归测试。"""
from datetime import datetime
from decimal import Decimal as D
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pandas as pd
import pytest

from core.usdm_ledger import Ledger
from trade_module.trade_engine import Position, TradeEngine
from trade_module.usdm_engine import Engine
from core.execution_settings import Settings

from test_cancel_rejudge import UnfilledApi


def _bare_engine_for_close():
    e = TradeEngine.__new__(TradeEngine)
    e.logger = Mock()
    e.trades = []
    e.realized_pnl = 0.1
    e.locked_capital = 0.0
    e.display_asset = "BTC"
    e.trade_recorder = Mock()
    e.feishu_bot = Mock()
    e.exchange = Mock()
    e.exchange.get_account_info.return_value = NS(total_wallet_balance=3.4)
    return e


def test_trade_details_filtered_by_order_id_and_retry(monkeypatch):
    monkeypatch.setattr("trade_module.trade_engine.time.sleep", lambda s: None)
    e = TradeEngine.__new__(TradeEngine)
    e.logger = Mock()
    e.exchange = Mock()

    target_trades = [
        dict(orderId=111, id=9001, commission="0.001", realizedPnl="0.04", commissionAsset="BTC"),
        dict(orderId=222, id=9002, commission="0.001", realizedPnl="-0.05", commissionAsset="BTC"),
        dict(orderId=111, id=9003, commission="0.0005", realizedPnl="0.06", commissionAsset="BTC"),
    ]
    # 第一次 userTrades 索引未就绪返回空（或只有别的订单），第二次返回目标成交
    e.exchange.get_user_trades.side_effect = [
        [dict(orderId=333, id=9000, commission="0.001", realizedPnl="1.0")],
        target_trades,
    ]

    r = e._get_order_trade_details(111)

    assert r["real_pnl_btc"] == pytest.approx(0.10), "只能汇总目标订单的盈亏"
    assert r["real_fee_btc"] == pytest.approx(0.0015), "只能汇总目标订单的手续费"
    assert r["trade_ids"] == ["9001", "9003"]
    # 不依赖服务端 orderId 过滤参数
    for c in e.exchange.get_user_trades.call_args_list:
        assert "order_id" not in c.kwargs and "orderId" not in c.kwargs


@pytest.mark.parametrize(
    "side,entry,close,expect_profit",
    [
        ("long", 50671.20, 51177.90, True),
        ("short", 51177.90, 50671.20, True),
        ("long", 51177.90, 50671.20, False),
    ],
)
def test_close_position_local_fallback_pnl_sign(side, entry, close, expect_profit):
    """未拿到成交明细时走本地估算，盈利单不能再报成约 -手续费 的亏损。"""
    e = _bare_engine_for_close()
    pos = Position(
        id="p-test",
        side=side,
        entry_price=entry,
        entry_time=pd.Timestamp("2026-12-31 00:26:00"),
        contracts=4986,
        entry_contracts=4986,
        contract_size_btc=100.0 / entry,
        tp_hit=[],
    )
    e.positions = [pos]

    e.close_position(pos, datetime(2026, 12, 31, 1, 0), close, "take_profit_final")

    kwargs = e.feishu_bot.send_close_position_notification.call_args.kwargs
    net_btc = kwargs["net_btc"]
    if expect_profit:
        assert net_btc > 0.08, f"应盈利约0.091 BTC，实际 {net_btc}"
    else:
        assert net_btc < -0.08, f"应亏损约-0.09 BTC，实际 {net_btc}"
    # 与数据库落库值一致
    rec = e.trade_recorder.record_position_close.call_args.kwargs
    assert rec["net_pnl"] == pytest.approx(kwargs["net_btc"] * close)


class FilledOnBuyApi(UnfilledApi):
    def submit(self, k, p):
        r = super().submit(k, p)
        if k == "order" and p["side"] == "BUY":
            r["status"] = "FILLED"
            r["executedQty"] = p["quantity"]
            r["avgPrice"] = "80500"
            self.pos = ("long", D(p["quantity"]), D(80500))
        return r


def test_usdm_open_notify_once_and_not_resent_after_restart(tmp_path):
    st = Settings("testnet", tmp_path / "u.db", 10000, "FILL_AVG", D(4000))
    cfg = NS(
        LEVERAGE=3, RESERVE_RATIO=0.01,
        OPEN_TAKER_OR_MAKER="MAKER", OPEN_MAKER_PRICE_OFFSET=0, OPEN_MAKER_PRICE_RATIO=0,
        OPEN_MAKER_DURATION_MINUTES=5, MAKER_FEE_RATE=0.0002, TAKER_FEE_RATE=0.0006,
        TP_LEVELS=[1.01], DRAWDOWN_POINTS=0.005, STOP_LOSS_POINTS=0.02,
        STOP_LOSS_CLOSE_POINTS=0, CLOSE_TIME_MINUTES=99,
    )
    ledger = Ledger(st.path)
    api = FilledOnBuyApi()
    clock = Mock()
    clock.now_ms.return_value = 121000
    notify = Mock()

    e = Engine(st, cfg, api, ledger, clock, notify)
    signal = NS(start=60000, signal_close="80000", reason="V5", side="long")
    from exchange_layer.usdm_market import Bar
    bar = Bar(60000, *map(D, ["80000"] * 4))

    e.try_open_once(signal, bar)
    open_msgs = [c.args[0] for c in notify.call_args_list if "开仓成交确认" in str(c.args[0])]
    assert len(open_msgs) == 1 and "80500" in open_msgs[0]

    # 模拟重启后再 reconcile，不应重发开仓通知
    notify2 = Mock()
    restarted = Engine(st, cfg, api, ledger, clock, notify2)
    restarted.reconcile()
    assert not any("开仓成交确认" in str(c.args[0]) for c in notify2.call_args_list)
    ledger.close()
