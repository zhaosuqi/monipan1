from decimal import Decimal as D
from types import SimpleNamespace as NS
from unittest.mock import Mock
import pytest
from core.usdm_ledger import Ledger, report
from core.execution_settings import Settings
from exchange_layer.usdm_market import Bar
from exchange_layer.binance_usdm_exchange import Rejected
from trade_module.usdm_engine import Engine


class Fake:
    hedge = False

    def __init__(self):
        self.orders = {}
        self.pos = None
        self.stops = 0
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
                        dict(
                            filterType="PRICE_FILTER",
                            tickSize=".1",
                            minPrice="0",
                            maxPrice="1000000",
                        ),
                        dict(filterType="LOT_SIZE", stepSize=".001", minQty=".001", maxQty="10"),
                        dict(
                            filterType="MARKET_LOT_SIZE",
                            stepSize=".001",
                            minQty=".001",
                            maxQty="10",
                        ),
                        dict(filterType="MIN_NOTIONAL", notional="100"),
                    ],
                )
            ]
        }

    def account(self, lev):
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
            self.stops += 1
            r = dict(algoId=oid, algoStatus="NEW", clientAlgoId=p["clientAlgoId"])
            self.orders[k, p["clientAlgoId"]] = r
            return r
        if p["side"] == "BUY":
            self.pos = ("long", D(p["quantity"]), D(80000))
        else:
            assert p["reduceOnly"] == "true"
            self.pos = None
        r = dict(
            orderId=oid,
            clientOrderId=p["newClientOrderId"],
            status="FILLED",
            executedQty=p["quantity"],
            avgPrice="80000",
            updateTime=120500,
        )
        self.orders[k, p["newClientOrderId"]] = r
        return r

    def fills(self, oid):
        return []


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
        TP_LEVELS=[1.01, 1.02],
        DRAWDOWN_POINTS=0.005,
        STOP_LOSS_POINTS=0.02,
        STOP_LOSS_CLOSE_POINTS=0,
        CLOSE_TIME_MINUTES=99,
    )
    ledger = Ledger(st.path)
    api = Fake()
    clock = Mock()
    clock.now_ms.return_value = 121000
    engine = Engine(st, cfg, api, ledger, clock, Mock())
    signal = NS(start=60000, signal_close="79950", reason="V5", side="long")
    bar = Bar(60000, *map(D, [80000] * 4))
    yield engine, signal, bar, api
    ledger.close()


def test_recover_close(setup):
    e, s, b, a = setup
    e.try_open_once(s, b)
    assert a.stops == 1 and a.pos[1] == D(".05")
    restarted = Engine(e.settings, e.cfg, a, e.ledger, e.clock, Mock())
    restarted.reconcile()
    assert a.stops == 1 and not restarted.flat
    restarted.clock.now_ms.return_value = 181000
    restarted.manage_existing(Bar(120000, *map(D, [80000, 80001, 77000, 78000])))
    restarted.reconcile()
    assert a.pos is None and not a.pending()
    assert report(e.settings.path, "positions")[0]["exit_reason"] == "stop_loss"


def test_protection_rejected(setup):
    e, s, b, a = setup
    original = a.submit

    def submit(k, p):
        if k == "algo":
            a.stops += 1
            raise Rejected()
        return original(k, p)

    a.submit = submit
    e.try_open_once(s, b)
    e.reconcile()
    assert a.stops == 2 and not a.pos


def test_unknown_result(setup):
    e, s, b, a = setup
    a.submit = Mock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        e.try_open_once(s, b)
    assert not e.ready
    with pytest.raises(KeyError):
        e.reconcile()
    assert a.submit.call_count == 1


def test_foreign(setup):
    e, s, b, a = setup
    a.pos = ("short", D(".05"), D(81000))
    with pytest.raises(ValueError):
        e.reconcile()
    assert not a.orders


def test_partial_then_cancel_and_remote_stop(setup):
    e, s, b, a = setup
    original = a.submit

    def partial(k, p):
        r = original(k, p)
        if k == "order":
            r.update(status="PARTIALLY_FILLED", executedQty="0.012")
            a.pos = ("long", D(".012"), D(80000))
        return r

    a.submit = partial
    e.try_open_once(s, b)
    assert a.stops == 1 and e.state["qty"] == "0.012"
    e.clock.now_ms.return_value = 500000
    e.reconcile()
    assert not e.active("open")
    for (k, c), o in a.orders.items():
        if k == "algo":
            o.update(algoStatus="FINISHED", actualOrderId="123")
    a.pos = None
    e.reconcile()
    assert e.flat and e.state["exit"] == "stop_loss"


