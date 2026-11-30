#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
信号计算器 - 基于MACD V5.0算法

参考: archive_old/macd_refactor.py 中的 macd_v5_0_signal 函数
集成移动平均值实时计算功能
"""

import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

import numpy as np
import pandas as pd

from core.config import config
from core.config_hot_reload import ROLLING_MEAN_FIELD_MAP
from core.logger import get_logger
from signal_module.rolling_mean_tracker import get_rolling_mean_tracker
from signal_module.time_rolling_mean import get_time_rolling_mean_tracker

logger = get_logger('signal_module.calculator')


class SafeRangeAnchor(NamedTuple):
    anchor: float        # 锚定点 M：多头为范围内最高收盘价，空头为最低收盘价
    leg_price: float     # 腿端点：多头为低点 L，空头为高点 A
    swing_price: float   # 摆动点：多头为高点 H，空头为低点 B


def _find_safe_range_anchor(window_closes, s, swing_ratio, side):
    """在窗口收盘价中定位锚定点 M，用于判断信号点 S 是否处于"前高/前低"附近。

    移植自 macd_refactor.py V5.0，逻辑保持一致。

    window_closes: 一维数组，按时间从最旧到最新（不含当前 bar）。
    s: 当前信号点收盘价。
    swing_ratio: 摆动幅度（如 0.02 表示 2%），仅用于第1步定位 L/A。
    side: 'long' 或 'short'，short 走完全镜像逻辑。

    多头：从最新向前找最近的 close <= s*(1-swing) 的低点 L；然后在窗口起点
    到 L 之间直接取最高收盘价作为锚点 M（不再要求 M >= L*(1+swing)）。
    L 之前没有任何 K 线时视为不存在 M，返回 None（视为安全，放行）。
    """
    closes = np.asarray(window_closes, dtype=float)
    n = closes.size
    if n == 0 or not np.isfinite(s) or s <= 0 or swing_ratio <= 0:
        return None
    is_long = side == 'long'

    # 第1步：多头找低于 S 的最近点 L；空头找高于 S 的最近点 A
    leg_threshold = s * (1 - swing_ratio) if is_long else s * (1 + swing_ratio)
    leg_idx = -1
    for j in range(n - 1, -1, -1):
        c = closes[j]
        if (is_long and c <= leg_threshold) or (not is_long and c >= leg_threshold):
            leg_idx = j
            break
    if leg_idx <= 0:
        # 找不到 L/A，或 L/A 就在窗口起点（之前没有 K 线可取极值）
        return None
    leg_price = closes[leg_idx]

    # 第2步：在窗口起点到 L/A 之间取最高（多头）/最低（空头）收盘价作为锚点 M
    seg = closes[:leg_idx]
    if not np.isfinite(seg).any():
        return None
    swing_idx = int(np.nanargmax(seg) if is_long else np.nanargmin(seg))
    anchor = float(seg[swing_idx])
    return SafeRangeAnchor(anchor=anchor, leg_price=leg_price, swing_price=anchor)


def _build_linear_safe_range_checks():
    """线性模式：从1小时到最大小时数逐档生成安全范围检查。"""
    def _f(name, default=0.0):
        try:
            return float(getattr(config, name, default))
        except Exception:
            return 0.0

    a = _f("SAFE_RANGE_LINEAR_A")
    b = _f("SAFE_RANGE_LINEAR_B")
    max_hours = _f("SAFE_RANGE_LINEAR_HOURS", 100.0)
    if not np.isfinite(a) or not np.isfinite(b) or not np.isfinite(max_hours) or a <= 0 or b <= 0 or max_hours < 1:
        return []

    checks = []
    for k in range(1, int(max_hours) + 1):
        w = float(k)
        checks.append((f"L{k}", w, w / a, w / b))
    return checks


def _pass_safe_range(history_rows: List[Dict], row: Dict, side_text: str) -> bool:
    """安全范围检查：固定组或线性档位全部通过才放行。

    固定组中任一参数<=0该组关闭；线性参数非法时线性模式关闭。
    history_rows 不含当前K线，与 V5.0 的 alldf['close'].iloc[i-bars:i] 对应。
    """
    _sr_mode = str(getattr(config, "SAFE_RANGE_MODE", "group")).strip().lower()
    if _sr_mode == "linear":
        checks = _build_linear_safe_range_checks()
    else:
        checks = [
            ("A", getattr(config, "SAFE_RANGE_WINDOW_HOURS", 0), getattr(config, "SAFE_RANGE_SWING_RATIO", 0), getattr(config, "SAFE_RANGE_NEAR_RATIO", 0)),
            ("B", getattr(config, "SAFE_RANGE_WINDOW_HOURS_B", 0), getattr(config, "SAFE_RANGE_SWING_RATIO_B", 0), getattr(config, "SAFE_RANGE_NEAR_RATIO_B", 0)),
            ("C", getattr(config, "SAFE_RANGE_WINDOW_HOURS_C", 0), getattr(config, "SAFE_RANGE_SWING_RATIO_C", 0), getattr(config, "SAFE_RANGE_NEAR_RATIO_C", 0)),
        ]
    for group_name, raw_hours, raw_swing, raw_near in checks:
        try:
            window_hours = float(raw_hours)
        except Exception:
            window_hours = 0.0
        try:
            swing_ratio = float(raw_swing)
        except Exception:
            swing_ratio = 0.0
        try:
            near_ratio = float(raw_near)
        except Exception:
            near_ratio = 0.0
        if window_hours <= 0 or swing_ratio <= 0 or near_ratio <= 0:
            continue
        bars = int(window_hours * 60)
        if bars <= 0:
            continue
        window_closes = [item['close'] for item in history_rows[-bars:] if item.get('close') is not None]
        sr_side = 'long' if side_text == "多头" else 'short'
        sr_result = _find_safe_range_anchor(window_closes, row['close'], swing_ratio, sr_side)
        if sr_result is None:
            continue
        if abs(row['close'] - sr_result.anchor) / sr_result.anchor <= near_ratio:
            logger.debug(
                "DEBUG: 跳过%s开仓 due to safe range anchor at %s, group=%s, close=%s, anchor=%s, leg_price=%s, swing_price=%s, near_ratio=%s, swing_ratio=%s, window_hours=%s",
                side_text,
                row.get('close_time'),
                group_name,
                row['close'],
                sr_result.anchor,
                sr_result.leg_price,
                sr_result.swing_price,
                near_ratio,
                swing_ratio,
                window_hours,
            )
            return False
    return True


def price_change_limit(window_size: int) -> float:
    """根据窗口大小计算价格变化阈值。"""
    return 0.003584 * window_size ** 0.261502 * (math.log(window_size)) ** 0.808209


def _build_func_price_change_checks():
    """函数模式：在窗口范围内均分档位，并按窗口大小计算阈值。"""
    def _i(name, default=0):
        try:
            return int(getattr(config, name, default))
        except Exception:
            return 0

    steps = _i("PRICE_CHANGE_FUNC_STEPS")
    w_min = _i("PRICE_CHANGE_FUNC_WINDOW_MIN")
    w_max = _i("PRICE_CHANGE_FUNC_WINDOW_MAX")
    if steps <= 0 or w_min <= 0 or w_max <= 0:
        return []
    if steps == 1:
        fracs = [0.0]
    else:
        fracs = [k / (steps - 1) for k in range(steps)]
    checks = []
    seen = set()
    for frac in fracs:
        count = int(round(w_min + (w_max - w_min) * frac))
        if count <= 0 or count in seen:
            continue
        seen.add(count)
        checks.append((f"F{len(checks) + 1}", count, price_change_limit(count)))
    return checks


def round_level_block(price, side, dev_ratio, step=10000, single_side=True):
    """价格处于整数关口禁区时返回关口价 N，否则返回 None。"""
    try:
        p = float(price)
        dev = float(dev_ratio)
        st = float(step)
    except Exception:
        return None
    if not (np.isfinite(p) and np.isfinite(dev) and np.isfinite(st)):
        return None
    if p <= 0 or dev <= 0 or st <= 0:
        return None
    m = p / st
    eps = 1e-9
    tol = st * 1e-9
    if side == 'long' or not single_side:
        n_high = math.ceil(m - eps) * st
        if n_high * (1 - dev) - tol <= p <= n_high + tol:
            return n_high
    if side == 'short' or not single_side:
        n_low = math.floor(m + eps) * st
        if n_low - tol <= p <= n_low * (1 + dev) + tol:
            return n_low
    return None


def _pass_round_level(row: Dict, side_text: str) -> bool:
    """整数关口过滤：单边时关口下方禁多、上方禁空；双边时两侧均禁。"""
    try:
        dev_ratio = float(getattr(config, "ROUND_LEVEL_DEV_RATIO", 0))
    except Exception:
        dev_ratio = 0.0
    if dev_ratio <= 0:
        return True

    side = 'long' if side_text == "多头" else 'short'
    step = getattr(config, "ROUND_LEVEL_STEP", 10000)
    single_raw = getattr(config, "ROUND_LEVEL_SINGLE_SIDE", True)
    if isinstance(single_raw, str):
        single_side = single_raw.strip().lower() in ("true", "1", "on", "yes")
    else:
        single_side = bool(single_raw)

    level = round_level_block(row['close'], side, dev_ratio, step, single_side)
    if level is None:
        return True
    logger.debug(
        "DEBUG: 跳过%s开仓 due to round level at %s, close=%s, level=%s, "
        "dev_ratio=%s, step=%s, single_side=%s",
        side_text,
        row.get('close_time'),
        row['close'],
        level,
        dev_ratio,
        step,
        single_side,
    )
    return False


def precompute_atr14_15m(df, period=14):
    """按墙钟15m K线计算 SMA(TR, 14)，并因果对齐到每根1m K线。

    当前15m K线只累计到当前1m行；ATR使用此前13根已完成15m K线的TR
    与当前forming TR。分母为当前1m收盘价，不使用后续分钟数据。
    """
    result = df.copy().reset_index(drop=True)
    result["atr14_15m"] = np.nan
    result["atr14_15m_close_ratio"] = np.nan
    required = {"open_time", "high", "low", "close"}
    if period < 2 or result.empty or not required.issubset(result.columns):
        return result

    result["_atr_open_time"] = pd.to_datetime(result["open_time"], errors="coerce", utc=True)
    result = result.sort_values("_atr_open_time", kind="mergesort").reset_index(drop=True)
    for column in ("high", "low", "close"):
        result[f"_atr_{column}"] = pd.to_numeric(result[column], errors="coerce")

    finite_ohlc = (
        np.isfinite(result["_atr_high"])
        & np.isfinite(result["_atr_low"])
        & np.isfinite(result["_atr_close"])
    )
    result["_atr_valid"] = (
        result["_atr_open_time"].notna()
        & finite_ohlc
        & (result["_atr_high"] >= result["_atr_low"])
        & (result["_atr_low"] > 0)
        & (result["_atr_close"] > 0)
    )
    result["_atr_bucket"] = result["_atr_open_time"].dt.floor("15min")

    bars = result.groupby("_atr_bucket", sort=True).agg(
        high=("_atr_high", "max"),
        low=("_atr_low", "min"),
        close=("_atr_close", "last"),
        valid=("_atr_valid", "all"),
    )
    bars["valid"] = bars["valid"].astype(bool)
    bars.loc[~bars["valid"], ["high", "low", "close"]] = np.nan
    bars["prev_close"] = bars["close"].shift(1)
    tr = pd.concat(
        [
            bars["high"] - bars["low"],
            (bars["high"] - bars["prev_close"]).abs(),
            (bars["low"] - bars["prev_close"]).abs(),
        ],
        axis=1,
    ).max(axis=1)
    # 首根15m K线允许用high-low；后续K线缺前收盘时TR不可用。
    missing_previous_close = bars["prev_close"].isna() & pd.Series(
        np.arange(len(bars)) > 0, index=bars.index
    )
    tr[missing_previous_close] = np.nan
    bars["tr"] = tr
    bars["previous_tr_sum"] = bars["tr"].rolling(
        period - 1, min_periods=period - 1
    ).sum().shift(1)

    grouped = result.groupby("_atr_bucket", sort=False)
    cumulative_high = grouped["_atr_high"].cummax()
    cumulative_low = grouped["_atr_low"].cummin()
    previous_close = result["_atr_bucket"].map(bars["prev_close"])
    forming_tr = pd.concat(
        [
            cumulative_high - cumulative_low,
            (cumulative_high - previous_close).abs(),
            (cumulative_low - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    previous_tr_sum = result["_atr_bucket"].map(bars["previous_tr_sum"])
    forming_valid = grouped["_atr_valid"].cumprod().astype(bool)
    atr = (previous_tr_sum + forming_tr) / float(period)
    valid_atr = forming_valid & np.isfinite(previous_tr_sum) & np.isfinite(forming_tr)
    result["atr14_15m"] = atr.where(valid_atr)
    ratio = result["atr14_15m"] / result["_atr_close"]
    result["atr14_15m_close_ratio"] = ratio.where(
        valid_atr & (result["_atr_close"] > 0) & np.isfinite(ratio)
    )

    helper_columns = [column for column in result.columns if column.startswith("_atr_")]
    return result.drop(columns=helper_columns)


def _get_atr14_close_ratio_limit():
    try:
        limit = float(getattr(config, "ATR14_15M_CLOSE_RATIO_LIMIT", 0.0))
    except Exception:
        return 0.0
    return limit if np.isfinite(limit) and limit > 0 else 0.0


def _attach_current_atr14(history_rows, row):
    """只用最近240根1m K线计算当前ATR，避免每分钟扫描全部历史。"""
    source_rows = list((history_rows or [])[-239:]) + [row]
    calculated = precompute_atr14_15m(pd.DataFrame(source_rows))
    latest = calculated.iloc[-1]
    row["atr14_15m"] = latest["atr14_15m"]
    row["atr14_15m_close_ratio"] = latest["atr14_15m_close_ratio"]


def _pass_atr14_close_ratio(row: Dict, side_text: str) -> bool:
    """15m ATR14/当前1m收盘价超过上限时禁止开仓。"""
    limit = _get_atr14_close_ratio_limit()
    if limit <= 0:
        return True
    try:
        atr = float(row.get("atr14_15m", np.nan))
        close = float(row.get("close", np.nan))
        ratio = float(row.get("atr14_15m_close_ratio", np.nan))
    except Exception:
        atr = close = ratio = np.nan
    if (
        not all(np.isfinite(value) for value in (atr, close, ratio))
        or atr < 0
        or close <= 0
        or ratio < 0
    ):
        logger.debug(
            "DEBUG: 跳过%s开仓 due to invalid 15m ATR14 at %s, atr14=%s, close=%s, ratio=%s, limit=%s",
            side_text, row.get("close_time"), atr, close, ratio, limit,
        )
        return False
    if ratio > limit:
        logger.debug(
            "DEBUG: 跳过%s开仓 due to 15m ATR14/close at %s, atr14=%s, close=%s, ratio=%s > limit=%s",
            side_text, row.get("close_time"), atr, close, ratio, limit,
        )
        return False
    return True


@dataclass
class Signal:
    """交易信号"""
    action: str  # 'open' or 'close'
    side: str    # 'long' or 'short'
    reason: str
    confidence: float = 1.0
    details: Optional[Dict[str, Any]] = None


class SignalCalculator:
    """信号计算器 - 实现MACD V5.0策略"""


    def __init__(self):
        self.logger = logger
        self.debug_count = 0  # 调试计数器

        # 使用基于时间窗口的滚动平均值计算器
        self.time_rolling_tracker = get_time_rolling_mean_tracker()

        # 初始化各个指标的时间窗口
        # Config 参数本身就是分钟数，直接传递即可
        # 参考：cg.precompute_sampled_means(df15, 'dea1d', Config.MEANS_DEA1D_COUNT_2)

        # 15分钟指标窗口（参数就是分钟数）
        if config.MEANS_HIST15_COUNT > 0:
            self.time_rolling_tracker.init_field('macd15m', config.MEANS_HIST15_COUNT)
        if config.MEANS_DIF15_COUNT > 0:
            self.time_rolling_tracker.init_field('dif15m', config.MEANS_DIF15_COUNT)
        if config.MEANS_DEA15_COUNT > 0:
            self.time_rolling_tracker.init_field('dea15m', config.MEANS_DEA15_COUNT)

        # 15分钟指标第二组窗口
        if config.MEANS_HIST15_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('macd15m_2', config.MEANS_HIST15_COUNT_2)
        if config.MEANS_DIF15_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('dif15m_2', config.MEANS_DIF15_COUNT_2)
        if config.MEANS_DEA15_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('dea15m_2', config.MEANS_DEA15_COUNT_2)

        # 1小时指标窗口（参数就是分钟数）
        if config.MEANS_HIST1H_COUNT > 0:
            self.time_rolling_tracker.init_field('macd1h', config.MEANS_HIST1H_COUNT)
        if config.MEANS_DIF1H_COUNT > 0:
            self.time_rolling_tracker.init_field('dif1h', config.MEANS_DIF1H_COUNT)
        if config.MEANS_DEA1H_COUNT > 0:
            self.time_rolling_tracker.init_field('dea1h', config.MEANS_DEA1H_COUNT)

        # 1小时指标第二组窗口
        if config.MEANS_HIST1H_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('macd1h_2', config.MEANS_HIST1H_COUNT_2)
        if config.MEANS_DIF1H_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('dif1h_2', config.MEANS_DIF1H_COUNT_2)
        if config.MEANS_DEA1H_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('dea1h_2', config.MEANS_DEA1H_COUNT_2)

        # 4小时指标窗口（参数就是分钟数）
        if config.MEANS_HIST4_COUNT > 0:
            self.time_rolling_tracker.init_field('macd4h', config.MEANS_HIST4_COUNT)
        if config.MEANS_DIF4_COUNT > 0:
            self.time_rolling_tracker.init_field('dif4h', config.MEANS_DIF4_COUNT)
        if config.MEANS_DEA4_COUNT > 0:
            self.time_rolling_tracker.init_field('dea4h', config.MEANS_DEA4_COUNT)

        # 4小时指标第二组窗口
        if config.MEANS_HIST4_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('macd4h_2', config.MEANS_HIST4_COUNT_2)
        if config.MEANS_DIF4_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('dif4h_2', config.MEANS_DIF4_COUNT_2)
        if config.MEANS_DEA4_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('dea4h_2', config.MEANS_DEA4_COUNT_2)

        # 1天指标窗口（参数就是分钟数）
        if config.MEANS_HIST1D_COUNT > 0:
            self.time_rolling_tracker.init_field('macd1d', config.MEANS_HIST1D_COUNT)
        if config.MEANS_DIF1D_COUNT > 0:
            self.time_rolling_tracker.init_field('dif1d', config.MEANS_DIF1D_COUNT)
        if config.MEANS_DEA1D_COUNT > 0:
            self.time_rolling_tracker.init_field('dea1d', config.MEANS_DEA1D_COUNT)

        # 1天指标第二组窗口
        if config.MEANS_HIST1D_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('macd1d_2', config.MEANS_HIST1D_COUNT_2)
        if config.MEANS_DIF1D_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('dif1d_2', config.MEANS_DIF1D_COUNT_2)
        if config.MEANS_DEA1D_COUNT_2 > 0:
            self.time_rolling_tracker.init_field('dea1d_2', config.MEANS_DEA1D_COUNT_2)

        self._sync_rolling_windows_from_config()
        self.logger.info("信号计算器初始化完成,已配置时间窗口移动平均值")

    def _sync_rolling_windows_from_config(self):
        """Ensure rolling tracker windows match the current runtime config."""
        for param_key, field_name in ROLLING_MEAN_FIELD_MAP.items():
            attr_name = param_key.upper()
            try:
                window_minutes = int(getattr(config, attr_name))
            except Exception:
                continue
            self.time_rolling_tracker.init_field(field_name, window_minutes)

    @staticmethod
    def _json_safe(value: Any):
        if isinstance(value, pd.Timestamp):
            return value.isoformat()
        if isinstance(value, datetime):
            return value.isoformat()
        if hasattr(value, 'item'):
            try:
                return value.item()
            except Exception:
                return str(value)
        if isinstance(value, dict):
            return {str(k): SignalCalculator._json_safe(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [SignalCalculator._json_safe(item) for item in value]
        return value

    @staticmethod
    def _format_audit_json(payload: Dict[str, Any]) -> str:
        return json.dumps(
            SignalCalculator._json_safe(payload),
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        )

    def _build_signal_context(self, row: Dict[str, Any]) -> Dict[str, Any]:
        indicator_keys = [
            'open_time', 'close_time', 'open', 'high', 'low', 'close', 'volume',
            'macd15m', 'dif15m', 'dea15m', 'j_15',
            'macd1h', 'dif1h', 'dea1h', 'j_1h',
            'macd4h', 'dif4h', 'dea4h', 'j_4h',
            'macd1d', 'dif1d', 'dea1d',
            'hist15_mean', 'dif15_mean', 'dea15_mean',
            'hist15_mean_2', 'dif15_mean_2', 'dea15_mean_2',
            'hist1h_mean', 'dif1h_mean', 'dea1h_mean',
            'hist1h_mean_2', 'dif1h_mean_2', 'dea1h_mean_2',
            'hist4_mean', 'dif4_mean', 'dea4_mean',
            'hist4_mean_2', 'dif4_mean_2', 'dea4_mean_2',
            'hist1d_mean', 'dif1d_mean', 'dea1d_mean',
            'hist1d_mean_2', 'dif1d_mean_2', 'dea1d_mean_2',
            'vol_ma5', 'vol_ma10',
            'atr14_15m', 'atr14_15m_close_ratio',
        ]
        return {
            key: row.get(key)
            for key in indicator_keys
            if key in row
        }

    def _log_signal_rejected(
        self,
        row: Dict[str, Any],
        long_reason: str,
        short_reason: str,
    ) -> None:
        payload = {
            'event': 'open_signal_rejected',
            'open_time': row.get('open_time'),
            'close_time': row.get('close_time'),
            'close': row.get('close'),
            'long_reject_reason': long_reason or '多头条件未通过，未返回具体原因',
            'short_reject_reason': short_reason or '空头条件未通过，未返回具体原因',
            'indicators': self._build_signal_context(row),
        }
        self.logger.info(f"📋 [信号未通过] {self._format_audit_json(payload)}")

    def _log_signal_passed(
        self,
        row: Dict[str, Any],
        side: str,
        reason: str,
        opposite_reject_reason: str = '',
    ) -> None:
        payload = {
            'event': 'open_signal_passed',
            'side': side,
            'reason': reason,
            'opposite_reject_reason': opposite_reject_reason,
            'open_time': row.get('open_time'),
            'close_time': row.get('close_time'),
            'trigger_close_price': row.get('close'),
            'indicators': self._build_signal_context(row),
            'runtime_params': self.get_signal_params(),
        }
        self.logger.info("=" * 80)
        self.logger.info(f"📋 [信号通过参数快照] {self._format_audit_json(payload)}")
        self.logger.info("=" * 80)

    def calculate_open_signal(self, indicators: Dict[str, Any], row_prev=None, row_list=None, state_prices=None) -> Optional[Signal]:
        """
        计算开仓信号 - 基于MACD V5.0算法

        Args:
            indicators: 包含所有技术指标的字典
            row_prev: 前一行数据（用于价格跳空检查）
            state_prices: 价格历史数据（用于价格变化限制检查）

        Returns:
            Signal or None
        """
        # 提取指标
        row = indicators
        if _get_atr14_close_ratio_limit() > 0:
            _attach_current_atr14(row_list, row)
        # self.logger.info(f"计算开仓信号,指标数据: {row}")
        self._sync_rolling_windows_from_config()

        # 获取当前时间戳
        ts = pd.to_datetime(row.get('open_time'))

        # ========== 第一步: 更新移动平均值 ==========
        # 使用基于时间窗口的滚动平均，每次都更新
        # pandas rolling 会自动处理时间窗口内的数据

        # 15分钟指标
        hist15_mean = self.time_rolling_tracker.update('macd15m', ts, row.get('macd15m', 0))
        dif15_mean = self.time_rolling_tracker.update('dif15m', ts, row.get('dif15m', 0))
        dea15_mean = self.time_rolling_tracker.update('dea15m', ts, row.get('dea15m', 0))

        # 15分钟指标第二组
        hist15_mean_2 = self.time_rolling_tracker.update('macd15m_2', ts, row.get('macd15m', 0))
        dif15_mean_2 = self.time_rolling_tracker.update('dif15m_2', ts, row.get('dif15m', 0))
        dea15_mean_2 = self.time_rolling_tracker.update('dea15m_2', ts, row.get('dea15m', 0))

        # 1小时指标
        hist1h_mean = self.time_rolling_tracker.update('macd1h', ts, row.get('macd1h', 0))
        dif1h_mean = self.time_rolling_tracker.update('dif1h', ts, row.get('dif1h', 0))
        dea1h_mean = self.time_rolling_tracker.update('dea1h', ts, row.get('dea1h', 0))

        # 1小时指标第二组
        hist1h_mean_2 = self.time_rolling_tracker.update('macd1h_2', ts, row.get('macd1h', 0))
        dif1h_mean_2 = self.time_rolling_tracker.update('dif1h_2', ts, row.get('dif1h', 0))
        dea1h_mean_2 = self.time_rolling_tracker.update('dea1h_2', ts, row.get('dea1h', 0))

        # 4小时指标
        hist4_mean = self.time_rolling_tracker.update('macd4h', ts, row.get('macd4h', 0))
        dif4_mean = self.time_rolling_tracker.update('dif4h', ts, row.get('dif4h', 0))
        dea4_mean = self.time_rolling_tracker.update('dea4h', ts, row.get('dea4h', 0))

        # 4小时指标第二组
        hist4_mean_2 = self.time_rolling_tracker.update('macd4h_2', ts, row.get('macd4h', 0))
        dif4_mean_2 = self.time_rolling_tracker.update('dif4h_2', ts, row.get('dif4h', 0))
        dea4_mean_2 = self.time_rolling_tracker.update('dea4h_2', ts, row.get('dea4h', 0))

        # 1天指标（只在启用时计算）
        hist1d_mean = self.time_rolling_tracker.update('macd1d', ts, row.get('macd1d', 0))
        dif1d_mean = self.time_rolling_tracker.update('dif1d', ts, row.get('dif1d', 0)) 
        dea1d_mean = self.time_rolling_tracker.update('dea1d', ts, row.get('dea1d', 0)) 

        # 1天指标第二组（只在启用时计算）
        hist1d_mean_2 = self.time_rolling_tracker.update('macd1d_2', ts, row.get('macd1d', 0)) 
        dif1d_mean_2 = self.time_rolling_tracker.update('dif1d_2', ts, row.get('dif1d', 0)) 
        dea1d_mean_2 = self.time_rolling_tracker.update('dea1d_2', ts, row.get('dea1d', 0))


        # 将移动平均值添加到row中,供后续检查使用
        row['hist15_mean'] = hist15_mean
        row['dif15_mean'] = dif15_mean
        row['dea15_mean'] = dea15_mean
        row['hist15_mean_2'] = hist15_mean_2
        row['dif15_mean_2'] = dif15_mean_2
        row['dea15_mean_2'] = dea15_mean_2
        row['hist1h_mean'] = hist1h_mean
        row['dif1h_mean'] = dif1h_mean
        row['dea1h_mean'] = dea1h_mean
        row['hist1h_mean_2'] = hist1h_mean_2
        row['dif1h_mean_2'] = dif1h_mean_2
        row['dea1h_mean_2'] = dea1h_mean_2
        row['hist4_mean'] = hist4_mean
        row['dif4_mean'] = dif4_mean
        row['dea4_mean'] = dea4_mean
        row['hist4_mean_2'] = hist4_mean_2
        row['dif4_mean_2'] = dif4_mean_2
        row['dea4_mean_2'] = dea4_mean_2
        row['hist1d_mean'] = hist1d_mean
        row['dif1d_mean'] = dif1d_mean
        row['dea1d_mean'] = dea1d_mean
        row['hist1d_mean_2'] = hist1d_mean_2
        row['dif1d_mean_2'] = dif1d_mean_2
        row['dea1d_mean_2'] = dea1d_mean_2
        close_time = row.get('close_time', '')
        if '2024-01-02 20:01:59' in str(close_time):
            self.logger.info(row)
            self.logger.info("=" * 80)

        # ========== 第二步: 提取原始指标 ==========
        # 15分钟指标
        hist15 = row.get('macd15m', 0)
        dif15 = row.get('dif15m', 0)
        dea15 = row.get('dea15m', 0)
        j_15m = row.get('j_15', 0)

        # 1小时指标
        hist1h = row.get('macd1h', 0)
        dif1h = row.get('dif1h', 0)
        dea1h = row.get('dea1h', 0)
        j_1h = row.get('j_1h', 0)

        # 4小时指标
        hist4 = row.get('macd4h', 0)
        dif4 = row.get('dif4h', 0)
        dea4 = row.get('dea4h', 0)
        j_4h = row.get('j_4h', 0)

        # 1天指标
        hist1d = row.get('macd1d', 0)
        dif1d = row.get('dif1d', 0)
        dea1d = row.get('dea1d', 0)

        # 📊 调试：输出特定时刻的信号计算数据
        ts_str = str(row.get('close_time', ''))
        logger.info(
            f"🔍 [信号计算] {ts_str} | "
            f"H15={hist15:.2f} H1H={hist1h:.2f} H4={hist4:.2f} H1D={hist1d:.2f} | "
            f"J15={j_15m:.2f} J1H={j_1h:.2f} J4H={j_4h:.2f}"
        )

        # 检查做多信号
        long_signal, long_reason = self._check_long_signal(
            hist15, dif15, dea15, j_15m,
            hist1h, dif1h, dea1h, j_1h,
            hist4, dif4, dea4, j_4h,
            hist1d, dif1d, dea1d,
            row,
            row_prev,  # 传递前一行数据
            row_list,
            state_prices,  # 传递价格历史
            ts_str  # 传递时间戳用于日志
        )



        if long_signal:
            self.debug_count += 1
            self._log_signal_passed(row, 'long', long_reason)
            # 🔍 调试：记录返回的 Signal 对象
            ts_str = str(row.get('open_time', ''))
            if '19:44' in ts_str or '19:39' in ts_str:
                self.logger.info(f"🔍 [signal_calculator] 返回多头 Signal 对象")
                self.logger.info(f"🔍 [signal_calculator] 时间={ts_str}")
                self.logger.info(f"🔍 [signal_calculator] action=open, side=long")
                self.logger.info(f"🔍 [signal_calculator] reason={long_reason}")

            return Signal(
                action='open',
                side='long',
                reason='V5多头信号',
                confidence=0.8,
                details={'reason_detail': long_reason}
            )

        # 检查做空信号
        short_signal, short_reason = self._check_short_signal(
            hist15, dif15, dea15, j_15m,
            hist1h, dif1h, dea1h, j_1h,
            hist4, dif4, dea4, j_4h,
            hist1d, dif1d, dea1d,
            row,
            row_prev,  # 传递前一行数据
            row_list,  # 传递历史K线
            state_prices  # 传递价格历史
        )

        # 📊 调试：输出特定时刻的空头信号检查结果
    
        if short_signal:
            self.debug_count += 1
            self._log_signal_passed(row, 'short', short_reason, opposite_reject_reason=long_reason)
            # 🔍 调试：记录返回的 Signal 对象
            ts_str = str(row.get('open_time', ''))
            if '19:44' in ts_str or '19:39' in ts_str:
                self.logger.info(f"🔍 [signal_calculator] 返回空头 Signal 对象")
                self.logger.info(f"🔍 [signal_calculator] 时间={ts_str}")
                self.logger.info(f"🔍 [signal_calculator] action=open, side=short")
                self.logger.info(f"🔍 [signal_calculator] reason={short_reason}")

            return Signal(
                action='open',
                side='short',
                reason='V5空头信号',
                confidence=0.8,
                details={'reason_detail': short_reason}
            )

        # 🔍 调试：记录没有信号的情况
        ts_str = str(row.get('open_time', ''))
        if '19:44' in ts_str or '19:39' in ts_str:
            self.logger.info(f"🔍 [signal_calculator] 返回 None - 无信号")
            self.logger.info(f"🔍 [signal_calculator] 时间={ts_str}")
            self.logger.info(f"🔍 [signal_calculator] long_signal={long_signal}, short_signal={short_signal}")

        self._log_signal_rejected(row, long_reason, short_reason)

        return None

    def _check_long_signal(
        self,
        hist15, dif15, dea15, j_15m,
        hist1h, dif1h, dea1h, j_1h,
        hist4, dif4, dea4, j_4h,
        hist1d, dif1d, dea1d,
        row,
        row_prev=None,
        row_list=None,
        state_prices=None,
        ts_str=''
    ) -> tuple:
        """
        检查做多信号

        Returns:
            (is_signal: bool, reason: str)
        """
        is_long = True
        reasons = []
        history_rows = row_list or []

        def _pass_multi_m_price_change(side_text: str) -> bool:
            checks = [
                ("A", getattr(config, "M_PRICE_CHANGE", 0), getattr(config, "M_PRICE_CHANGE_MINUTES", 0)),
                ("B", getattr(config, "M_PRICE_CHANGE_B", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_B", 0)),
                ("C", getattr(config, "M_PRICE_CHANGE_C", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_C", 0)),
                ("D", getattr(config, "M_PRICE_CHANGE_D", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_D", 0)),
                ("E", getattr(config, "M_PRICE_CHANGE_E", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_E", 0)),
                ("F", getattr(config, "M_PRICE_CHANGE_F", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_F", 0)),
                ("G", getattr(config, "M_PRICE_CHANGE_G", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_G", 0)),
            ]
            for group_name, raw_limit, raw_minutes in checks:
                try:
                    limit = float(raw_limit)
                except Exception:
                    limit = 0.0
                try:
                    minutes_back = int(raw_minutes)
                except Exception:
                    minutes_back = 0
                if limit <= 0 or minutes_back <= 0 or len(history_rows) < minutes_back:
                    continue
                # 窗口 = 前 minutes_back 根历史K线 + 当前K线（对齐 V5.0 的 alldf[i-minutes_back:i+1]）
                window_rows = history_rows[-1 * minutes_back:] + [row]
                r_high_max = max(item['high'] for item in window_rows)
                r_low_min = min(item['low'] for item in window_rows)
                price_change_limit = limit if limit > 1 else abs(row['close']) * limit
                # V5.0 新逻辑：最高价超过上浮价，或最低价跌破下浮价时不开仓
                upper_price = row['close'] + price_change_limit
                lower_price = row['close'] - price_change_limit
                if r_high_max > upper_price or r_low_min < lower_price:
                    logger.debug(
                        "DEBUG: 跳过%s开仓 due to price jump at %s, group=%s, close=%s, high_max=%s, low_min=%s, upper=%s, lower=%s, limit=%s, minutes_back=%s",
                        side_text,
                        row.get('close_time'),
                        group_name,
                        row['close'],
                        r_high_max,
                        r_low_min,
                        upper_price,
                        lower_price,
                        price_change_limit,
                        minutes_back,
                    )
                    return False
            return True

        def _pass_multi_price_change_window(side_text: str) -> bool:
            _pc_mode = str(getattr(config, "PRICE_CHANGE_MODE", "group")).strip().lower()
            if _pc_mode == "func":
                checks = _build_func_price_change_checks()
            else:
                checks = [
                    ("A", getattr(config, "PRICE_CHANGE_COUNT", 0), getattr(config, "PRICE_CHANGE_LIMIT", 0)),
                    ("B", getattr(config, "PRICE_CHANGE_COUNT_B", 0), getattr(config, "PRICE_CHANGE_LIMIT_B", 0)),
                    ("C", getattr(config, "PRICE_CHANGE_COUNT_C", 0), getattr(config, "PRICE_CHANGE_LIMIT_C", 0)),
                    ("D", getattr(config, "PRICE_CHANGE_COUNT_D", 0), getattr(config, "PRICE_CHANGE_LIMIT_D", 0)),
                    ("E", getattr(config, "PRICE_CHANGE_COUNT_E", 0), getattr(config, "PRICE_CHANGE_LIMIT_E", 0)),
                    ("F", getattr(config, "PRICE_CHANGE_COUNT_F", 0), getattr(config, "PRICE_CHANGE_LIMIT_F", 0)),
                    ("G", getattr(config, "PRICE_CHANGE_COUNT_G", 0), getattr(config, "PRICE_CHANGE_LIMIT_G", 0)),
                ]
            for group_name, raw_count, raw_limit in checks:
                try:
                    count = int(raw_count)
                except Exception:
                    count = 0
                try:
                    limit = float(raw_limit)
                except Exception:
                    limit = 0.0
                if state_prices is None or count <= 0 or limit <= 0:
                    continue
                # 窗口含当前K线收盘价，共 count 根（对齐 V5.0 的 alldf close[i-count+1:i+1]）
                price_slice = state_prices.iloc[-1 * count:]
                if price_slice.empty:
                    continue
                price_values = price_slice.to_numpy(dtype=float)
                if side_text == "空头":
                    # 空头：先找窗口最高点，再找最高点时间到当前点区间的最低点
                    # 变化率 = (最高点 - 最低点) / 最高点
                    peak_pos = int(price_values.argmax())
                    max_price = float(price_values[peak_pos])
                    min_price = float(price_values[peak_pos:].min())
                    base_price = max_price
                    anchor_price = max_price
                    direction = "先高后低"
                else:
                    # 多头：先找窗口最低点，再找最低点时间到当前点区间的最高点
                    # 变化率 = (最高点 - 最低点) / 最低点
                    trough_pos = int(price_values.argmin())
                    min_price = float(price_values[trough_pos])
                    max_price = float(price_values[trough_pos:].max())
                    base_price = min_price
                    anchor_price = min_price
                    direction = "先低后高"
                price_diff = max_price - min_price
                price_rate = price_diff / base_price if base_price > 0 else 0.0
                price_blocked = price_rate > limit
                logger.info(
                    "价格判断%s组 at %s: side=%s, count=%s分钟, 窗口收盘价(最近%s根,含当前)=%s, %s, max=%.2f, min=%.2f, 基准价=%.2f, 变化率=(max-min)/基准=%.4f, 当前close=%.2f, limit=%.4f, 判定=%s",
                    group_name,
                    row.get('close_time'),
                    side_text,
                    count,
                    len(price_slice),
                    [round(float(p), 2) for p in price_slice.tolist()],
                    direction,
                    max_price,
                    min_price,
                    base_price,
                    price_rate,
                    row['close'],
                    limit,
                    "禁止开仓(变化率>limit)" if price_blocked else "通过",
                )
                if price_blocked:
                    logger.debug(
                        "DEBUG: 跳过%s开仓 due to price change window at %s, group=%s, close=%s, anchor_price=%s, max_price=%s, min_price=%s, rate=%s, limit=%s, count=%s",
                        side_text,
                        row.get('close_time'),
                        group_name,
                        row['close'],
                        anchor_price,
                        max_price,
                        min_price,
                        price_rate,
                        limit,
                        count,
                    )
                    return False
            return True

        # 📊 调试：记录特定时刻的检查开始
        debug_mode = True

        # ========== 15分钟指标检查 ==========
        # HIST15限制
        if hist15 > config.T0_HIST15_LIMIT or hist15 < config.T0_HIST15_LIMIT_MIN:
            is_long = False
            reasons.append(f"HIST15: {hist15:.2f} config.T0_HIST15_LIMIT:{config.T0_HIST15_LIMIT} config.T0_HIST15_LIMIT_MIN:{config.T0_HIST15_LIMIT_MIN}")
            if debug_mode:
                logger.warning(f"❌ [{ts_str}] HIST15限制: {hist15:.2f} 超出范围 [{config.T0_HIST15_LIMIT_MIN}, {config.T0_HIST15_LIMIT}]")
        elif debug_mode:
            logger.info(f"✅ [{ts_str}] HIST15限制: {hist15:.2f} 在范围内")

        # DIF15限制
        if is_long and (dif15 > config.T0_DIF15_LIMIT or dif15 < config.T0_DIF15_LIMIT_MIN):
            is_long = False
            reasons.append(f"DIF15: {dif15:.2f} config.T0_DIF15_LIMIT:{config.T0_DIF15_LIMIT} config.T0_DIF15_LIMIT_MIN:{config.T0_DIF15_LIMIT_MIN}")
            if debug_mode:
                logger.warning(f"❌ [{ts_str}] DIF15限制: {dif15:.2f} 超出范围 [{config.T0_DIF15_LIMIT_MIN}, {config.T0_DIF15_LIMIT}]")
        # HIST15均值检查 (第一组)
        if is_long and config.MEANS_HIST15_COUNT != 0:
            hist15_mean = row.get('hist15_mean', 0)
            if hist15 - config.HIST15_MEANS_LIMIT < hist15_mean:
                is_long = False
                reasons.append(f"HIST15均值1: {hist15:.2f} - {config.HIST15_MEANS_LIMIT:.2f} < {hist15_mean:.2f}")

        # HIST15均值检查 (第二组)
        if is_long and config.MEANS_HIST15_COUNT_2 != 0:
            hist15_mean_2 = row.get('hist15_mean_2', 0)
            if hist15 - config.HIST15_MEANS_LIMIT_2 < hist15_mean_2:
                is_long = False
                reasons.append(f"HIST15均值2: {hist15:.2f} - {config.HIST15_MEANS_LIMIT_2:.2f} < {hist15_mean_2:.2f}")

        # DIF15均值检查 (第一组)
        if is_long and config.MEANS_DIF15_COUNT != 0:
            dif15_mean = row.get('dif15_mean', 0)
            dif15_mean_2_for_first = row.get('dif15_mean_2', 0)
            if dif15 - config.DIF15_MEANS_LIMIT < dif15_mean or dif15 - config.DIF15_MEANS_LIMIT_2 < dif15_mean_2_for_first:
                is_long = False
                reasons.append(f"DIF15均值1: {dif15:.2f} - {config.DIF15_MEANS_LIMIT:.2f} < {dif15_mean:.2f}")

        # DIF15均值检查 (第二组)
        if is_long and config.MEANS_DIF15_COUNT_2 != 0:
            dif15_mean_2 = row.get('dif15_mean_2', 0)
            if dif15 - config.DIF15_MEANS_LIMIT_2 < dif15_mean_2:
                is_long = False
                reasons.append(f"DIF15均值2: {dif15:.2f} - {config.DIF15_MEANS_LIMIT_2:.2f} < {dif15_mean_2:.2f}")

        # DEA15均值检查 (第一组)
        if is_long and config.MEANS_DEA15_COUNT != 0:
            dea15_mean = row.get('dea15_mean', 0)
            if dea15 - config.DEA15_MEANS_LIMIT < dea15_mean:
                is_long = False
                reasons.append(f"DEA15均值1: {dea15:.2f} - {config.DEA15_MEANS_LIMIT:.2f} < {dea15_mean:.2f}")

        # DEA15均值检查 (第二组)
        if is_long and config.MEANS_DEA15_COUNT_2 != 0:
            dea15_mean_2 = row.get('dea15_mean_2', 0)
            if dea15 - config.DEA15_MEANS_LIMIT_2 < dea15_mean_2:
                is_long = False
                reasons.append(f"DEA15均值2: {dea15:.2f} < {dea15_mean_2:.2f}")

        # ========== 1小时指标检查 ==========
        # HIST1H限制
        if is_long and (hist1h > config.T0_HIST1H_LIMIT or hist1h < config.T0_HIST1H_LIMIT_MIN):
            is_long = False
            reasons.append(f"HIST1H: {hist1h:.2f} config.T0_HIST1H_LIMIT:{config.T0_HIST1H_LIMIT} config.T0_HIST1H_LIMIT_MIN:{config.T0_HIST1H_LIMIT_MIN}")

        # DIF1H限制
        if is_long and (dif1h > config.T0_DIF1H_LIMIT or dif1h < config.T0_DIF1H_LIMIT_MIN):
            is_long = False
            reasons.append(f"DIF1H: {dif1h:.2f} config.T0_DIF1H_LIMIT:{config.T0_DIF1H_LIMIT} config.T0_DIF1H_LIMIT_MIN:{config.T0_DIF1H_LIMIT_MIN}")

        # HIST1H均值检查 (第一组)
        if is_long and config.MEANS_HIST1H_COUNT != 0:
            hist1h_mean = row.get('hist1h_mean', 0)
            if hist1h - config.HIST1H_MEANS_LIMIT < hist1h_mean:
                is_long = False
                reasons.append(f"HIST1H均值1: {hist1h:.2f} - {config.HIST1H_MEANS_LIMIT:.2f} < {hist1h_mean:.2f}")

        # HIST1H均值检查 (第二组)
        if is_long and config.MEANS_HIST1H_COUNT_2 != 0:
            hist1h_mean_2 = row.get('hist1h_mean_2', 0)
            if hist1h - config.HIST1H_MEANS_LIMIT_2 < hist1h_mean_2:
                is_long = False
                reasons.append(f"HIST1H均值2: {hist1h:.2f} - {config.HIST1H_MEANS_LIMIT_2:.2f} < {hist1h_mean_2:.2f}")

        # DIF1H均值检查 (第一组)
        if is_long and config.MEANS_DIF1H_COUNT != 0:
            dif1h_mean = row.get('dif1h_mean', 0)
            if dif1h - config.DIF1H_MEANS_LIMIT < dif1h_mean:
                is_long = False
                reasons.append(f"DIF1H均值1: {dif1h:.2f} - {config.DIF1H_MEANS_LIMIT:.2f} < {dif1h_mean:.2f}")

        # DIF1H均值检查 (第二组)
        if is_long and config.MEANS_DIF1H_COUNT_2 != 0:
            dif1h_mean_2 = row.get('dif1h_mean_2', 0)
            if dif1h - config.DIF1H_MEANS_LIMIT_2 < dif1h_mean_2:
                is_long = False
                reasons.append(f"DIF1H均值2: {dif1h:.2f} - {config.DIF1H_MEANS_LIMIT_2:.2f} < {dif1h_mean_2:.2f}")

        # DEA1H均值检查 (第一组)
        if is_long and config.MEANS_DEA1H_COUNT != 0:
            dea1h_mean = row.get('dea1h_mean', 0)
            if dea1h - config.DEA1H_MEANS_LIMIT < dea1h_mean:
                is_long = False
                reasons.append(f"DEA1H均值1: {dea1h:.2f} - {config.DEA1H_MEANS_LIMIT:.2f} < {dea1h_mean:.2f}")

        # DEA1H均值检查 (第二组)
        if is_long and config.MEANS_DEA1H_COUNT_2 != 0:
            dea1h_mean_2 = row.get('dea1h_mean_2', 0)
            if dea1h - config.DEA1H_MEANS_LIMIT_2 < dea1h_mean_2:
                is_long = False
                reasons.append(f"DEA1H均值2: {dea1h:.2f} - {config.DEA1H_MEANS_LIMIT_2:.2f} < {dea1h_mean_2:.2f}")

        # ========== 1天指标检查 ==========
        # HIST1D限制
        if is_long and (hist1d > config.T0_HIST1D_LIMIT or hist1d < config.T0_HIST1D_LIMIT_MIN):
            is_long = False
            reasons.append(f"HIST1D: {hist1d:.2f} config.T0_HIST1D_LIMIT:{config.T0_HIST1D_LIMIT} config.T0_HIST1D_LIMIT_MIN:{config.T0_HIST1D_LIMIT_MIN}")

        # DIF1D限制
        if is_long and (dif1d > config.T0_DIF1D_LIMIT or dif1d < config.T0_DIF1D_LIMIT_MIN):
            is_long = False
            reasons.append(f"DIF1D: {dif1d:.2f}")

        # HIST1D均值检查 (第一组)
        if is_long and config.MEANS_HIST1D_COUNT != 0:
            hist1d_mean = row.get('hist1d_mean', 0)
            if hist1d - config.HIST1D_MEANS_LIMIT < hist1d_mean:
                is_long = False
                reasons.append(f"HIST1D均值1: {hist1d:.2f} - {config.HIST1D_MEANS_LIMIT:.2f} < {hist1d_mean:.2f}")
                if debug_mode:
                    logger.warning(
                        f"❌ [{ts_str}] HIST1D均值1拒绝: {hist1d:.2f} - {config.HIST1D_MEANS_LIMIT} < {hist1d_mean:.2f}"
                    )
            elif debug_mode:
                logger.info(
                    f"✅ [{ts_str}] HIST1D均值1通过: {hist1d:.2f} - {config.HIST1D_MEANS_LIMIT} >= {hist1d_mean:.2f}"
                )

        # HIST1D均值检查 (第二组)
        if is_long and config.MEANS_HIST1D_COUNT_2 != 0:
            hist1d_mean_2 = row.get('hist1d_mean_2', 0)
            if hist1d - config.HIST1D_MEANS_LIMIT_2 < hist1d_mean_2:
                is_long = False
                reasons.append(f"HIST1D均值2: {hist1d:.2f} - {config.HIST1D_MEANS_LIMIT_2:.2f} < {hist1d_mean_2:.2f}")
                if debug_mode:
                    logger.warning(
                        f"❌ [{ts_str}] HIST1D均值2拒绝: {hist1d:.2f} - {config.HIST1D_MEANS_LIMIT_2} < {hist1d_mean_2:.2f}"
                    )
            elif debug_mode:
                logger.info(
                    f"✅ [{ts_str}] HIST1D均值2通过: {hist1d:.2f} - {config.HIST1D_MEANS_LIMIT_2} >= {hist1d_mean_2:.2f}"
                )

        # DIF1D均值检查 (第一组)
        if is_long and config.MEANS_DIF1D_COUNT != 0:
            dif1d_mean = row.get('dif1d_mean', 0)
            if dif1d - config.DIF1D_MEANS_LIMIT < dif1d_mean:
                is_long = False
                reasons.append(f"DIF1D均值1: {dif1d:.2f} - {config.DIF1D_MEANS_LIMIT:.2f} < {dif1d_mean:.2f}")

        # DIF1D均值检查 (第二组)
        if is_long and config.MEANS_DIF1D_COUNT_2 != 0:
            dif1d_mean_2 = row.get('dif1d_mean_2', 0)
            if dif1d - config.DIF1D_MEANS_LIMIT_2 < dif1d_mean_2:
                is_long = False
                reasons.append(f"DIF1D均值2: {dif1d:.2f} - {config.DIF1D_MEANS_LIMIT_2:.2f} < {dif1d_mean_2:.2f}")

        # DEA1D均值检查 (第一组)
        if is_long and config.MEANS_DEA1D_COUNT != 0:
            dea1d_mean = row.get('dea1d_mean', 0)
            if dea1d - config.DEA1D_MEANS_LIMIT < dea1d_mean:
                is_long = False
                reasons.append(f"DEA1D均值1: {dea1d:.2f} - {config.DEA1D_MEANS_LIMIT:.2f} < {dea1d_mean:.2f}")

        # DEA1D均值检查 (第二组)
        if is_long and config.MEANS_DEA1D_COUNT_2 != 0:
            dea1d_mean_2 = row.get('dea1d_mean_2', 0)
            if dea1d - config.DEA1D_MEANS_LIMIT_2 < dea1d_mean_2:
                is_long = False
                reasons.append(f"DEA1D均值2: {dea1d:.2f} - {config.DEA1D_MEANS_LIMIT_2:.2f} < {dea1d_mean_2:.2f}")

        # ========== 4小时指标检查 ==========
        # HIST4限制
        if is_long and (hist4 > config.T0_HIST4_LIMIT or hist4 < config.T0_HIST4_LIMIT_MIN):
            is_long = False
            reasons.append(f"HIST4: {hist4:.2f} config.T0_HIST4_LIMIT:{config.T0_HIST4_LIMIT} config.T0_HIST4_LIMIT_MIN:{config.T0_HIST4_LIMIT_MIN}")

        # DIF4限制
        if is_long and (dif4 > config.T0_DIF4_LIMIT or dif4 < config.T0_DIF4_LIMIT_MIN):
            is_long = False
            reasons.append(f"DIF4: {dif4:.2f} config.T0_DIF4_LIMIT:{config.T0_DIF4_LIMIT} config.T0_DIF4_LIMIT_MIN:{config.T0_DIF4_LIMIT_MIN}")

        # HIST4均值检查 (第一组)
        if is_long and config.MEANS_HIST4_COUNT != 0:
            hist4_mean = row.get('hist4_mean', 0)
            if hist4 - config.HIST4_MEANS_LIMIT < hist4_mean:
                is_long = False
                reasons.append(f"HIST4均值1: {hist4:.2f} - {config.HIST4_MEANS_LIMIT:.2f} < {hist4_mean:.2f}")

        # HIST4均值检查 (第二组)
        if is_long and config.MEANS_HIST4_COUNT_2 != 0:
            hist4_mean_2 = row.get('hist4_mean_2', 0)
            if hist4 - config.HIST4_MEANS_LIMIT_2 < hist4_mean_2:
                is_long = False
                reasons.append(f"HIST4均值2: {hist4:.2f} - {config.HIST4_MEANS_LIMIT_2:.2f} < {hist4_mean_2:.2f}")

        # DIF4均值检查 (第一组)
        if is_long and config.MEANS_DIF4_COUNT != 0:
            dif4_mean = row.get('dif4_mean', 0)
            if dif4 - config.DIF4_MEANS_LIMIT < dif4_mean:
                is_long = False
                reasons.append(f"DIF4均值1: {dif4:.2f} - {config.DIF4_MEANS_LIMIT:.2f} < {dif4_mean:.2f}")

        # DIF4均值检查 (第二组)
        if is_long and config.MEANS_DIF4_COUNT_2 != 0:
            dif4_mean_2 = row.get('dif4_mean_2', 0)
            if dif4 - config.DIF4_MEANS_LIMIT_2 < dif4_mean_2:
                is_long = False
                reasons.append(f"DIF4均值2: {dif4:.2f} - {config.DIF4_MEANS_LIMIT_2:.2f} < {dif4_mean_2:.2f}")

        # DEA4均值检查 (第一组)
        if is_long and config.MEANS_DEA4_COUNT != 0:
            dea4_mean = row.get('dea4_mean', 0)
            if dea4 - config.DEA4_MEANS_LIMIT < dea4_mean:
                is_long = False
                reasons.append(f"DEA4均值1: {dea4:.2f} - {config.DEA4_MEANS_LIMIT:.2f} < {dea4_mean:.2f}")

        # DEA4均值检查 (第二组)
        if is_long and config.MEANS_DEA4_COUNT_2 != 0:
            dea4_mean_2 = row.get('dea4_mean_2', 0)
            if dea4 - config.DEA4_MEANS_LIMIT_2 < dea4_mean_2:
                is_long = False
                reasons.append(f"DEA4均值2: {dea4:.2f} - {config.DEA4_MEANS_LIMIT_2:.2f} < {dea4_mean_2:.2f}")

        # ========== J指标检查 ==========
        if is_long and j_15m > config.T0_J15M_LIMIT:
            is_long = False
            reasons.append(f"J15: {j_15m:.2f}")
            if debug_mode:
                logger.warning(f"❌ [{ts_str}] J15超限: {j_15m:.2f} > {config.T0_J15M_LIMIT}")

        if is_long and j_1h > config.T0_J1H_LIMIT:
            is_long = False
            reasons.append(f"J1H: {j_1h:.2f}")
            if debug_mode:
                logger.warning(f"❌ [{ts_str}] J1H超限: {j_1h:.2f} > {config.T0_J1H_LIMIT}")

        if is_long and j_4h > config.T0_J4H_LIMIT:
            is_long = False
            reasons.append(f"J4H: {j_4h:.2f}")
            if debug_mode:
                logger.warning(f"❌ [{ts_str}] J4H超限: {j_4h:.2f} > {config.T0_J4H_LIMIT}")
        elif debug_mode and is_long:
            logger.info(f"✅ [{ts_str}] J4H检查: {j_4h:.2f} <= {config.T0_J4H_LIMIT}")

        if is_long and not _pass_multi_m_price_change("多头"):
            is_long = False
            reasons.append("价格跳空过滤未通过")

        if is_long and not _pass_multi_price_change_window("多头"):
            is_long = False
            reasons.append("价格变化窗口过滤未通过")

        if is_long and not _pass_safe_range(history_rows, row, "多头"):
            is_long = False
            reasons.append("安全范围检查未通过")

        if is_long and not _pass_round_level(row, "多头"):
            is_long = False
            reasons.append("整数关口过滤未通过")

        if is_long and not _pass_atr14_close_ratio(row, "多头"):
            is_long = False
            reasons.append("15m ATR14波动率过滤未通过")

        # 对齐 V5.0：成交量 MA5/MA10 过滤已停用（注释保留，与 macd_refactor.py 一致）
        # if is_long and config.ENABLE_MA5_MA10 and row.get('vol_ma5') is not None and row.get('vol_ma10') is not None:
        #     if row.get('vol_ma5') < row.get('vol_ma10'):
        #         is_long = False
        #         reasons.append(f"成交量MA: vol_ma5={row.get('vol_ma5'):.2f} < vol_ma10={row.get('vol_ma10'):.2f}")
        #         logger.debug(f"DEBUG: 跳过多头开仓 due to vol_ma5 < vol_ma10 at {row.get('close_time')}, vol_ma5={row.get('vol_ma5')}, vol_ma10={row.get('vol_ma10')}")

        # 通过所有检查
        if is_long:
            reason = f"多头开仓信号 H15={hist15:.2f} H1H={hist1h:.2f} H4={hist4:.2f}"
            if debug_mode:
                logger.info(f"🎉 [{ts_str}] ✅✅✅ 信号通过所有检查！ ✅✅✅")
                logger.info(f"🎉 [{ts_str}] {reason}")
            logger.debug(f"✓ 多头信号: {reason}")
            return True, reason
        else:
            logger.warning(f"❌ [{ts_str}] 多头信号被拒绝，原因: {'; '.join(reasons)}")
            # if debug_mode or self.debug_count % 100 == 0:  # 调试模式或每100次输出一次详细日志
            #     logger.warning(f"❌ [{ts_str}] 信号被拒绝，原因: {'; '.join(reasons)}")
            # elif not debug_mode:
            #     logger.debug(f"❌ [{ts_str}]  多头被过滤: {'; '.join(reasons)}")
            return False, "; ".join(reasons)

    def _check_short_signal(
        self,
        hist15, dif15, dea15, j_15m,
        hist1h, dif1h, dea1h, j_1h,
        hist4, dif4, dea4, j_4h,
        hist1d, dif1d, dea1d,
        row,
        row_prev=None,
        row_list=None,
        state_prices=None
    ) -> tuple:
        """
        检查做空信号

        Returns:
            (is_signal: bool, reason: str)
        """
        is_short = True
        reasons = []
        history_rows = row_list or []
        if '2024-01-03 12:01:59' in str(row.get('close_time')):
            self.logger.info(row)
            self.logger.info(row_prev)
            self.logger.info("=" * 80)

        def _pass_multi_m_price_change(side_text: str) -> bool:
            checks = [
                ("A", getattr(config, "M_PRICE_CHANGE", 0), getattr(config, "M_PRICE_CHANGE_MINUTES", 0)),
                ("B", getattr(config, "M_PRICE_CHANGE_B", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_B", 0)),
                ("C", getattr(config, "M_PRICE_CHANGE_C", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_C", 0)),
                ("D", getattr(config, "M_PRICE_CHANGE_D", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_D", 0)),
                ("E", getattr(config, "M_PRICE_CHANGE_E", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_E", 0)),
                ("F", getattr(config, "M_PRICE_CHANGE_F", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_F", 0)),
                ("G", getattr(config, "M_PRICE_CHANGE_G", 0), getattr(config, "M_PRICE_CHANGE_MINUTES_G", 0)),
            ]
            for group_name, raw_limit, raw_minutes in checks:
                try:
                    limit = float(raw_limit)
                except Exception:
                    limit = 0.0
                try:
                    minutes_back = int(raw_minutes)
                except Exception:
                    minutes_back = 0
                if limit <= 0 or minutes_back <= 0 or len(history_rows) < minutes_back:
                    continue
                # 窗口 = 前 minutes_back 根历史K线 + 当前K线（对齐 V5.0 的 alldf[i-minutes_back:i+1]）
                window_rows = history_rows[-1 * minutes_back:] + [row]
                r_high_max = max(item['high'] for item in window_rows)
                r_low_min = min(item['low'] for item in window_rows)
                price_change_limit = limit if limit > 1 else abs(row['close']) * limit
                # V5.0 新逻辑：最高价超过上浮价，或最低价跌破下浮价时不开仓
                upper_price = row['close'] + price_change_limit
                lower_price = row['close'] - price_change_limit
                if r_high_max > upper_price or r_low_min < lower_price:
                    logger.debug(
                        "DEBUG: 跳过%s开仓 due to price jump at %s, group=%s, close=%s, high_max=%s, low_min=%s, upper=%s, lower=%s, limit=%s, minutes_back=%s",
                        side_text,
                        row.get('close_time'),
                        group_name,
                        row['close'],
                        r_high_max,
                        r_low_min,
                        upper_price,
                        lower_price,
                        price_change_limit,
                        minutes_back,
                    )
                    return False
            return True

        def _pass_multi_price_change_window(side_text: str) -> bool:
            _pc_mode = str(getattr(config, "PRICE_CHANGE_MODE", "group")).strip().lower()
            if _pc_mode == "func":
                checks = _build_func_price_change_checks()
            else:
                checks = [
                    ("A", getattr(config, "PRICE_CHANGE_COUNT", 0), getattr(config, "PRICE_CHANGE_LIMIT", 0)),
                    ("B", getattr(config, "PRICE_CHANGE_COUNT_B", 0), getattr(config, "PRICE_CHANGE_LIMIT_B", 0)),
                    ("C", getattr(config, "PRICE_CHANGE_COUNT_C", 0), getattr(config, "PRICE_CHANGE_LIMIT_C", 0)),
                    ("D", getattr(config, "PRICE_CHANGE_COUNT_D", 0), getattr(config, "PRICE_CHANGE_LIMIT_D", 0)),
                    ("E", getattr(config, "PRICE_CHANGE_COUNT_E", 0), getattr(config, "PRICE_CHANGE_LIMIT_E", 0)),
                    ("F", getattr(config, "PRICE_CHANGE_COUNT_F", 0), getattr(config, "PRICE_CHANGE_LIMIT_F", 0)),
                    ("G", getattr(config, "PRICE_CHANGE_COUNT_G", 0), getattr(config, "PRICE_CHANGE_LIMIT_G", 0)),
                ]
            for group_name, raw_count, raw_limit in checks:
                try:
                    count = int(raw_count)
                except Exception:
                    count = 0
                try:
                    limit = float(raw_limit)
                except Exception:
                    limit = 0.0
                if state_prices is None or count <= 0 or limit <= 0:
                    continue
                # 窗口含当前K线收盘价，共 count 根（对齐 V5.0 的 alldf close[i-count+1:i+1]）
                price_slice = state_prices.iloc[-1 * count:]
                if price_slice.empty:
                    continue
                price_values = price_slice.to_numpy(dtype=float)
                if side_text == "空头":
                    # 空头：先找窗口最高点，再找最高点时间到当前点区间的最低点
                    # 变化率 = (最高点 - 最低点) / 最高点
                    peak_pos = int(price_values.argmax())
                    max_price = float(price_values[peak_pos])
                    min_price = float(price_values[peak_pos:].min())
                    base_price = max_price
                    anchor_price = max_price
                    direction = "先高后低"
                else:
                    # 多头：先找窗口最低点，再找最低点时间到当前点区间的最高点
                    # 变化率 = (最高点 - 最低点) / 最低点
                    trough_pos = int(price_values.argmin())
                    min_price = float(price_values[trough_pos])
                    max_price = float(price_values[trough_pos:].max())
                    base_price = min_price
                    anchor_price = min_price
                    direction = "先低后高"
                price_diff = max_price - min_price
                price_rate = price_diff / base_price if base_price > 0 else 0.0
                price_blocked = price_rate > limit
                logger.info(
                    "价格判断%s组 at %s: side=%s, count=%s分钟, 窗口收盘价(最近%s根,含当前)=%s, %s, max=%.2f, min=%.2f, 基准价=%.2f, 变化率=(max-min)/基准=%.4f, 当前close=%.2f, limit=%.4f, 判定=%s",
                    group_name,
                    row.get('close_time'),
                    side_text,
                    count,
                    len(price_slice),
                    [round(float(p), 2) for p in price_slice.tolist()],
                    direction,
                    max_price,
                    min_price,
                    base_price,
                    price_rate,
                    row['close'],
                    limit,
                    "禁止开仓(变化率>limit)" if price_blocked else "通过",
                )
                if price_blocked:
                    logger.debug(
                        "DEBUG: 跳过%s开仓 due to price change window at %s, group=%s, close=%s, anchor_price=%s, max_price=%s, min_price=%s, rate=%s, limit=%s, count=%s",
                        side_text,
                        row.get('close_time'),
                        group_name,
                        row['close'],
                        anchor_price,
                        max_price,
                        min_price,
                        price_rate,
                        limit,
                        count,
                    )
                    return False
            return True

        # ========== 15分钟指标检查 ==========
        #❌ [2026-09-15 11:29:00] 空头信号被拒绝，原因: HIST15: 45.56，T0_HIST15_LIMIT=9999, T0_HIST15_LIMIT_MIN=15
        # HIST15限制 (空头符号相反)
        if hist15 < -1 * config.T0_HIST15_LIMIT or hist15 > -1 * config.T0_HIST15_LIMIT_MIN:
            is_short = False
            reasons.append(f"HIST15: {hist15:.2f}，T0_HIST15_LIMIT={config.T0_HIST15_LIMIT}, T0_HIST15_LIMIT_MIN={config.T0_HIST15_LIMIT_MIN}")
            ts_str = str(row.get('open_time', ''))
            logger.warning(f"❌ [{ts_str}] 空头信号被拒绝，原因: {'; '.join(reasons)}")
            return False, "; ".join(reasons)

        # DIF15限制 (空头符号相反)
        if is_short and (dif15 < -1 * config.T0_DIF15_LIMIT or dif15 > -1 * config.T0_DIF15_LIMIT_MIN):
            is_short = False
            reasons.append(f"DIF15: {dif15:.2f}，T0_DIF15_LIMIT={config.T0_DIF15_LIMIT}, T0_DIF15_LIMIT_MIN={config.T0_DIF15_LIMIT_MIN}")

        # DIF15均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_DIF15_COUNT != 0:
            dif15_mean = row.get('dif15_mean', 0)
            if dif15 + config.DIF15_MEANS_LIMIT > dif15_mean:
                is_short = False
                reasons.append(f"DIF15均值1: {dif15:.2f} > {dif15_mean:.2f}")

        # DIF15均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_DIF15_COUNT_2 != 0:
            dif15_mean_2 = row.get('dif15_mean_2', 0)
            if dif15 + config.DIF15_MEANS_LIMIT_2 > dif15_mean_2:
                is_short = False
                reasons.append(f"DIF15均值2: {dif15:.2f} > {dif15_mean_2:.2f}")

        # HIST15均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_HIST15_COUNT != 0:
            hist15_mean = row.get('hist15_mean', 0)
            if hist15 + config.HIST15_MEANS_LIMIT > hist15_mean:
                is_short = False
                reasons.append(f"HIST15均值1: {hist15:.2f} > {hist15_mean:.2f}")

        # HIST15均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_HIST15_COUNT_2 != 0:
            hist15_mean_2 = row.get('hist15_mean_2', 0)
            if hist15 + config.HIST15_MEANS_LIMIT_2 > hist15_mean_2:
                is_short = False
                reasons.append(f"HIST15均值2: {hist15:.2f} > {hist15_mean_2:.2f}")

        # DEA15均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_DEA15_COUNT != 0:
            dea15_mean = row.get('dea15_mean', 0)
            if dea15 + config.DEA15_MEANS_LIMIT > dea15_mean:
                is_short = False
                reasons.append(f"DEA15均值1: {dea15:.2f} > {dea15_mean:.2f}")

        # DEA15均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_DEA15_COUNT_2 != 0:
            dea15_mean_2 = row.get('dea15_mean_2', 0)
            if dea15 + config.DEA15_MEANS_LIMIT_2 > dea15_mean_2:
                is_short = False
                reasons.append(f"DEA15均值2: {dea15:.2f} > {dea15_mean_2:.2f}")

        # ========== 1小时指标检查 ==========
        # HIST1H限制 (空头符号相反)
        if is_short and (hist1h < -1 * config.T0_HIST1H_LIMIT or hist1h > -1 * config.T0_HIST1H_LIMIT_MIN):
            is_short = False
            reasons.append(f"HIST1H: {hist1h:.2f}，T0_HIST1H_LIMIT={config.T0_HIST1H_LIMIT}, T0_HIST1H_LIMIT_MIN={config.T0_HIST1H_LIMIT_MIN}")

        # DIF1H限制 (空头符号相反)
        if is_short and (dif1h < -1 * config.T0_DIF1H_LIMIT or dif1h > -1 * config.T0_DIF1H_LIMIT_MIN):
            is_short = False
            reasons.append(f"DIF1H: {dif1h:.2f}，T0_DIF1H_LIMIT={config.T0_DIF1H_LIMIT}, T0_DIF1H_LIMIT_MIN={config.T0_DIF1H_LIMIT_MIN}")

        # HIST1H均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_HIST1H_COUNT != 0:
            hist1h_mean = row.get('hist1h_mean', 0)
            if hist1h + config.HIST1H_MEANS_LIMIT > hist1h_mean:
                is_short = False
                reasons.append(f"HIST1H均值1: {hist1h:.2f} > {hist1h_mean:.2f}")

        # HIST1H均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_HIST1H_COUNT_2 != 0:
            hist1h_mean_2 = row.get('hist1h_mean_2', 0)
            if hist1h + config.HIST1H_MEANS_LIMIT_2 > hist1h_mean_2:
                is_short = False
                reasons.append(f"HIST1H均值2: {hist1h:.2f} > {hist1h_mean_2:.2f}")

        # DIF1H均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_DIF1H_COUNT != 0:
            dif1h_mean = row.get('dif1h_mean', 0)
            if dif1h + config.DIF1H_MEANS_LIMIT > dif1h_mean:
                is_short = False
                reasons.append(f"DIF1H均值1: {dif1h:.2f} > {dif1h_mean:.2f}")

        # DIF1H均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_DIF1H_COUNT_2 != 0:
            dif1h_mean_2 = row.get('dif1h_mean_2', 0)
            if dif1h + config.DIF1H_MEANS_LIMIT_2 > dif1h_mean_2:
                is_short = False
                reasons.append(f"DIF1H均值2: {dif1h:.2f} > {dif1h_mean_2:.2f}")

        # DEA1H均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_DEA1H_COUNT != 0:
            dea1h_mean = row.get('dea1h_mean', 0)
            if dea1h + config.DEA1H_MEANS_LIMIT > dea1h_mean:
                is_short = False
                reasons.append(f"DEA1H均值1: {dea1h:.2f} > {dea1h_mean:.2f}")

        # DEA1H均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_DEA1H_COUNT_2 != 0:
            dea1h_mean_2 = row.get('dea1h_mean_2', 0)
            if dea1h + config.DEA1H_MEANS_LIMIT_2 > dea1h_mean_2:
                is_short = False
                reasons.append(f"DEA1H均值2: {dea1h:.2f} > {dea1h_mean_2:.2f}")

        # ========== 1天指标检查 ==========
        # HIST1D限制 (空头符号相反)
        if is_short and (hist1d < -1 * config.T0_HIST1D_LIMIT or hist1d > -1 * config.T0_HIST1D_LIMIT_MIN):
            is_short = False
            reasons.append(f"HIST1D: {hist1d:.2f}，T0_HIST1D_LIMIT={config.T0_HIST1D_LIMIT}, T0_HIST1D_LIMIT_MIN={config.T0_HIST1D_LIMIT_MIN}")

        # DIF1D限制 (空头符号相反)
        if is_short and (dif1d < -1 * config.T0_DIF1D_LIMIT or dif1d > -1 * config.T0_DIF1D_LIMIT_MIN):
            is_short = False
            reasons.append(f"DIF1D: {dif1d:.2f}，T0_DIF1D_LIMIT={config.T0_DIF1D_LIMIT}, T0_DIF1D_LIMIT_MIN={config.T0_DIF1D_LIMIT_MIN}")

        # HIST1D均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_HIST1D_COUNT != 0:
            hist1d_mean = row.get('hist1d_mean', 0)
            if hist1d + config.HIST1D_MEANS_LIMIT > hist1d_mean:
                is_short = False
                reasons.append(f"HIST1D均值1: {hist1d:.2f} > {hist1d_mean:.2f}")

        # HIST1D均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_HIST1D_COUNT_2 != 0:
            hist1d_mean_2 = row.get('hist1d_mean_2', 0)
            if hist1d + config.HIST1D_MEANS_LIMIT_2 > hist1d_mean_2:
                is_short = False
                reasons.append(f"HIST1D均值2: {hist1d:.2f} > {hist1d_mean_2:.2f}")

        # DIF1D均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_DIF1D_COUNT != 0:
            dif1d_mean = row.get('dif1d_mean', 0)
            if dif1d + config.DIF1D_MEANS_LIMIT > dif1d_mean:
                is_short = False
                reasons.append(f"DIF1D均值1: {dif1d:.2f} > {dif1d_mean:.2f}")

        # DIF1D均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_DIF1D_COUNT_2 != 0:
            dif1d_mean_2 = row.get('dif1d_mean_2', 0)
            if dif1d + config.DIF1D_MEANS_LIMIT_2 > dif1d_mean_2:
                is_short = False
                reasons.append(f"DIF1D均值2: {dif1d:.2f} > {dif1d_mean_2:.2f}")

        # DEA1D均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_DEA1D_COUNT != 0:
            dea1d_mean = row.get('dea1d_mean', 0)
            if dea1d + config.DEA1D_MEANS_LIMIT > dea1d_mean:
                is_short = False
                reasons.append(f"DEA1D均值1: {dea1d:.2f} > {dea1d_mean:.2f}")

        # DEA1D均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_DEA1D_COUNT_2 != 0:
            dea1d_mean_2 = row.get('dea1d_mean_2', 0)
            if dea1d + config.DEA1D_MEANS_LIMIT_2 > dea1d_mean_2:
                is_short = False
                reasons.append(f"DEA1D均值2: {dea1d:.2f} > {dea1d_mean_2:.2f}")

        # ========== 4小时指标检查 ==========
        # HIST4限制 (空头符号相反)
        if is_short and (hist4 < -1 * config.T0_HIST4_LIMIT or hist4 > -1 * config.T0_HIST4_LIMIT_MIN):
            is_short = False
            reasons.append(f"HIST4: {hist4:.2f}，T0_HIST4_LIMIT={config.T0_HIST4_LIMIT}, T0_HIST4_LIMIT_MIN={config.T0_HIST4_LIMIT_MIN}")

        # DIF4限制 (空头符号相反)
        if is_short and (dif4 < -1 * config.T0_DIF4_LIMIT or dif4 > -1 * config.T0_DIF4_LIMIT_MIN):
            is_short = False
            reasons.append(f"DIF4: {dif4:.2f}，T0_DIF4_LIMIT={config.T0_DIF4_LIMIT}, T0_DIF4_LIMIT_MIN={config.T0_DIF4_LIMIT_MIN}")

        # HIST4均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_HIST4_COUNT != 0:
            hist4_mean = row.get('hist4_mean', 0)
            if hist4 + config.HIST4_MEANS_LIMIT > hist4_mean:
                is_short = False
                reasons.append(f"HIST4均值1: {hist4:.2f} > {hist4_mean:.2f}")

        # HIST4均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_HIST4_COUNT_2 != 0:
            hist4_mean_2 = row.get('hist4_mean_2', 0)
            if hist4 + config.HIST4_MEANS_LIMIT_2 > hist4_mean_2:
                is_short = False
                reasons.append(f"HIST4均值2: {hist4:.2f} > {hist4_mean_2:.2f}")

        # DIF4均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_DIF4_COUNT != 0:
            dif4_mean = row.get('dif4_mean', 0)
            if dif4 + config.DIF4_MEANS_LIMIT > dif4_mean:
                is_short = False
                reasons.append(f"DIF4均值1: {dif4:.2f} > {dif4_mean:.2f}")

        # DIF4均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_DIF4_COUNT_2 != 0:
            dif4_mean_2 = row.get('dif4_mean_2', 0)
            if dif4 + config.DIF4_MEANS_LIMIT_2 > dif4_mean_2:
                is_short = False
                reasons.append(f"DIF4均值2: {dif4:.2f} > {dif4_mean_2:.2f}")

        # DEA4均值检查 (第一组，空头符号相反)
        if is_short and config.MEANS_DEA4_COUNT != 0:
            dea4_mean = row.get('dea4_mean', 0)
            if dea4 + config.DEA4_MEANS_LIMIT > dea4_mean:
                is_short = False
                reasons.append(f"DEA4均值1: {dea4:.2f} > {dea4_mean:.2f}")

        # DEA4均值检查 (第二组，空头符号相反)
        if is_short and config.MEANS_DEA4_COUNT_2 != 0:
            dea4_mean_2 = row.get('dea4_mean_2', 0)
            if dea4 + config.DEA4_MEANS_LIMIT_2 > dea4_mean_2:
                is_short = False
                reasons.append(f"DEA4均值2: {dea4:.2f} > {dea4_mean_2:.2f}")

        # ========== J指标检查 (空头符号相反) ==========
        if is_short and j_15m < config.T0_J15M_LIMIT_KONG:
            is_short = False
            reasons.append(f"J15: {j_15m:.2f}，T0_J15M_LIMIT_KONG={config.T0_J15M_LIMIT_KONG}")

        if is_short and j_1h < config.T0_J1H_LIMIT_KONG:
            is_short = False
            reasons.append(f"J1H: {j_1h:.2f}，T0_J1H_LIMIT_KONG={config.T0_J1H_LIMIT_KONG}")
        if is_short and j_4h < config.T0_J4H_LIMIT_KONG:
            is_short = False
            reasons.append(f"J4H: {j_4h:.2f}，T0_J4H_LIMIT_KONG={config.T0_J4H_LIMIT_KONG}")

        if is_short and not _pass_multi_m_price_change("空头"):
            is_short = False
            reasons.append("价格跳空过滤未通过")

        if is_short and not _pass_multi_price_change_window("空头"):
            is_short = False
            reasons.append("价格变化窗口过滤未通过")

        if is_short and not _pass_safe_range(history_rows, row, "空头"):
            is_short = False
            reasons.append("安全范围检查未通过")

        if is_short and not _pass_round_level(row, "空头"):
            is_short = False
            reasons.append("整数关口过滤未通过")

        if is_short and not _pass_atr14_close_ratio(row, "空头"):
            is_short = False
            reasons.append("15m ATR14波动率过滤未通过")

        # 对齐 V5.0：成交量 MA5/MA10 过滤已停用（注释保留，与 macd_refactor.py 一致）
        # if is_short and config.ENABLE_MA5_MA10 and row.get('vol_ma5') is not None and row.get('vol_ma10') is not None:
        #     if row.get('vol_ma5') < row.get('vol_ma10'):
        #         is_short = False
        #         reasons.append(f"成交量MA: vol_ma5={row.get('vol_ma5'):.2f} < vol_ma10={row.get('vol_ma10'):.2f}")
        #         logger.debug(f"DEBUG: 跳过空头开仓 due to vol_ma5 < vol_ma10 at {row.get('close_time')}, vol_ma5={row.get('vol_ma5')}, vol_ma10={row.get('vol_ma10')}")

        # 通过所有检查
        if is_short:
            reason = f"空头开仓信号 H15={hist15:.2f} H1H={hist1h:.2f} H4={hist4:.2f}"
            logger.debug(f"✓ 空头信号: {reason}")
            return True, reason
        else:
            ts_str = str(row.get('open_time', ''))
            logger.warning(f"❌ [{ts_str}] 空头信号被拒绝，原因: {'; '.join(reasons)}")
            # if self.debug_count % 100 == 0:  # 每100次输出一次详细日志
            #     logger.debug(f"✗ 空头被过滤: {'; '.join(reasons)}")
            return False, "; ".join(reasons)
            return False, "; ".join(reasons)

    # ==================== 参数导出接口 ====================

    @staticmethod
    def get_signal_params() -> Dict[str, Any]:
        """
        返回信号计算和交易引擎实际使用的全部运行时参数。

        直接从 config 单例读取当前值，保证与运行时一致。
        key 使用 config 属性名的小写形式。
        """
        return {
            # ===== 基础配置 =====
            'symbol': config.SYMBOL,
            'version': getattr(config, 'VERSION', 'V5.0'),
            'kline_interval': config.KLINE_INTERVAL,

            # ===== 仓位配置 =====
            'position_btc': config.POSITION_BTC,
            'contract_notional': config.CONTRACT_NOTIONAL,
            'leverage': config.LEVERAGE,
            'position_nominal': config.POSITION_NOMINAL,
            'no_limit_pos': config.NO_LIMIT_POS,

            # ===== MACD指标参数 =====
            'macd_fast': config.MACD_FAST,
            'macd_slow': config.MACD_SLOW,
            'macd_signal': config.MACD_SIGNAL,

            # ===== T0参数-15分钟 =====
            't0_hist15_limit': config.T0_HIST15_LIMIT,
            't0_hist15_limit_min': config.T0_HIST15_LIMIT_MIN,
            't0_hist15_limit_max': config.T0_HIST15_LIMIT_MAX,
            't0_hist15_count': config.T0_HIST15_COUNT,
            't0_dif15_limit': config.T0_DIF15_LIMIT,
            't0_dif15_limit_min': config.T0_DIF15_LIMIT_MIN,
            't0_j15m_limit': config.T0_J15M_LIMIT,
            't0_j15m_limit_kong': config.T0_J15M_LIMIT_KONG,

            # ===== T0参数-1小时 =====
            't0_hist1h_limit': config.T0_HIST1H_LIMIT,
            't0_hist1h_limit_min': config.T0_HIST1H_LIMIT_MIN,
            't0_dif1h_limit': config.T0_DIF1H_LIMIT,
            't0_dif1h_limit_min': config.T0_DIF1H_LIMIT_MIN,
            't0_j1h_limit': config.T0_J1H_LIMIT,
            't0_j1h_limit_kong': config.T0_J1H_LIMIT_KONG,

            # ===== T0参数-4小时 =====
            't0_hist4_limit': config.T0_HIST4_LIMIT,
            't0_hist4_limit_min': config.T0_HIST4_LIMIT_MIN,
            't0_dif4_limit': config.T0_DIF4_LIMIT,
            't0_dif4_limit_min': config.T0_DIF4_LIMIT_MIN,
            't0_j4h_limit': config.T0_J4H_LIMIT,
            't0_j4h_limit_kong': config.T0_J4H_LIMIT_KONG,
            't0_dea4_limit': config.T0_DEA4_LIMIT,

            # ===== T0参数-1天 =====
            't0_hist1d_limit': config.T0_HIST1D_LIMIT,
            't0_hist1d_limit_min': config.T0_HIST1D_LIMIT_MIN,
            't0_dif1d_limit': config.T0_DIF1D_LIMIT,
            't0_dif1d_limit_min': config.T0_DIF1D_LIMIT_MIN,
            't0_hist_1d_limit': config.T0_HIST_1D_LIMIT,

            # ===== 均值参数-第一组(15m) =====
            'means_hist15_count': config.MEANS_HIST15_COUNT,
            'hist15_means_limit': config.HIST15_MEANS_LIMIT,
            'means_dif15_count': config.MEANS_DIF15_COUNT,
            'dif15_means_limit': config.DIF15_MEANS_LIMIT,
            'means_dea15_count': config.MEANS_DEA15_COUNT,
            'dea15_means_limit': config.DEA15_MEANS_LIMIT,

            # ===== 均值参数-第一组(1h) =====
            'means_hist1h_count': config.MEANS_HIST1H_COUNT,
            'hist1h_means_limit': config.HIST1H_MEANS_LIMIT,
            'means_dif1h_count': config.MEANS_DIF1H_COUNT,
            'dif1h_means_limit': config.DIF1H_MEANS_LIMIT,
            'means_dea1h_count': config.MEANS_DEA1H_COUNT,
            'dea1h_means_limit': config.DEA1H_MEANS_LIMIT,

            # ===== 均值参数-第一组(4h) =====
            'means_hist4_count': config.MEANS_HIST4_COUNT,
            'hist4_means_limit': config.HIST4_MEANS_LIMIT,
            'means_dif4_count': config.MEANS_DIF4_COUNT,
            'dif4_means_limit': config.DIF4_MEANS_LIMIT,
            'means_dea4_count': config.MEANS_DEA4_COUNT,
            'dea4_means_limit': config.DEA4_MEANS_LIMIT,

            # ===== 均值参数-第一组(1d) =====
            'means_hist1d_count': config.MEANS_HIST1D_COUNT,
            'hist1d_means_limit': config.HIST1D_MEANS_LIMIT,
            'means_dif1d_count': config.MEANS_DIF1D_COUNT,
            'dif1d_means_limit': config.DIF1D_MEANS_LIMIT,
            'means_dea1d_count': config.MEANS_DEA1D_COUNT,
            'dea1d_means_limit': config.DEA1D_MEANS_LIMIT,

            # ===== 均值参数-第二组(15m) =====
            'means_hist15_count_2': config.MEANS_HIST15_COUNT_2,
            'hist15_means_limit_2': config.HIST15_MEANS_LIMIT_2,
            'means_dif15_count_2': config.MEANS_DIF15_COUNT_2,
            'dif15_means_limit_2': config.DIF15_MEANS_LIMIT_2,
            'means_dea15_count_2': config.MEANS_DEA15_COUNT_2,
            'dea15_means_limit_2': config.DEA15_MEANS_LIMIT_2,

            # ===== 均值参数-第二组(1h) =====
            'means_hist1h_count_2': config.MEANS_HIST1H_COUNT_2,
            'hist1h_means_limit_2': config.HIST1H_MEANS_LIMIT_2,
            'means_dif1h_count_2': config.MEANS_DIF1H_COUNT_2,
            'dif1h_means_limit_2': config.DIF1H_MEANS_LIMIT_2,
            'means_dea1h_count_2': config.MEANS_DEA1H_COUNT_2,
            'dea1h_means_limit_2': config.DEA1H_MEANS_LIMIT_2,

            # ===== 均值参数-第二组(4h) =====
            'means_hist4_count_2': config.MEANS_HIST4_COUNT_2,
            'hist4_means_limit_2': config.HIST4_MEANS_LIMIT_2,
            'means_dif4_count_2': config.MEANS_DIF4_COUNT_2,
            'dif4_means_limit_2': config.DIF4_MEANS_LIMIT_2,
            'means_dea4_count_2': config.MEANS_DEA4_COUNT_2,
            'dea4_means_limit_2': config.DEA4_MEANS_LIMIT_2,

            # ===== 均值参数-第二组(1d) =====
            'means_hist1d_count_2': config.MEANS_HIST1D_COUNT_2,
            'hist1d_means_limit_2': config.HIST1D_MEANS_LIMIT_2,
            'means_dif1d_count_2': config.MEANS_DIF1D_COUNT_2,
            'dif1d_means_limit_2': config.DIF1D_MEANS_LIMIT_2,
            'means_dea1d_count_2': config.MEANS_DEA1D_COUNT_2,
            'dea1d_means_limit_2': config.DEA1D_MEANS_LIMIT_2,

            # ===== 价格变化参数 =====
            'price_change_limit': config.PRICE_CHANGE_LIMIT,
            'price_change_count': config.PRICE_CHANGE_COUNT,
            'price_change_limit_b': config.PRICE_CHANGE_LIMIT_B,
            'price_change_count_b': config.PRICE_CHANGE_COUNT_B,
            'price_change_limit_c': config.PRICE_CHANGE_LIMIT_C,
            'price_change_count_c': config.PRICE_CHANGE_COUNT_C,
            'price_change_limit_d': config.PRICE_CHANGE_LIMIT_D,
            'price_change_count_d': config.PRICE_CHANGE_COUNT_D,
            'price_change_limit_e': config.PRICE_CHANGE_LIMIT_E,
            'price_change_count_e': config.PRICE_CHANGE_COUNT_E,
            'price_change_limit_f': config.PRICE_CHANGE_LIMIT_F,
            'price_change_count_f': config.PRICE_CHANGE_COUNT_F,
            'price_change_limit_g': config.PRICE_CHANGE_LIMIT_G,
            'price_change_count_g': config.PRICE_CHANGE_COUNT_G,
            'price_change_mode': config.PRICE_CHANGE_MODE,
            'price_change_func_window_min': config.PRICE_CHANGE_FUNC_WINDOW_MIN,
            'price_change_func_window_max': config.PRICE_CHANGE_FUNC_WINDOW_MAX,
            'price_change_func_steps': config.PRICE_CHANGE_FUNC_STEPS,
            'm_price_change': config.M_PRICE_CHANGE,
            'm_price_change_minutes': config.M_PRICE_CHANGE_MINUTES,
            'm_price_change_b': config.M_PRICE_CHANGE_B,
            'm_price_change_minutes_b': config.M_PRICE_CHANGE_MINUTES_B,
            'm_price_change_c': config.M_PRICE_CHANGE_C,
            'm_price_change_minutes_c': config.M_PRICE_CHANGE_MINUTES_C,
            'm_price_change_d': config.M_PRICE_CHANGE_D,
            'm_price_change_minutes_d': config.M_PRICE_CHANGE_MINUTES_D,
            'm_price_change_e': config.M_PRICE_CHANGE_E,
            'm_price_change_minutes_e': config.M_PRICE_CHANGE_MINUTES_E,
            'm_price_change_f': config.M_PRICE_CHANGE_F,
            'm_price_change_minutes_f': config.M_PRICE_CHANGE_MINUTES_F,
            'm_price_change_g': config.M_PRICE_CHANGE_G,
            'm_price_change_minutes_g': config.M_PRICE_CHANGE_MINUTES_G,

            # ===== 安全范围检查 =====
            'safe_range_window_hours': config.SAFE_RANGE_WINDOW_HOURS,
            'safe_range_swing_ratio': config.SAFE_RANGE_SWING_RATIO,
            'safe_range_near_ratio': config.SAFE_RANGE_NEAR_RATIO,
            'safe_range_window_hours_b': config.SAFE_RANGE_WINDOW_HOURS_B,
            'safe_range_swing_ratio_b': config.SAFE_RANGE_SWING_RATIO_B,
            'safe_range_near_ratio_b': config.SAFE_RANGE_NEAR_RATIO_B,
            'safe_range_window_hours_c': config.SAFE_RANGE_WINDOW_HOURS_C,
            'safe_range_swing_ratio_c': config.SAFE_RANGE_SWING_RATIO_C,
            'safe_range_near_ratio_c': config.SAFE_RANGE_NEAR_RATIO_C,
            'safe_range_mode': config.SAFE_RANGE_MODE,
            'safe_range_linear_hours': config.SAFE_RANGE_LINEAR_HOURS,
            'safe_range_linear_a': config.SAFE_RANGE_LINEAR_A,
            'safe_range_linear_b': config.SAFE_RANGE_LINEAR_B,

            # ===== 整数关口过滤 =====
            'round_level_step': config.ROUND_LEVEL_STEP,
            'round_level_dev_ratio': config.ROUND_LEVEL_DEV_RATIO,
            'round_level_single_side': config.ROUND_LEVEL_SINGLE_SIDE,

            # ===== 15m ATR14波动率过滤 =====
            'atr14_15m_close_ratio_limit': getattr(config, 'ATR14_15M_CLOSE_RATIO_LIMIT', 0.0),

            # ===== 止盈止损 =====
            'stop_loss_points': config.STOP_LOSS_POINTS,
            'tp_levels': list(config.TP_LEVELS) if config.TP_LEVELS else [],
            'tp_ratio_per_level': config.TP_RATIO_PER_LEVEL,
            'drawdown_points': config.DRAWDOWN_POINTS,
            'stop_loss_hold_time': config.STOP_LOSS_HOLD_TIME,
            'close_time_minutes': config.CLOSE_TIME_MINUTES,
            'close_decay_points': config.CLOSE_DECAY_POINTS,
            'timeout_close_ratio': config.TIMEOUT_CLOSE_RATIO,

            # ===== T1参数 =====
            't1_t0_hist_change': config.T1_T0_HIST_CHANGE,
            't1_t0_dif_change': config.T1_T0_DIF_CHANGE,
            't1_t0_dea_change': config.T1_T0_DEA_CHANGE,
            't1_t0_hist_limit': config.T1_T0_HIST_LIMIT,
            't1_hist15_limit': config.T1_HIST15_LIMIT,
            't1_hist15_max': config.T1_HIST15_MAX,
            't1_dif4_limit': config.T1_DIF4_LIMIT,

            # ===== 特殊参数 =====
            'hist4_extreme_limit': config.HIST4_EXTREME_LIMIT,
            'hist4_neutral_band': config.HIST4_NEUTRAL_BAND,
            'dif4_t0_min_change': config.DIF4_T0_MIN_CHANGE,
            'enable_ma5_ma10': config.ENABLE_MA5_MA10,
            't0_lock_enabled': config.T0_LOCK_ENABLED,

            # ===== 手续费 =====
            'maker_fee_rate': config.MAKER_FEE_RATE,
            'taker_fee_rate': config.TAKER_FEE_RATE,
            'fee_rate': config.FEE_RATE,
            'open_taker_or_maker': config.OPEN_TAKER_OR_MAKER,
            'open_maker_price_ratio': config.OPEN_MAKER_PRICE_RATIO,
            'open_maker_duration_minutes': config.OPEN_MAKER_DURATION_MINUTES,
        }

    @staticmethod
    def export_signal_params(filepath: str = None):
        """
        将当前运行时参数导出为 JSON 文件，供 Web 等外部模块读取。

        Args:
            filepath: 导出路径，默认 data/running_signal_params.json
        """
        if filepath is None:
            filepath = str(
                Path(__file__).parent.parent / 'data' / 'running_signal_params.json'
            )

        params = SignalCalculator.get_signal_params()
        tz_east8 = timezone(timedelta(hours=8))
        params['_exported_at'] = datetime.now(tz_east8).strftime('%Y-%m-%d %H:%M:%S')

        try:
            with open(filepath, 'w', encoding='utf-8') as f:
                json.dump(params, f, indent=2, ensure_ascii=False)
            # logger.debug(f"运行时参数已导出: {filepath}")
        except Exception as e:
            logger.error(f"导出运行时参数失败: {e}")
