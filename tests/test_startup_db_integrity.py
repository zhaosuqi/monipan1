from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from data.startup_db_integrity import (
    StartupDBIntegrityChecker,
    resolve_sqlite_path,
)

FIXED_NOW = datetime(2026, 12, 28, 12, 0, 30, tzinfo=timezone.utc)
SYMBOL = "BTCUSD_PERP"

KLINE_DDL = """
CREATE TABLE klines_1m (
    symbol TEXT, interval TEXT, open_time TEXT, open REAL, high REAL, low REAL,
    close REAL, volume REAL, close_time TEXT, quote_asset_volume REAL,
    number_of_trades INTEGER, taker_buy_base REAL, taker_buy_quote REAL,
    PRIMARY KEY (symbol, interval, open_time)
)
"""
MACD_DDL = "CREATE TABLE klines_1m_macd_smooth_ma (open_time TEXT PRIMARY KEY)"


def fmt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def make_bar(open_dt: datetime) -> dict:
    return {
        "symbol": SYMBOL,
        "interval": "1m",
        "open_time": open_dt,
        "open": 80000.0,
        "high": 80010.0,
        "low": 79990.0,
        "close": 80005.0,
        "volume": 10.0,
        "close_time": open_dt + timedelta(minutes=1) - timedelta(milliseconds=1),
        "quote_asset_volume": 800050.0,
        "number_of_trades": 100,
        "taker_buy_base": 5.0,
        "taker_buy_quote": 400000.0,
    }


def insert_bars(db_path: Path, start_dt: datetime, count: int) -> None:
    conn = sqlite3.connect(db_path)
    try:
        for i in range(count):
            b = make_bar(start_dt + timedelta(minutes=i))
            conn.execute(
                "INSERT INTO klines_1m VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    b["symbol"], b["interval"], fmt(b["open_time"]), b["open"], b["high"],
                    b["low"], b["close"], b["volume"], fmt(b["close_time"]),
                    b["quote_asset_volume"], b["number_of_trades"],
                    b["taker_buy_base"], b["taker_buy_quote"],
                ),
            )
            conn.execute("INSERT OR IGNORE INTO klines_1m_macd_smooth_ma VALUES (?)", (fmt(b["open_time"]),))
        conn.commit()
    finally:
        conn.close()


def make_db(tmp_path: Path, total_minutes: int = 60, end_offset_minutes: int = 1) -> Path:
    db_path = tmp_path / "klines.db"
    conn = sqlite3.connect(db_path)
    conn.execute(KLINE_DDL)
    conn.execute(MACD_DDL)
    conn.commit()
    conn.close()
    # FIXED_NOW 为 12:00:30，最后一根已收盘 K 线 open_time 为 11:59
    last_closed_open = FIXED_NOW.replace(second=0, microsecond=0) - timedelta(minutes=end_offset_minutes)
    start = last_closed_open - timedelta(minutes=total_minutes - 1)
    insert_bars(db_path, start, total_minutes)
    return db_path


def build_fake_repairer(db_path: Path):
    """构造真实 _SQLiteKlineRepairer（使用其真实补数/截断/落库逻辑），只替换外部 REST 与指标子进程。"""
    from data.startup_db_integrity import _SQLiteKlineRepairer

    rep = _SQLiteKlineRepairer(str(db_path), SYMBOL)
    calls = {"fetch": [], "macd": 0}

    def fake_fetch(start_dt, end_dt=None, limit=1000):
        calls["fetch"].append((start_dt, end_dt))
        bars = []
        cur = start_dt.replace(second=0, microsecond=0)
        while cur < (end_dt or FIXED_NOW) and len(bars) < limit:
            bars.append(make_bar(cur))
            cur += timedelta(minutes=1)
        return bars

    def fake_macd_sync():
        calls["macd"] += 1
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT OR IGNORE INTO klines_1m_macd_smooth_ma (open_time) SELECT open_time FROM klines_1m"
            )
            conn.commit()
            return True
        finally:
            conn.close()

    rep.fetch_klines_rest = fake_fetch
    rep.run_macd_sync = fake_macd_sync
    return rep, calls


def test_resolve_sqlite_path_variants():
    assert resolve_sqlite_path("sqlite:////var/data/klines.db") == "/var/data/klines.db"
    assert resolve_sqlite_path("data/klines.db") == str(Path("data/klines.db").resolve())
    assert resolve_sqlite_path("postgresql://u:p@host/db") is None
    assert resolve_sqlite_path("sqlite:///data/klines.db").endswith("/data/klines.db")


def test_healthy_db_passes_without_repair(tmp_path):
    db_path = make_db(tmp_path, total_minutes=120)
    checker = StartupDBIntegrityChecker(
        str(db_path), check_minutes=120, stale_minutes=5, now_fn=lambda: FIXED_NOW
    )
    ok, actions, msg = checker.check_and_repair()
    assert ok and actions == [] and msg == "healthy"
    # 健康时不创建补数器（不触发任何外部客户端/子进程）
    assert checker._repairer is None


