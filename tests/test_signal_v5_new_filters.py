#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
V5.0 新增过滤逻辑测试（对齐 bigtree/macd_refactor.py）：
- F/G 组防插针（M_PRICE_CHANGE）与价格变化窗口（PRICE_CHANGE）
- M_PRICE_CHANGE 上下界判定（窗口含当前K线）
- PRICE_CHANGE 窗口极差判定
- SAFE_RANGE 安全范围锚点检查
- ENABLE_MA5_MA10 已停用
"""

import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.config import config
from signal_module.signal_calculator import (
    SignalCalculator,
    _attach_current_atr14,
    _build_func_price_change_checks,
    _build_linear_safe_range_checks,
    _find_safe_range_anchor,
    _pass_safe_range,
    precompute_atr14_15m,
    price_change_limit,
    round_level_block,
)


def _permissive_config(monkeypatch):
    """把所有信号阈值设为宽松值，只保留被测的过滤组。"""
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
    # 关闭全部防插针/价格窗口/安全范围组，由各用例按需打开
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


def _make_calc():
    return SignalCalculator()


def _long_args(row, history, state_prices=None):
    return (
        0.0, 0.0, 0.0, 0.0,      # hist15, dif15, dea15, j_15m
        0.0, 0.0, 0.0, 0.0,      # hist1h, dif1h, dea1h, j_1h
        0.0, 0.0, 0.0, 0.0,      # hist4, dif4, dea4, j_4h
        0.0, 0.0, 0.0,           # hist1d, dif1d, dea1d
        row, None, history, state_prices, "",
    )


def _row(close, high, low):
    return {"close": close, "high": high, "low": low, "close_time": "2026-09-08 10:00:59"}


def _short_args(row, history, state_prices=None):
    # _check_short_signal 没有 ts_str 参数
    return _long_args(row, history, state_prices)[:-1]


# ==================== _find_safe_range_anchor ====================

def test_safe_range_anchor_long_found():
    # 多头：最近低点 L=99（<=130*0.98），L 之前最高收盘价 150 为锚点
    result = _find_safe_range_anchor([150, 100, 130, 99], 130.0, 0.02, 'long')
    assert result is not None
    assert result.anchor == 150.0
    assert result.leg_price == 99.0


def test_safe_range_anchor_long_no_leg_returns_none():
    # 窗口内没有任何 close <= s*(1-swing)，视为安全
    assert _find_safe_range_anchor([129, 130, 131], 130.0, 0.02, 'long') is None


def test_safe_range_anchor_long_leg_at_window_start_returns_none():
    # L 位于窗口起点，之前没有 K 线可取极值
    assert _find_safe_range_anchor([99, 150, 130], 130.0, 0.02, 'long') is None


def test_safe_range_anchor_short_mirror():
    # 空头镜像：最近高点 A=105（>=95*1.02），A 之前最低收盘价 80 为锚点
    result = _find_safe_range_anchor([90, 110, 80, 105], 95.0, 0.02, 'short')
    assert result is not None
    assert result.anchor == 80.0
    assert result.leg_price == 105.0


def test_safe_range_anchor_invalid_inputs():
    assert _find_safe_range_anchor([], 100.0, 0.02, 'long') is None
    assert _find_safe_range_anchor([100, 99], 0.0, 0.02, 'long') is None
    assert _find_safe_range_anchor([100, 99], 100.0, 0.0, 'long') is None


# ==================== _pass_safe_range ====================

def test_safe_range_disabled_by_default(monkeypatch):
    _permissive_config(monkeypatch)
    history = [{"close": c} for c in [150, 100, 130, 99]]
    assert _pass_safe_range(history, _row(150.05, 151, 149), "多头") is True


def test_safe_range_blocks_long_near_anchor(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "SAFE_RANGE_WINDOW_HOURS", 1.0)
    monkeypatch.setattr(config, "SAFE_RANGE_SWING_RATIO", 0.02)
    monkeypatch.setattr(config, "SAFE_RANGE_NEAR_RATIO", 0.001)
    history = [{"close": c} for c in [150, 100, 130, 99]]
    # 当前价 150.05 在锚点 150 的 ±0.1% 内 → 放弃追多
    assert _pass_safe_range(history, _row(150.05, 151, 149), "多头") is False


def test_safe_range_passes_long_far_from_anchor(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "SAFE_RANGE_WINDOW_HOURS", 1.0)
    monkeypatch.setattr(config, "SAFE_RANGE_SWING_RATIO", 0.02)
    monkeypatch.setattr(config, "SAFE_RANGE_NEAR_RATIO", 0.001)
    history = [{"close": c} for c in [150, 100, 130, 99]]
    # 当前价 160 距锚点 150 超过 0.1% → 放行
    assert _pass_safe_range(history, _row(160.0, 161, 159), "多头") is True


def test_safe_range_blocks_short_near_anchor(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "SAFE_RANGE_WINDOW_HOURS_B", 1.0)
    monkeypatch.setattr(config, "SAFE_RANGE_SWING_RATIO_B", 0.02)
    monkeypatch.setattr(config, "SAFE_RANGE_NEAR_RATIO_B", 0.001)
    history = [{"close": c} for c in [90, 110, 80, 105]]
    # 当前价 80.05 在锚点 80 的 ±0.1% 内 → 放弃追空（B组也生效）
    assert _pass_safe_range(history, _row(80.05, 81, 79), "空头") is False


# ==================== 线性安全范围 ====================

def _set_linear_safe_range(monkeypatch, a=1800.0, b=36000.0):
    monkeypatch.setattr(config, "SAFE_RANGE_MODE", "linear")
    monkeypatch.setattr(config, "SAFE_RANGE_LINEAR_A", a)
    monkeypatch.setattr(config, "SAFE_RANGE_LINEAR_B", b)


def test_linear_safe_range_checks_100_windows(monkeypatch):
    _permissive_config(monkeypatch)
    checks = _build_linear_safe_range_checks()

    assert len(checks) == 100
    assert [item[0] for item in checks[:3]] == ["L1", "L2", "L3"]
    assert [item[1] for item in checks] == pytest.approx([float(k) for k in range(1, 101)])
    assert checks[0][2:] == pytest.approx((1 / 1800, 1 / 36000))
    assert checks[-1][2:] == pytest.approx((100 / 1800, 100 / 36000))


def test_linear_safe_range_checks_respect_max_hours(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "SAFE_RANGE_LINEAR_HOURS", 12)

    checks = _build_linear_safe_range_checks()

    assert len(checks) == 12
    assert [item[0] for item in checks] == [f"L{k}" for k in range(1, 13)]
    assert checks[-1][2:] == pytest.approx((12 / 1800, 12 / 36000))


@pytest.mark.parametrize("attr", [
    "SAFE_RANGE_LINEAR_A",
    "SAFE_RANGE_LINEAR_B",
    "SAFE_RANGE_LINEAR_HOURS",
])
def test_linear_safe_range_invalid_params_return_empty(monkeypatch, attr):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, attr, 0)
    assert _build_linear_safe_range_checks() == []


def test_linear_safe_range_blocks_long_when_one_step_hits(monkeypatch):
    _permissive_config(monkeypatch)
    _set_linear_safe_range(monkeypatch)
    history = [{"close": c} for c in [96000, 100300, 99900, 99500, 98900, 97500]]

    # 第18档定位锚点100300，当前价100350进入该档锚定范围
    assert _pass_safe_range(history, _row(100350, 100351, 100349), "多头") is False


def test_linear_safe_range_all_steps_pass_allows_long(monkeypatch):
    _permissive_config(monkeypatch)
    _set_linear_safe_range(monkeypatch)
    history = [{"close": c} for c in [96000, 100300, 99900, 99500, 98900, 97500]]

    assert _pass_safe_range(history, _row(100000, 100001, 99999), "多头") is True


def test_linear_safe_range_blocks_short(monkeypatch):
    _permissive_config(monkeypatch)
    _set_linear_safe_range(monkeypatch)
    history = [{"close": c} for c in [103500, 99700, 100100, 100400, 101100, 102500]]

    assert _pass_safe_range(history, _row(99750, 99751, 99749), "空头") is False


def test_linear_safe_range_invalid_params_disable_filter(monkeypatch):
    _permissive_config(monkeypatch)
    _set_linear_safe_range(monkeypatch, a=0)
    history = [{"close": c} for c in [96000, 100300, 99900, 99500, 98900, 97500]]

    assert _pass_safe_range(history, _row(100350, 100351, 100349), "多头") is True


def test_group_safe_range_ignores_linear_params(monkeypatch):
    _permissive_config(monkeypatch)
    _set_linear_safe_range(monkeypatch)
    monkeypatch.setattr(config, "SAFE_RANGE_MODE", "group")
    history = [{"close": c} for c in [96000, 100300, 99900, 99500, 98900, 97500]]

    assert _pass_safe_range(history, _row(100350, 100351, 100349), "多头") is True


# ==================== M_PRICE_CHANGE 新判定逻辑 ====================

def test_m_price_change_blocks_when_history_high_exceeds_upper(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "M_PRICE_CHANGE", 2.0)        # 绝对点数
    monkeypatch.setattr(config, "M_PRICE_CHANGE_MINUTES", 1)
    calc = _make_calc()
    # close=100 → 上界102 下界98；历史 high=103 超上界 → 拒绝
    history = [{"close": 100.0, "high": 103.0, "low": 99.8}]
    ok, _ = calc._check_long_signal(*_long_args(_row(100.0, 100.5, 99.5), history))
    assert ok is False


def test_m_price_change_window_includes_current_bar(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "M_PRICE_CHANGE", 2.0)
    monkeypatch.setattr(config, "M_PRICE_CHANGE_MINUTES", 1)
    calc = _make_calc()
    # 历史K线完全平稳，但当前K线 high=105 超过上界102 → 拒绝（证明窗口含当前K线）
    history = [{"close": 100.0, "high": 100.2, "low": 99.8}]
    ok, _ = calc._check_long_signal(*_long_args(_row(100.0, 105.0, 99.9), history))
    assert ok is False


def test_m_price_change_passes_within_bounds(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "M_PRICE_CHANGE", 2.0)
    monkeypatch.setattr(config, "M_PRICE_CHANGE_MINUTES", 1)
    calc = _make_calc()
    history = [{"close": 100.0, "high": 101.0, "low": 99.0}]
    ok, _ = calc._check_long_signal(*_long_args(_row(100.0, 100.5, 99.5), history))
    assert ok is True


def test_m_price_change_group_f_is_wired(monkeypatch):
    _permissive_config(monkeypatch)
    # 只打开 F 组，验证新增组生效
    monkeypatch.setattr(config, "M_PRICE_CHANGE_F", 2.0)
    monkeypatch.setattr(config, "M_PRICE_CHANGE_MINUTES_F", 6)
    calc = _make_calc()
    history = [{"close": 100.0, "high": 100.1, "low": 99.9}] * 5 + [
        {"close": 100.0, "high": 103.0, "low": 99.9}
    ]
    ok, _ = calc._check_long_signal(*_long_args(_row(100.0, 100.5, 99.5), history))
    assert ok is False


def test_m_price_change_short_blocks_when_low_breaks_lower(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "M_PRICE_CHANGE", 2.0)
    monkeypatch.setattr(config, "M_PRICE_CHANGE_MINUTES", 1)
    calc = _make_calc()
    # close=100 → 下界98；历史 low=97 破下界 → 空头也拒绝
    history = [{"close": 100.0, "high": 100.3, "low": 97.0}]
    ok, _ = calc._check_short_signal(*_short_args(_row(100.0, 100.5, 99.5), history))
    assert ok is False


# ==================== PRICE_CHANGE 窗口极差判定 ====================

def test_price_change_window_diff_logic(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "PRICE_CHANGE_COUNT", 5)
    monkeypatch.setattr(config, "PRICE_CHANGE_LIMIT", 0.01)
    calc = _make_calc()
    # close=100 → 允许波动1.0；窗口收盘极差 101.2-99.0=2.2 > 1.0 → 拒绝
    # 旧逻辑（max>上界 且 min<下界）会放行：min=99 未跌破 99
    state_prices = pd.Series([101.2, 99.0, 100.3, 100.1, 100.0])
    ok, _ = calc._check_long_signal(*_long_args(_row(100.0, 100.5, 99.5), [], state_prices))
    assert ok is False


def test_price_change_window_passes_small_diff(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "PRICE_CHANGE_COUNT", 5)
    monkeypatch.setattr(config, "PRICE_CHANGE_LIMIT", 0.01)
    calc = _make_calc()
    state_prices = pd.Series([100.4, 99.7, 100.2, 100.1, 100.0])
    ok, _ = calc._check_long_signal(*_long_args(_row(100.0, 100.5, 99.5), [], state_prices))
    assert ok is True


def test_price_change_window_group_g_is_wired(monkeypatch):
    _permissive_config(monkeypatch)
    # 只打开 G 组
    monkeypatch.setattr(config, "PRICE_CHANGE_COUNT_G", 5)
    monkeypatch.setattr(config, "PRICE_CHANGE_LIMIT_G", 0.01)
    calc = _make_calc()
    state_prices = pd.Series([101.2, 99.0, 100.3, 100.1, 100.0])
    ok, _ = calc._check_short_signal(*_short_args(_row(100.0, 100.5, 99.5), [], state_prices))
    assert ok is False


# ==================== PRICE_CHANGE 函数模式 ====================

def _set_func_mode(monkeypatch, w_min=5, w_max=20, steps=10):
    monkeypatch.setattr(config, "PRICE_CHANGE_MODE", "func")
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_WINDOW_MIN", w_min)
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_WINDOW_MAX", w_max)
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_STEPS", steps)


def test_price_change_limit_uses_current_formula():
    for window in (1, 5, 20):
        expected = 0.003584 * window ** 0.261502 * math.log(window) ** 0.808209
        assert price_change_limit(window) == pytest.approx(expected)
    assert price_change_limit(10) > price_change_limit(5)


def test_func_checks_default_interpolation(monkeypatch):
    _set_func_mode(monkeypatch)
    checks = _build_func_price_change_checks()
    assert [item[1] for item in checks] == [5, 7, 8, 10, 12, 13, 15, 17, 18, 20]
    for _, count, limit in checks:
        assert limit == pytest.approx(price_change_limit(count))


def test_func_checks_steps_one_uses_min(monkeypatch):
    _set_func_mode(monkeypatch, w_min=5, w_max=20, steps=1)
    checks = _build_func_price_change_checks()
    assert [item[1] for item in checks] == [5]


def test_func_checks_reversed_min_max(monkeypatch):
    _set_func_mode(monkeypatch, w_min=20, w_max=5, steps=2)
    assert [item[1] for item in _build_func_price_change_checks()] == [20, 5]


def test_func_checks_dedupes_windows(monkeypatch):
    _set_func_mode(monkeypatch, w_min=1, w_max=2, steps=10)
    checks = _build_func_price_change_checks()
    assert [item[1] for item in checks] == [1, 2]
    assert checks[0][2] == 0


@pytest.mark.parametrize("attr,value", [
    ("PRICE_CHANGE_FUNC_STEPS", 0),
    ("PRICE_CHANGE_FUNC_STEPS", -1),
    ("PRICE_CHANGE_FUNC_STEPS", "bad"),
    ("PRICE_CHANGE_FUNC_WINDOW_MIN", 0),
    ("PRICE_CHANGE_FUNC_WINDOW_MAX", 0),
])
def test_func_checks_invalid_params_return_empty(monkeypatch, attr, value):
    _set_func_mode(monkeypatch)
    monkeypatch.setattr(config, attr, value)
    assert _build_func_price_change_checks() == []


def test_func_mode_blocks_long_when_step_hits(monkeypatch):
    _permissive_config(monkeypatch)
    _set_func_mode(monkeypatch, w_min=5, w_max=5, steps=1)
    calc = _make_calc()
    state_prices = pd.Series([10000, 9950, 9900, 9800, 10000])
    ok, _ = calc._check_long_signal(
        *_long_args(_row(10000.0, 10000.0, 10000.0), [], state_prices)
    )
    assert ok is False


def test_func_mode_blocks_short_when_step_hits(monkeypatch):
    _permissive_config(monkeypatch)
    _set_func_mode(monkeypatch, w_min=5, w_max=5, steps=1)
    calc = _make_calc()
    state_prices = pd.Series([10000, 10050, 10100, 10200, 10000])
    ok, _ = calc._check_short_signal(
        *_short_args(_row(10000.0, 10000.0, 10000.0), [], state_prices)
    )
    assert ok is False


def test_func_mode_all_steps_pass_allows_long(monkeypatch):
    _permissive_config(monkeypatch)
    _set_func_mode(monkeypatch, w_min=3, w_max=10, steps=3)
    calc = _make_calc()
    state_prices = pd.Series([10000.0] * 12)
    ok, _ = calc._check_long_signal(
        *_long_args(_row(10000.0, 10000.0, 10000.0), [], state_prices)
    )
    assert ok is True


def test_func_mode_disabled_steps_allows_long(monkeypatch):
    _permissive_config(monkeypatch)
    _set_func_mode(monkeypatch, w_min=5, w_max=5, steps=0)
    calc = _make_calc()
    state_prices = pd.Series([10000, 9950, 9900, 9800, 10000])
    ok, _ = calc._check_long_signal(
        *_long_args(_row(10000.0, 10000.0, 10000.0), [], state_prices)
    )
    assert ok is True


def test_group_mode_ignores_func_params(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_WINDOW_MIN", 5)
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_WINDOW_MAX", 5)
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_STEPS", 1)
    calc = _make_calc()
    state_prices = pd.Series([10000, 9950, 9900, 9800, 10000])
    ok, _ = calc._check_long_signal(
        *_long_args(_row(10000.0, 10000.0, 10000.0), [], state_prices)
    )
    assert ok is True


def test_func_mode_ignores_group_params(monkeypatch):
    _permissive_config(monkeypatch)
    _set_func_mode(monkeypatch, steps=0)
    monkeypatch.setattr(config, "PRICE_CHANGE_COUNT", 5)
    monkeypatch.setattr(config, "PRICE_CHANGE_LIMIT", 0.01)
    calc = _make_calc()
    state_prices = pd.Series([10000, 9950, 9900, 9800, 10000])
    ok, _ = calc._check_long_signal(
        *_long_args(_row(10000.0, 10000.0, 10000.0), [], state_prices)
    )
    assert ok is True


# ==================== 整数关口过滤 ====================

def test_round_level_single_side_boundaries():
    assert round_level_block(79760, 'long', 0.003) == 80000
    assert round_level_block(80000, 'long', 0.003) == 80000
    assert round_level_block(79759, 'long', 0.003) is None
    assert round_level_block(80100, 'long', 0.003) is None
    assert round_level_block(80000, 'short', 0.003) == 80000
    assert round_level_block(80240, 'short', 0.003) == 80000
    assert round_level_block(80241, 'short', 0.003) is None
    assert round_level_block(79770, 'short', 0.003) is None
    assert round_level_block(89730, 'long', 0.003) == 90000
    assert round_level_block(90270, 'short', 0.003) == 90000


def test_round_level_double_side_blocks_both_directions():
    for side in ('long', 'short'):
        for price in (79760, 79770, 80000, 80100, 80240):
            assert round_level_block(price, side, 0.003, single_side=False) == 80000
        for price in (79759, 80241):
            assert round_level_block(price, side, 0.003, single_side=False) is None


def test_round_level_disabled_and_invalid_inputs():
    assert round_level_block(79770, 'long', 0) is None
    assert round_level_block(79770, 'long', -0.1) is None
    assert round_level_block(0, 'long', 0.003) is None
    assert round_level_block(-80000, 'short', 0.003) is None
    assert round_level_block(float('nan'), 'long', 0.003) is None
    assert round_level_block(float('inf'), 'long', 0.003) is None
    assert round_level_block(79770, 'long', float('nan')) is None
    assert round_level_block('bad', 'long', 0.003) is None
    assert round_level_block(79770, 'long', 0.003, step=0) is None


def test_round_level_signal_single_side(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "ROUND_LEVEL_DEV_RATIO", 0.003)
    calc = _make_calc()
    history = []
    ok, _ = calc._check_long_signal(*_long_args(_row(79770.0, 79770.0, 79770.0), history))
    assert ok is False
    ok, _ = calc._check_long_signal(*_long_args(_row(80100.0, 80100.0, 80100.0), history))
    assert ok is True
    ok, _ = calc._check_short_signal(*_short_args(_row(80100.0, 80100.0, 80100.0), history))
    assert ok is False
    ok, _ = calc._check_short_signal(*_short_args(_row(79770.0, 79770.0, 79770.0), history))
    assert ok is True


def test_round_level_signal_double_side(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "ROUND_LEVEL_DEV_RATIO", 0.003)
    monkeypatch.setattr(config, "ROUND_LEVEL_SINGLE_SIDE", False)
    calc = _make_calc()
    ok, _ = calc._check_long_signal(*_long_args(_row(80100.0, 80100.0, 80100.0), []))
    assert ok is False
    ok, _ = calc._check_short_signal(*_short_args(_row(79770.0, 79770.0, 79770.0), []))
    assert ok is False
    ok, _ = calc._check_long_signal(*_long_args(_row(80241.0, 80241.0, 80241.0), []))
    assert ok is True
    ok, _ = calc._check_short_signal(*_short_args(_row(79759.0, 79759.0, 79759.0), []))
    assert ok is True


@pytest.mark.parametrize("raw_value,expected", [("false", False), ("true", True)])
def test_round_level_signal_string_boolean(monkeypatch, raw_value, expected):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "ROUND_LEVEL_DEV_RATIO", 0.003)
    monkeypatch.setattr(config, "ROUND_LEVEL_SINGLE_SIDE", raw_value)
    calc = _make_calc()
    ok, _ = calc._check_long_signal(*_long_args(_row(80100.0, 80100.0, 80100.0), []))
    assert ok is expected


def test_round_level_disabled_does_not_change_signal(monkeypatch):
    _permissive_config(monkeypatch)
    calc = _make_calc()
    ok, _ = calc._check_long_signal(*_long_args(_row(79770.0, 79770.0, 79770.0), []))
    assert ok is True
    ok, _ = calc._check_short_signal(*_short_args(_row(80100.0, 80100.0, 80100.0), []))
    assert ok is True


# ==================== ENABLE_MA5_MA10 已停用 ====================

def test_enable_ma5_ma10_no_longer_blocks(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "ENABLE_MA5_MA10", True)
    calc = _make_calc()
    row = _row(100.0, 100.5, 99.5)
    row["vol_ma5"] = 10.0
    row["vol_ma10"] = 20.0  # vol_ma5 < vol_ma10，旧逻辑会拒绝
    ok, _ = calc._check_long_signal(*_long_args(row, []))
    assert ok is True


# ==================== 15m ATR14 / 当前收盘价 ====================

def _atr_test_frame():
    tr_values = np.arange(1.0, 16.0)
    return pd.DataFrame({
        "open_time": pd.date_range("2026-01-01", periods=15, freq="15min", tz="UTC"),
        "high": 100.0 + tr_values,
        "low": 100.0,
        "close": 100.0,
    })


def test_atr14_uses_sma14_and_wall_clock_buckets():
    source = _atr_test_frame()

    result = precompute_atr14_15m(source)

    assert result.loc[:12, "atr14_15m"].isna().all()
    assert result.loc[13, "atr14_15m"] == pytest.approx(np.mean(np.arange(1.0, 15.0)))
    assert result.loc[14, "atr14_15m"] == pytest.approx(np.mean(np.arange(2.0, 16.0)))

    # 去掉首行后仍有足够历史，相同时间的结果不随DataFrame行号改变。
    sliced = precompute_atr14_15m(source.iloc[1:])
    assert sliced.iloc[-1]["atr14_15m"] == pytest.approx(result.loc[14, "atr14_15m"])


def test_atr14_ratio_uses_current_1m_close():
    source = _atr_test_frame()
    source.loc[14, ["high", "low", "close"]] = [120.0, 100.0, 120.0]

    result = precompute_atr14_15m(source)

    expected_atr = (np.arange(2.0, 15.0).sum() + 20.0) / 14.0
    assert result.loc[14, "atr14_15m"] == pytest.approx(expected_atr)
    assert result.loc[14, "atr14_15m_close_ratio"] == pytest.approx(expected_atr / 120.0)


def test_atr14_forming_15m_bar_has_no_lookahead():
    start = pd.Timestamp("2026-01-01", tz="UTC")
    times = list(pd.date_range(start, periods=14, freq="15min"))
    times.extend([start + pd.Timedelta(minutes=210), start + pd.Timedelta(minutes=211)])
    source = pd.DataFrame({
        "open_time": times,
        "high": [101.0] * 15 + [200.0],
        "low": 100.0,
        "close": 100.0,
    })

    full = precompute_atr14_15m(source)
    prefix = precompute_atr14_15m(source.iloc[:-1])

    assert full.loc[14, "atr14_15m"] == pytest.approx(1.0)
    assert prefix.loc[14, "atr14_15m"] == pytest.approx(full.loc[14, "atr14_15m"])
    assert full.loc[15, "atr14_15m"] == pytest.approx((13.0 + 100.0) / 14.0)


def test_atr14_invalid_ohlc_produces_unavailable_ratio():
    source = _atr_test_frame()
    source.loc[14, "close"] = 0.0
    result = precompute_atr14_15m(source)
    assert np.isnan(result.loc[14, "atr14_15m_close_ratio"])

    source = _atr_test_frame()
    source.loc[14, "high"] = np.inf
    result = precompute_atr14_15m(source)
    assert np.isnan(result.loc[14, "atr14_15m"])


def test_attach_current_atr14_uses_history_plus_current_row():
    source = _atr_test_frame()
    history = source.iloc[:-1].to_dict("records")
    row = source.iloc[-1].to_dict()

    _attach_current_atr14(history, row)

    expected = precompute_atr14_15m(source).iloc[-1]
    assert row["atr14_15m"] == pytest.approx(expected["atr14_15m"])
    assert row["atr14_15m_close_ratio"] == pytest.approx(expected["atr14_15m_close_ratio"])


def _atr_signal_row(ratio=None, close=10000.0, include_atr=True):
    row = _row(close, close + 1.0, close - 1.0)
    if include_atr:
        row["atr14_15m"] = ratio * close if ratio is not None else None
        row["atr14_15m_close_ratio"] = ratio
    return row


def _run_atr_signal(side, row):
    calc = _make_calc()
    if side == "long":
        return calc._check_long_signal(*_long_args(row, []))[0]
    return calc._check_short_signal(*_short_args(row, []))[0]


@pytest.mark.parametrize("side", ["long", "short"])
def test_atr14_ratio_above_limit_blocks_open(monkeypatch, side):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "ATR14_15M_CLOSE_RATIO_LIMIT", 0.01)

    assert _run_atr_signal(side, _atr_signal_row(ratio=0.0101)) is False


@pytest.mark.parametrize("side", ["long", "short"])
def test_atr14_ratio_equal_to_or_below_limit_allows_open(monkeypatch, side):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "ATR14_15M_CLOSE_RATIO_LIMIT", 0.01)

    for ratio in (0.01, 0.009):
        assert _run_atr_signal(side, _atr_signal_row(ratio=ratio)) is True


@pytest.mark.parametrize("limit", [0, -0.1])
def test_atr14_disabled_does_not_require_columns(monkeypatch, limit):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "ATR14_15M_CLOSE_RATIO_LIMIT", limit)

    assert _run_atr_signal("long", _atr_signal_row(include_atr=False)) is True


@pytest.mark.parametrize("ratio", [np.nan, np.inf, -0.01, None])
def test_atr14_invalid_ratio_blocks_when_enabled(monkeypatch, ratio):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "ATR14_15M_CLOSE_RATIO_LIMIT", 0.01)

    assert _run_atr_signal("long", _atr_signal_row(ratio=ratio)) is False


def test_atr14_missing_ratio_and_invalid_close_block_when_enabled(monkeypatch):
    _permissive_config(monkeypatch)
    monkeypatch.setattr(config, "ATR14_15M_CLOSE_RATIO_LIMIT", 0.01)

    assert _run_atr_signal("long", _atr_signal_row(include_atr=False)) is False
    assert _run_atr_signal("short", _atr_signal_row(ratio=0.005, close=0.0)) is False


# ==================== 参数导出 ====================

def test_get_signal_params_exports_new_keys():
    params = SignalCalculator.get_signal_params()
    for key in (
        "m_price_change_f", "m_price_change_minutes_f",
        "m_price_change_g", "m_price_change_minutes_g",
        "price_change_count_f", "price_change_limit_f",
        "price_change_count_g", "price_change_limit_g",
        "safe_range_window_hours", "safe_range_swing_ratio", "safe_range_near_ratio",
        "safe_range_window_hours_b", "safe_range_swing_ratio_b", "safe_range_near_ratio_b",
        "safe_range_window_hours_c", "safe_range_swing_ratio_c", "safe_range_near_ratio_c",
        "safe_range_mode", "safe_range_linear_hours",
        "safe_range_linear_a", "safe_range_linear_b",
        "price_change_mode", "price_change_func_window_min",
        "price_change_func_window_max", "price_change_func_steps",
        "round_level_step", "round_level_dev_ratio", "round_level_single_side",
        "atr14_15m_close_ratio_limit",
    ):
        assert key in params, f"缺少导出参数: {key}"


def test_trade_params_template_contains_new_filter_inputs():
    template = (PROJECT_ROOT / "web" / "templates" / "trade_params.html").read_text(encoding="utf-8")
    for input_name in (
        "price_change_mode",
        "price_change_func_window_min",
        "price_change_func_window_max",
        "price_change_func_steps",
        "safe_range_mode",
        "safe_range_linear_hours",
        "safe_range_linear_a",
        "safe_range_linear_b",
        "round_level_step",
        "round_level_dev_ratio",
        "round_level_single_side",
        "atr14_15m_close_ratio_limit",
    ):
        assert f'name="{input_name}"' in template
