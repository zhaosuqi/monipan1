from decimal import Decimal as D
from trade_module.usdm_exits import close_reason, target, manage
from exchange_layer.usdm_market import Bar
from types import SimpleNamespace


def test_edges():
    assert target(D(80000), D("1.006"), "long") == 80480
    assert close_reason("short", D(100), D(102), D(".02"), D(0), None) == "stop_loss"
    assert close_reason("long", D(100), D(97), D(".02"), D(".01"), None) == "stop_loss_close"


def test_no_partial_take():
    cfg = SimpleNamespace(
        TP_LEVELS=[1.01, 1.02],
        DRAWDOWN_POINTS=0.005,
        STOP_LOSS_POINTS=0.03,
        STOP_LOSS_CLOSE_POINTS=0,
    )
    pos = dict(side="long", entry_ms=10, base="100", hit=[])
    b = Bar(60000, D(100), D(103), D(99), D(101))
    assert not manage(pos, b, cfg)
    assert pos["hit"] == ["1.01"]
    assert manage(pos, b, cfg) == "tp"
    pos.update(hit=[], dd=None, entry_ms=61000)
    assert not manage(pos, Bar(60000, D(100), D(103), D(99), D(100)), cfg)
    assert pos["hit"] == []
