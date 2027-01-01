import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from core.usdm_ledger import Ledger
from core.usdm_report import (
    REPORT_CHECKPOINT,
    build_daily_report,
    load_checkpoint,
    save_checkpoint,
)
from interaction_module.feishu_bot import FeishuBot
from trade_module.usdm_runtime import build_um_runtime


def _position_state(pid, oid_base, side, entry_ms, closed_ms, phase="CLOSED", exit_reason="tp"):
    orders = [
        dict(kind="order", id=f"c-{oid_base}-o", oid=f"{oid_base}-open", role="open", status="FILLED"),
        dict(kind="order", id=f"c-{oid_base}-t", oid=f"{oid_base}-tp", role="tp", status="FILLED"),
    ]
    return dict(
        id=pid, phase=phase, side=side, qty="0.1", avg="90000",
        entry_ms=entry_ms, base_mode="FILL_AVG", base="90000",
        exit=exit_reason, closed_ms=closed_ms, orders=orders, hit=0,
    )


def _trade(tid, oid, price, pnl, fee, fee_asset="USDT", ts=0):
    return dict(
        symbol="BTCUSDT", id=str(tid), orderId=str(oid), qty="0.1",
        price=str(price), realizedPnl=str(pnl), commission=str(fee),
        commissionAsset=fee_asset, time=ts,
    )


def test_build_daily_report_window_stats_and_details(tmp_path):
    path = tmp_path / "ledger.sqlite3"
    ledger = Ledger(path)
    w0 = 1_700_000_000_000
    w1 = w0 + 86_400_000

    ledger.save(_position_state("p1", "o1", "long", w0 - 3600000, w0 + 10000, exit_reason="tp"))
    ledger.record([
        _trade("t1", "o1-open", 90000, 0, 1.8, ts=w0 - 3500000),
        _trade("t2", "o1-tp", 90100, 10, 1.802, ts=w0 + 5000),
    ], [])

    ledger.save(_position_state("p2", "o2", "short", w0 - 1000, w0 + 20000, exit_reason="stop_loss"))
    ledger.record([
        _trade("t3", "o2-open", 91000, 0, 0.5, fee_asset="BNB", ts=w0 + 1000),
        _trade("t4", "o2-tp", 91050, -5, 1.0, ts=w0 + 15000),
    ], [dict(symbol="BTCUSDT", incomeType="FUNDING_FEE", tranId="f1", asset="USDT", income="-2.5", time=w0 + 3000)])

    ledger.save(_position_state("p3", "o3", "long", w0 - 7200000, w0 - 500, exit_reason="tp"))
    ledger.record([_trade("t5", "o3-tp", 92000, 999, 0.1, ts=w0 - 500)], [])
    ledger.save(_position_state("p4", "o4", "long", w0 + 1000, None, phase="OPEN", exit_reason=None))

    rep = build_daily_report(path, w0, w1, 1)
    ledger.close()

    assert rep["count"] == 2
    assert rep["win_count"] == 1 and rep["loss_count"] == 1
    assert abs(rep["gross_usdt"] - 5.0) < 1e-6
    assert abs(rep["fee_usdt"] - 4.602) < 1e-6
    assert abs(rep["net_usdt"] - (5.0 - 4.602)) < 1e-6
    assert abs(rep["funding_usdt"] - (-2.5)) < 1e-6
    assert abs(rep["other_fees"]["BNB"] - 0.5) < 1e-6
    assert len(rep["trades"]) == 1 and rep["omitted"] == 1
    assert rep["trades"][0]["side"] == "short" and rep["trades"][0]["reason"] == "止损"
    assert abs(rep["trades"][0]["net_pnl"] - (-6.0)) < 1e-6


def test_feishu_card_sent_in_low_freq_even_without_trades():
    bot = FeishuBot()
    bot.enabled = True
    bot.webhooks = ["https://example.invalid/hook"]
    bot.push_freq = "low"
    captured = []

    def fake_post(data, desc=""):
        captured.append(data)
        return True

    bot._post_to_all_webhooks = fake_post
    runtime = dict(ready=True, warmed=True, heartbeat=1767225600000 - 1000)
    empty = dict(
        count=0, trades=[],
        window_range_text="01-01 00:00 ~ 01-02 00:00", window_end_ms=1767225600000,
    )
    assert bot.send_usdm_daily_report(empty, "live", runtime) is True
    assert captured[0]["card"]["header"]["template"] == "blue"
    assert "无交易心跳" in captured[0]["card"]["header"]["title"]["content"]

    traded = dict(
        count=1, win_count=1, loss_count=0, net_usdt=3.0, gross_usdt=3.5, fee_usdt=0.5,
        trades=[dict(exit_time="01-01 08:00", side="long", entry_price=90000, exit_price=90050, net_pnl=3.0, fee=0.5, reason="止盈")],
        window_range_text="01-01 00:00 ~ 01-02 00:00", window_end_ms=1767225600000,
    )
    assert bot.send_usdm_daily_report(traded, "live", runtime) is True
    assert captured[1]["card"]["header"]["template"] == "green"


