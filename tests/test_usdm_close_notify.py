from decimal import Decimal as D
from types import SimpleNamespace as NS
from unittest.mock import Mock
import pytest

from core.usdm_ledger import Ledger
from core.execution_settings import Settings
from exchange_layer.usdm_market import Bar
from trade_module.usdm_engine import Engine


class FakeApi:
    hedge = False

    def __init__(self):
        self.orders = {}
        self.pos = None
        self.client = Mock()
        self.client.futures_exchange_info.return_value = {
            "symbols": [
                dict(
                    symbol="BTCUSDT",
                    status="TRADING",
                    contractType="PERPETUAL",
                    marginAsset="USDT",
                    baseAsset="BTC",
                    filters=[
                        dict(filterType="PRICE_FILTER", tickSize=".1", minPrice="0", maxPrice="1000000"),
                        dict(filterType="LOT_SIZE", stepSize=".001", minQty=".001", maxQty="10"),
                        dict(filterType="MARKET_LOT_SIZE", stepSize=".001", minQty=".001", maxQty="10"),
                        dict(filterType="MIN_NOTIONAL", notional="100"),
                    ],
                )
            ]
        }
        self.trades_by_oid = {}

    def account(self, lev):
        return D(2000), D(2000)

    def position(self):
        return self.pos

    def pending(self):
        return {
            k for k, v in self.orders.items()
            if v.get("status", v.get("algoStatus")) in ("NEW", "PARTIALLY_FILLED")
        }

    def lookup(self, k, c):
        return self.orders[k, c]

    def cancel(self, k, c):
        self.orders[k, c]["status" if k == "order" else "algoStatus"] = "CANCELED"

    def submit(self, k, p):
        if k == "algo":
            r = dict(
                algoId=500 + len(self.orders),
                algoStatus="NEW",
                clientAlgoId=p["clientAlgoId"],
            )
            self.orders[k, p["clientAlgoId"]] = r
            return r

        if p["side"] == "BUY":
            # 开多立即成交（Maker LIMIT / Taker MARKET 在测试中统一模拟成交）
            self.pos = ("long", D(p["quantity"]), D(80000))
            r = dict(
                orderId=100 + len(self.orders),
                clientOrderId=p["newClientOrderId"],
                status="FILLED",
                executedQty=p["quantity"],
                avgPrice="80000",
                updateTime=120500,
            )
        elif p.get("type") == "LIMIT":
            # 预挂止盈 LIMIT：默认挂单不成交，由测试显式改为 FILLED
            r = dict(
                orderId=100 + len(self.orders),
                clientOrderId=p["newClientOrderId"],
                status="NEW",
                executedQty="0",
                avgPrice="0",
            )
        else:
            # 主动市价平仓
            self.pos = None
            r = dict(
                orderId=100 + len(self.orders),
                clientOrderId=p["newClientOrderId"],
                status="FILLED",
                executedQty=p["quantity"],
                avgPrice="79000",
                updateTime=130000,
            )
        self.orders[k, p["newClientOrderId"]] = r
        return r

    def fills(self, oid):
        return self.trades_by_oid.get(str(oid), [])


@pytest.fixture
def setup(tmp_path):
    st = Settings("testnet", tmp_path / "x.db", 10000, "FILL_AVG", D(4000))
    cfg = NS(
        LEVERAGE=3,
        RESERVE_RATIO=0.01,
        OPEN_TAKER_OR_MAKER="MAKER",
        OPEN_MAKER_PRICE_OFFSET=0,
        OPEN_MAKER_PRICE_RATIO=0,
        MAKER_FEE_RATE=0.0002,
        TAKER_FEE_RATE=0.0006,
        OPEN_MAKER_DURATION_MINUTES=5,
        TP_LEVELS=[1.01],
        DRAWDOWN_POINTS=0.005,
        STOP_LOSS_POINTS=0.02,
        STOP_LOSS_CLOSE_POINTS=0,
        CLOSE_TIME_MINUTES=99,
    )
    ledger = Ledger(st.path)
    api = FakeApi()
    clock = Mock()
    clock.now_ms.return_value = 121000
    notify = Mock()
    engine = Engine(st, cfg, api, ledger, clock, notify)
    signal = NS(start=60000, signal_close="79950", reason="V5", side="long")
    bar = Bar(60000, *map(D, [80000] * 4))
    yield engine, signal, bar, api, notify
    ledger.close()


