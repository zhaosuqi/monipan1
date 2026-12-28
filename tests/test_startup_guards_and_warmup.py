from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pandas as pd
import pytest
from sqlalchemy import create_engine

from data import db_driven_trading
from data.db_driven_trading import DBDrivenTrader
from signal_module.time_rolling_mean import TimeRollingMean


def make_bare_trader() -> DBDrivenTrader:
    t = DBDrivenTrader.__new__(DBDrivenTrader)
    t.logger = Mock()
    t.feishu_bot = Mock()
    t.um = None
    t.price_history = []
    t.max_price_history = 3000
    t.prev_row = None
    t.rowList = []
    t.last_processed_time = None
    t.signal_calculator = NS(time_rolling_tracker=TimeRollingMean())
    return t


def test_warmup_matches_reference_tracker_update_state():
    """直接入队预热与原逐行 update 预热的最终状态、后续均值输出完全一致。"""
    fields = DBDrivenTrader.WARMUP_TRACKER_FIELDS
    ref_tracker = TimeRollingMean()
    new_tracker = TimeRollingMean()
    t = make_bare_trader()

    base = pd.Timestamp("2026-12-20 00:00:00")
    rows = []
    for i in range(40):
        row = {col: 100.0 + i * 0.25 for _, col in fields}
        row["open_time"] = str(base + pd.Timedelta(minutes=i))
        rows.append(row)

    # 参考旧实现：逐行调用 tracker.update
    for row in rows:
        ts = pd.to_datetime(row["open_time"])
        for field, col in fields:
            ref_tracker.update(field, ts, row.get(col, 0))

    # 新实现：直接入队预热
    for row in rows:
        t._warm_up_signal_calculator(row, _tracker=new_tracker)

    for field, _ in fields:
        assert list(ref_tracker.data[field]["times"]) == list(new_tracker.data[field]["times"])
        assert list(ref_tracker.data[field]["values"]) == list(new_tracker.data[field]["values"])
        assert ref_tracker.data[field]["window_minutes"] == new_tracker.data[field]["window_minutes"]

    # 预热结束后来一行新数据，实时 update 返回值应完全一致
    next_ts = base + pd.Timedelta(minutes=len(rows))
    for field, _ in fields:
        assert ref_tracker.update(field, next_ts, 999.0) == new_tracker.update(field, next_ts, 999.0)


def test_preload_6000_rows_is_fast(tmp_path):
    db_path = tmp_path / "preload.db"
    cols = sorted({col for _, col in DBDrivenTrader.WARMUP_TRACKER_FIELDS} | {"close"})
    col_defs = ", ".join(f"{c} REAL" for c in cols)
    conn = sqlite3.connect(db_path)
    conn.execute(f"CREATE TABLE klines_1m_macd_smooth_ma (open_time TEXT PRIMARY KEY, {col_defs})")
    base = datetime(2026, 12, 20, tzinfo=timezone.utc)
    rows = []
    for i in range(6000):
        ts = (base + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        values = [60000.0 + i * 0.01 if c == "close" else float(i % 97) for c in cols]
        rows.append((ts, *values))
    placeholders = ",".join("?" * (len(cols) + 1))
    conn.executemany(f"INSERT INTO klines_1m_macd_smooth_ma VALUES ({placeholders})", rows)
    conn.commit()
    conn.close()

    t = make_bare_trader()
    t.engine = create_engine(f"sqlite:///{db_path}")

    start = time.time()
    df = t.preload_data()
    elapsed = time.time() - start

    assert len(df) == 6000 and len(t.rowList) == 6000 and len(t.price_history) == 3000
    assert t.last_processed_time is not None
    # 优化前 6000 行需十几分钟；优化后应在毫秒级~一两秒内完成
    assert elapsed < 10.0, f"预热耗时异常: {elapsed:.2f}s"


def test_ensure_db_integrity_retries_until_ok(tmp_path, monkeypatch):
    calls = {"n": 0}

    class FakeChecker:
        def __init__(self, db_path, **kwargs):
            self.db_path = db_path

        def check_and_repair(self):
            calls["n"] += 1
            if calls["n"] == 1:
                return False, [], "发现断点，重试中"
            return True, ["修复成功"], "repaired"

    monkeypatch.setattr(
        "data.startup_db_integrity.StartupDBIntegrityChecker", FakeChecker
    )
    monkeypatch.setenv("DB_URI", f"sqlite:///{tmp_path / 'k.db'}")
    monkeypatch.delenv("SKIP_DB_INTEGRITY_CHECK", raising=False)
    monkeypatch.setattr(db_driven_trading.time, "sleep", Mock())

    t = make_bare_trader()
    t._ensure_db_integrity()

    assert calls["n"] == 2
    t.feishu_bot.send_message.assert_called_once()
    assert t.feishu_bot.send_message.call_args.kwargs.get("category") == "alert"


def test_ensure_db_integrity_can_be_skipped_by_env(tmp_path, monkeypatch):
    fake_cls = Mock()
    monkeypatch.setattr("data.startup_db_integrity.StartupDBIntegrityChecker", fake_cls)
    monkeypatch.setenv("SKIP_DB_INTEGRITY_CHECK", "1")
    t = make_bare_trader()
    t._ensure_db_integrity()
    fake_cls.assert_not_called()


def test_main_loop_survives_signal_exceptions(monkeypatch):
    """信号读取抛出普通异常时跳过本轮继续运行，不退出进程，直到 KeyboardInterrupt 停止。"""
    t = make_bare_trader()
    t.um = NS(warmed=Mock(), settings=NS(path=Path("data/usdm_test_nonexist.sqlite3")))
    t.config_reloader = Mock()
    t.config_reloader.check_and_reload.return_value = False
    monkeypatch.setattr(t, "_ensure_db_integrity", Mock())
    monkeypatch.setattr(t, "preload_data", Mock(return_value=pd.DataFrame()))
    t.last_processed_time = "2026-12-28 00:00:00"
    monkeypatch.setattr(t, "_export_params", Mock())

    t.get_new_data = Mock(
        side_effect=[
            RuntimeError("database is locked"),
            [{"open_time": "2026-12-28 12:00:00", "close": 80000}],
            KeyboardInterrupt(),
        ]
    )
    t.process_new_data = Mock()
    monkeypatch.setattr(db_driven_trading.time, "sleep", Mock())

    # 不应抛出 RuntimeError
    t._run()

    assert t.get_new_data.call_count == 3
    t.process_new_data.assert_called_once()
    t.feishu_bot.send_message.assert_called_once()
