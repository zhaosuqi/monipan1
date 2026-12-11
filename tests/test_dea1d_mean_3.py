#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
DEA1D 第 3 组均值判定测试（对齐 bigtree/macd_refactor.py）：
- Config 新增 MEANS_DEA1D_COUNT_3 / DEA1D_MEANS_LIMIT_3
- 滚动窗口注册与热加载同步
- 多头 / 空头第 3 组均值判定（符号与 bigtree 一致）
- COUNT_3 = 0 时不参与判定
"""

import sys
from pathlib import Path

import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.config import config
from core.config_hot_reload import ConfigHotReloader
from signal_module import time_rolling_mean
from signal_module.signal_calculator import SignalCalculator


def _permissive_config(monkeypatch):
    """把所有信号阈值设为宽松值，只保留被测的 DEA1D 第 3 组。"""
    for name in ("HIST15", "DIF15", "HIST1H", "DIF1H", "HIST4", "DIF4", "HIST1D", "DIF1D"):
        monkeypatch.setattr(config, f"T0_{name}_LIMIT", 9999.0)
        monkeypatch.setattr(config, f"T0_{name}_LIMIT_MIN", -9999.0)
    monkeypatch.setattr(config, "T0_J15M_LIMIT", 999.0)
    monkeypatch.setattr(config, "T0_J1H_LIMIT", 999.0)
    monkeypatch.setattr(config, "T0_J4H_LIMIT", 999.0)
    monkeypatch.setattr(config, "T0_J15M_LIMIT_KONG", -999.0)
    monkeypatch.setattr(config, "T0_J1H_LIMIT_KONG", -999.0)
    monkeypatch.setattr(config, "T0_J4H_LIMIT_KONG", -999.0)
    # 关闭所有均值组
    for prefix in ("MEANS_HIST15", "MEANS_DIF15", "MEANS_DEA15",
                   "MEANS_HIST1H", "MEANS_DIF1H", "MEANS_DEA1H",
                   "MEANS_HIST4", "MEANS_DIF4", "MEANS_DEA4",
                   "MEANS_HIST1D", "MEANS_DIF1D", "MEANS_DEA1D"):
        monkeypatch.setattr(config, f"{prefix}_COUNT", 0)
        monkeypatch.setattr(config, f"{prefix}_COUNT_2", 0)
    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 0)
    # 关闭全部防插针/价格窗口/安全范围组
    for suffix in ("", "_B", "_C", "_D", "_E", "_F", "_G"):
        monkeypatch.setattr(config, f"M_PRICE_CHANGE{suffix}", 0.0)
        monkeypatch.setattr(config, f"M_PRICE_CHANGE_MINUTES{suffix}", 0)
        monkeypatch.setattr(config, f"PRICE_CHANGE_COUNT{suffix}", 0)
        monkeypatch.setattr(config, f"PRICE_CHANGE_LIMIT{suffix}", 0.0)
    monkeypatch.setattr(config, "PRICE_CHANGE_MODE", "group")
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_WINDOW_MIN", 5)
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_WINDOW_MAX", 20)
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_STEPS", 0)
    monkeypatch.setattr(config, "ROUND_LEVEL_STEP", 10000)
    monkeypatch.setattr(config, "ROUND_LEVEL_DEV_RATIO", 0.0)
    monkeypatch.setattr(config, "ROUND_LEVEL_SINGLE_SIDE", True)
    monkeypatch.setattr(config, "ATR14_15M_CLOSE_RATIO_LIMIT", 0.0)
    for suffix in ("", "_B", "_C"):
        monkeypatch.setattr(config, f"SAFE_RANGE_WINDOW_HOURS{suffix}", 0.0)
        monkeypatch.setattr(config, f"SAFE_RANGE_SWING_RATIO{suffix}", 0.0)
        monkeypatch.setattr(config, f"SAFE_RANGE_NEAR_RATIO{suffix}", 0.0)
    monkeypatch.setattr(config, "SAFE_RANGE_MODE", "group")
    monkeypatch.setattr(config, "SAFE_RANGE_LINEAR_HOURS", 100)
    monkeypatch.setattr(config, "SAFE_RANGE_LINEAR_A", 1800.0)
    monkeypatch.setattr(config, "SAFE_RANGE_LINEAR_B", 36000.0)


def _signal_args(row, dea1d=0.0, history=None, state_prices=None):
    """构造 _check_long_signal / _check_short_signal 的位置参数。"""
    args = (
        0.0, 0.0, 0.0, 0.0,      # hist15, dif15, dea15, j_15m
        0.0, 0.0, 0.0, 0.0,      # hist1h, dif1h, dea1h, j_1h
        0.0, 0.0, 0.0, 0.0,      # hist4, dif4, dea4, j_4h
        0.0, 0.0, dea1d,         # hist1d, dif1d, dea1d
        row, None, history or [], state_prices, "",
    )
    return args


def _short_args(row, dea1d=0.0, history=None, state_prices=None):
    # _check_short_signal 没有 ts_str 参数
    return _signal_args(row, dea1d, history, state_prices)[:-1]


def _row(dea1d_mean_3=None):
    row = {"close": 100.0, "high": 100.5, "low": 99.5, "close_time": "2026-09-08 10:00:59"}
    if dea1d_mean_3 is not None:
        row["dea1d_mean_3"] = dea1d_mean_3
    return row


# ==================== 配置项 ====================

def test_config_has_group3_params():
    assert hasattr(config, "MEANS_DEA1D_COUNT_3")
    assert hasattr(config, "DEA1D_MEANS_LIMIT_3")


def test_group3_disabled_by_default():
    """COUNT_3 = 0 表示该组不参与开仓判定（bigtree 默认即 0）。"""
    assert config.MEANS_DEA1D_COUNT_3 == 0


# ==================== 多头判定 ====================

def test_long_blocked_when_dea1d_below_mean_3(monkeypatch):
    """dea1d - LIMIT_3 < dea1d_mean_3 → 跳过多头开仓（bigtree:2242）。"""
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 120)
    monkeypatch.setattr(config, "DEA1D_MEANS_LIMIT_3", 1.0)
    calc = SignalCalculator()

    # dea1d=10, limit=1 → 9 < 20 → 拒绝
    ok, _ = calc._check_long_signal(*_signal_args(_row(20.0), dea1d=10.0))
    assert ok is False


def test_long_allowed_when_dea1d_above_mean_3(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 120)
    monkeypatch.setattr(config, "DEA1D_MEANS_LIMIT_3", 1.0)
    calc = SignalCalculator()

    # dea1d=30, limit=1 → 29 < 20 为假 → 放行
    ok, _ = calc._check_long_signal(*_signal_args(_row(20.0), dea1d=30.0))
    assert ok is True


def test_long_boundary_equal_not_blocked(monkeypatch):
    """dea1d - LIMIT_3 == dea1d_mean_3 时不否决（严格小于）。"""
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 120)
    monkeypatch.setattr(config, "DEA1D_MEANS_LIMIT_3", 1.0)
    calc = SignalCalculator()

    # dea1d=21, limit=1 → 20 < 20 为假 → 放行
    ok, _ = calc._check_long_signal(*_signal_args(_row(20.0), dea1d=21.0))
    assert ok is True


# ==================== 空头判定 ====================

def test_short_blocked_when_dea1d_above_mean_3(monkeypatch):
    """dea1d + LIMIT_3 > dea1d_mean_3 → 跳过空头开仓（bigtree:2566）。"""
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 120)
    monkeypatch.setattr(config, "DEA1D_MEANS_LIMIT_3", 1.0)
    calc = SignalCalculator()

    # dea1d=10, limit=1 → 11 > 5 → 拒绝
    ok, _ = calc._check_short_signal(*_short_args(_row(5.0), dea1d=10.0))
    assert ok is False


def test_short_allowed_when_dea1d_below_mean_3(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 120)
    monkeypatch.setattr(config, "DEA1D_MEANS_LIMIT_3", 1.0)
    calc = SignalCalculator()

    # dea1d=10, limit=1 → 11 > 30 为假 → 放行
    ok, _ = calc._check_short_signal(*_short_args(_row(30.0), dea1d=10.0))
    assert ok is True


def test_short_boundary_equal_not_blocked(monkeypatch):
    """dea1d + LIMIT_3 == dea1d_mean_3 时不否决（严格大于）。"""
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 120)
    monkeypatch.setattr(config, "DEA1D_MEANS_LIMIT_3", 1.0)
    calc = SignalCalculator()

    # dea1d=9, limit=1 → 10 > 10 为假 → 放行
    ok, _ = calc._check_short_signal(*_short_args(_row(10.0), dea1d=9.0))
    assert ok is True


# ==================== 关闭态 ====================

def test_group3_disabled_ignores_mean_3(monkeypatch):
    """COUNT_3 = 0 时即使 mean_3 很高也不否决。"""
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "DEA1D_MEANS_LIMIT_3", 1.0)
    calc = SignalCalculator()

    ok, _ = calc._check_long_signal(*_signal_args(_row(9999.0), dea1d=10.0))
    assert ok is True
    ok, _ = calc._check_short_signal(*_short_args(_row(-9999.0), dea1d=10.0))
    assert ok is True


def test_group3_missing_mean_value_does_not_crash(monkeypatch):
    """row 中没有 dea1d_mean_3 时按 0 处理，不抛异常。"""
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 120)
    monkeypatch.setattr(config, "DEA1D_MEANS_LIMIT_3", 1.0)
    calc = SignalCalculator()

    ok, _ = calc._check_long_signal(*_signal_args(_row(), dea1d=10.0))
    assert ok is True


# ==================== 滚动窗口 ====================

def test_rolling_window_registered_for_group3(monkeypatch):
    """启用第 3 组时注册 dea1d_3 窗口，窗口长度等于配置分钟数。"""
    time_rolling_mean._tracker_instance = time_rolling_mean.TimeRollingMean()
    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 120)

    SignalCalculator()

    tracker = time_rolling_mean.get_time_rolling_mean_tracker()
    assert tracker.data["dea1d_3"]["window_minutes"] == 120


def test_group3_rolling_mean_matches_pandas_rolling(monkeypatch):
    """dea1d_mean_3 与 bigtree precompute_sampled_means 的窗口口径一致。"""
    time_rolling_mean._tracker_instance = time_rolling_mean.TimeRollingMean()
    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 3)
    calc = SignalCalculator()

    values = [-100.0, -50.0, 10.0, 40.0, 90.0]
    result = None
    for index, value in enumerate(values):
        result = calc.time_rolling_tracker.update(
            'dea1d_3', pd.Timestamp("2026-09-08 10:00:00") + pd.Timedelta(minutes=index), value
        )

    expected = pd.Series(values).rolling(window=3, min_periods=1).mean().iloc[-1]
    assert result == pytest.approx(expected)


def test_hot_reload_updates_group3_window(monkeypatch):
    """热加载 means_dea1d_count_3 会同步 rolling tracker 窗口。"""
    time_rolling_mean._tracker_instance = time_rolling_mean.TimeRollingMean()
    tracker = time_rolling_mean.get_time_rolling_mean_tracker()
    tracker.update("dea1d_3", pd.Timestamp("2026-09-08 14:17:00"), -2331.68)

    reloader = ConfigHotReloader.__new__(ConfigHotReloader)
    applied = reloader._apply_params({
        "means_dea1d_count_3": 120,
        "dea1d_means_limit_3": 3.5,
    })

    assert applied == 2
    assert config.MEANS_DEA1D_COUNT_3 == 120
    assert config.DEA1D_MEANS_LIMIT_3 == 3.5
    assert tracker.data["dea1d_3"]["window_minutes"] == 120


def test_signal_calculation_resyncs_stale_group3_window(monkeypatch):
    """信号计算前会把过期的窗口长度纠正回配置值。"""
    time_rolling_mean._tracker_instance = time_rolling_mean.TimeRollingMean()
    tracker = time_rolling_mean.get_time_rolling_mean_tracker()

    monkeypatch.setattr(config, "MEANS_DEA1D_COUNT_3", 120)
    calc = SignalCalculator()

    tracker.data["dea1d_3"]["window_minutes"] = 60
    calc.calculate_open_signal({
        "open_time": "2026-09-08 14:17:00",
        "close_time": "2026-09-08 14:17:59",
        "close": 59969.7,
        "macd15m": 0.0, "dif15m": 0.0, "dea15m": 0.0, "j_15": 0.0,
        "macd1h": 0.0, "dif1h": 0.0, "dea1h": 0.0, "j_1h": 0.0,
        "macd4h": 0.0, "dif4h": 0.0, "dea4h": 0.0, "j_4h": 0.0,
        "macd1d": 0.0, "dif1d": 0.0, "dea1d": -2331.68,
    })

    assert tracker.data["dea1d_3"]["window_minutes"] == 120


# ==================== 参数导出 ====================

def test_get_signal_params_exports_group3():
    params = SignalCalculator.get_signal_params()
    assert "means_dea1d_count_3" in params
    assert "dea1d_means_limit_3" in params


def test_trade_params_template_contains_group3_inputs():
    template = (PROJECT_ROOT / "web" / "templates" / "trade_params.html").read_text(encoding="utf-8")
    assert 'name="means_dea1d_count_3"' in template
    assert 'name="dea1d_means_limit_3"' in template