def _settle_flat(e, max_ticks=10):
    for _ in range(max_ticks):
        e.reconcile()
        if e.state.get("phase") == "CLOSED" and e.state.get("close_notified"):
            return True
    return False


def _close_msgs(notify):
    return [c.args[0] for c in notify.call_args_list if "入场均价" in c.args[0]]


def test_exchange_tp_fill_sends_close_notification_once_and_survives_restart(setup):
    e, s, b, a, notify = setup
    e.try_open_once(s, b)
    e.reconcile()
    tp = e.active("tp")[0]
    assert tp is not None

    # 预挂止盈在交易所成交：无仓、止盈单 FILLED，回报对应成交明细
    tp_oid = str(tp["oid"])
    a.orders["order", tp["id"]].update(status="FILLED", executedQty=str(a.pos[1]), avgPrice="80800")
    a.trades_by_oid[tp_oid] = [
        dict(symbol="BTCUSDT", id=9001, orderId=int(tp_oid), qty="0.05", price="80800",
             realizedPnl="40", commission="0.404", commissionAsset="USDT", time=131000)
    ]
    a.pos = None

    assert _settle_flat(e)
    assert len(_close_msgs(notify)) == 1
    msg = _close_msgs(notify)[0]
    assert "止盈平仓" in msg and "80800.00" in msg and "USDT" in msg

    # 后续轮询不重复发送
    e.reconcile()
    assert len(_close_msgs(notify)) == 1

    # 进程重启后也不补发旧通知
    notify_after_restart = Mock()
    restarted = Engine(e.settings, e.cfg, a, e.ledger, e.clock, notify_after_restart)
    restarted.reconcile()
    assert len(_close_msgs(notify_after_restart)) == 0


def test_exchange_hard_stop_fill_sends_sl_notification_with_fill_price(setup):
    e, s, b, a, notify = setup
    e.try_open_once(s, b)
    sl = e.active("sl")[0]
    # 模拟交易所 STOP_MARKET 条件单触发（出现 actualOrderId 与 FINISHED），仓位清零
    sl_row = a.orders["algo", sl["id"]]
    sl_row.update(algoStatus="FINISHED", actualOrderId="778899")
    a.trades_by_oid["778899"] = [
        dict(symbol="BTCUSDT", id=9002, orderId=778899, qty="0.05", price="78400",
             realizedPnl="-80", commission="0.392", commissionAsset="USDT", time=132000)
    ]
    a.pos = None

    assert _settle_flat(e)
    assert e.state["exit"] == "stop_loss"
    assert len(_close_msgs(notify)) == 1
    msg = _close_msgs(notify)[0]
    assert "止损" in msg and "78400.00" in msg


def test_engine_initiated_timeout_exit_also_notifies(setup):
    e, s, b, a, notify = setup
    e.try_open_once(s, b)
    e.exit("timeout_close")
    assert _settle_flat(e)
    assert len(_close_msgs(notify)) == 1
    assert "超时平仓" in _close_msgs(notify)[0]


def test_zero_fill_canceled_entry_does_not_send_close_notification(setup):
    e, s, b, a, notify = setup
    # 开仓提交后未成交即被取消（交易所无仓、成交量 0）
    a.submit = lambda k, p: (
        a.orders.setdefault(("order", p["newClientOrderId"]), dict(
            orderId=999, clientOrderId=p["newClientOrderId"], status="CANCELED",
            executedQty="0", avgPrice="0", updateTime=120500,
        )) if k == "order" else dict(
            algoId=888, algoStatus="CANCELED", clientAlgoId=p["clientAlgoId"]
        )
    )
    e.try_open_once(s, b)
    for _ in range(5):
        e.reconcile()
    assert e.state["phase"] == "CLOSED"
    assert notify.call_count == 0