def test_stale_tail_is_backfilled_and_indicators_synced(tmp_path):
    # 最新数据停在 3 天前（模拟库停了几天未更新）
    db_path = make_db(tmp_path, total_minutes=60, end_offset_minutes=3 * 24 * 60)
    rep, calls = build_fake_repairer(db_path)
    checker = StartupDBIntegrityChecker(
        str(db_path), check_minutes=300, stale_minutes=5, repairer=rep, now_fn=lambda: FIXED_NOW
    )
    assert not checker.inspect(FIXED_NOW).healthy
    assert checker.inspect(FIXED_NOW).stale

    ok, actions, msg = checker.check_and_repair()
    assert ok, msg
    assert msg == "repaired"
    assert calls["macd"] >= 1 and len(calls["fetch"]) >= 1
    after = checker.inspect(FIXED_NOW)
    assert after.healthy and after.lag_minutes == 0 and not after.kline_gaps


def test_internal_gap_is_truncated_and_refilled_continuously(tmp_path):
    db_path = make_db(tmp_path, total_minutes=200, end_offset_minutes=1)
    # 在中间挖掉连续的 10 分钟 K 线及其指标，形成断档
    conn = sqlite3.connect(db_path)
    base = FIXED_NOW.replace(second=0, microsecond=0) - timedelta(minutes=150)
    gap_start = fmt(base)
    gap_end = fmt(base + timedelta(minutes=9))
    conn.execute("DELETE FROM klines_1m WHERE open_time BETWEEN ? AND ?", (gap_start, gap_end))
    conn.execute("DELETE FROM klines_1m_macd_smooth_ma WHERE open_time BETWEEN ? AND ?", (gap_start, gap_end))
    conn.commit()
    conn.close()

    rep, calls = build_fake_repairer(db_path)
    checker = StartupDBIntegrityChecker(
        str(db_path), check_minutes=300, stale_minutes=5, repairer=rep, now_fn=lambda: FIXED_NOW
    )
    before = checker.inspect(FIXED_NOW)
    assert len(before.kline_gaps) == 1

    ok, actions, msg = checker.check_and_repair()
    assert ok, msg
    after = checker.inspect(FIXED_NOW)
    assert after.healthy and after.kline_gaps == [] and after.missing_indicator_mins == []
    assert calls["macd"] >= 1


def test_indicator_internal_hole_repaired_without_deleting_klines(tmp_path):
    db_path = make_db(tmp_path, total_minutes=100, end_offset_minutes=1)
    conn = sqlite3.connect(db_path)
    count_before = conn.execute("SELECT COUNT(*) FROM klines_1m").fetchone()[0]
    # 只删指标表中间 10 根（后面指标仍在），原增量 run_sync 只看 max 之后无法发现这种内部洞
    hole_base = FIXED_NOW.replace(second=0, microsecond=0) - timedelta(minutes=50)
    conn.execute(
        "DELETE FROM klines_1m_macd_smooth_ma WHERE open_time BETWEEN ? AND ?",
        (fmt(hole_base), fmt(hole_base + timedelta(minutes=9))),
    )
    conn.commit()
    conn.close()

    rep, calls = build_fake_repairer(db_path)
    checker = StartupDBIntegrityChecker(
        str(db_path), check_minutes=120, stale_minutes=5, repairer=rep, now_fn=lambda: FIXED_NOW
    )
    before = checker.inspect(FIXED_NOW)
    assert not before.kline_gaps and len(before.missing_indicator_mins) == 10

    ok, actions, msg = checker.check_and_repair()
    assert ok, msg
    conn = sqlite3.connect(db_path)
    count_after = conn.execute("SELECT COUNT(*) FROM klines_1m").fetchone()[0]
    conn.close()
    assert count_after == count_before  # 原始 K 线一根未动
    assert checker.inspect(FIXED_NOW).healthy


def test_repair_failure_returns_false_without_raising(tmp_path):
    db_path = make_db(tmp_path, total_minutes=60, end_offset_minutes=3 * 24 * 60)
    rep, _ = build_fake_repairer(db_path)
    rep.run_macd_sync = Mock(return_value=False)
    checker = StartupDBIntegrityChecker(
        str(db_path), check_minutes=300, stale_minutes=5, repairer=rep, now_fn=lambda: FIXED_NOW
    )
    ok, actions, msg = checker.check_and_repair()
    assert not ok and "失败" in msg


def test_missing_db_file_does_not_create_phantom_file(tmp_path):
    db_path = tmp_path / "nonexistent.db"
    checker = StartupDBIntegrityChecker(str(db_path), now_fn=lambda: FIXED_NOW)
    ok, _, msg = checker.check_and_repair()
    assert not ok
    assert not db_path.exists()
