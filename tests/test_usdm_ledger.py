import pytest
from core.usdm_ledger import Ledger, report
from types import SimpleNamespace
from decimal import Decimal as D


def test_claim_and_restart(tmp_path):
    path = tmp_path / "test.db"
    ledger = Ledger(path)
    sig = SimpleNamespace(start=123, side="long", signal_close="80000", reason="V5")
    bar = SimpleNamespace(close=D(80010))
    assert ledger.claim_entry(sig, bar, D(".05"), None)
    assert not ledger.claim_entry(sig, bar, D(".05"), None)
    with pytest.raises(BlockingIOError):
        Ledger(path)
    ledger.close()
    ledger = Ledger(path)
    assert not ledger.claim_entry(sig, bar, D(".05"), None)
    trade = dict(
        id=111,
        orderId=21,
        qty="0.05",
        price="1",
        realizedPnl="10",
        commission="0.2",
        commissionAsset="USDT",
        time=123,
        symbol="BTCUSDT",
    )
    income = dict(
        incomeType="FUNDING_FEE", tranId=123, asset="USDT", income="-1", time=123, symbol="BTCUSDT"
    )
    for _ in range(2):
        ledger.record([trade], [income])
    assert D(report(path, "summary")["net_usdt"]) == D("8.8")
    ledger.close()