def _make_runtime(tmp_path, extra_env=None):
    Path(tmp_path).mkdir(parents=True, exist_ok=True)
    env = dict(TRADE_MARKET="USD_M", TRADE_SYMBOL="BTCUSDT", MARGIN_ASSET="USDT")
    if extra_env:
        env.update(extra_env)
    cfg = SimpleNamespace(
        data_dir=tmp_path,
        OPEN_TAKER_OR_MAKER="MAKER",
        OPEN_MAKER_PRICE_OFFSET=5,
        OPEN_MAKER_PRICE_RATIO=0,
    )
    return build_um_runtime("shadow", cfg, env)


def test_runtime_send_persists_and_does_not_mark_failed(tmp_path):
    rt = _make_runtime(tmp_path)
    try:
        assert rt.report_interval_ms == 1440 * 60000
        assert rt.report_count == 10
        now_ms = 1_700_000_000_000
        rt.engine.ledger.put(
            "health",
            dict(balance={"total_wallet_balance": 100.0}, heartbeat=now_ms - 1000, reason=""),
        )
        bot = Mock()
        bot.send_usdm_daily_report.return_value = True
        assert rt._send_daily_report_once(now_ms, 0, bot=bot) is True
        assert bot.send_usdm_daily_report.call_count == 1
        args, _ = bot.send_usdm_daily_report.call_args
        assert args[1] == "shadow"
        assert load_checkpoint(rt.settings.path, REPORT_CHECKPOINT)["last_sent_ms"] == now_ms

        bot2 = Mock()
        bot2.send_usdm_daily_report.return_value = False
        later = now_ms + 86400000
        assert rt._send_daily_report_once(later, now_ms, bot=bot2) is False
        saved = load_checkpoint(rt.settings.path, REPORT_CHECKPOINT)
        assert saved["last_sent_ms"] == now_ms
    finally:
        rt.stop()


import threading


class _FakeStop:
    def __init__(self, raise_after_waits):
        self.raise_after_waits = raise_after_waits
        self.waits = []

    def is_set(self):
        return len(self.waits) >= self.raise_after_waits

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return self.is_set()


def _finish_loop_rt(rt):
    rt.stopped = threading.Event()
    rt.stop()


def test_run_daily_report_first_send_then_waits_period(tmp_path):
    rt = _make_runtime(tmp_path / "a")
    try:
        rt.report_startup_delay_sec = 0
        rt.report_interval_ms = 60000
        rt.stopped = _FakeStop(1)

        def ok_once(now_ms, last_sent=0, bot=None):
            rt._last_report_sent_ms = now_ms
            return True

        rt._send_daily_report_once = Mock(side_effect=ok_once)
        rt.run_daily_report()
        assert rt._send_daily_report_once.call_count == 1
        assert len(rt.stopped.waits) == 1
        assert 59 < rt.stopped.waits[0] <= 60
    finally:
        _finish_loop_rt(rt)


def test_run_daily_report_restart_before_due_does_not_send(tmp_path):
    rt = _make_runtime(tmp_path / "b")
    try:
        rt.report_startup_delay_sec = 0
        rt.report_interval_ms = 60000
        recent_sent = int(time.time() * 1000) - 1000
        save_checkpoint(rt.settings.path, REPORT_CHECKPOINT, {"last_sent_ms": recent_sent})
        rt.stopped = _FakeStop(1)
        rt._send_daily_report_once = Mock(return_value=True)
        rt.run_daily_report()
        assert rt._send_daily_report_once.call_count == 0
        assert len(rt.stopped.waits) == 1
        assert 58 < rt.stopped.waits[0] <= 59.5
    finally:
        _finish_loop_rt(rt)


def test_run_daily_report_catchup_after_downtime_and_retry_on_failure(tmp_path):
    rt = _make_runtime(tmp_path / "c")
    try:
        rt.report_startup_delay_sec = 0
        rt.report_interval_ms = 60000
        old_sent = int(time.time() * 1000) - 25 * 3600 * 1000
        save_checkpoint(rt.settings.path, REPORT_CHECKPOINT, {"last_sent_ms": old_sent})
        rt.stopped = _FakeStop(1)
        rt._send_daily_report_once = Mock(return_value=True)
        rt.run_daily_report()
        assert rt._send_daily_report_once.call_count == 1
    finally:
        _finish_loop_rt(rt)

    rt2 = _make_runtime(tmp_path / "d")
    try:
        rt2.report_startup_delay_sec = 0
        rt2.report_interval_ms = 60000
        rt2.stopped = _FakeStop(2)
        rt2._send_daily_report_once = Mock(return_value=False)
        rt2.run_daily_report()
        assert rt2._send_daily_report_once.call_count == 2
        assert rt2.stopped.waits == [30.0, 30.0]
    finally:
        _finish_loop_rt(rt2)
