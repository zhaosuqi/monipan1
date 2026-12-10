#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
开仓叠加过滤测试（对齐 bigtree/macd_refactor.py）：
- 可配置价格变化函数表达式（AST 白名单校验 + 非法回退）
- 热加载时表达式非法则拒绝应用
- BB 叠加过滤（典型价格偏离带量能占比）
- CCC 叠加过滤（相邻量能腿）
- 区间边缘缩量过滤
- 历史不足 / 时间不连续时跳过过滤（放行）
"""

import math
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.config import config
from core.config_hot_reload import ConfigHotReloader
from signal_module.signal_calculator import (
    DEFAULT_PRICE_CHANGE_FUNC_EXPRESSION,
    _build_overlay_frame,
    _compile_price_change_expression,
    _overlay_required_bars,
    _pass_overlay_entries,
    _pass_range_volume_filter,
    price_change_limit,
)


# ============================================================
# 表达式
# ============================================================

def test_default_expression_matches_legacy_formula():
    """默认表达式与改造前的硬编码公式数值完全一致（保证回归安全）。"""
    for window in (5, 20, 60, 1500):
        expected = 0.003584 * window ** 0.261502 * (math.log(window)) ** 0.808209
        assert price_change_limit(window) == pytest.approx(expected)


def test_expression_rejects_unsafe_syntax():
    for expression in (
        '__import__("os").system("ls")',
        'window_size.__class__',
        'lambda x: x',
        'window_size[0]',
        'open("/etc/passwd")',
        'window_size if window_size else 1',
    ):
        with pytest.raises(ValueError):
            _compile_price_change_expression(expression)


def test_expression_allows_supported_syntax():
    for expression in (
        '0.02 * (window_size / 60) ** 0.5 + 0.018 * window_size / (window_size + 10)',
        'log(window_size)',
        'log(window_size, 2)',
        '-window_size ** 2',
    ):
        _compile_price_change_expression(expression)


def test_price_change_limit_uses_configured_expression():
    expression = '0.02 * (window_size / 60) ** 0.5 + 0.018 * window_size / (window_size + 10)'
    value = price_change_limit(1500, expression)
    expected = 0.02 * (1500 / 60) ** 0.5 + 0.018 * 1500 / (1500 + 10)
    assert value == pytest.approx(expected)


def test_price_change_limit_falls_back_on_invalid_expression():
    """非法表达式不抛错中断交易，回退到默认表达式。"""
    value = price_change_limit(60, 'window_size.__class__')
    expected = 0.003584 * 60 ** 0.261502 * (math.log(60)) ** 0.808209
    assert value == pytest.approx(expected)


class _SilentLogger:
    def warning(self, *args, **kwargs):
        pass

    def info(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


def test_hot_reload_rejects_invalid_expression(monkeypatch):
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_EXPRESSION", DEFAULT_PRICE_CHANGE_FUNC_EXPRESSION)
    reloader = ConfigHotReloader.__new__(ConfigHotReloader)
    reloader.logger = _SilentLogger()

    applied = reloader._apply_params({"price_change_func_expression": 'window_size.__class__'})

    assert applied == 0
    assert config.PRICE_CHANGE_FUNC_EXPRESSION == DEFAULT_PRICE_CHANGE_FUNC_EXPRESSION


def test_hot_reload_accepts_valid_expression(monkeypatch):
    monkeypatch.setattr(config, "PRICE_CHANGE_FUNC_EXPRESSION", DEFAULT_PRICE_CHANGE_FUNC_EXPRESSION)
    reloader = ConfigHotReloader.__new__(ConfigHotReloader)
    reloader.logger = _SilentLogger()
    expression = '0.02 * (window_size / 60) ** 0.5'

    applied = reloader._apply_params({"price_change_func_expression": expression})

    assert applied == 1
    assert config.PRICE_CHANGE_FUNC_EXPRESSION == expression


# ============================================================
# 辅助数据
# ============================================================

def _rows(count, start="2026-07-01 00:00:00", high=100.0, low=100.0,
          close=100.0, volume=10.0, step_minutes=1, skip_at=None):
    """构造连续的1m K线行（open_time 连续）。skip_at 指定跳过的分钟索引。"""
    base = datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
    result = []
    for index in range(count):
        if skip_at is not None and index == skip_at:
            base += timedelta(minutes=step_minutes)
            continue
        result.append({
            "open_time": base.strftime("%Y-%m-%d %H:%M:%S"),
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        })
        base += timedelta(minutes=step_minutes)
    return result


def _frame(history, current, need):
    return _build_overlay_frame(history, current, need)


# ============================================================
# BB
# ============================================================

def test_bb_blocks_when_gap_volume_ratio_exceeds_cap(monkeypatch):
    monkeypatch.setattr(config, "BB_ENABLED", True)
    monkeypatch.setattr(config, "BB_MINUTES", 10)
    monkeypatch.setattr(config, "BB_BAND", 0.01)
    monkeypatch.setattr(config, "BB_CAP", 0.29)
    monkeypatch.setattr(config, "CCC_ENABLED", False)

    # 每根 K 线典型价 (101+100+100)/3 = 100.33 > 收盘价 100，gap 落在 (0, 0.01]
    history = _rows(10, high=101.0, low=100.0, close=100.0, volume=1.0)
    current = {
        "open_time": "2026-07-01 00:10:00",
        "high": 101.0, "low": 100.0, "close": 100.0, "volume": 1.0,
    }
    frame = _frame(history, current, _overlay_required_bars())

    assert _pass_overlay_entries(frame, current, "多头") is False


def test_bb_passes_when_gap_volume_ratio_below_cap(monkeypatch):
    monkeypatch.setattr(config, "BB_ENABLED", True)
    monkeypatch.setattr(config, "BB_MINUTES", 10)
    monkeypatch.setattr(config, "BB_BAND", 0.01)
    monkeypatch.setattr(config, "BB_CAP", 0.29)
    monkeypatch.setattr(config, "CCC_ENABLED", False)

    # 典型价 (100+99+100)/3 = 99.67 < 收盘价，gap 为负，不计入命中量能
    history = _rows(10, high=100.0, low=99.0, close=100.0, volume=1.0)
    current = {
        "open_time": "2026-07-01 00:10:00",
        "high": 100.0, "low": 99.0, "close": 100.0, "volume": 1.0,
    }
    frame = _frame(history, current, _overlay_required_bars())

    assert _pass_overlay_entries(frame, current, "多头") is True


def test_bb_skipped_when_time_not_continuous(monkeypatch):
    """时间不连续时跳过 BB 过滤（放行），与 bigtree window(n) 语义一致。"""
    monkeypatch.setattr(config, "BB_ENABLED", True)
    monkeypatch.setattr(config, "BB_MINUTES", 10)
    monkeypatch.setattr(config, "BB_BAND", 0.01)
    monkeypatch.setattr(config, "BB_CAP", 0.29)
    monkeypatch.setattr(config, "CCC_ENABLED", False)

    history = _rows(11, high=101.0, low=100.0, close=100.0, volume=1.0, skip_at=5)
    current = {
        "open_time": "2026-07-01 00:11:00",
        "high": 101.0, "low": 100.0, "close": 100.0, "volume": 1.0,
    }
    frame = _frame(history, current, _overlay_required_bars())

    assert _pass_overlay_entries(frame, current, "多头") is True


def test_bb_skipped_when_history_insufficient(monkeypatch):
    monkeypatch.setattr(config, "BB_ENABLED", True)
    monkeypatch.setattr(config, "BB_MINUTES", 10)
    monkeypatch.setattr(config, "CCC_ENABLED", False)

    history = _rows(3, high=101.0, low=100.0, close=100.0, volume=1.0)
    current = {
        "open_time": "2026-07-01 00:03:00",
        "high": 101.0, "low": 100.0, "close": 100.0, "volume": 1.0,
    }
    frame = _frame(history, current, _overlay_required_bars())

    assert frame is None
    assert _pass_overlay_entries(frame, current, "多头") is True


# ============================================================
# CCC
# ============================================================

def _ccc_setup(monkeypatch, volumes, closes):
    monkeypatch.setattr(config, "CCC_ENABLED", True)
    monkeypatch.setattr(config, "CCC_MINUTES", 2)
    monkeypatch.setattr(config, "CCC_DAY_MINUTES", 6)
    monkeypatch.setattr(config, "CCC_POSITION", 0.9)
    monkeypatch.setattr(config, "CCC_VOLUME", 1.25)
    monkeypatch.setattr(config, "CCC_PROGRESS", 0.75)
    monkeypatch.setattr(config, "BB_ENABLED", False)

    history = []
    base = datetime.strptime("2026-07-01 00:00:00", "%Y-%m-%d %H:%M:%S")
    for index, close in enumerate(closes):
        history.append({
            "open_time": (base + timedelta(minutes=index)).strftime("%Y-%m-%d %H:%M:%S"),
            "high": 100.5,
            "low": 89.5,
            "close": close,
            "volume": volumes[index],
        })
    current = {
        "open_time": (base + timedelta(minutes=len(closes))).strftime("%Y-%m-%d %H:%M:%S"),
        "high": 100.5, "low": 89.5, "close": closes[-1], "volume": volumes[-1],
    }
    return history, current


def test_ccc_blocks_when_volume_and_progress_conditions_met(monkeypatch):
    history, current = _ccc_setup(
        monkeypatch,
        volumes=[1, 1, 2, 2, 5, 5],
        closes=[90, 95, 98, 99, 99.5, 100],
    )
    frame = _frame(history, current, _overlay_required_bars())

    assert _pass_overlay_entries(frame, current, "多头") is False


def test_ccc_passes_when_volume_ratio_insufficient(monkeypatch):
    """后一腿量能不足 CCC_VOLUME*v1 时不否决。"""
    history, current = _ccc_setup(
        monkeypatch,
        volumes=[1, 1, 5, 5, 2, 2],
        closes=[90, 95, 98, 99, 99.5, 100],
    )
    frame = _frame(history, current, _overlay_required_bars())

    assert _pass_overlay_entries(frame, current, "多头") is True


def test_ccc_passes_when_price_not_at_range_edge(monkeypatch):
    """价格不在区间边缘（position 不足）时不否决。"""
    history, current = _ccc_setup(
        monkeypatch,
        volumes=[1, 1, 2, 2, 5, 5],
        closes=[90, 95, 98, 99, 99.5, 100],
    )
    current = dict(current)
    current["close"] = 90.0
    frame = _frame(history, current, _overlay_required_bars())

    assert _pass_overlay_entries(frame, current, "多头") is True


# ============================================================
# 区间边缘缩量过滤
# ============================================================

def _range_setup(monkeypatch, current_close, current_volume, reference_volume):
    monkeypatch.setattr(config, "RANGE_VOLUME_FILTER_ENABLED", True)
    monkeypatch.setattr(config, "RANGE_LOOKBACK_HOURS", 1)   # 60 根
    monkeypatch.setattr(config, "RANGE_POSITION_THRESHOLD", 0.9)
    monkeypatch.setattr(config, "VOLUME_WINDOW_MIN", 1)
    monkeypatch.setattr(config, "VOLUME_WINDOW_MAX", 2)
    monkeypatch.setattr(config, "VOLUME_REFERENCE_MINUTES", 5)
    monkeypatch.setattr(config, "MEAN_VOLUME_RATIO_THRESHOLD", 1.2)

    history = _rows(59, high=110.0, low=100.0, close=105.0, volume=reference_volume)
    current = {
        "open_time": "2026-07-01 00:59:00",
        "high": 110.0, "low": 109.0, "close": current_close, "volume": current_volume,
    }
    return history, current


def test_range_volume_blocks_at_range_edge_with_low_volume(monkeypatch):
    history, current = _range_setup(monkeypatch, current_close=109.5, current_volume=5.0,
                                    reference_volume=10.0)
    frame = _frame(history, current, _overlay_required_bars())

    assert _pass_range_volume_filter(frame, current, "多头") is False


def test_range_volume_passes_when_not_at_range_edge(monkeypatch):
    history, current = _range_setup(monkeypatch, current_close=105.0, current_volume=5.0,
                                    reference_volume=10.0)
    frame = _frame(history, current, _overlay_required_bars())

    assert _pass_range_volume_filter(frame, current, "多头") is True


def test_range_volume_passes_when_volume_ratio_sufficient(monkeypatch):
    history, current = _range_setup(monkeypatch, current_close=109.5, current_volume=50.0,
                                    reference_volume=10.0)
    frame = _frame(history, current, _overlay_required_bars())

    assert _pass_range_volume_filter(frame, current, "多头") is True


def test_range_volume_skipped_when_history_insufficient(monkeypatch):
    history, current = _range_setup(monkeypatch, current_close=109.5, current_volume=5.0,
                                    reference_volume=10.0)
    short_history = history[:10]
    frame = _frame(short_history, current, _overlay_required_bars())

    assert _pass_range_volume_filter(frame, current, "多头") is True


def test_range_volume_disabled_passes(monkeypatch):
    monkeypatch.setattr(config, "RANGE_VOLUME_FILTER_ENABLED", False)
    assert _pass_range_volume_filter(None, {"close": 100.0}, "多头") is True
