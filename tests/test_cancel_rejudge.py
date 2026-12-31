"""撤单/挂单占位后的开仓判断语义测试：
- 不补单：历史信号/历史行不补挂开仓；
- 撤单后只按最新价格判断：撤单收尾当轮恢复 flat/ready，下一分钟用最新收盘价正常判断。
"""
from decimal import Decimal as D
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pandas as pd
import pytest

from core.execution_settings import Settings
from core.usdm_ledger import Ledger
from exchange_layer.usdm_market import Bar
from trade_module.usdm_engine import Engine
from trade_module.usdm_runtime import Runtime
from data.db_driven_trading import DBDrivenTrader


FILTERS = {
    "symbols": [
        dict(
            symbol="BTCUSDT",
            status="TRADING",
            contractType="PERPETUAL",
            marginAsset="USDT",
            baseAsset="BTC",
            filters=[
                dict(
                    filterType="PRICE_FILTER",
                    tickSize=".1",
                    minPrice="0",
                    maxPrice="1000000",
                ),
                dict(filterType="LOT_SIZE", stepSize=".001", minQty=".001", maxQty="10"),
                dict(filterType="MARKET_LOT_SIZE", stepSize=".001", minQty=".001", maxQty="10"),
                dict(filterType="MIN_NOTIONAL", notional="100"),
            ],
        )
    ]
}


class UnfilledApi:
    """模拟 MAKER 挂单一直挂在盘口未成交；非 reduceOnly 的市价/限价单不自动产生持仓。"""

    hedge = False

    def __init__(self):
        self.orders = {}
        self.pos = None
        self.client = Mock()
        self.client.futures_exchange_info.return_value = FILTERS

    def account(self, lev):
        return D(2000), D(2000)

    def balance(self):
        return D(2000), D(2000)

    def position(self):
        return self.pos

    def pending(self):
        return {
            k
            for k, v in self.orders.items()
            if v.get("status", v.get("algoStatus")) in ("NEW", "PARTIALLY_FILLED")
        }

    def lookup(self, k, c):
        return self.orders[k, c]

    def cancel(self, k, c):
        self.orders[k, c]["status" if k == "order" else "algoStatus"] = "CANCELED"

    def submit(self, k, p):
        oid = len(self.orders) + 1
        if k == "algo":
            r = dict(algoId=oid, algoStatus="NEW", clientAlgoId=p["clientAlgoId"])
            self.orders[k, p["clientAlgoId"]] = r
            return r
        r = dict(
            orderId=oid,
            symbol="BTCUSDT",
            clientOrderId=p["newClientOrderId"],
            status="NEW",
            executedQty="0",
            avgPrice="0",
            updateTime=120000,
            price=p.get("price"),
            side=p["side"],
        )
        self.orders[k, p["newClientOrderId"]] = r
        return r

    def fills(self, oid):
        return []

    def entry_orders(self):
        return [o for (k, _), o in self.orders.items() if k == "order"]


@pytest.fixture
def um_env(tmp_path):
    st = Settings("testnet", tmp_path / "u.db", 10000, "FILL_AVG", D(4000))
    cfg = NS(
        LEVERAGE=3,
        RESERVE_RATIO=0.01,
        OPEN_TAKER_OR_MAKER="MAKER",
        OPEN_MAKER_PRICE_OFFSET=0,
        OPEN_MAKER_PRICE_RATIO=0,
        OPEN_MAKER_DURATION_MINUTES=5,
        MAKER_FEE_RATE=0.0002,
        TAKER_FEE_RATE=0.0006,
        TP_LEVELS=[1.01],
        DRAWDOWN_POINTS=0.005,
        STOP_LOSS_POINTS=0.02,
        STOP_LOSS_CLOSE_POINTS=0,
        CLOSE_TIME_MINUTES=99,
    )
    ledger = Ledger(st.path)
    api = UnfilledApi()
    clock = Mock()
    clock.now_ms.return_value = 121000
    notify = Mock()
    engine = Engine(st, cfg, api, ledger, clock, notify)
    yield engine, api, clock, notify, st, ledger
    ledger.close()


