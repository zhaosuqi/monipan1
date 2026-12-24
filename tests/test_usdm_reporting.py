from unittest.mock import Mock
from core.usdm_ledger import Ledger, report
from scripts.service_health_check import check_usdm
from scripts.sync_trades_from_binance import sync_um_range
from web.kline_viewer import app, api_trades


def test_reporting(tmp_path, monkeypatch):
    from web import kline_viewer

    path = tmp_path / "test.db"
    db = Ledger(path)
    client = Mock()
    client.futures_account_trades.return_value = []
    client.futures_income_history.return_value = []
    sync_um_range(client, db, 0, 100)
    assert db.get("sync")["until"] == 100
    assert check_usdm(path, 1000, 180)
    db.put(
        "health",
        dict(minute=900000, heartbeat=999999, reconciled=999000, reason="", phase="CLOSED"),
    )
    assert not check_usdm(path, 1000, 180)
    monkeypatch.setattr(kline_viewer, "UM_PATH", path)
    with app.test_request_context("/api/trades"):
        assert api_trades().get_json()["market"] == "USD_M"
    db.close()
