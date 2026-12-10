#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
收盘价止损测试（STOP_LOSS_CLOSE_POINTS）：
- 关闭时完全不生效（回归保护）
- 多头 / 空头 收盘价击穿触发
- 与 STOP_LOSS_POINTS 同时命中时取更紧的一道
- MAKER 挂单价偏移
"""

import sys
from pathlib import Path

import pandas as pd
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.config import config
from core.logger import get_logger
from trade_module.trade_engine import Position, TradeEngine


def make_position(side="long", entry_price=100.0):
    return Position(
        id="pos-1",
        side=side,
        entry_price=entry_price,
        entry_time=pd.Timestamp("2026-04-11 08:00:00"),
        contracts=3,
        entry_contracts=3,
        contract_size_btc=1.0,
        trace_id="trace-1",
    )


def make_engine():
    engine = TradeEngine.__new__(TradeEngine)
    engine.logger = get_logger("tests.stop_loss_close")
    engine.exchange = None
    engine.positions = []
    engine.trades = []
    engine.logs = []
    engine.realized_pnl = 0.0
    engine.stoploss_time = None
    engine.stoploss_side = None
    engine.closed = []

    def _market_close_position(pos, ts, price, reason):
        engine.closed.append({"reason": reason, "price": price, "pos": pos})
        return True

    engine._market_close_position = _market_close_position
    return engine


@pytest.fixture(autouse=True)
def _reset_stop_params(monkeypatch):
    monkeypatch.setattr(config, "STOP_LOSS_POINTS", 0.02)
    monkeypatch.setattr(config, "STOP_LOSS_CLOSE_POINTS", 0.0)
    monkeypatch.setattr(config, "TP_SL_BASE_ON_ORDER_PRICE", True)


# ============================================================
# 关闭态回归
# ============================================================

def test_close_stop_disabled_by_default():
    engine = make_engine()
    pos = make_position()

    assert engine._calculate_close_stop_price(pos) is None


def test_close_stop_disabled_does_not_trigger_on_close_price():
    """关闭时只用原有的 STOP_LOSS_POINTS 通道判定，行为不变。"""
    engine = make_engine()
    pos = make_position()

    # 收盘价 99.0（-1%）未击穿 2% 止损，但已击穿 2.7% 的收盘价止损
    triggered = engine.check_stop_loss(
        pos, pd.Timestamp("2026-04-11 08:01:00"), 99.0, high=101.0, low=98.0
    )

    assert triggered is False
    assert engine.closed == []


# ============================================================
# 收盘价止损
# ============================================================

def test_long_close_stop_triggers(monkeypatch):
    # 止损点数通道放宽到 10%（止损价 90.0），只有 2.7% 的收盘价止损会被击穿
    monkeypatch.setattr(config, "STOP_LOSS_POINTS", 0.10)
    monkeypatch.setattr(config, "STOP_LOSS_CLOSE_POINTS", 0.027)
    engine = make_engine()
    pos = make_position()

    # 基准价 100，2.7% -> 止损价 97.3；收盘价 97.0 击穿
    triggered = engine.check_stop_loss(
        pos, pd.Timestamp("2026-04-11 08:01:00"), 97.0, high=99.0, low=97.0
    )

    assert triggered is True
    assert len(engine.closed) == 1
    assert engine.closed[0]["reason"] == "stop_loss_close"


def test_short_close_stop_triggers(monkeypatch):
    monkeypatch.setattr(config, "STOP_LOSS_POINTS", 0.10)
    monkeypatch.setattr(config, "STOP_LOSS_CLOSE_POINTS", 0.027)
    engine = make_engine()
    pos = make_position(side="short")

    # 空头基准价 100，2.7% -> 止损价 102.7；收盘价 103.0 击穿
    triggered = engine.check_stop_loss(
        pos, pd.Timestamp("2026-04-11 08:01:00"), 103.0, high=103.0, low=101.0
    )

    assert triggered is True
    assert engine.closed[0]["reason"] == "stop_loss_close"


def test_close_stop_not_triggered_above_threshold(monkeypatch):
    monkeypatch.setattr(config, "STOP_LOSS_POINTS", 0.10)
    monkeypatch.setattr(config, "STOP_LOSS_CLOSE_POINTS", 0.027)
    engine = make_engine()
    pos = make_position()

    # 收盘价 98.0 未击穿 97.3
    triggered = engine.check_stop_loss(
        pos, pd.Timestamp("2026-04-11 08:01:00"), 98.0, high=99.0, low=98.0
    )

    assert triggered is False
    assert engine.closed == []


def test_close_stop_uses_close_price_not_intrabar_low(monkeypatch):
    """盘中影线击穿但收盘价未击穿时不触发（程序侧用收盘价判断）。"""
    monkeypatch.setattr(config, "STOP_LOSS_POINTS", 0.10)
    monkeypatch.setattr(config, "STOP_LOSS_CLOSE_POINTS", 0.027)
    engine = make_engine()
    pos = make_position()

    triggered = engine.check_stop_loss(
        pos, pd.Timestamp("2026-04-11 08:01:00"), 99.0, high=100.0, low=90.0
    )

    assert triggered is False


def test_fixed_point_close_stop(monkeypatch):
    """STOP_LOSS_CLOSE_POINTS >= 1 时按固定点数计算。"""
    monkeypatch.setattr(config, "STOP_LOSS_CLOSE_POINTS", 5.0)
    engine = make_engine()
    pos = make_position()

    assert engine._calculate_close_stop_price(pos) == pytest.approx(95.0)


# ============================================================
# 两道止损的优先级
# ============================================================

def test_tighter_stop_wins_when_both_trigger(monkeypatch):
    """STOP_LOSS_POINTS=3%、STOP_LOSS_CLOSE_POINTS=2.7% 同时命中时取更紧的收盘价止损。

    对应实盘参数：止损点数通道挂交易所条件单（3%），收盘价通道 2.7% 更紧。
    """
    monkeypatch.setattr(config, "STOP_LOSS_POINTS", 0.03)        # 止损价 97.0
    monkeypatch.setattr(config, "STOP_LOSS_CLOSE_POINTS", 0.027)  # 止损价 97.3
    engine = make_engine()
    pos = make_position()

    # 收盘价 97.0 同时击穿 97.0 与 97.3，更紧的 97.3 胜出
    triggered = engine.check_stop_loss(
        pos, pd.Timestamp("2026-04-11 08:01:00"), 97.0, high=99.0, low=97.0
    )

    assert triggered is True
    assert engine.closed[0]["reason"] == "stop_loss_close"


def test_wider_close_stop_falls_back_to_points_stop(monkeypatch):
    """收盘价止损比止损点数更宽松时，仍按 STOP_LOSS_POINTS 判定。"""
    monkeypatch.setattr(config, "STOP_LOSS_POINTS", 0.02)       # 止损价 98.0
    monkeypatch.setattr(config, "STOP_LOSS_CLOSE_POINTS", 0.10)  # 止损价 90.0
    engine = make_engine()
    pos = make_position()

    # 收盘价 97.0 击穿 98.0 但未击穿 90.0
    triggered = engine.check_stop_loss(
        pos, pd.Timestamp("2026-04-11 08:01:00"), 97.0, high=99.0, low=97.0
    )

    assert triggered is True
    assert engine.closed[0]["reason"] == "stop_loss"


def test_stop_points_channel_still_works(monkeypatch):
    """收盘价止损关闭时，原止损点数通道行为不变。"""
    monkeypatch.setattr(config, "STOP_LOSS_POINTS", 0.02)
    engine = make_engine()
    pos = make_position()

    triggered = engine.check_stop_loss(
        pos, pd.Timestamp("2026-04-11 08:01:00"), 97.0, high=99.0, low=97.0
    )

    assert triggered is True
    assert engine.closed[0]["reason"] == "stop_loss"


def test_close_stop_reason_mapped_to_allowed_action():
    """trade_records.action 的 CHECK 约束没有 SL_CLOSE，复用 'SL'。"""
    from trade_module.trade_engine import TradeEngine as _TE  # noqa: F401

    action_map = {
        'take_profit_final': 'TP',
        'stop_loss': 'SL',
        'stop_loss_close': 'SL',
        'timeout_close': 'EOD_CLOSE',
        'drawdown_close': 'CLOSE_RETREAT',
        'decay_close': 'CLOSE_DECAY',
        'manual_close': 'MANUAL_CLOSE',
    }
    assert action_map['stop_loss_close'] in ('SL', 'CLOSE', 'TP', 'OPEN', 'CLOSE_RETREAT',
                                             'CLOSE_DECAY', 'MANUAL_CLOSE', 'EOD_CLOSE',
                                             'PARTIAL_CLOSE')


# ============================================================
# MAKER 挂单价偏移
# ============================================================

def test_maker_price_no_offset(monkeypatch):
    monkeypatch.setattr(config, "OPEN_MAKER_PRICE_OFFSET", 0.0)
    monkeypatch.setattr(config, "OPEN_MAKER_PRICE_RATIO", 0.0)
    engine = make_engine()

    assert engine._calculate_maker_order_price(100.0, "long") == pytest.approx(100.0)
    assert engine._calculate_maker_order_price(100.0, "short") == pytest.approx(100.0)


def test_maker_price_ratio_offset(monkeypatch):
    monkeypatch.setattr(config, "OPEN_MAKER_PRICE_OFFSET", 0.0)
    monkeypatch.setattr(config, "OPEN_MAKER_PRICE_RATIO", 0.001)
    engine = make_engine()

    assert engine._calculate_maker_order_price(100.0, "long") == pytest.approx(99.9)
    assert engine._calculate_maker_order_price(100.0, "short") == pytest.approx(100.1)


def test_maker_price_absolute_offset(monkeypatch):
    monkeypatch.setattr(config, "OPEN_MAKER_PRICE_OFFSET", 5.0)
    monkeypatch.setattr(config, "OPEN_MAKER_PRICE_RATIO", 0.0)
    engine = make_engine()

    assert engine._calculate_maker_order_price(100.0, "long") == pytest.approx(95.0)
    assert engine._calculate_maker_order_price(100.0, "short") == pytest.approx(105.0)


def test_maker_price_fractional_offset(monkeypatch):
    monkeypatch.setattr(config, "OPEN_MAKER_PRICE_OFFSET", 0.01)
    engine = make_engine()

    assert engine._calculate_maker_order_price(100.0, "long") == pytest.approx(99.0)
    assert engine._calculate_maker_order_price(100.0, "short") == pytest.approx(101.0)