def test_usdm_cancel_restores_flat_and_ready_in_same_round(um_env):
    e, api, clock, notify, _, _ = um_env
    signal = NS(start=60000, signal_close="80000", reason="V5", side="long")
    bar = Bar(60000, *map(D, ["80000"] * 4))

    e.try_open_once(signal, bar)
    assert e.state["phase"] == "ENTRY" and not e.flat and not api.pos

    # 推进到挂单超时（deadline = 121000 + 5*60000 = 421000）
    clock.now_ms.return_value = 500000
    e.reconcile()  # 只调用一次

    assert not e.active("open")
    assert e.flat and e.state["phase"] == "CLOSED"
    assert e.ready is True, "撤单收尾干净后应当轮恢复 ready"
    assert api.pos is None and not api.pending()
    assert any("开仓挂单已撤销" in str(c) for c in notify.call_args_list)


def test_usdm_no_backfill_after_cancel_only_latest_price(um_env):
    e, api, clock, notify, st, _ = um_env
    # 用确定性 reconcile 替代带 monotonic 节流的 reconcile_due
    e.reconcile_due = e.reconcile

    rt = Runtime.__new__(Runtime)
    rt.engine = e
    rt.clock = clock
    rt.settings = st
    rt.minute = e.last_bar
    rt.tried = None
    rt.expired = 0
    rt.bar = None
    rt.signal = None
    rt.warmed = Event()
    rt.warmed.set()
    rt.wake = Event()
    rt.last_signal_ms = 0
    rt.last_bar_ms = 0
    rt._last_skip_key = None

    # 1) 00:01 收到 00:00 信号（收盘 80000），挂 maker 不成交
    bar0 = Bar(60000, *map(D, ["80000"] * 4))
    rt.publish(bar0)
    rt.offer_signal(60000, "long", "V5", "80000", {})
    rt.advance()
    assert len(api.entry_orders()) == 1
    assert not e.flat

    # 2) 挂单占位期间，00:01 新信号到达（1秒后仍在TTL内），不得开第二笔
    clock.now_ms.return_value = 181000
    bar1 = Bar(120000, *map(D, ["80100"] * 4))
    rt.publish(bar1)
    rt.offer_signal(120000, "long", "V5", "80100", {})
    rt.advance()
    assert len(api.entry_orders()) == 1

    # 3) 该候选信号超过 TTL(10s)，作废，绝不事后补开
    clock.now_ms.return_value = 191000
    rt.advance()
    assert rt.tried == 120000
    assert len(api.entry_orders()) == 1

    # 4) 00:07:05（425000）超时撤单：当轮回到 flat，且不立即用旧信号补开
    clock.now_ms.return_value = 425000
    bar_latest = Bar(360000, *map(D, ["80050", "80150", "80020", "80500"]))
    rt.publish(bar_latest)
    rt.advance()
    assert e.flat and e.ready
    assert len(api.entry_orders()) == 1, "撤单时刻不得用旧信号补开新仓"

    # 5) 下一分钟新信号到达（start=360000，最新收盘 80500）：按最新 bar 收盘价正常开仓
    clock.now_ms.return_value = 427000
    rt.offer_signal(360000, "long", "V5", "80400", {})
    rt.advance()

    entries = api.entry_orders()
    assert len(entries) == 2, "最新一分钟的新信号应正常执行"
    assert D(entries[-1]["price"]) == D("80500"), "挂单价必须是最新收盘价，而非旧信号价"


def test_usdm_fresh_signal_judged_immediately_after_cancel(um_env):
    e, api, clock, notify, st, _ = um_env
    e.reconcile_due = e.reconcile

    rt = Runtime.__new__(Runtime)
    rt.engine = e
    rt.clock = clock
    rt.settings = st
    rt.minute = e.last_bar
    rt.tried = None
    rt.expired = 0
    rt.bar = None
    rt.signal = None
    rt.warmed = Event()
    rt.warmed.set()
    rt.wake = Event()
    rt.last_signal_ms = 0
    rt.last_bar_ms = 0
    rt._last_skip_key = None

    # 基于 00:00 收盘价 80000 挂单不成交
    rt.publish(Bar(60000, *map(D, ["80000"] * 4)))
    rt.offer_signal(60000, "long", "V5", "80000", {})
    rt.advance()
    assert len(api.entry_orders()) == 1

    # 到 00:07:05 撤单时，最新收盘 bar(00:06) 的新信号已经到达（价 80500），未超 TTL
    clock.now_ms.return_value = 425000
    rt.publish(Bar(360000, *map(D, ["80050", "80150", "80020", "80500"])))
    rt.offer_signal(360000, "long", "V5", "80500", {})
    rt.advance()

    entries = api.entry_orders()
    assert e.flat is False and e.state["phase"] == "ENTRY"
    assert len(entries) == 2, "撤单后若有新鲜最新信号应当场按最新价判断"
    assert D(entries[-1]["price"]) == D("80500")
    assert api.orders[("order", entries[-1]["clientOrderId"])]["status"] == "NEW"
    # 旧的那笔挂单已撤销
    assert entries[0]["status"] == "CANCELED"