def test_unknown_protection_is_not_flat(setup):
    e, s, b, a = setup
    original = a.submit

    def timeout(k, p):
        r = original(k, p)
        if k == "algo":
            raise TimeoutError()
        return r

    a.submit = timeout
    with pytest.raises(TimeoutError):
        e.try_open_once(s, b)
    e.reconcile()
    assert not e.flat and a.stops == 1


def test_no_reopen_during_exit_minute(setup):
    e, s, b, a = setup
    e.try_open_once(s, b)
    e.clock.now_ms.return_value = 181000
    e.exit("timeout_close")
    e.reconcile()
    e.reconcile()
    assert e.flat
    assert e.blocked == 120000


def test_tp_partial_cannot_be_mistaken_for_manual(setup):
    e, s, b, a = setup
    e.try_open_once(s, b)
    a.pos = ("long", D(".025"), D(80000))
    with pytest.raises(ValueError):
        e.reconcile()
    assert not e.ready and a.stops == 1


def test_minute_timeout_and_unchanged_balance(setup):
    e, s, b, a = setup
    e.try_open_once(s, b)
    e.clock.now_ms.return_value = 121000 + 100 * 60000
    e.timeout()
    assert a.pos is None


def test_changed_config_doesnt_remove_protection(setup):
    e, s, b, a = setup
    e.try_open_once(s, b)
    e.cfg.STOP_LOSS_POINTS = 0
    with pytest.raises(ValueError):
        e.reconcile()
    assert len(a.pending()) == 1 and a.stops == 1


def test_protection_triggered_with_zero_placeholder(setup):
    e, s, b, a = setup
    e.try_open_once(s, b)
    for (k, c), row in a.orders.items():
        if k == "algo":
            row["actualOrderId"] = "0"
    e.reconcile()
    assert a.pos and e.active("sl")


def test_partial_tp_restart(setup):
    e, s, b, a = setup
    e.cfg.TP_LEVELS = [1.01]
    submit = a.submit

    def with_tp(k, p):
        if p.get("side") == "SELL" and k == "order":
            r = dict(
                orderId=3,
                clientOrderId=p["newClientOrderId"],
                status="NEW",
                executedQty="0",
                avgPrice="0",
            )
            a.orders[k, p["newClientOrderId"]] = r
            return r
        return submit(k, p)

    a.submit = with_tp
    e.try_open_once(s, b)
    o = e.active("tp")[0]
    a.orders["order", o["id"]].update(status="PARTIALLY_FILLED", executedQty="0.02")
    a.pos = ("long", D(".03"), D(80000))
    e.reconcile()
    assert len(a.pending()) == 2 and D(e.state["qty"]) == D(".03")
    a.orders["order", o["id"]].update(status="FILLED", executedQty="0.05")
    a.pos = None
    e.reconcile()
    e.reconcile()
    assert e.state["exit"] == "tp" and not a.pending()


def test_armed_protection_lost_twice(setup):
    e, s, b, a = setup
    e.try_open_once(s, b)
    o = e.active("sl")[0]
    a.cancel("algo", o["id"])
    e.reconcile()
    assert a.stops == 2 and a.pos


def test_declined_order_no_loop(setup):
    e, s, b, a = setup
    e.try_open_once(s, b)
    a.submit = Mock(side_effect=Rejected())
    with pytest.raises(ValueError):
        e.exit("timeout_close")
    with pytest.raises(ValueError):
        e.reconcile()
    assert a.submit.call_count == 1


def test_realistic_rule_rejects_hidden_stop_failure(setup):
    e, s, b, a = setup
    e.cfg.STOP_LOSS_POINTS = 90000
    with pytest.raises(ValueError):
        e.try_open_once(s, b)
    assert not a.pos and not a.orders


def test_order_id_unknown_on_ack_event(setup):
    e, s, b, a = setup
    submit = a.submit

    def ack(k, p):
        r = submit(k, p)
        if k == "order":
            return {"orderId": r["orderId"], "clientOrderId": r["clientOrderId"]}
        return r

    a.submit = ack
    e.try_open_once(s, b)
    assert e.active("sl")


def test_pause_only_blocks_new_entries(setup):
    e, s, b, a = setup
    flag = e.settings.path.with_suffix(".pause")
    flag.touch()
    e.try_open_once(s, b)
    assert e.flat and not a.orders
    flag.unlink()
    e.try_open_once(s, b)
    flag.touch()
    e.reconcile()
    assert a.pos and a.stops == 1
    e.exit("timeout_close")
    assert not a.pos


def test_shadow_restart_is_flat(setup):
    e, s, b, a = setup
    from dataclasses import replace

    e.ledger.save(dict(id="shadow-only", phase="SHADOW", blocked=b.start))
    restarted = Engine(replace(e.settings, mode="shadow"), e.cfg, None, e.ledger, e.clock, Mock())
    assert restarted.flat