def _coin_trader():
    trader = DBDrivenTrader.__new__(DBDrivenTrader)
    trader.um = None
    trader.logger = Mock()
    trader._params_reported = True
    trader.price_history = []
    trader.max_price_history = 3000
    trader.prev_row = None
    trader.rowList = []
    trader.last_processed_time = None
    trader.trade_engine = Mock()
    trader.signal_calculator = Mock(
        return_value=NS(action="open", side="long", reason="V5", details=None)
    )
    return trader


def test_coin_backlog_no_backfill_only_latest_row_executes():
    trader = _coin_trader()
    rows = [
        dict(open_time="2026-12-30 22:26:00", close=49010.0),
        dict(open_time="2026-12-30 22:27:00", close=49020.0),
        dict(open_time="2026-12-30 22:28:00", close=49030.0),
    ]

    plan = trader._plan_process_rows(rows)
    assert [execute for _, execute in plan] == [False, False, True]

    for row, execute in plan:
        trader.process_new_data(row, execute=execute)

    # 积压历史行不进入 process_tick（不开仓、不拿历史价触发平仓），只对最新一行完整判断
    assert trader.trade_engine.process_tick.call_count == 1
    call = trader.trade_engine.process_tick.call_args
    assert "allow_open" not in call.kwargs
    assert call.kwargs["row"]["close"] == 49030.0
    assert call.kwargs["ts"] == pd.to_datetime("2026-12-30 22:28:00")

    # 历史窗口与滚动状态已完整补齐，last_processed_time 不回头
    assert len(trader.rowList) == 3
    assert trader.price_history == [49010.0, 49020.0, 49030.0]
    assert trader.last_processed_time == "2026-12-30 22:28:00"
    assert trader.signal_calculator.calculate_open_signal.call_count == 3


def test_coin_single_row_and_usdm_keep_normal_behavior():
    trader = _coin_trader()
    one = [dict(open_time="2026-12-30 22:26:00", close=49010.0)]
    assert [ex for _, ex in trader._plan_process_rows(one)] == [True]

    # U 本位：异步执行器由 offer_signal 只保留最新一根，逐行原样处理
    trader.um = Mock()
    assert [ex for _, ex in trader._plan_process_rows(one * 3)] == [True, True, True]


def test_usdm_no_info_log_when_no_candidate_signal(tmp_path, caplog):
    """策略未给出候选信号（signal=None）属常态，不应打印 INFO 噪音日志。"""
    from trade_module.usdm_runtime import Runtime
    from core.execution_settings import Settings
    from trade_module.usdm_engine import Engine
    from core.usdm_ledger import Ledger

    st = Settings("testnet", tmp_path / "r.db", 10000, "FILL_AVG", D(4000))
    ledger = Ledger(st.path)
    cfg = NS()
    engine = Mock()
    engine.reconcile_due = Mock()
    engine.timeout = Mock()
    engine.ready = True
    engine.flat = True
    engine.last_bar = None
    engine.manage_existing = Mock()

    rt = Runtime.__new__(Runtime)
    rt.engine = engine
    clock = Mock()
    clock.now_ms.return_value = 181000
    rt.clock = clock
    rt.settings = st
    rt.minute = 120000
    rt.bar = Bar(120000, *map(D, ["80000"] * 4))
    rt.signal = None
    rt.tried = None
    rt._last_skip_key = None
    rt.warmed = Event()
    rt.warmed.set()

    import logging
    with caplog.at_level(logging.INFO, logger="trade_module.usdm_runtime"):
        rt.advance()

    assert not any("信号未执行原因" in r.getMessage() for r in caplog.records)
    ledger.close()
