#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
交易引擎 - 核心交易逻辑
包含: 开仓、平仓、止盈、止损、回撤、超时等完整逻辑

开仓流程:
1. 检查资金和风控
2. 通过Exchange接口下单
3. 检测订单状态（FILLED/EXPIRED/REJECTED）
4. 成功 -> 进入持仓
5. 失败 -> 作废本地订单，继续寻找信号
"""

import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import pandas as pd

from core.config import config
from core.logger import get_logger
# 新增: 导入Exchange接口
from exchange_layer import ExchangeType, create_exchange
# 飞书通知
from interaction_module.feishu_bot import FeishuBot
# 周收益聚合
from interaction_module.weekly_chart import aggregate_weekly_pnl_btc
from trade_module.account_tracker import AccountTracker
from trade_module.local_order import LocalOrderManager
from trade_module.local_order import Order as LocalOrder
# 导入交易记录器
from core.trade_recorder import get_trade_recorder, TradeRecord, PositionRecord

SINGLE_TP_CLIENT_ID_PREFIX = 'mono-tp-'


@dataclass
class Position:
    """持仓信息"""
    id: str
    side: str  # 'long' or 'short'
    entry_price: float
    entry_time: pd.Timestamp
    contracts: int
    entry_contracts: int
    contract_size_btc: float
    tp_hit: List[float] = field(default_factory=list)
    tp_activated: bool = False
    tp_hit_value: float = 0.0
    trace_id: str = ""
    # 止盈止损计算基准价: 程序开仓=信号收盘价(即挂单价), 同步持仓=币安持仓均价;
    # None/非法值时回退 entry_price（见 _get_tp_sl_base_price）
    benchmark_price: Optional[float] = None
    up_once: bool = False

    # 入场时的指标值
    entry_hist4: Optional[float] = None
    entry_dif4: Optional[float] = None
    entry_hist1h: Optional[float] = None
    entry_hist15: Optional[float] = None

    # 新增: 止损单追踪
    sl_triggered: bool = False  # 止损是否被触发
    sl_order_id: Optional[str] = None  # 当前止损单ID
    sl_order_attempts: int = 0  # 止损单尝试次数
    sl_order_last_time: Optional[pd.Timestamp] = None  # 最后一次挂止损单时间

    # 新增: 止盈单追踪
    tp_order_id: Optional[str] = None  # 当前止盈单ID
    tp_order_level: int = 0  # 当前止盈单级别 (0表示未挂单)
    tp_order_contracts: int = 0  # 当前止盈单数量
    tp_exit_pending: bool = False  # 交易所已无持仓，等待确认止盈单最终状态

    # 新增: 止盈回撤追踪 (新策略)
    tp_level_reached: int = 0  # 已达到的止盈级别 (1-N，0表示未触发)
    tp_confirmed_price: Optional[float] = None  # 确认的止盈价格（分钟收盘价确认）
    tp_drawdown_price: Optional[float] = None  # 止盈回撤触发价格
    tp_highest_price: Optional[float] = None  # 止盈后的最高价（多头）/最低价（空头）


@dataclass
class Trade:
    """交易记录"""
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    side: str
    entry_price: float
    exit_price: float
    qty: int
    gross_pnl: float
    net_pnl: float
    reason: str
    trace_id: str


TRADE_HISTORY_REPORT_COUNT = 10
TRADE_HISTORY_FETCH_LIMIT = 100
TRADE_HISTORY_MAX_FETCH_PAGES = 20
# 交易报告查询的回看窗口（天）。币安 userTrades 传 startTime 时会从该时间起
# 升序返回最旧的成交（约 7 天封顶），与向更早时间翻页的方向相反；
# 因此查询只带 endTime（不传时返回最近成交），该常量仅作为回溯的停止条件。
TRADE_HISTORY_LOOKBACK_DAYS = 30
# 某页窗口内无成交时，向更早时间回退的步长（天）。
# 币安不传 startTime 时只返回 endTime 前约 7 天内的成交，空页需按此步长继续回退。
TRADE_HISTORY_EMPTY_PAGE_STEP_DAYS = 7


class TradeEngine:
    """交易引擎 - 处理开仓、平仓、止盈、止损等核心逻辑"""

    @staticmethod
    def _resolve_display_asset(symbol: str) -> str:
        """从交易对中提取用于显示/余额查询的基础币种，例如 ETHUSD_PERP -> ETH。"""
        symbol_upper = (symbol or '').upper()
        if not symbol_upper:
            return 'BTC'

        # 先去掉常见后缀（如 _PERP），再按常见计价币后缀裁剪
        symbol_main = symbol_upper.split('_', 1)[0]
        for quote_suffix in ('USDT', 'USDC', 'BUSD', 'FDUSD', 'TUSD', 'USD'):
            if symbol_main.endswith(quote_suffix) and len(symbol_main) > len(quote_suffix):
                return symbol_main[:-len(quote_suffix)]

        return symbol_main

    def __init__(self, exchange=None):
        self.logger = get_logger('trade_module.engine')
        self.order_manager = LocalOrderManager()
        self.account_tracker = AccountTracker()
        # 飞书通知机器人
        self.feishu_bot = FeishuBot()

        # 新增: 创建Exchange实例，支持外部注入
        self.exchange = exchange or create_exchange()
        if not getattr(self.exchange, 'connected', False):
            self.exchange.connect()

        # 持仓和交易记录
        self.positions: List[Position] = []
        self.trades: List[Trade] = []
        self.logs: List[tuple] = []

        # 交易记录器（持久化到数据库）
        self.trade_recorder = get_trade_recorder()

        # 账户状态
        self.initial_capital = config.POSITION_BTC
        self.realized_pnl = self.initial_capital
        self.cached_total_balance = self.initial_capital  # 缓存的交易所账户总余额（由定时同步更新）
        self.display_asset = self._resolve_display_asset(getattr(config, 'SYMBOL', ''))

        # 统计数据
        self.signals_count = 0
        self.triggers_count = 0
        self.processed_count = 0  # 已处理的K线数量

        # 资金锁定（挂单占用的可用资金）
        self.locked_capital = 0.0

        # 订单统计
        self.order_success_count = 0
        self.order_failed_count = 0

        # 止损冷却
        self.stoploss_time = None  # 最后止损时间
        self.stoploss_side = None  # 最后止损方向

        # 远端订单巡检
        self.order_sync_interval = getattr(config, 'ORDER_SYNC_INTERVAL', 120)
        self.order_sync_log_limit = getattr(config, 'ORDER_SYNC_LOG_LIMIT', 5)
        self.last_order_sync: Optional[pd.Timestamp] = None
        self.remote_stop_orders: Dict[str, Any] = {}

        # 后台订单巡检线程，避免依赖主循环
        self._order_sync_stop_event = threading.Event()
        self._order_sync_thread = None
        if self.order_sync_interval > 0:
            self._order_sync_thread = threading.Thread(
                target=self._order_sync_loop,
                name="order-sync-thread",
                daemon=True,
            )
            self._order_sync_thread.start()
            self.logger.info(
                f"后台订单巡检线程已启动，每 {self.order_sync_interval}s 执行一次"
            )

        # 交易历史报告定时发送
        self.trade_history_report_interval = getattr(config, 'TRADE_HISTORY_REPORT_INTERVAL', 0)
        configured_report_count = getattr(
            config,
            'TRADE_HISTORY_REPORT_COUNT',
            TRADE_HISTORY_REPORT_COUNT,
        )
        self.trade_history_report_count = max(
            10,
            int(configured_report_count or TRADE_HISTORY_REPORT_COUNT)
        )
        self.last_trade_history_report: Optional[pd.Timestamp] = None
        self._trade_report_stop_event = threading.Event()
        self._trade_report_thread = None
        if self.trade_history_report_interval > 0:
            self._trade_report_thread = threading.Thread(
                target=self._trade_report_loop,
                name="trade-report-thread",
                daemon=True,
            )
            self._trade_report_thread.start()
            self.logger.info(
                f"交易历史报告线程已启动，每 {self.trade_history_report_interval} 分钟发送一次"
            )

        self.logger.info("=" * 60)
        self.logger.info("交易引擎初始化完成")
        self.logger.info(f"初始资金: {self.initial_capital} {self.display_asset}")
        self.logger.info(f"合约名义价值: ${config.CONTRACT_NOTIONAL}")
        self.logger.info("=" * 60)

    def record_log(self, time_val, event, side, price_val, contracts_val,
                   pnl_val, details_val, fee_rate_val=None, fee_usd_val=None):
        """记录日志"""
        log_entry = (
            time_val, event, side, price_val, contracts_val,
            pnl_val, details_val, fee_rate_val, fee_usd_val,
            self.positions[0].trace_id if self.positions else None,
            self.realized_pnl
        )
        self.logs.append(log_entry)

        self.logger.info(
            f"{event} {side} | "
            f"价格={price_val:.2f} | "
            f"数量={contracts_val} | "
            f"盈亏={pnl_val:.6f} {self.display_asset} | "
            f"{details_val}"
        )

    # ------------------ 外部触发开仓 ------------------

    def _supports_remote_stop_loss(self) -> bool:
        """仅在真实交易所场景启用远端保护止损。"""
        return self.exchange.__class__.__name__ != 'MockExchange'

    def _place_initial_stop_loss_order(self, pos: Position, ts: pd.Timestamp) -> bool:
        """开仓后立刻在交易所挂保护止损单。"""
        if not self._supports_remote_stop_loss():
            self.logger.info("跳过远端保护止损单: 当前为本地模拟交易所")
            return False

        stop_price = self._calculate_stop_price(pos)
        close_side = 'SELL' if pos.side == 'long' else 'BUY'

        try:
            order = self.exchange.place_order(
                symbol=config.SYMBOL,
                side=close_side,
                order_type='STOP_MARKET',
                quantity=float(pos.contracts),
                stop_price=stop_price,
                business_order_type='SL',
                trace_id=pos.trace_id,
                kline_close_time=str(ts),
                closePosition=True,
                workingType='MARK_PRICE',
            )
        except Exception as exc:
            self.logger.error(f"挂保护止损单异常: {exc}", exc_info=True)
            return False

        pos.sl_order_attempts += 1
        pos.sl_order_last_time = ts

        if order.status.value in ['REJECTED', 'EXPIRED', 'CANCELED']:
            self.logger.error(
                f"保护止损单下单失败 | 持仓ID={pos.id} | 状态={order.status.value} | 止损价={stop_price:.2f}"
            )
            return False

        pos.sl_order_id = str(order.order_id)
        self._remember_remote_stop_order(order, ts)
        self.logger.info(
            f"🛡️ 已挂远端保护止损单 | 持仓ID={pos.id} | 订单ID={pos.sl_order_id} | "
            f"方向={close_side} | 止损价={stop_price:.2f} | workingType=MARK_PRICE"
        )
        return True

    def _order_enum_value(self, value: Any) -> Any:
        return getattr(value, 'value', value)

    def _uses_remote_take_profit(self) -> bool:
        return len(config.TP_LEVELS) == 1 and self.exchange.__class__.__name__ != 'MockExchange'

    def _take_profit_target(self, pos: Position, level: float) -> float:
        base = self._get_tp_sl_base_price(pos)
        if level < 1:
            points = round(base * level, 1)
        elif level < 2:
            points = round(base * (level - 1), 1)
        else:
            points = level
        return round(base + points if pos.side == 'long' else base - points, 1)

    def _ensure_single_take_profit_order(self, pos: Position, ts: pd.Timestamp) -> bool:
        """Place or recover the exchange-managed, closing-only limit order."""
        side = 'SELL' if pos.side == 'long' else 'BUY'
        position_key = (pos.trace_id or pos.id).replace('-', '')
        client_id = f"{SINGLE_TP_CLIENT_ID_PREFIX}{position_key[:28]}"
        try:
            if pos.tp_order_id:
                current = self.exchange.get_order(config.SYMBOL, pos.tp_order_id)
                if current is None:
                    return False
                if self._order_enum_value(current.status) not in ('CANCELED', 'EXPIRED', 'REJECTED'):
                    return True
                pos.tp_order_id = None

            # Recover an accepted request after a timeout or position restoration.
            for order in self.exchange.get_open_orders(config.SYMBOL, raise_on_error=True):
                if (
                    (order.client_order_id or '').startswith(SINGLE_TP_CLIENT_ID_PREFIX)
                    and self._order_enum_value(order.side) == side
                    and self._order_enum_value(order.type) == 'LIMIT'
                ):
                    pos.tp_order_id = str(order.order_id)
                    return True

            target = self._take_profit_target(pos, config.TP_LEVELS[0])
            closing_args = (
                {'positionSide': pos.side.upper()}
                if getattr(self.exchange, 'hedge_mode', False)
                else {'reduceOnly': True}
            )
            order = self.exchange.place_order(
                symbol=config.SYMBOL,
                side=side,
                order_type='LIMIT',
                quantity=float(pos.contracts),
                price=target,
                client_order_id=client_id,
                timeInForce='GTC',
                business_order_type='TP',
                trace_id=pos.trace_id,
                kline_close_time=str(ts),
                **closing_args,
            )
            if order and order.order_id and self._order_enum_value(order.status) in (
                'NEW', 'PARTIALLY_FILLED', 'FILLED',
            ):
                pos.tp_order_id = str(order.order_id)
                self.logger.info(f"单级止盈已提交 | 订单ID={order.order_id} | 价格={target:.2f}")
                return True
            self.logger.error(f"单级止盈挂单未确认 | 持仓ID={pos.id}")
        except Exception as exc:
            self.logger.warning(f"单级止盈订单同步失败 | 持仓ID={pos.id} | {exc}")
        return False

    def _settle_single_take_profit_when_flat(self, pos: Position, ts: pd.Timestamp) -> bool:
        """Settle a filled TP or wait for cancellation before releasing the position."""
        pos.tp_exit_pending = True
        order = self.exchange.get_order(config.SYMBOL, pos.tp_order_id)
        if order is None:
            if self.exchange.cancel_order(config.SYMBOL, pos.tp_order_id):
                pos.tp_order_id = None
                return False
            return True

        status = self._order_enum_value(order.status)
        if status == 'FILLED':
            if pos.sl_order_id and not self.exchange.cancel_order(config.SYMBOL, pos.sl_order_id):
                stop = self.exchange.get_order(config.SYMBOL, pos.sl_order_id)
                if stop is None or self._order_enum_value(stop.status) in ('NEW', 'PARTIALLY_FILLED'):
                    return True
            actual_price = order.avg_price or order.price
            if actual_price <= 0:
                return True
            if order.filled_quantity > pos.contracts:
                pos.contracts = int(order.filled_quantity)
            pos.tp_activated = True
            pos.tp_level_reached = 1
            self.logger.info(f"单级止盈挂单成交 | 订单ID={order.order_id} | 成交均价={actual_price:.2f}")
            self.close_position(pos, ts, actual_price, 'take_profit_final',
                                close_order_id=str(order.order_id))
            return True

        if status in ('CANCELED', 'EXPIRED', 'REJECTED') or self.exchange.cancel_order(
            config.SYMBOL, pos.tp_order_id,
        ):
            pos.tp_order_id = None
            return False
        return True

    def _is_remote_stop_order_for_position(self, order: Any, pos: Position) -> bool:
        """判断一个远端 STOP_MARKET 挂单是否是当前持仓的保护止损单。"""
        order_type = self._order_enum_value(getattr(order, 'type', None))
        order_status = self._order_enum_value(getattr(order, 'status', None))
        order_side = self._order_enum_value(getattr(order, 'side', None))

        if order_type != 'STOP_MARKET':
            return False
        if order_status not in ('NEW', 'PARTIALLY_FILLED', 'FILLED'):
            return False

        expected_side = 'SELL' if pos.side == 'long' else 'BUY'
        if order_side != expected_side:
            return False

        stop_price = float(getattr(order, 'stop_price', 0) or 0)
        if stop_price <= 0:
            return True

        expected_stop = self._calculate_stop_price(pos)
        return abs(stop_price - expected_stop) <= 2.0

    def _remember_remote_stop_order(self, order: Any, ts: pd.Timestamp) -> None:
        """缓存巡检发现的远端保护止损单，并尽量绑定到当前持仓。"""
        order_id = str(getattr(order, 'order_id', '') or '')
        if not order_id:
            return

        order_type = self._order_enum_value(getattr(order, 'type', None))
        if order_type != 'STOP_MARKET':
            return

        remote_stop_orders = getattr(self, 'remote_stop_orders', None)
        if remote_stop_orders is None:
            self.remote_stop_orders = {}
            remote_stop_orders = self.remote_stop_orders
        remote_stop_orders[order_id] = order

        for pos in self.positions:
            if pos.sl_order_id:
                continue
            if not self._is_remote_stop_order_for_position(order, pos):
                continue

            pos.sl_order_id = order_id
            pos.sl_order_last_time = ts
            self.logger.warning(
                f"🔗 绑定远端保护止损单 | 持仓ID={pos.id} | "
                f"订单ID={order_id} | 方向={pos.side}"
            )
            break

    def _find_persisted_remote_stop_order_id(self, pos: Position) -> Optional[str]:
        """从本地订单表找回可能丢失的远端保护止损单 ID。"""
        manager = getattr(self, 'order_manager', None)
        db = getattr(manager, 'db', None)
        if db is None:
            exchange_manager = getattr(getattr(self, 'exchange', None), 'local_order_manager', None)
            db = getattr(exchange_manager, 'db', None)
        if db is None:
            return None

        expected_stop = self._calculate_stop_price(pos)
        expected_close_side = 'SELL' if pos.side == 'long' else 'BUY'
        # BinanceExchange 将 BUY/SELL 映射为 local_order.side 的 long/short。
        expected_local_side = 'short' if expected_close_side == 'SELL' else 'long'

        def row_matches(row) -> bool:
            try:
                row_price = float(row['price'] or 0)
            except (TypeError, ValueError):
                row_price = 0
            if row_price > 0 and abs(row_price - expected_stop) > 2.0:
                return False
            return True

        try:
            if pos.trace_id:
                rows = db.fetchall(
                    """
                    SELECT order_id, price, side, trace_id
                    FROM orders
                    WHERE symbol = ?
                      AND order_type = 'SL'
                      AND status IN ('PENDING', 'PARTIALLY_FILLED')
                      AND trace_id = ?
                    ORDER BY created_time DESC
                    LIMIT 5
                    """,
                    (config.SYMBOL, pos.trace_id),
                )
                for row in rows:
                    if row_matches(row):
                        return str(row['order_id'])

            rows = db.fetchall(
                """
                SELECT order_id, price, side, trace_id
                FROM orders
                WHERE symbol = ?
                  AND order_type = 'SL'
                  AND status IN ('PENDING', 'PARTIALLY_FILLED')
                  AND side = ?
                ORDER BY created_time DESC
                LIMIT 10
                """,
                (config.SYMBOL, expected_local_side),
            )
            for row in rows:
                if row_matches(row):
                    return str(row['order_id'])
        except Exception as exc:
            self.logger.warning(f"查询本地保护止损单失败: {exc}")

        return None

    def _reconcile_remote_stop_loss_fill(self, pos: Position, ts: pd.Timestamp) -> bool:
        """当交易所已无持仓时，检查是否是远端保护止损单触发。"""
        if not pos.sl_order_id:
            recovered_order_id = self._find_persisted_remote_stop_order_id(pos)
            if not recovered_order_id:
                return False
            pos.sl_order_id = str(recovered_order_id)
            self.logger.warning(
                f"🔎 从本地记录找回远端保护止损单 | 持仓ID={pos.id} | "
                f"订单ID={pos.sl_order_id}"
            )

        try:
            order = self.exchange.get_order(config.SYMBOL, pos.sl_order_id)
        except Exception as exc:
            self.logger.warning(f"查询远端止损单失败: {exc}")
            return False

        if not order or order.status.value != 'FILLED':
            return False

        fallback_price = order.stop_price or self._calculate_stop_price(pos)
        actual_price = self._poll_close_order_price(
            order.order_id,
            fallback_price=fallback_price,
        )
        self.logger.warning(
            f"🔄 检测到远端保护止损单已成交 | 持仓ID={pos.id} | "
            f"止损单ID={order.order_id} | 成交价={actual_price:.2f}"
        )
        self._close_position_after_sl(
            pos,
            ts,
            actual_price,
            reason='stop_loss_remote',
            order_id=str(order.order_id),
        )
        return True

    # ------------------ 远端订单巡检与反向同步 ------------------
    def sync_positions_from_exchange(self, ts: pd.Timestamp, price: float) -> bool:
        """
        从交易所同步持仓到本地，以交易所为准（单向持仓模式）
        
        返回:
            bool: 是否有变化
        """
        try:
            pos_info = self.exchange.get_position(config.SYMBOL)
        except Exception as fetch_err:
            self.logger.warning(f"同步持仓失败(get_position): {fetch_err}")
            return False
            
        # 解析交易所持仓
        remote_amt = float(pos_info.get('position_amount', 0)) if pos_info else 0
        
        # 交易所无持仓
        if remote_amt == 0:
            if self.positions:
                for pos in list(self.positions):
                    if pos.tp_order_id and self._settle_single_take_profit_when_flat(pos, ts):
                        return True
                    if self._reconcile_remote_stop_loss_fill(pos, ts):
                        return True
                old_positions = [(p.side, p.entry_price, p.contracts) for p in self.positions]
                self.logger.warning(
                    f"🔄 持仓同步: 交易所无持仓，清除本地持仓 | "
                    f"清除: {old_positions}"
                )
                self.positions.clear()
                return True
            return False
        
        # 交易所有持仓
        remote_side = 'long' if remote_amt > 0 else 'short'
        remote_contracts = abs(int(remote_amt))
        remote_entry = float(pos_info.get('entry_price', 0)) or price
        
        # 检查本地持仓是否与交易所一致
        # 容差改为 1.0 USD，避免币安返回的精度截断（如 72450.49999994 vs 72450.51）触发不必要的持仓重建
        if len(self.positions) == 1:
            local_pos = self.positions[0]
            local_pos.tp_exit_pending = False
            if (local_pos.side == remote_side and 
                local_pos.contracts == remote_contracts and
                abs(local_pos.entry_price - remote_entry) < 1.0):
                # 完全一致，无需处理
                return False
        
        # 不一致，用交易所持仓替换本地
        old_positions = [(p.side, p.entry_price, p.contracts) for p in self.positions]

        # 止盈单部分成交后仍继承原持仓的订单和记录 ID。
        old_matched = next(
            (p for p in self.positions
             if p.side == remote_side and (
                 p.contracts == remote_contracts or (
                     p.tp_order_id and remote_contracts < p.contracts
                     and abs(p.entry_price - remote_entry) < 1.0
                 )
             )),
            None
        )
        
        # 清空本地
        self.positions.clear()
        
        # 从交易所创建新的本地持仓
        cn = config.CONTRACT_NOTIONAL
        qty_per_contract = cn / remote_entry if remote_entry > 0 else 0
        trace_id = old_matched.trace_id if old_matched else str(uuid.uuid4())
        entry_contracts = (
            old_matched.entry_contracts
            if old_matched and old_matched.tp_order_id else remote_contracts
        )

        new_pos = Position(
            id=old_matched.id if old_matched else str(uuid.uuid4()),
            side=remote_side,
            entry_price=remote_entry,
            entry_time=old_matched.entry_time if old_matched else ts,
            contracts=remote_contracts,
            entry_contracts=entry_contracts,
            contract_size_btc=qty_per_contract,
            tp_hit=list(old_matched.tp_hit) if old_matched else [],
            tp_activated=old_matched.tp_activated if old_matched else False,
            tp_hit_value=old_matched.tp_hit_value if old_matched else 0.0,
            trace_id=trace_id,
            benchmark_price=old_matched.benchmark_price if old_matched else remote_entry,
            entry_hist4=old_matched.entry_hist4 if old_matched else None,
            entry_dif4=old_matched.entry_dif4 if old_matched else None,
            entry_hist1h=old_matched.entry_hist1h if old_matched else None,
            entry_hist15=old_matched.entry_hist15 if old_matched else None,
        )
        # 继承止损单 ID，防止止损单成交后无法检测并推送飞书通知
        if old_matched:
            new_pos.tp_order_id = old_matched.tp_order_id
            new_pos.sl_order_id = old_matched.sl_order_id
            new_pos.sl_order_attempts = old_matched.sl_order_attempts
            new_pos.sl_order_last_time = old_matched.sl_order_last_time
        
        self.positions.append(new_pos)
        
        self.logger.warning(
            f"🔄 持仓同步: 本地与交易所不一致，已同步 | "
            f"交易所: {remote_side}@{remote_entry:.2f} x{remote_contracts} | "
            f"原本地: {old_positions} | "
            f"继承sl_order_id: {new_pos.sl_order_id}"
        )
        return True

    def _maybe_sync_remote_orders(self, ts: pd.Timestamp, price: float):
        """定期从交易所拉取订单与持仓，补充本地状态"""
        if self.order_sync_interval <= 0:
            return

        if self.last_order_sync is not None:
            # 统一转为 tz-naive 避免 tz-aware 与 tz-naive 相减报错
            ts_naive = ts.tz_localize(None) if ts.tzinfo is not None else ts
            last_naive = self.last_order_sync.tz_localize(None) if self.last_order_sync.tzinfo is not None else self.last_order_sync
            delta_sec = (ts_naive - last_naive).total_seconds()
            if delta_sec < self.order_sync_interval:
                return

        try:
            open_orders = []
            try:
                open_orders = self.exchange.get_open_orders(config.SYMBOL)
            except Exception as fetch_err:
                self.logger.warning(f"订单巡检失败(get_open_orders): {fetch_err}")

            # 打印部分挂单便于观察
            if open_orders:
                for od in open_orders:
                    self._remember_remote_stop_order(od, ts)

                self.logger.info("🔍 挂单巡检 | 总数=%s", len(open_orders))
                for idx, od in enumerate(open_orders[: self.order_sync_log_limit]):
                    self.logger.info(
                        "  #%s id=%s side=%s type=%s status=%s price=%.4f qty=%.4f filled=%.4f",
                        idx + 1,
                        getattr(od, 'order_id', ''),
                        getattr(getattr(od, 'side', None), 'value', getattr(od, 'side', '')),
                        getattr(getattr(od, 'type', None), 'value', getattr(od, 'type', '')),
                        getattr(getattr(od, 'status', None), 'value', getattr(od, 'status', '')),
                        getattr(od, 'price', 0.0) or 0.0,
                        getattr(od, 'quantity', 0.0) or 0.0,
                        getattr(od, 'filled_quantity', 0.0) or 0.0,
                    )

            # 同步持仓已在 process_tick 开头完成，这里不再重复调用
            # 同步可能由其它渠道平仓的情况（已在 sync_positions_from_exchange 中处理）
            # try:
            #     self.sync_external_fills()
            # except Exception as e:
            #     self.logger.warning(f"同步外部成交时出错: {e}")

        except Exception as e:  # 防御性日志，避免中断主流程
            self.logger.warning(f"订单巡检异常: {e}", exc_info=True)
        finally:
            self.last_order_sync = ts

    def _order_sync_loop(self):
        """后台线程：不依赖主循环的订单巡检"""
        # 使用 Event.wait 便于快速退出
        interval = max(1, int(self.order_sync_interval))
        while not self._order_sync_stop_event.is_set():
            try:
                ts = pd.Timestamp.utcnow()
                # price 在反向同步中仅作备用，实时价缺失时可为0
                self._maybe_sync_remote_orders(ts, price=0.0)
            except Exception as e:
                self.logger.warning(f"后台订单巡检异常: {e}", exc_info=True)
            self._order_sync_stop_event.wait(interval)

    def stop(self):
        """停止后台线程"""
        # 停止订单巡检线程
        if not self._order_sync_stop_event.is_set():
            self._order_sync_stop_event.set()
        if self._order_sync_thread and self._order_sync_thread.is_alive():
            self._order_sync_thread.join(timeout=2)
        # 停止交易报告线程
        if not self._trade_report_stop_event.is_set():
            self._trade_report_stop_event.set()
        if self._trade_report_thread and self._trade_report_thread.is_alive():
            self._trade_report_thread.join(timeout=2)

    def _trade_report_loop(self):
        """后台线程：定时发送交易历史报告"""
        interval_seconds = max(60, int(self.trade_history_report_interval * 60))
        # 首次启动时先等待一个周期，避免与启动时的显式调用重复
        self._trade_report_stop_event.wait(interval_seconds)
        while not self._trade_report_stop_event.is_set():
            try:
                self._send_trade_history_report()
            except Exception as e:
                self.logger.warning(f"发送交易历史报告异常: {e}", exc_info=True)
            self._trade_report_stop_event.wait(interval_seconds)

    @staticmethod
    def _trade_value_to_float(value: Any, default: float = 0.0) -> float:
        try:
            number = float(value if value is not None else default)
        except (TypeError, ValueError):
            return default
        if math.isnan(number) or math.isinf(number):
            return default
        return number

    @staticmethod
    def _trade_dedupe_key(trade: Dict[str, Any]) -> tuple:
        trade_id = trade.get('id')
        if trade_id is not None:
            return ('id', trade_id)
        return (
            'fallback',
            trade.get('orderId'),
            trade.get('time'),
            trade.get('side'),
            trade.get('price'),
            trade.get('qty'),
        )

    def _build_trade_history_report_trades(
        self,
        trades_from_api: List[Dict[str, Any]],
        target_count: int,
    ) -> List[Dict[str, Any]]:
        """将交易所成交明细重建为最近 target_count 笔完整平仓交易。"""
        if not trades_from_api:
            return []

        from collections import defaultdict

        grouped = defaultdict(list)
        for t in trades_from_api:
            grouped[t.get('orderId')].append(t)

        order_summaries = []
        for order_id, order_trades in grouped.items():
            total_pnl = sum(
                self._trade_value_to_float(t.get('realizedPnl', 0))
                for t in order_trades
            )
            total_fee = sum(
                self._trade_value_to_float(t.get('commission', 0))
                for t in order_trades
            )
            total_qty = sum(
                self._trade_value_to_float(t.get('qty', 0))
                for t in order_trades
            )
            total_notional = sum(
                self._trade_value_to_float(t.get('price', 0)) *
                self._trade_value_to_float(t.get('qty', 0))
                for t in order_trades
            )
            first_trade = sorted(
                order_trades,
                key=lambda item: item.get('time', 0) or 0
            )[0]
            trade_side = first_trade.get('side')  # BUY or SELL
            avg_price = total_notional / total_qty if total_qty else 0
            trade_time = max(t.get('time', 0) or 0 for t in order_trades)

            order_summaries.append({
                'order_id': order_id,
                'time': trade_time,
                'trade_side': trade_side,
                'price': avg_price,
                'qty': total_qty,
                'pnl': total_pnl,
                'fee': total_fee,
                'is_close': abs(total_pnl) > 0
            })

        order_summaries.sort(key=lambda x: x['time'])
        long_opens = []
        short_opens = []
        close_orders = []

        for order in order_summaries:
            if not order['is_close']:
                if order['trade_side'] == 'BUY':
                    long_opens.append(order)
                else:
                    short_opens.append(order)
                continue

            if order['trade_side'] == 'SELL':
                position_side = 'long'
                opens_list = long_opens
            else:
                position_side = 'short'
                opens_list = short_opens

            entry_price = 0
            for i in range(len(opens_list) - 1, -1, -1):
                if opens_list[i]['time'] < order['time']:
                    entry_price = opens_list[i]['price']
                    opens_list.pop(i)
                    break

            if entry_price <= 0:
                continue

            exit_time = pd.to_datetime(
                order['time'], unit='ms'
            ) if order['time'] else None

            close_orders.append({
                'exit_time': exit_time,
                'side': position_side,
                'entry_price': entry_price,
                'exit_price': order['price'],
                'net_pnl_btc': order['pnl'],
                'fee_btc': order['fee']
            })

        close_orders.sort(
            key=lambda x: x['exit_time'] or pd.Timestamp.min,
            reverse=True
        )
        report_trades = close_orders[:target_count]
        report_trades.reverse()
        return report_trades

    def _fetch_report_trades_from_db(
        self,
        target_count: int,
    ) -> List[Dict[str, Any]]:
        """从本地 position_records 读取最近 target_count 笔已平仓交易。

        单位契约：引擎平仓时按 USD 落库（net_usd = net_btc * close_price，
        total_fee = fee_btc * close_price，见 close_position），因此
        BTC 口径精确可还原为 net_pnl/exit_price、total_fee_usd/exit_price。

        Returns:
            时间升序的报告 dict 列表（与飞书/微信 bot 约定一致）
        """
        rows = self.trade_recorder.get_recent_closed_positions(
            symbol=config.SYMBOL, limit=target_count
        )
        trades = []
        for r in rows:
            exit_price = float(r.get('exit_price') or 0)
            if exit_price <= 0:
                continue  # SQL 已过滤，双保险防除零
            try:
                close_time = pd.Timestamp(r['close_time'])
            except Exception:
                continue
            trades.append({
                'exit_time': close_time,
                'side': r.get('side'),
                'entry_price': float(r.get('entry_price') or 0),
                'exit_price': exit_price,
                'net_pnl_btc': float(r['net_pnl']) / exit_price,
                'fee_btc': float(r.get('total_fee_usd') or 0) / exit_price,
            })
        trades.reverse()  # DB 为 close_time DESC，报告按时间升序展示
        return trades

    def _fetch_weekly_pnl_btc(self) -> List[Dict[str, Any]]:
        """从本地 position_records 聚合最近 N 周净盈亏（北京时间周一为界）。"""
        weeks = max(1, int(getattr(config, 'TRADE_REPORT_WEEKLY_WEEKS', 8)))
        now = datetime.utcnow()
        # 北京时间当前周的周一 00:00，往前推 weeks-1 周，再换算回 UTC 作为查询起点
        now_bj = now + timedelta(hours=8)
        oldest_monday_bj = (now_bj - timedelta(days=now_bj.weekday() + 7 * (weeks - 1))).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        start_utc = oldest_monday_bj - timedelta(hours=8)

        rows = self.trade_recorder.get_closed_positions_since(
            start_time=start_utc.isoformat(), symbol=config.SYMBOL
        )
        converted = []
        for r in rows:
            exit_price = float(r.get('exit_price') or 0)
            if exit_price <= 0:
                continue
            converted.append({
                'close_time': r['close_time'],
                'net_pnl_btc': float(r['net_pnl']) / exit_price,
            })
        return aggregate_weekly_pnl_btc(converted, weeks=weeks, now=now)

    def _fetch_trade_history_report_trades(
        self,
        target_count: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """分段正向拉取交易所成交明细，重建最近 target_count 笔完整平仓交易。"""
        target = max(
            10,
            int(target_count or getattr(self, 'trade_history_report_count', TRADE_HISTORY_REPORT_COUNT))
        )
        all_trades: List[Dict[str, Any]] = []
        seen_keys = set()
        now = datetime.now()
        start_time = now - timedelta(days=TRADE_HISTORY_LOOKBACK_DAYS)
        self.logger.info(
            f"   查询窗口: {start_time.strftime('%Y-%m-%d %H:%M')} 至今 "
            f"(回看 {TRADE_HISTORY_LOOKBACK_DAYS} 天)"
        )

        # 币安 dapi userTrades 不传 startTime 时按升序返回窗口内最旧的 limit 条，
        # 成交总数超过 limit 后最新成交永远拉不到；且 startTime~endTime 不能
        # 超过 7 天。因此显式分段（≤7天）自过去向现在正向翻页，保证最新成交易漏。
        page_index = 0
        seg_start = start_time
        while seg_start < now and page_index < TRADE_HISTORY_MAX_FETCH_PAGES:
            seg_end = min(
                seg_start + timedelta(days=TRADE_HISTORY_EMPTY_PAGE_STEP_DAYS),
                now
            )
            cursor = seg_start
            while page_index < TRADE_HISTORY_MAX_FETCH_PAGES:
                batch = self.exchange.get_user_trades(
                    config.SYMBOL,
                    limit=TRADE_HISTORY_FETCH_LIMIT,
                    start_time=cursor,
                    end_time=seg_end,
                    raise_on_error=True
                )
                page_index += 1
                self.logger.info(
                    f"   第 {page_index} 页成交明细数: {len(batch) if batch else 0}"
                )
                if not batch:
                    break
                for trade in batch:
                    key = self._trade_dedupe_key(trade)
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    all_trades.append(trade)
                if len(batch) < TRADE_HISTORY_FETCH_LIMIT:
                    break  # 本段已拉完
                latest_ms = max(int(t.get('time', 0) or 0) for t in batch)
                cursor = datetime.fromtimestamp((latest_ms + 1) / 1000)
            seg_start = seg_end

        report_trades = self._build_trade_history_report_trades(all_trades, target)
        self.logger.info(
            f"   已重建完整平仓交易数: {len(report_trades)}/{target}"
        )
        return report_trades

    def _send_trade_history_report(self):
        """发送交易历史报告到飞书"""
        self.logger.info("=" * 60)
        self.logger.info("📊 [交易历史报告] 开始生成...")
        target_count = max(
            10,
            int(getattr(self, 'trade_history_report_count', TRADE_HISTORY_REPORT_COUNT))
        )
        self.logger.info(f"   报告固定显示最近 {target_count} 笔交易")

        trade_list = []
        report_source = getattr(config, 'TRADE_REPORT_SOURCE', 'db').lower()

        if report_source == 'db':
            self.logger.info("   从本地数据库 position_records 读取历史成交...")
            try:
                trade_list = self._fetch_report_trades_from_db(target_count)
                self.logger.info(f"   最终报告交易数: {len(trade_list)} (来源: db)")
                if 0 < len(trade_list) < target_count:
                    self.logger.warning(
                        f"   本地库平仓记录不足，仅找到 "
                        f"{len(trade_list)}/{target_count} 笔完整交易"
                    )
            except Exception as e:
                # 仅异常时回退旧 API 路径；空结果不回退（首部署库为空是合法状态，
                # 可用 scripts/sync_trades_from_binance.py 回补历史）
                self.logger.warning(
                    f"   本地库读取失败，回退交易所 API 路径: {e}", exc_info=True
                )
                report_source = 'api'

        if report_source != 'db':
            self.logger.info("   从交易所 API 实时获取历史成交...")
            try:
                trade_list = self._fetch_trade_history_report_trades(target_count)
                self.logger.info(f"   最终报告交易数: {len(trade_list)} (来源: api)")
                if 0 < len(trade_list) < target_count:
                    self.logger.warning(
                        f"   交易所历史不足或开仓成交缺失，仅找到 "
                        f"{len(trade_list)}/{target_count} 笔完整交易"
                    )
            except Exception as e:
                self.logger.warning(f"   从交易所获取历史成交失败: {e}", exc_info=True)

        if not trade_list:
            self.logger.info("   暂无交易记录，发送无交易心跳通知")
            try:
                account_info = self.exchange.get_account_info(self.display_asset)
                total_balance = account_info.total_wallet_balance
            except Exception as e:
                self.logger.warning(f"   获取交易所余额失败，余额显示为0: {e}")
                total_balance = 0.0
            try:
                result = self.feishu_bot.send_no_trade_notification(
                    total_balance_btc=total_balance
                )
                self.last_trade_history_report = pd.Timestamp.utcnow()
                self.logger.info(f"📊 无交易心跳通知发送结果: {result}")
            except Exception as e:
                self.logger.warning(f"发送无交易心跳通知失败: {e}", exc_info=True)
            self.logger.info("=" * 60)
            return

        # 输出报告详情到日志
        self.logger.info("-" * 50)
        self.logger.info("📋 交易历史报告详情:")
        for idx, t in enumerate(trade_list, 1):
            exit_time_str = t['exit_time'].strftime('%m-%d %H:%M') \
                if t.get('exit_time') else 'N/A'
            side_str = '多' if t.get('side') == 'long' else '空'
            entry_p = t.get('entry_price', 0)
            exit_p = t.get('exit_price', 0)
            pnl = t.get('net_pnl_btc', 0)
            fee = t.get('fee_btc', 0)
            self.logger.info(
                f"   {idx}. {exit_time_str} | {side_str} | "
                f"{entry_p:.1f}→{exit_p:.1f} | "
                f"{pnl:+.6f} {self.display_asset} | 费:{fee:.6f}"
            )
        self.logger.info("-" * 50)

        # 周收益聚合（失败不影响报告本体）
        weekly = None
        try:
            weekly = self._fetch_weekly_pnl_btc()
            if weekly:
                self.logger.info(
                    f"   周收益聚合: {len(weekly)} 周, 本周净盈亏 "
                    f"{weekly[-1]['net_pnl_btc']:+.6f} {self.display_asset}"
                )
            else:
                self.logger.info("   周收益聚合为空")
        except Exception as e:
            self.logger.warning(f"   周收益聚合失败，跳过周收益区块: {e}", exc_info=True)
            weekly = None

        # 发送报告
        self.logger.info(f"   准备发送飞书报告，交易数: {len(trade_list)}")
        self.logger.info(
            f"   飞书配置: FEISHU_ENABLED={config.FEISHU_ENABLED}, "
            f"WEBHOOK数量={len(getattr(self.feishu_bot, 'webhooks', None) or [])}"
        )

        # 从交易所API获取真实账户余额
        try:
            account_info = self.exchange.get_account_info(self.display_asset)
            total_balance_eth = account_info.total_wallet_balance
            self.logger.info(f"   交易所账户余额: {total_balance_eth:.8f} {self.display_asset}")
        except Exception as e:
            self.logger.warning(f"   获取交易所余额失败，使用本地记录: {e}")
            total_balance_eth = 1

        try:
            result = self.feishu_bot.send_trade_history_report(
                trades=trade_list,
                total_balance_btc=total_balance_eth,
                weekly=weekly
            )
            self.last_trade_history_report = pd.Timestamp.utcnow()
            self.logger.info(f"📊 交易历史报告发送结果: {result}")
            self.logger.info("=" * 60)
        except Exception as e:
            self.logger.warning(f"发送交易历史报告失败: {e}", exc_info=True)
            self.logger.info("=" * 60)

    def _calculate_maker_order_price(self, signal_close: float, side: str) -> float:
        """计算 MAKER 限价挂单价格（相对信号收盘价偏移）。

        OPEN_MAKER_PRICE_OFFSET：
          >=1    绝对点数：多头 signal_close - offset，空头 signal_close + offset
          0<x<1  比例：    多头 signal_close * (1 - x)，空头 signal_close * (1 + x)
          =0     回退使用 OPEN_MAKER_PRICE_RATIO（按比例，<=0 表示不偏移）

        价格对齐到交易所最小价格步长由交易所层统一处理。
        """
        try:
            offset = float(getattr(config, 'OPEN_MAKER_PRICE_OFFSET', 0.0) or 0.0)
        except Exception:
            offset = 0.0
        try:
            ratio = float(getattr(config, 'OPEN_MAKER_PRICE_RATIO', 0.0) or 0.0)
        except Exception:
            ratio = 0.0

        base = float(signal_close)
        if base <= 0:
            return base

        if offset >= 1:
            delta = offset
        elif offset > 0:
            delta = base * offset
        elif ratio > 0:
            delta = base * ratio
        else:
            return base

        result = base - delta if side == 'long' else base + delta
        return result if result > 0 else base

    def open_position(self, ts, price: float, row: Dict,
                      side: str, signal_name: str) -> bool:
        """
        开仓（通过Exchange接口下单）

        流程:
        1. 检查资金和风控
        2. 通过Exchange.place_order()下单到交易所
        3. 检测订单状态:
           - FILLED: 成功，创建持仓
           - EXPIRED/REJECTED: 失败，作废本地订单，继续寻找信号
           - NEW: 待成交（限价单可能需要等待）

        Args:
            ts: 开仓时间(pandas.Timestamp, str, or datetime)
            price: 开仓价格
            row: K线数据(包含指标)
            side: 'long' or 'short'
            signal_name: 信号名称

        Returns:
            bool: 是否成功开仓（订单成交）
        """
        # 📊 调试：记录开仓尝试
        ts_str = str(ts)

        # 始终使用收盘价作为限价挂单价格
        price = row.get('close', price)

        # 🔍 详细日志：记录每次开仓尝试
        self.logger.info("=" * 80)
        self.logger.info(f"🎯 [开仓尝试] 时间={ts_str} | 方向={side} | 价格={price:.2f} | 信号={signal_name}")
        self.logger.info(f"   当前持仓数: {len(self.positions)}")
        for idx, pos in enumerate(self.positions):
            self.logger.info(f"   持仓{idx+1}: {pos.side} | 入场={pos.entry_price:.2f} | 数量={pos.contracts}张")
        self.logger.info(f"   可用资金: {self.realized_pnl:.6f} {self.display_asset}")
        self.logger.info(f"   NO_LIMIT_POS: {config.NO_LIMIT_POS}")
        self.logger.info("=" * 80)

        # 转换时间戳为pandas.Timestamp
        if not isinstance(ts, pd.Timestamp):
            if isinstance(ts, str):
                ts = pd.to_datetime(ts)
            elif isinstance(ts, datetime):
                ts = pd.Timestamp(ts)
            else:
                try:
                    ts = pd.to_datetime(ts)
                except Exception as e:
                    self.logger.error(
                        f"无法转换时间戳: {ts}, 类型: {type(ts)}, 错误: {e}"
                    )
                    return False

        # 计算可用资金（扣除已锁定部分）
        leverage = max(1.0, float(getattr(config, 'LEVERAGE', 1)))
        available_capital = max(0.0, self.realized_pnl - self.locked_capital)
        # 使用缓存的账户总余额（由定时同步更新）
        total_balance = self.cached_total_balance

        # 预留账户总余额的一定比例作为安全垫（默认0.8%，可通过 config.RESERVE_RATIO 热更新），避免资金耗尽导致开仓失败
        reserve_ratio = float(getattr(config, 'RESERVE_RATIO', 0.008)) if not config.NO_LIMIT_POS else 0.0
        min_reserve = total_balance * reserve_ratio  # 按缓存的账户总余额计算预留
        tradable_capital = max(0.0, available_capital - min_reserve)
        if tradable_capital <= 0:
            self.logger.warning(
                f"❌ [{ts_str}] ❌❌❌ 开仓失败: 可交易资金不足 "
                f"(可用={available_capital:.6f} {self.display_asset}, "
                f"预留={min_reserve:.6f} {self.display_asset})，跳过开仓"
            )
            return False

        # 检查止损冷却 - 与macd_refactor.py保持一致
        # if self.stoploss_time is not None:
        #     time_since_stoploss = (ts - self.stoploss_time).total_seconds() / 60
        #     if time_since_stoploss < config.STOP_LOSS_HOLD_TIME and side == self.stoploss_side:
        #         msg = (f"❌❌❌ 开仓失败: 跳过开仓 - 距离{side}止损仅{time_since_stoploss:.1f}分钟 "
        #                f"(冷却期{config.STOP_LOSS_HOLD_TIME}分钟)")
        #         self.logger.info(msg)
        #         return False

        # 检查价格是否有效
        if not price or price <= 0:
            self.logger.error(
                f"❌❌❌ 开仓失败: [{ts_str}] 开仓价格无效: {price} (type: {type(price).__name__}), "
                f"跳过开仓 | 信号: {signal_name}"
            )
            self.logger.error(
                f"   K线数据: price={row.get('price')}, close={row.get('close')}, "
                f"open={row.get('open')}, high={row.get('high')}, low={row.get('low')}"
            )
            return False

        # 计算合约数量
        cn = config.CONTRACT_NOTIONAL
        max_contracts = int((tradable_capital * price * leverage) / cn)

        # 检查是否足够开仓
        insufficient = (
            config.TP_RATIO_PER_LEVEL > 0 and
            max_contracts * config.TP_RATIO_PER_LEVEL <= 1
        )
        if insufficient or max_contracts <= 0:
            msg = (f"❌❌❌ 开仓失败: 资金不足，无法开仓。"
                   f"可用资金={available_capital:.6f} {self.display_asset}, "
                   f"当前价格={price:.2f}, "
                   f"计算得出={max_contracts}张合约, "
                   f"要求至少={1 / config.TP_RATIO_PER_LEVEL if config.TP_RATIO_PER_LEVEL > 0 else 0:.1f}张")

            self.logger.info(msg)
            return False

        # 解析开仓模式：MAKER=限价挂单，TAKER=市价吃单
        open_mode = str(getattr(config, 'OPEN_TAKER_OR_MAKER', 'MAKER') or 'MAKER').strip().upper()
        if open_mode not in ('MAKER', 'TAKER'):
            self.logger.warning(f"OPEN_TAKER_OR_MAKER 配置非法: {open_mode}，回退为 MAKER")
            open_mode = 'MAKER'
        is_maker_open = open_mode == 'MAKER'

        # 预估手续费并锁定对应资金
        open_fee_rate = (
            float(getattr(config, 'MAKER_FEE_RATE', 0.0002))
            if is_maker_open
            else float(getattr(config, 'TAKER_FEE_RATE', 0.0006))
        )

        required_margin_btc = (max_contracts * cn) / (price * leverage)
        estimated_fee_btc = (max_contracts * cn * open_fee_rate) / price
        required_btc = required_margin_btc + estimated_fee_btc if not config.NO_LIMIT_POS else 0.0

        if not config.NO_LIMIT_POS:
            self.locked_capital += required_btc
            self.logger.info(
                f"🔒 [资金锁定] {required_btc:.6f} {self.display_asset} | "
                f"已锁定={self.locked_capital:.6f} {self.display_asset} | "
                f"可用={self.realized_pnl - self.locked_capital:.6f} {self.display_asset}"
            )

        # ============================================================
        # 🚀 新增: 通过Exchange接口下单
        # ============================================================
        exchange_side = 'BUY' if side == 'long' else 'SELL'
        open_mode_desc = '限价挂单(MAKER)' if is_maker_open else '市价吃单(TAKER)'

        self.logger.info(
            f"📡 [下单到交易所] {exchange_side} | "
            f"{open_mode_desc} | 价格={price:.2f} | 数量={max_contracts}张"
        )

        try:
            # 生成 trace_id（用于关联 sim_log 和 orders）
            trace_id = str(uuid.uuid4())
            filled_contracts = max_contracts

            # 按配置选择 MAKER/LIMIT 或 TAKER/MARKET 开仓
            order_type = 'LIMIT' if is_maker_open else 'MARKET'
            order_params = {
                'symbol': config.SYMBOL,
                'side': exchange_side,
                'order_type': order_type,
                'quantity': float(max_contracts),
                'current_time': ts,
                'business_order_type': 'OPEN',  # 业务类型：开仓
                'trace_id': trace_id,  # 传递 trace_id
                'kline_close_time': str(row.get('close_time', '')),  # K线收盘时间
            }
            if is_maker_open:
                maker_price = self._calculate_maker_order_price(price, side)
                if maker_price != float(price):
                    self.logger.info(
                        f"💱 [MAKER偏移] 挂单价={maker_price:.2f} | 信号收盘价={price:.2f} | "
                        f"偏移={getattr(config, 'OPEN_MAKER_PRICE_OFFSET', 0.0)}"
                    )
                order_params['price'] = float(maker_price)
                order_params['timeInForce'] = 'GTC'

            order = self.exchange.place_order(**order_params)

            avg_price_display = (
                order.avg_price if order.avg_price and order.avg_price > 0
                else (order.price if order.price and order.price > 0 else price)
            )
            self.logger.info(
                f"📋 [订单响应] ID={order.order_id} | "
                f"状态={order.status.value} | "
                f"成交价={avg_price_display:.2f}"
            )

            # 仅 MAKER 模式发送挂单通知（TAKER 市价单会直接走成交通知）
            if is_maker_open:
                try:
                    self.feishu_bot.send_open_order_placed_notification(
                        symbol=config.SYMBOL,
                        side=side,
                        price=price,
                        contracts=max_contracts,
                        signal_name=signal_name,
                        order_id=str(order.order_id),
                        ts=ts.to_pydatetime() if hasattr(ts, 'to_pydatetime') else ts
                    )
                except Exception as e:
                    self.logger.warning(f"飞书开仓挂单通知发送失败: {e}")

            # 检测订单状态
            if order.status.value == 'FILLED':
                # ✅ 订单成交成功
                self.logger.info(f"✅ [订单成交] 订单 {order.order_id} 已完全成交")
                self.order_success_count += 1
                actual_price = (
                    order.avg_price if order.avg_price is not None and order.avg_price > 0
                    else order.price if hasattr(order, 'price') else price
                )  # 使用成交价，回退到下单价

            elif order.status.value in ['EXPIRED', 'REJECTED']:
                # ❌ 订单失败
                self.logger.warning(
                    f"❌ [订单失败] 订单 {order.order_id} {order.status.value}，"
                    f"作废本地订单，继续寻找信号"
                )
                self.order_failed_count += 1
                if not config.NO_LIMIT_POS:
                    self.locked_capital = max(0.0, self.locked_capital - required_btc)
                return False  # 不创建持仓

            elif order.status.value in ['NEW', 'PARTIALLY_FILLED']:
                # MAKER 开仓按配置分钟数等待成交；等待期间主交易循环不会进入下一次开仓信号判定
                if is_maker_open:
                    poll_timeout = int(max(1, getattr(config, 'OPEN_MAKER_DURATION_MINUTES', 5)) * 60)
                else:
                    poll_timeout = int(getattr(config, 'OPEN_MARKET_TIMEOUT_SECONDS', 10))
                poll_interval = 0.5
                mode_cn = "限价挂单" if is_maker_open else "市价单"
                self.logger.info(
                    f"⏳ [订单待成交] {mode_cn} {order.order_id} 状态为{order.status.value}，"
                    f"开始轮询等待成交..."
                )
                start_time = time.time()
                final_status = None
                final_order = order

                while time.time() - start_time < poll_timeout:
                    try:
                        queried_order = self.exchange.get_order(config.SYMBOL, order.order_id)
                        if queried_order:
                            final_order = queried_order
                            self.logger.debug(
                                f"📊 [轮询订单] ID={order.order_id} | "
                                f"状态={queried_order.status.value} | "
                                f"avg_price={queried_order.avg_price:.2f} | "
                                f"filled_qty={queried_order.filled_quantity}"
                            )
                            if queried_order.status.value == 'FILLED':
                                final_status = 'FILLED'
                                break
                            elif queried_order.status.value in ['EXPIRED', 'REJECTED', 'CANCELED']:
                                final_status = queried_order.status.value
                                break
                    except Exception as poll_err:
                        self.logger.warning(f"轮询订单状态异常: {poll_err}")
                    time.sleep(poll_interval)

                # 超时后的兜底处理
                if final_status is None:
                    if True:
                        self.logger.warning(
                            f"⌛ [挂单超时] 订单 {order.order_id} 超过 {poll_timeout} 秒未完全成交，准备撤单"
                        )
                        try:
                            self.exchange.cancel_order(config.SYMBOL, order.order_id)
                        except Exception as cancel_err:
                            self.logger.warning(f"撤单异常: {cancel_err}")

                        # 撤单后再查询一次最终状态
                        try:
                            queried_order = self.exchange.get_order(config.SYMBOL, order.order_id)
                            if queried_order:
                                final_order = queried_order
                                final_status = queried_order.status.value
                        except Exception as query_err:
                            self.logger.warning(f"撤单后查询订单异常: {query_err}")

                if final_order and final_order.status.value == 'FILLED':
                    # ✅ 订单最终成交
                    self.logger.info(f"✅ [订单成交] 订单 {order.order_id} 轮询确认已成交")
                    self.order_success_count += 1
                    order = final_order
                    filled_contracts = int(float(final_order.filled_quantity or max_contracts))
                    actual_price = (
                        final_order.avg_price if final_order.avg_price > 0
                        else price
                    )
                elif final_order and float(final_order.filled_quantity or 0) > 0:
                    # ✅ 部分成交后撤单，按实际成交数量入场
                    filled_contracts = int(float(final_order.filled_quantity))
                    if filled_contracts <= 0:
                        self.order_failed_count += 1
                        if not config.NO_LIMIT_POS:
                            self.locked_capital = max(0.0, self.locked_capital - required_btc)
                        return False
                    self.logger.info(
                        f"✅ [部分成交] 订单 {order.order_id} 部分成交后已撤单 | 成交={filled_contracts}/{max_contracts}"
                    )
                    self.order_success_count += 1
                    order = final_order
                    actual_price = (
                        final_order.avg_price if final_order.avg_price > 0 else price
                    )
                else:
                    # ❌ 订单未能在规定时间内成交
                    self.logger.warning(
                        f"❌ [订单失败] 订单 {order.order_id} 在{poll_timeout}秒内未成交，"
                        f"最终状态={final_status or 'UNKNOWN'}，放弃本次开仓"
                    )
                    try:
                        self.feishu_bot.send_open_order_canceled_notification(
                            symbol=config.SYMBOL,
                            side=side,
                            price=price,
                            contracts=max_contracts,
                            signal_name=signal_name,
                            order_id=str(order.order_id),
                            reason=f"{poll_timeout}秒未成交，已撤单",
                            ts=ts.to_pydatetime() if hasattr(ts, 'to_pydatetime') else ts
                        )
                    except Exception as notify_err:
                        self.logger.warning(f"飞书开仓撤单通知发送失败: {notify_err}")
                    self.order_failed_count += 1
                    if not config.NO_LIMIT_POS:
                        self.locked_capital = max(0.0, self.locked_capital - required_btc)
                    return False

            else:
                # 未知状态
                self.logger.error(
                    f"❓ [未知状态] 订单 {order.order_id} 状态: {order.status.value}"
                )
                self.order_failed_count += 1
                if not config.NO_LIMIT_POS:
                    self.locked_capital = max(0.0, self.locked_capital - required_btc)
                return False

        except Exception as e:
            self.logger.error(f"❌ [下单异常] {e}", exc_info=True)
            self.order_failed_count += 1
            if not config.NO_LIMIT_POS:
                self.locked_capital = max(0.0, self.locked_capital - required_btc)
            return False

        # ============================================================
        # 订单成交成功，创建持仓
        # ============================================================

        qty_per_contract = cn / actual_price
        open_notional_usd = cn * filled_contracts

        # 若交易所返回真实手续费（币种在 order.commission_asset 中），优先使用
        commission_asset = getattr(order, 'commission_asset', '') or ''
        real_fee = getattr(order, 'commission', 0.0) or 0.0
        if real_fee > 0 and commission_asset.upper() in (self.display_asset, ''):
            open_fee_btc = real_fee
        else:
            open_fee_btc = (open_notional_usd * open_fee_rate) / actual_price

        # 解锁占用资金并扣除实际成本
        if not config.NO_LIMIT_POS:
            self.locked_capital = max(0.0, self.locked_capital - required_btc)
            # 占用保证金按杠杆缩放
            self.realized_pnl -= (filled_contracts * cn / (actual_price * leverage)) + open_fee_btc
        else:
            self.realized_pnl = 0

        # 创建持仓（使用实际成交价格）
        pos = Position(
            id=str(uuid.uuid4()),
            side=side,
            entry_price=actual_price,  # 使用实际成交价
            entry_time=ts,
            contracts=filled_contracts,
            entry_contracts=filled_contracts,
            contract_size_btc=qty_per_contract,
            tp_hit=[],
            tp_activated=False,
            tp_hit_value=0.0,
            trace_id=trace_id,  # 使用与订单相同的 trace_id
            # 止盈止损基准价 = 信号收盘价（上方已将 price 固定为 row['close']，
            # MAKER 即挂单价；不区分 MAKER/TAKER，统一按信号收盘价）
            benchmark_price=price,
            entry_hist4=row.get('macd4h'),
            entry_dif4=row.get('dif4h'),
            entry_hist1h=row.get('macd1h'),
            entry_hist15=row.get('macd15m'),
        )

        self.positions.append(pos)
        self.triggers_count += 1

        try:
            self._place_initial_stop_loss_order(pos, ts)
        except Exception as e:
            self.logger.error(f"挂开仓保护止损单失败: {e}", exc_info=True)

        # 记录开仓到数据库 (TradeRecorder)
        try:
            # 获取成交记录，使用成交ID作为 trade_id
            trade_id = str(order.order_id)  # 默认使用订单ID
            try:
                trades = self.exchange.get_user_trades(config.SYMBOL, order_id=int(order.order_id))
                if trades and len(trades) > 0:
                    # 使用第一条成交记录的ID作为 trade_id
                    trade_id = str(trades[0].get('id', order.order_id))
                    self.logger.info(f"获取到成交记录: trade_id={trade_id}, 成交数量={len(trades)}")
            except Exception as e:
                self.logger.warning(f"获取成交记录失败，使用订单ID作为trade_id: {e}")

            position_record = PositionRecord(
                position_id=pos.id,
                trace_id=trace_id,
                symbol=config.SYMBOL,
                side=side,
                entry_price=actual_price,
                entry_contracts=filled_contracts,
                open_time=ts.isoformat() if hasattr(ts, 'isoformat') else str(ts),
                status='OPEN',
                entry_order_id=str(order.order_id)
            )
            self.trade_recorder.record_position_open(position_record)

            # 同时记录交易记录（使用成交ID）
            trade_record = TradeRecord(
                trace_id=trace_id,
                trade_id=trade_id,
                symbol=config.SYMBOL,
                side=side,
                action='OPEN',
                entry_price=actual_price,
                exit_price=None,
                contracts=filled_contracts,
                position_id=pos.id,
                order_id=str(order.order_id),
                fee_rate=open_fee_rate,
                fee_usd=open_fee_btc * actual_price,
                source='trade_engine',
                trade_time=ts.isoformat() if hasattr(ts, 'isoformat') else str(ts),
                notes=f"开仓信号: {signal_name}"
            )
            self.trade_recorder.record_trade(trade_record)
        except Exception as e:
            self.logger.warning(f"记录开仓到数据库失败: {e}")

        # 飞书开仓通知
        try:
            # 计算一级止盈和止损价格（基准与引擎触发价一致: 信号收盘价/币安持仓均价）
            base_price = self._get_tp_sl_base_price(pos)
            tp_levels = list(config.TP_LEVELS) if config.TP_LEVELS else []
            if side == 'long':
                tp1_price = base_price * tp_levels[0] if tp_levels else None
                sl_price = base_price * (1 - config.STOP_LOSS_POINTS)
            else:
                tp1_price = base_price * (2 - tp_levels[0]) if tp_levels else None
                sl_price = base_price * (1 + config.STOP_LOSS_POINTS)
            
            self.feishu_bot.send_open_order_filled_notification(
                symbol=config.SYMBOL,
                side=side,
                price=actual_price,
                contracts=filled_contracts,
                signal_name=signal_name,
                ts=ts.to_pydatetime() if hasattr(ts, 'to_pydatetime') else ts,
                tp1_price=tp1_price,
                sl_price=sl_price
            )
        except Exception as e:
            self.logger.warning(f"飞书开仓通知发送失败: {e}")

        # 记录日志
        self.record_log(
            ts,
            f"开仓{'多头' if side == 'long' else '空头'}",
            side,
            actual_price,
            filled_contracts,
            -1 * open_fee_btc,
            f"开仓成功({signal_name}) "
            f"HIST15={row.get('macd15m', 0):.2f} "
            f"HIST1H={row.get('macd1h', 0):.2f} "
            f"HIST4={row.get('macd4h', 0):.2f}",
            open_fee_rate,
            open_fee_btc * actual_price
        )

        self.logger.info(
            f"✓ 开仓成功 | {side.upper()} | "
            f"价格={actual_price:.2f} | "
            f"数量={filled_contracts}张 | "
            f"手续费={open_fee_btc:.6f} {self.display_asset} (资产={commission_asset or f'{self.display_asset}/估算'}) | "
            f"剩余资金={self.realized_pnl:.6f} {self.display_asset} | "
            f"订单ID={order.order_id}"
        )

        if self._uses_remote_take_profit():
            self._ensure_single_take_profit_order(pos, ts)

        return True

    def close_position(self, pos: Position, close_time, close_price: float,
                       reason: str, net_btc: Optional[float] = None,
                       pnl_already_applied: bool = False,
                       close_order_id: Optional[str] = None):
        """
        平仓

        所有交易相关数据优先使用交易所真实成交记录，仅在无法获取时回退到本地计算。

        Args:
            pos: 持仓对象
            close_time: 平仓时间(pandas.Timestamp, str, or datetime)
            close_price: 平仓价格
            reason: 平仓原因
            net_btc: 净盈亏(BTC)，仅在无close_order_id时作为回退使用
            pnl_already_applied: 盈亏是否已经在上游处理
            close_order_id: 平仓订单ID，用于获取真实成交明细
        """
        # 转换时间戳为pandas.Timestamp
        if not isinstance(close_time, pd.Timestamp):
            if isinstance(close_time, str):
                close_time = pd.to_datetime(close_time)
            elif isinstance(close_time, datetime):
                close_time = pd.Timestamp(close_time)
            else:
                try:
                    close_time = pd.to_datetime(close_time)
                except Exception as e:
                    self.logger.error(
                        f"无法转换时间戳: {close_time}, "
                        f"类型: {type(close_time)}, 错误: {e}"
                    )
                    return

        if pos not in self.positions:
            self.logger.warning(f"持仓{pos.id}不存在，无法平仓")
            return

        # 检查价格是否有效
        if not close_price or close_price <= 0:
            self.logger.error(
                f"❌ [{close_time}] 平仓价格无效: {close_price} (type: {type(close_price).__name__})"
            )
            self.logger.error(
                f"   持仓信息: {pos.side} | 入场价={pos.entry_price:.2f} | "
                f"数量={pos.contracts}张 | 入场时间={pos.entry_time}"
            )
            self.logger.error(
                f"   平仓原因: {reason}"
            )
            self.logger.error(
                f"   K线索引: {id(pos)} | 持仓ID: {pos.id}"
            )
            return

        # 📊 输出平仓前信息
        self.logger.info("=" * 80)
        self.logger.info(f"📊 准备平仓 | 持仓ID: {pos.id}")
        self.logger.info(f"平仓时间: {close_time}")
        self.logger.info(f"平仓价格: {close_price:.2f}")
        self.logger.info(f"平仓原因: {reason}")
        self.logger.info(f"持仓方向: {pos.side}")
        self.logger.info(f"入场价格: {pos.entry_price:.2f}")
        self.logger.info(f"持仓数量: {pos.contracts}张")
        self.logger.info(f"入场时间: {pos.entry_time}")
        self.logger.info(f"已触发止盈级别: {pos.tp_hit}")
        self.logger.info("=" * 80)

        cn = config.CONTRACT_NOTIONAL
        notional_usd = cn * pos.contracts
        qty_btc = pos.contracts * pos.contract_size_btc

        # 获取真实成交明细（优先使用交易所数据）
        trade_details = {}
        trade_id = None
        real_fee_btc = None
        real_pnl_btc = None
        if close_order_id:
            try:
                trade_details = self._get_order_trade_details(int(close_order_id))
                trade_id = trade_details.get('trade_id')
                real_fee_btc = trade_details.get('real_fee_btc')
                real_pnl_btc = trade_details.get('real_pnl_btc')
                if trade_id:
                    self.logger.info(f"获取到平仓成交记录: trade_id={trade_id}")
            except Exception as e:
                self.logger.warning(f"获取平仓成交记录失败: {e}")

        # 优先使用交易所真实成交数据，否则回退到本地计算
        if real_pnl_btc is not None and real_fee_btc is not None:
            fee_btc = real_fee_btc
            gross_btc = real_pnl_btc + real_fee_btc
            net_btc = real_pnl_btc
            gross_usd = gross_btc * close_price if close_price else 0.0
            net_usd = net_btc * close_price if close_price else 0.0
            close_fee_rate = (fee_btc * close_price / notional_usd) if notional_usd and close_price else config.TAKER_FEE_RATE
            self.logger.info(
                f"📊 使用交易所真实成交数据 | "
                f"手续费={fee_btc:.8f} {self.display_asset} | "
                f"净盈亏={net_btc:.8f} {self.display_asset} | "
                f"毛盈亏={gross_btc:.8f} {self.display_asset}"
            )
        else:
            # 回退到本地估算（币本位反向合约，固定面值 cn USD/张）
            # 毛盈亏(BTC) = 张数 * cn * (1/entry - 1/close)，做空取反；
            # 注意 qty_btc * (close-entry)/close 本身就是 BTC 盈亏，不能对 BTC 值再除一次 close_price
            if close_price and pos.entry_price:
                gross_btc = (
                    qty_btc * (close_price - pos.entry_price) / close_price
                    if pos.side == 'long'
                    else qty_btc * (pos.entry_price - close_price) / close_price
                )
            else:
                gross_btc = 0.0
            gross_usd = gross_btc * close_price if close_price else 0.0

            close_fee_rate = config.TAKER_FEE_RATE
            fee_btc = (
                (notional_usd * close_fee_rate) / close_price
                if close_price else 0.0
            )
            net_btc = gross_btc - fee_btc
            net_usd = net_btc * close_price if close_price else net_btc
            self.logger.warning(
                f"⚠️ 使用本地估算平仓盈亏（未取到交易所成交明细）: "
                f"毛盈亏={gross_btc:.6f} {self.display_asset} | 手续费={fee_btc:.6f} | "
                f"净盈亏={net_btc:.6f} {self.display_asset} (${net_usd:.2f})"
            )

        # 更新已实现盈亏（如果尚未在上游处理）
        if net_btc is not None and not pnl_already_applied:
            self.realized_pnl += net_btc

        # 释放锁定资金（使用入场价计算，与开仓时保持一致）
        if not config.NO_LIMIT_POS:
            cn = config.CONTRACT_NOTIONAL
            entry_price = pos.entry_price
            leverage = max(1.0, float(getattr(config, 'LEVERAGE', 1)))
            open_fee_rate = 0

            required_margin_btc = (pos.contracts * cn) / (entry_price * leverage) if entry_price > 0 else 0
            estimated_fee_btc = (pos.contracts * cn * open_fee_rate) / entry_price if entry_price > 0 else 0
            locked_btc = required_margin_btc + estimated_fee_btc

            self.locked_capital = max(0.0, self.locked_capital - locked_btc)
            self.logger.info(
                f"🔓 [资金释放] {locked_btc:.6f} {self.display_asset} | "
                f"已锁定={self.locked_capital:.6f} {self.display_asset} | "
                f"可用={self.realized_pnl - self.locked_capital:.6f} {self.display_asset}"
            )

        # 记录交易
        trade = Trade(
            entry_time=pos.entry_time,
            exit_time=close_time,
            side=pos.side,
            entry_price=pos.entry_price,
            exit_price=close_price,
            qty=pos.contracts,
            gross_pnl=gross_usd,
            net_pnl=net_usd,
            reason=reason,
            trace_id=pos.trace_id
        )
        self.trades.append(trade)

        # 记录平仓到数据库 (TradeRecorder)
        try:
            close_time_str = close_time.isoformat() if hasattr(close_time, 'isoformat') else str(close_time)
            self.trade_recorder.record_position_close(
                position_id=pos.id,
                exit_price=close_price,
                exit_contracts=pos.contracts,
                close_time=close_time_str,
                exit_reason=reason,
                total_fee=fee_btc * close_price if close_price else 0,
                gross_pnl=gross_usd,
                net_pnl=net_usd
            )

            # 记录平仓交易（trade_id 已在上方获取真实成交明细时取得）
            # 将 reason 映射到数据库 CHECK 约束允许的 action 值
            _reason_to_action = {
                'take_profit_final': 'TP',
                'stop_loss': 'SL',
                # 收盘价止损（第二道独立止损）：trade_records.action 的 CHECK
                # 约束没有 SL_CLOSE，这里复用 'SL'，通过 notes/exit_reason 区分
                'stop_loss_close': 'SL',
                'timeout_close': 'EOD_CLOSE',
                'drawdown_close': 'CLOSE_RETREAT',
                'decay_close': 'CLOSE_DECAY',
                'manual_close': 'MANUAL_CLOSE',
            }
            _action = _reason_to_action.get(reason, 'CLOSE')
            trade_record = TradeRecord(
                trace_id=pos.trace_id,
                trade_id=trade_id,  # 使用真实成交ID
                symbol=config.SYMBOL,
                side=pos.side,
                action=_action,
                entry_price=pos.entry_price,
                exit_price=close_price,
                contracts=pos.contracts,
                position_id=pos.id,
                order_id=close_order_id,
                fee_rate=close_fee_rate,
                fee_usd=fee_btc * close_price if close_price else 0,
                gross_pnl=gross_usd,
                net_pnl=net_usd,
                source='trade_engine',
                trade_time=close_time_str,
                notes=f"平仓原因: {reason}"
            )
            self.trade_recorder.record_trade(trade_record)
        except Exception as e:
            self.logger.warning(f"记录平仓到数据库失败: {e}")

        # 注意: 不在这里记录日志,与macd_refactor.py保持一致
        # 日志记录已经在各个业务逻辑中完成(止盈、止损、回撤、超时)
        # 避免重复记录

        self.logger.info(
            f"✓ 平仓成功 | {pos.side.upper()} | "
            f"入场={pos.entry_price:.2f} | "
            f"出场={close_price:.2f} | "
            f"数量={pos.contracts}张 | "
            f"盈亏={net_btc:.6f} {self.display_asset} (${net_usd:.2f}) | "
            f"原因={reason} | "
            f"当前资金={self.realized_pnl:.6f} {self.display_asset}"
        )

        # 平仓后查询交易所账户余额并更新缓存（在发送飞书通知之前）
        try:
            account_info = self.exchange.get_account_info(self.display_asset)
            if account_info and hasattr(account_info, 'total_wallet_balance'):
                self.cached_total_balance = account_info.total_wallet_balance
                # 同步更新 realized_pnl 为交易所实际余额
                self.realized_pnl = account_info.total_wallet_balance
                self.logger.info(
                    f"📊 平仓后账户余额更新: {self.cached_total_balance:.8f} {self.display_asset}"
                )
        except Exception as e:
            self.logger.warning(f"⚠️ 平仓后查询账户余额失败: {e}")

        # 发送飞书平仓通知（所有值已基于真实成交数据或本地计算）
        try:
            self.feishu_bot.send_close_position_notification(
                symbol=config.SYMBOL,
                side=pos.side,
                entry_price=pos.entry_price,
                close_price=close_price,
                contracts=pos.contracts,
                entry_time=pos.entry_time,
                close_time=close_time,
                gross_btc=gross_btc,
                fee_btc=fee_btc,
                net_btc=net_btc,
                reason=reason,
                tp_hit=pos.tp_hit if hasattr(pos, 'tp_hit') else [],
                total_balance_btc=self.cached_total_balance
            )
        except Exception as e:
            self.logger.warning(f"发送飞书平仓通知失败: {e}")

        # 移除持仓
        self.positions.remove(pos)








    def apply_take_profit(
        self, pos: Position, ts: pd.Timestamp, price: float, row: Dict
    ) -> bool:
        """
        K线止盈检测（兼容旧逻辑，用于回测模式）

        新策略:
        1. 使用K线最高/最低价检测是否达到止盈级别
        2. 如果达到的不是最后一级别，不进行止盈操作，只记录标准，标定止盈回撤价格
        3. 如果达到最后一级别止盈标准，直接挂市价单平仓

        Args:
            pos: 持仓对象
            ts: 当前时间
            price: 当前价格（收盘价）
            row: K线数据

        Returns:
            bool: 是否全部平仓
        """
        if self._uses_remote_take_profit():
            return False
        if pos.tp_order_id:
            # 热更新离开单级模式时，先撤掉现有止盈单。
            if not self.exchange.cancel_order(config.SYMBOL, pos.tp_order_id):
                return False
            pos.tp_order_id = None

        ref_high = row.get('high', price)
        ref_low = row.get('low', price)
        close_price = row.get('close', price)
        tp_levels = list(config.TP_LEVELS)

        if not tp_levels:
            return False

        # 止盈基准价: 默认用信号收盘价(benchmark_price)，开关关闭时回退实际成交价
        ref_price = self._get_tp_sl_base_price(pos)
        cn = config.CONTRACT_NOTIONAL
        max_level_idx = len(tp_levels) - 1  # 最后一级别的索引
        
        # 📊 止盈计算日志
        # 计算各级止盈价格和预期盈利
        tp_info_list = []
        for idx, lvl in enumerate(tp_levels):
            tp_target = self._take_profit_target(pos, lvl)
            if pos.side == 'long':
                tp_pnl = (tp_target - ref_price) * pos.contracts * cn / tp_target
            else:
                tp_pnl = (ref_price - tp_target) * pos.contracts * cn / tp_target
            hit_mark = "✓" if lvl in pos.tp_hit else ""
            tp_info_list.append(f"L{idx+1}=${tp_target:.2f}(+{tp_pnl:.6f}{self.display_asset}){hit_mark}")
        
        self.logger.debug(
            f"📊 [止盈检测] 持仓ID={pos.id} | 方向={pos.side} | "
            f"入场价={ref_price:.2f} | 合约={pos.contracts}张"
        )
        self.logger.debug(
            f"   K线价格: 最高={ref_high:.2f} | 最低={ref_low:.2f} | "
            f"收盘={close_price:.2f}"
        )
        self.logger.debug(f"   止盈级别: {' | '.join(tp_info_list)}")

        # 遍历各级别，检查是否触发
        for idx, lvl in enumerate(tp_levels):
            # 跳过已触发的级别
            if lvl in pos.tp_hit:
                continue

            target_price = self._take_profit_target(pos, lvl)

            # 检查是否触发止盈（使用最高/最低价判断）
            triggered = False
            if pos.side == 'long':
                if ref_high is not None and ref_high >= target_price:
                    triggered = True
                    self.logger.info(
                        f"🎯 [止盈触发] 多头Lv{idx+1} | "
                        f"最高价{ref_high:.2f} >= 目标价{target_price:.2f}"
                    )
            else:
                if ref_low is not None and ref_low <= target_price:
                    triggered = True
                    self.logger.info(
                        f"🎯 [止盈触发] 空头Lv{idx+1} | "
                        f"最低价{ref_low:.2f} <= 目标价{target_price:.2f}"
                    )

            if not triggered:
                continue

            # ============================================================
            # 止盈触发！
            # ============================================================
            is_last_level = (idx == max_level_idx)

            # 标记此级别已触发
            pos.tp_hit.append(lvl)
            pos.tp_activated = True
            pos.tp_hit_value = target_price
            pos.tp_level_reached = idx + 1  # 1-based级别

            self.logger.info("=" * 80)
            self.logger.info(f"📈 [止盈触发] 持仓ID: {pos.id}")
            self.logger.info(f"级别: {idx + 1}/{len(tp_levels)} (最后级别: {'是' if is_last_level else '否'})")
            self.logger.info(f"目标价: {target_price:.2f}")
            self.logger.info("=" * 80)

            # 飞书止盈触发通知
            try:
                # 计算未实现盈亏
                cn = config.CONTRACT_NOTIONAL
                if pos.side == 'long':
                    unrealized_usd = (close_price - pos.entry_price) * (pos.contracts * pos.contract_size_btc / close_price)
                else:
                    unrealized_usd = (pos.entry_price - close_price) * (pos.contracts * pos.contract_size_btc / close_price)

                self.feishu_bot.send_tp_hit_notification(
                    symbol=config.SYMBOL,
                    side=pos.side,
                    entry_price=pos.entry_price,
                    current_price=close_price,
                    tp_level=idx + 1,
                    tp_price=target_price,
                    contracts=pos.contracts,
                    unrealized_pnl=unrealized_usd
                )
            except Exception as e:
                self.logger.warning(f"飞书止盈触发通知发送失败: {e}")

            if is_last_level:
                # ============================================================
                # 最后一级别：直接市价平仓
                # ============================================================
                self.logger.info(f"🎯 [最后级别止盈] 直接市价全平")

                # 注意: 不在此处取消挂单, 保留保护止损单作为兜底
                # 取消操作延后到 _market_close_for_tp 成交成功后执行

                # 市价平仓
                return self._market_close_for_tp(pos, ts, close_price)

            else:
                # ============================================================
                # 非最后级别：只记录，标定回撤价格，不平仓
                # ============================================================
                # 计算回撤价格
                if config.DRAWDOWN_POINTS <= 0:
                    self.logger.warning("⚠️ DRAWDOWN_POINTS <= 0，无法计算回撤价格")
                    continue

                dd = (
                    config.DRAWDOWN_POINTS if config.DRAWDOWN_POINTS > 1
                    else round(target_price * config.DRAWDOWN_POINTS, 1)
                )

                if pos.side == 'long':
                    # 多头：回撤价 = 止盈价 - 回撤点
                    drawdown_price = round(target_price - dd, 1)
                else:
                    # 空头：回撤价 = 止盈价 + 回撤点
                    drawdown_price = round(target_price + dd, 1)

                pos.tp_confirmed_price = target_price
                pos.tp_drawdown_price = drawdown_price
                pos.tp_highest_price = (
                    ref_high if pos.side == 'long' else ref_low
                )

                self.logger.info(f"📝 [止盈级别记录] 不平仓")
                self.logger.info(f"   止盈价: {target_price:.2f}")
                self.logger.info(f"   回撤点: {dd:.2f}")
                self.logger.info(f"   回撤触发价: {drawdown_price:.2f}")

                # 记录日志（不平仓）
                self.record_log(
                    ts,
                    'TP_LEVEL_HIT',
                    pos.side,
                    close_price,
                    pos.contracts,
                    0,  # 不平仓，盈亏为0
                    f"止盈级别{idx + 1}触发 回撤价={drawdown_price:.2f}"
                )

                # 只处理第一个触发的级别
                break

        return False

    def _market_close_for_tp(self, pos: Position, ts: pd.Timestamp, price: float) -> bool:
        """
        止盈市价平仓

        Args:
            pos: 持仓对象
            ts: 时间戳
            price: 参考价格

        Returns:
            bool: 是否成功平仓
        """
        close_side = 'SELL' if pos.side == 'long' else 'BUY'
        cn = config.CONTRACT_NOTIONAL

        self.logger.info(
            f"🚨 [止盈市价平仓] {close_side} @ 市价 | 数量={pos.contracts}张"
        )

        # 查询实际持仓余额，如果没有持仓则不下单
        try:
            position_info = self.exchange.get_position(config.SYMBOL)
            if position_info is None:
                self.logger.warning(f"⚠️ [止盈市价平仓] 查询持仓为空，跳过平仓订单")
                return False
            position_amt = abs(position_info.get('position_amount', 0))
            if position_amt <= 0:
                self.logger.warning(f"⚠️ [止盈市价平仓] 持仓余额为0，跳过平仓订单")
                return False
        except Exception as e:
            self.logger.error(f"❌ [止盈市价平仓] 查询持仓失败: {e}")
            # 查询失败时仍然允许下单，保持原有行为

        try:
            order = self.exchange.place_order(
                symbol=config.SYMBOL,
                side=close_side,
                order_type='MARKET',
                quantity=float(pos.contracts),
                price=None,
                business_order_type='TP',
                trace_id=pos.trace_id,
                kline_close_time=str(ts),
                reduceOnly=True  # 🔑 关键：确保是平仓操作，不会开反向仓
            )

            # 如果市价单返回NEW状态，轮询等待成交
            if order.status.value == 'NEW':
                self.logger.info(f"⏳ [止盈平仓订单待成交] 订单 {order.order_id} 轮询等待...")
                poll_timeout = 10
                poll_interval = 0.5
                start_time = time.time()
                
                while time.time() - start_time < poll_timeout:
                    try:
                        queried_order = self.exchange.get_order(config.SYMBOL, order.order_id)
                        if queried_order and queried_order.status.value == 'FILLED':
                            order = queried_order
                            break
                        elif queried_order and queried_order.status.value in ['EXPIRED', 'REJECTED', 'CANCELED']:
                            order = queried_order
                            break
                    except Exception as poll_err:
                        self.logger.warning(f"轮询止盈平仓订单状态异常: {poll_err}")
                    time.sleep(poll_interval)

            if order.status.value == 'FILLED':
                # 轮询查询真实成交价格
                actual_price = self._poll_close_order_price(
                    order.order_id,
                    fallback_price=order.avg_price if order.avg_price > 0 else price
                )
                self.logger.info(f"✅ 止盈市价单成交 @ {actual_price:.2f}")

                # 平仓成交后再取消所有相关挂单(保护止损/止盈),
                # 避免平仓失败时仓位裸露
                try:
                    self._cancel_all_related_orders(pos)
                except Exception as cancel_err:
                    self.logger.warning(f"⚠️ 平仓后取消挂单失败(不影响平仓结果): {cancel_err}")

                # 计算盈亏
                notional_usd = cn * pos.contracts
                if pos.side == 'long':
                    gross_pnl_btc = notional_usd * (1 / pos.entry_price - 1 / actual_price)
                else:
                    gross_pnl_btc = notional_usd * (1 / actual_price - 1 / pos.entry_price)

                fee_rate = config.TAKER_FEE_RATE
                fee_btc = (notional_usd * fee_rate) / actual_price
                net_btc = gross_pnl_btc - fee_btc

                # 更新已实现盈亏
                self.realized_pnl += net_btc

                # 记录日志
                self.record_log(
                    ts,
                    'TAKE_PROFIT_FINAL',
                    pos.side,
                    actual_price,
                    pos.contracts,
                    gross_pnl_btc,
                    f"最后级别止盈全平 级别={pos.tp_level_reached}",
                    fee_rate,
                    fee_btc * actual_price
                )

                # 关闭持仓（close_position 内部通过 close_order_id 获取真实成交数据）
                self.close_position(pos, ts, actual_price, 'take_profit_final', net_btc, pnl_already_applied=True,
                                   close_order_id=str(order.order_id))
                return True
            else:
                self.logger.error(f"❌ 止盈市价单失败: {order.status.value}")
                return False

        except Exception as e:
            self.logger.error(f"❌ [止盈市价平仓异常] {e}", exc_info=True)
            return False



    def _poll_close_order_price(self, order_id: str, fallback_price: float) -> float:
        """
        轮询查询平仓单成交价格

        市价单下单后，轮询查询订单状态获取真实的成交价格，
        避免使用下单接口返回的预估价格。

        Args:
            order_id: 订单ID
            fallback_price: 回退价格（查询失败时使用）

        Returns:
            float: 成交价格，查询失败时返回 fallback_price
        """
        timeout = 60  # 60秒超时
        poll_interval = 0.5  # 每次轮询间隔秒数
        start_time = time.time()

        while True:
            elapsed = time.time() - start_time

            # 检查超时
            if elapsed >= timeout:
                self.logger.error(f"❌ [查询订单] 轮询超时({timeout}秒)，订单未成交")
                # 发送飞书告警（归类为异常告警，低频推送模式下也会发送）
                try:
                    self.feishu_bot.send_message(
                        f"⚠️ 平仓订单查询超时\n"
                        f"订单ID: {order_id}\n"
                        f"超时时间: {timeout}秒\n"
                        f"使用fallback价格: ${fallback_price:.2f}",
                        category='alert'
                    )
                except Exception as e:
                    self.logger.warning(f"飞书告警发送失败: {e}")
                return fallback_price

            try:
                queried_order = self.exchange.get_order(config.SYMBOL, order_id)
                if queried_order is None:
                    self.logger.warning(f"⚠️ [查询订单] 返回None，已轮询{elapsed:.1f}秒")
                    time.sleep(poll_interval)
                    continue

                self.logger.debug(
                    f"📊 [查询订单] ID={order_id} | "
                    f"状态={queried_order.status.value} | "
                    f"avg_price={queried_order.avg_price:.2f} | "
                    f"filled_qty={queried_order.filled_quantity} | "
                    f"已轮询{elapsed:.1f}秒"
                )

                # 订单已完全成交
                if queried_order.status.value == 'FILLED':
                    if queried_order.avg_price > 0:
                        self.logger.info(
                            f"✅ [查询订单] 获取真实成交价: {queried_order.avg_price:.2f} | 耗时{elapsed:.1f}秒"
                        )
                        return queried_order.avg_price
                    else:
                        self.logger.warning(
                            f"⚠️ [查询订单] FILLED但avg_price=0，使用fallback价格 | 耗时{elapsed:.1f}秒"
                        )
                        return fallback_price

                # 订单部分成交，使用已成交部分的均价
                elif queried_order.status.value == 'PARTIALLY_FILLED':
                    if queried_order.avg_price > 0:
                        self.logger.info(
                            f"📊 [查询订单] 部分成交，使用部分均价: {queried_order.avg_price:.2f} | 耗时{elapsed:.1f}秒"
                        )
                        return queried_order.avg_price

                # 订单被拒绝/取消，使用fallback价格
                elif queried_order.status.value in ['REJECTED', 'CANCELED', 'EXPIRED']:
                    self.logger.warning(
                        f"⚠️ [查询订单] 订单{queried_order.status.value}，使用fallback价格 | 耗时{elapsed:.1f}秒"
                    )
                    return fallback_price

                # 其他状态继续轮询
                time.sleep(poll_interval)

            except Exception as e:
                self.logger.warning(
                    f"⚠️ [查询订单] 异常(已轮询{elapsed:.1f}秒): {e}"
                )
                time.sleep(poll_interval)

    def _get_order_trade_details(self, order_id: int) -> dict:
        """
        获取订单成交明细中的手续费和实现盈亏

        通过 get_user_trades 接口获取订单的真实成交数据，
        从中提取手续费(commission)和实现盈亏(realizedPnl)。

        Args:
            order_id: 订单ID

        Returns:
            dict: 包含以下字段：
                - real_fee_btc: 真实手续费(基础币种)，无数据时为 None
                - real_pnl_btc: 真实实现盈亏(基础币种)，无数据时为 None
                - commission_asset: 手续费资产类型
                - trade_id: 第一条成交记录的ID（用于与同步数据去重）
                - trade_ids: 所有成交记录ID列表
        """
        result = {
            'real_fee_btc': None,
            'real_pnl_btc': None,
            'commission_asset': None,
            'trade_id': None,
            'trade_ids': []
        }

        try:
            # COIN-M 的 /dapi/v1/userTrades 不支持 orderId 过滤参数（传了会被忽略或查不到），
            # 改为按 symbol 拉取最近成交后在本地按 orderId 过滤，并对索引延迟做短重试
            matched = []
            for attempt in range(3):
                trades = self.exchange.get_user_trades(config.SYMBOL, limit=100)
                if trades:
                    matched = [
                        t for t in trades
                        if str(t.get('orderId', '')) == str(order_id)
                    ]
                if matched:
                    break
                if attempt < 2:
                    time.sleep(0.4)
            if not matched:
                self.logger.warning(f"⚠️ [成交明细] 订单 {order_id} 无成交记录")
                return result

            total_commission = 0.0
            total_realized_pnl = 0.0
            commission_asset = None
            trade_ids = []

            for trade in matched:
                # 累加手续费
                commission = float(trade.get('commission', 0) or 0)
                total_commission += commission

                # 累加实现盈亏
                realized_pnl = float(trade.get('realizedPnl', 0) or 0)
                total_realized_pnl += realized_pnl

                # 获取手续费资产（通常是 BTC 或 USDT）
                if not commission_asset:
                    commission_asset = trade.get('commissionAsset', '')

                # 收集成交ID
                trade_id = trade.get('id')
                if trade_id:
                    trade_ids.append(str(trade_id))

            # 直接使用 BTC 值（币本位合约）
            result['real_fee_btc'] = total_commission
            result['real_pnl_btc'] = total_realized_pnl
            result['commission_asset'] = commission_asset
            result['trade_ids'] = trade_ids
            if trade_ids:
                result['trade_id'] = trade_ids[0]  # 使用第一条成交ID

        except Exception as e:
            self.logger.warning(f"⚠️ [成交明细] 获取订单 {order_id} 成交明细失败: {e}")

        return result



    def check_stop_loss(self, pos: Position, ts: pd.Timestamp,
                        price: float, high: float = None,
                        low: float = None) -> bool:
        """
        收盘价止损检测（程序侧）

        分工说明：
          - 交易所 STOP_MARKET 条件单（_place_initial_stop_loss_order）负责
            "止损价" 的执行：标记价盘中穿越止损价即按市价平仓，覆盖影线插针。
          - 本方法负责 "用收盘价判断止损"：只用 1m 收盘价判定是否击穿止损价，
            命中后按当前价市价平仓，同时撤掉交易所那张条件单。

        两道止损相互独立（STOP_LOSS_POINTS / STOP_LOSS_CLOSE_POINTS），
        同时命中时取更紧的一道（多头取更高止损价，空头取更低止损价）。

        Args:
            pos: 持仓对象
            ts: 当前时间
            price: 当前价格（收盘价）
            high: 最高价（保留入参兼容旧调用，实际判定不使用）
            low: 最低价（保留入参兼容旧调用，实际判定不使用）

        Returns:
            bool: 是否触发止损并平仓
        """
        # 计算止损价格
        stop_price = self._calculate_stop_price(pos)
        close_stop_price = self._calculate_close_stop_price(pos)

        # 止损判定统一使用 1m 收盘价：ref_low/ref_high 都等于收盘价
        ref_low = price
        ref_high = price
        # 📊 止损计算日志
        self.logger.debug(
            f"📊 [止损检测] 持仓ID={pos.id} | 方向={pos.side} | "
            f"入场价={pos.entry_price:.2f}"
        )
        self.logger.debug(
            f"   止损参数: STOP_LOSS_POINTS={config.STOP_LOSS_POINTS} | "
            f"止损价={stop_price:.2f} | "
            f"收盘价止损价={close_stop_price if close_stop_price is not None else '关闭'}"
        )
        self.logger.debug(
            f"   K线价格: 最高={high if high is not None else price:.2f} | "
            f"最低={low if low is not None else price:.2f} | "
            f"收盘={price:.2f}"
        )

        # 检查是否触发止损（候选：收盘价止损 / 止损点数）
        candidates = []
        if close_stop_price is not None:
            if pos.side == 'long':
                if ref_low <= close_stop_price:
                    candidates.append(('stop_loss_close', close_stop_price))
            else:
                if ref_high >= close_stop_price:
                    candidates.append(('stop_loss_close', close_stop_price))
        if pos.side == 'long':
            if ref_low <= stop_price:
                candidates.append(('stop_loss', stop_price))
        else:  # short
            if ref_high >= stop_price:
                candidates.append(('stop_loss', stop_price))

        if not candidates:
            return False

        if len(candidates) > 1:
            # 两道止损同时命中：多头取更高（更紧）的止损价，空头取更低的
            if pos.side == 'long':
                reason, stop_price = max(candidates, key=lambda item: item[1])
            else:
                reason, stop_price = min(candidates, key=lambda item: item[1])
        else:
            reason, stop_price = candidates[0]

        self.logger.info(
            f"🛑 [止损触发] {pos.side} | "
            f"收盘价{ref_low:.2f} 触发 {reason} | 止损价={stop_price:.2f}"
        )

        # ============================================================
        # 止损已触发，取消所有挂单并市价平仓
        # ============================================================
        pos.sl_triggered = True
        self.logger.info("=" * 80)
        self.logger.info(f"🛑 止损触发 | 持仓ID: {pos.id}")
        self.logger.info(f"方向: {pos.side}")
        self.logger.info(f"入场价: {pos.entry_price:.2f}")
        self.logger.info(f"止损价: {stop_price:.2f}")
        self.logger.info(f"触发原因: {reason}")
        self.logger.info(f"当前价: {price:.2f}")
        self.logger.info("=" * 80)

        # 注意: 不在此处取消挂单, 保留保护止损单作为兜底
        # 取消操作延后到 _market_close_position 成交成功后执行

        # 市价单平仓
        return self._market_close_position(pos, ts, price, reason=reason)

    def _get_tp_sl_base_price(self, pos: Position) -> float:
        """止盈止损计算基准价。

        开关 TP_SL_BASE_ON_ORDER_PRICE 开启且持仓有有效基准价时，使用
        benchmark_price（程序开仓=信号收盘价/挂单价，同步持仓=币安持仓均价）；
        否则回退实际成交价 entry_price（旧行为）。
        """
        if not getattr(config, 'TP_SL_BASE_ON_ORDER_PRICE', True):
            return pos.entry_price
        base = pos.benchmark_price
        return base if base and base > 0 else pos.entry_price

    def _calculate_stop_price(self, pos: Position) -> float:
        """计算止损价格（基准价: 信号收盘价/币安持仓均价，见 _get_tp_sl_base_price）"""
        ref_price = self._get_tp_sl_base_price(pos)
        
        # 计算止损点数
        if config.STOP_LOSS_POINTS < 1:
            # 百分比模式
            stop = round(ref_price * config.STOP_LOSS_POINTS, 1)
            self.logger.debug(
                f"   止损计算(百分比): {ref_price:.2f} × {config.STOP_LOSS_POINTS} = {stop:.1f}"
            )
        else:
            # 固定点数模式
            stop = config.STOP_LOSS_POINTS
            self.logger.debug(
                f"   止损计算(固定点数): {stop:.1f}"
            )

        if pos.side == 'long':
            result = ref_price - stop
            self.logger.debug(
                f"   多头止损价: {ref_price:.2f} - {stop:.1f} = {result:.2f}"
            )
            return result
        else:  # short
            result = ref_price + stop
            self.logger.debug(
                f"   空头止损价: {ref_price:.2f} + {stop:.1f} = {result:.2f}"
            )
            return result

    def _calculate_close_stop_price(self, pos: Position) -> Optional[float]:
        """计算收盘价止损价（第二道独立止损）。

        参数 STOP_LOSS_CLOSE_POINTS：
          <=0  关闭该通道（返回 None）
          <1   按基准价比例（0.027 = 2.7%）
          >=1  按固定点数
        基准价与 _calculate_stop_price 一致（信号收盘价/币安持仓均价）。
        """
        try:
            points = float(getattr(config, 'STOP_LOSS_CLOSE_POINTS', 0.0) or 0.0)
        except Exception:
            return None
        if points <= 0:
            return None

        ref_price = self._get_tp_sl_base_price(pos)
        if points < 1:
            stop = round(ref_price * points, 1)
        else:
            stop = points

        if pos.side == 'long':
            return ref_price - stop
        return ref_price + stop

    def _cancel_all_related_orders(self, pos: Position):
        """
        取消所有与持仓相关的挂单

        Args:
            pos: 持仓对象
        """
        self.logger.info(f"🔕 [取消所有挂单] 持仓ID: {pos.id}")
        
        try:
            open_orders = self.exchange.get_open_orders(config.SYMBOL)
            if not open_orders:
                self.logger.info("   没有需要取消的挂单")
                return
            
            cancelled_count = 0
            for order in open_orders:
                try:
                    self.logger.info(
                        f"   撤销订单: ID={order.order_id} | "
                        f"方向={order.side.value} | 价格={order.price:.2f}"
                    )
                    self.exchange.cancel_order(config.SYMBOL, order.order_id)
                    cancelled_count += 1
                except Exception as e:
                    self.logger.warning(f"   撤销订单失败: {order.order_id} | {e}")
            
            self.logger.info(f"   共撤销 {cancelled_count} 个挂单")
            
            # 清理持仓中的订单记录
            pos.tp_order_id = None
            pos.tp_order_contracts = 0
            pos.sl_order_id = None
            
        except Exception as e:
            self.logger.error(f"❌ [取消挂单失败] {e}", exc_info=True)



    def _market_close_position(self, pos: Position, ts: pd.Timestamp,
                                price: float, reason: str) -> bool:
        """
        使用市价单强制平仓（吃单）

        Args:
            pos: 持仓对象
            ts: 当前时间
            price: 价格
            reason: 平仓原因

        Returns:
            bool: 是否成功
        """
        close_side = 'SELL' if pos.side == 'long' else 'BUY'

        self.logger.warning(
            f"🚨 [市价平仓] {close_side} @ 市价 | "
            f"数量={pos.contracts}张 | 原因={reason}"
        )

        try:
            # 🔑 关键：查询交易所实际持仓，检查方向是否一致
            try:
                position_info = self.exchange.get_position(config.SYMBOL)
                if position_info is None:
                    self.logger.warning(f"⚠️ [市价平仓] 查询持仓为空，清理本地虚假持仓 | 原因={reason}")
                    self.positions.remove(pos)
                    return True  # 返回True表示已处理

                exchange_amt = float(position_info.get('position_amount', 0))
                exchange_side = 'long' if exchange_amt > 0 else 'short' if exchange_amt < 0 else None
                exchange_qty = abs(int(exchange_amt))

                self.logger.info(
                    f"📊 [市价平仓前检查] 交易所持仓: {exchange_side} {exchange_qty}张 | "
                    f"本地持仓: {pos.side} {pos.contracts}张"
                )

                if exchange_qty <= 0:
                    self.logger.warning(f"⚠️ [市价平仓] 交易所无持仓，清理本地虚假持仓 | 原因={reason}")
                    self.positions.remove(pos)
                    return True

                if exchange_side != pos.side:
                    self.logger.warning(
                        f"⚠️ [市价平仓] 交易所持仓方向({exchange_side})与本地({pos.side})不符，"
                        f"清理本地虚假持仓 | 原因={reason}"
                    )
                    self.positions.remove(pos)
                    return True

            except Exception as e:
                self.logger.error(f"❌ [市价平仓] 查询持仓失败: {e}")
                # 查询失败时仍然允许下单，保持原有行为

            # 使用市价单，添加reduceOnly确保是平仓而非开反向仓
            # 注意: 此时尚未取消保护止损单, 若平仓失败保护止损仍可兜底
            order = self.exchange.place_order(
                symbol=config.SYMBOL,
                side=close_side,
                order_type='MARKET',
                quantity=float(pos.contracts),
                price=None,
                current_time=ts,
                business_order_type='SL',  # 业务类型：止损
                trace_id=pos.trace_id,  # 使用持仓的 trace_id
                kline_close_time=str(ts),  # 使用当前K线时间
                reduceOnly=True  # 🔑 关键：确保是平仓操作，不会开反向仓
            )

            # 如果市价单返回NEW状态，轮询等待成交
            if order.status.value == 'NEW':
                self.logger.info(f"⏳ [平仓订单待成交] 订单 {order.order_id} 轮询等待...")
                poll_timeout = 10
                poll_interval = 0.5
                start_time = time.time()

                while time.time() - start_time < poll_timeout:
                    try:
                        queried_order = self.exchange.get_order(config.SYMBOL, order.order_id)
                        if queried_order and queried_order.status.value == 'FILLED':
                            order = queried_order
                            break
                        elif queried_order and queried_order.status.value in ['EXPIRED', 'REJECTED', 'CANCELED']:
                            order = queried_order
                            break
                    except Exception as poll_err:
                        self.logger.warning(f"轮询平仓订单状态异常: {poll_err}")
                    time.sleep(poll_interval)

            if order.status.value == 'FILLED':
                # 轮询查询真实成交价格
                actual_price = self._poll_close_order_price(
                    order.order_id,
                    fallback_price=order.avg_price if order.avg_price > 0 else price
                )
                self.logger.info(f"✅ 市价单成交 @ {actual_price:.2f}")

                # 平仓成功后再取消所有相关挂单(保护止损/止盈),
                # 避免平仓失败时仓位裸露
                try:
                    self._cancel_all_related_orders(pos)
                except Exception as cancel_err:
                    self.logger.warning(f"⚠️ 平仓后取消挂单失败(不影响平仓结果): {cancel_err}")

                self._close_position_after_sl(pos, ts, actual_price, reason, order_id=order.order_id)
                return True
            else:
                self.logger.error(f"❌ 市价单失败: {order.status.value}")
                return False

        except Exception as e:
            self.logger.error(f"❌ [市价平仓异常] {e}", exc_info=True)
            return False

    def _close_position_after_sl(self, pos: Position, ts: pd.Timestamp,
                                   price: float, reason: str,
                                   order_id: Optional[int] = None):
        """
        止损平仓后的清理工作

        Args:
            pos: 持仓对象
            ts: 平仓时间
            price: 平仓价格
            reason: 平仓原因
            order_id: 平仓订单ID，用于获取真实成交明细
        """
        # 记录止损时间和方向（用于冷却逻辑）
        self.stoploss_time = ts
        self.stoploss_side = pos.side

        # 计算盈亏
        cn = config.CONTRACT_NOTIONAL
        notional_usd = cn * pos.contracts

        if pos.side == 'long':
            gross_pnl_btc = notional_usd * (1 / pos.entry_price - 1 / price)
        else:  # short
            gross_pnl_btc = notional_usd * (1 / price - 1 / pos.entry_price)

        fee_rate = config.TAKER_FEE_RATE
        fee_btc = (notional_usd * fee_rate) / price
        net_btc = gross_pnl_btc - fee_btc

        # 更新已实现盈亏
        self.realized_pnl += net_btc

        # 根据平仓原因选择日志事件标签和描述
        if reason == 'timeout_close':
            event_label = 'EOD_CLOSE'
            details = f"超时强制平仓"
        elif reason == 'stop_loss':
            event_label = 'STOP_LOSS'
            details = f"止损触发 尝试次数={pos.sl_order_attempts}"
        elif reason == 'stop_loss_close':
            event_label = 'STOP_LOSS_CLOSE'
            details = f"收盘价止损触发 尝试次数={pos.sl_order_attempts}"
        else:
            event_label = reason.upper() if reason else 'CLOSE'
            details = f"平仓原因: {reason}"

        # 记录日志
        self.record_log(
            ts,
            event_label,
            pos.side,
            price,
            pos.contracts,
            gross_pnl_btc,
            details,
            fee_rate,
            fee_btc * price
        )

        # 关闭持仓（close_position 内部通过 close_order_id 获取真实成交数据）
        self.close_position(pos, ts, price, reason, net_btc, pnl_already_applied=True,
                           close_order_id=str(order_id) if order_id else None)


    def check_drawdown(self, pos: Position, ts: pd.Timestamp,
                       price: float, row: Dict) -> bool:
        """
        检查止盈后的回撤平仓（使用分钟收盘价检测）

        新策略:
        1. 根据止盈级别确认的价格（tp_confirmed_price）
        2. 检测分钟收盘价是否达到回撤价格（tp_drawdown_price）
        3. 如果达到，挂市价单全平

        Args:
            pos: 持仓对象
            ts: 当前时间
            price: 当前价格
            row: K线数据

        Returns:
            bool: 是否触发回撤平仓
        """
        # 检查是否有已确认的止盈回撤价格
        if pos.tp_drawdown_price is None:
            # 兼容旧逻辑
            if (
                not pos.tp_activated or
                config.DRAWDOWN_POINTS <= 0 or
                not pos.tp_hit
            ):
                return False
            # 使用旧的 tp_hit_value 作为确认价格
            pos.tp_confirmed_price = pos.tp_hit_value
            dd = (
                config.DRAWDOWN_POINTS if config.DRAWDOWN_POINTS > 1
                else round(pos.tp_confirmed_price * config.DRAWDOWN_POINTS, 1)
            )
            if pos.side == 'long':
                pos.tp_drawdown_price = round(pos.tp_confirmed_price - dd, 1)
            else:
                pos.tp_drawdown_price = round(pos.tp_confirmed_price + dd, 1)

        # 使用分钟收盘价检测回撤
        close_price = row.get('close', price)
        cn = config.CONTRACT_NOTIONAL

        # 📊 回撤检测日志
        self.logger.debug(
            f"📊 [回撤检测] 持仓ID={pos.id} | 方向={pos.side}"
        )
        self.logger.debug(
            f"   确认价: {pos.tp_confirmed_price:.2f} | "
            f"回撤价: {pos.tp_drawdown_price:.2f} | "
            f"收盘价: {close_price:.2f}"
        )

        # 检查收盘价是否达到回撤价格
        triggered = False
        if pos.side == 'long':
            # 多头：收盘价 <= 回撤价
            if close_price <= pos.tp_drawdown_price:
                triggered = True
                self.logger.info(
                    f"📉 [回撤触发] 多头 | "
                    f"收盘价{close_price:.2f} <= 回撤价{pos.tp_drawdown_price:.2f}"
                )
        else:  # short
            # 空头：收盘价 >= 回撤价
            if close_price >= pos.tp_drawdown_price:
                triggered = True
                self.logger.info(
                    f"📉 [回撤触发] 空头 | "
                    f"收盘价{close_price:.2f} >= 回撤价{pos.tp_drawdown_price:.2f}"
                )

        if not triggered:
            return False

        # ============================================================
        # 回撤触发，市价全平
        # ============================================================
        self.logger.info("=" * 80)
        self.logger.info(f"📉 [回撤平仓] 持仓ID: {pos.id}")
        self.logger.info(f"确认价: {pos.tp_confirmed_price:.2f}")
        self.logger.info(f"回撤价: {pos.tp_drawdown_price:.2f}")
        self.logger.info(f"收盘价: {close_price:.2f}")
        self.logger.info("=" * 80)

        # 飞书止盈回撤通知
        try:
            # 计算未实现盈亏
            cn = config.CONTRACT_NOTIONAL
            if pos.side == 'long':
                unrealized_usd = (close_price - pos.entry_price) * (pos.contracts * pos.contract_size_btc / close_price)
            else:
                unrealized_usd = (pos.entry_price - close_price) * (pos.contracts * pos.contract_size_btc / close_price)

            self.feishu_bot.send_tp_pullback_notification(
                symbol=config.SYMBOL,
                side=pos.side,
                entry_price=pos.entry_price,
                current_price=close_price,
                highest_tp_level=pos.tp_level_reached,
                pullback_price=pos.tp_drawdown_price,
                unrealized_pnl=unrealized_usd,
                contracts=pos.contracts
            )
        except Exception as e:
            self.logger.warning(f"飞书止盈回撤通知发送失败: {e}")

        # 注意: 不在此处取消挂单, 保留保护止损单作为兜底
        # 取消操作延后到市价平仓成交成功后执行

        # 🔑 关键：先查询交易所实际持仓，确认本地持仓与交易所一致
        try:
            position_info = self.exchange.get_position(config.SYMBOL)
            if position_info:
                exchange_amt = float(position_info.get('position_amount', 0))
                exchange_side = 'long' if exchange_amt > 0 else 'short' if exchange_amt < 0 else None
                exchange_qty = abs(int(exchange_amt))
                
                self.logger.info(
                    f"📊 [回撤平仓前检查] 交易所持仓: {exchange_side} {exchange_qty}张 | "
                    f"本地持仓: {pos.side} {pos.contracts}张"
                )
                
                # 如果交易所没有持仓，或者方向不一致，则清理本地状态不下单
                if exchange_qty <= 0:
                    self.logger.warning(
                        f"⚠️ [回撤平仓] 交易所无持仓，清理本地虚假持仓 {pos.id}"
                    )
                    self.positions.remove(pos)
                    return True  # 返回True表示处理完成
                
                if exchange_side != pos.side:
                    self.logger.warning(
                        f"⚠️ [回撤平仓] 交易所持仓方向({exchange_side})与本地({pos.side})不符，"
                        f"清理本地虚假持仓 {pos.id}"
                    )
                    self.positions.remove(pos)
                    return True  # 返回True表示处理完成
            else:
                self.logger.warning(f"⚠️ [回撤平仓] 查询交易所持仓为空，清理本地虚假持仓")
                self.positions.remove(pos)
                return True
        except Exception as e:
            self.logger.error(f"❌ [回撤平仓] 查询交易所持仓失败: {e}")
            # 查询失败时继续尝试平仓

        # 市价全平
        close_side = 'SELL' if pos.side == 'long' else 'BUY'

        try:
            order = self.exchange.place_order(
                symbol=config.SYMBOL,
                side=close_side,
                order_type='MARKET',
                quantity=float(pos.contracts),
                price=None,
                business_order_type='CLOSE_RETREAT',
                trace_id=pos.trace_id,
                kline_close_time=str(ts),
                reduceOnly=True  # 🔑 关键：确保是平仓操作，不会开反向仓
            )

            # 如果市价单返回NEW状态，轮询等待成交
            if order.status.value == 'NEW':
                self.logger.info(f"⏳ [回撤平仓订单待成交] 订单 {order.order_id} 轮询等待...")
                poll_timeout = 10
                poll_interval = 0.5
                start_time = time.time()
                
                while time.time() - start_time < poll_timeout:
                    try:
                        queried_order = self.exchange.get_order(config.SYMBOL, order.order_id)
                        if queried_order and queried_order.status.value == 'FILLED':
                            order = queried_order
                            break
                        elif queried_order and queried_order.status.value in ['EXPIRED', 'REJECTED', 'CANCELED']:
                            order = queried_order
                            break
                    except Exception as poll_err:
                        self.logger.warning(f"轮询回撤平仓订单状态异常: {poll_err}")
                    time.sleep(poll_interval)

            if order.status.value == 'FILLED':
                actual_price = order.avg_price if order.avg_price > 0 else close_price
                self.logger.info(f"✅ 回撤市价单成交 @ {actual_price:.2f}")

                # 平仓成交后再取消所有相关挂单(保护止损/止盈),
                # 避免平仓失败时仓位裸露
                try:
                    self._cancel_all_related_orders(pos)
                except Exception as cancel_err:
                    self.logger.warning(f"⚠️ 平仓后取消挂单失败(不影响平仓结果): {cancel_err}")

                # 计算盈亏
                notional_usd = cn * pos.contracts
                if pos.side == 'long':
                    gross_pnl_btc = notional_usd * (1 / pos.entry_price - 1 / actual_price)
                else:
                    gross_pnl_btc = notional_usd * (1 / actual_price - 1 / pos.entry_price)

                fee_rate = config.TAKER_FEE_RATE
                fee_btc = (notional_usd * fee_rate) / actual_price
                net_btc = gross_pnl_btc - fee_btc

                # 更新已实现盈亏
                self.realized_pnl += net_btc

                # 记录日志
                self.record_log(
                    ts,
                    'CLOSE_RETREAT',
                    pos.side,
                    actual_price,
                    pos.contracts,
                    gross_pnl_btc,
                    f"止盈回撤全平 确认价={pos.tp_confirmed_price:.2f} 回撤价={pos.tp_drawdown_price:.2f}",
                    fee_rate,
                    fee_btc * actual_price
                )

                # 关闭持仓（close_position 内部通过 close_order_id 获取真实成交数据）
                self.close_position(pos, ts, actual_price, 'drawdown_close', net_btc, pnl_already_applied=True,
                                   close_order_id=str(order.order_id))
                return True
            else:
                self.logger.error(f"❌ 回撤市价单失败: {order.status.value}")
                return False

        except Exception as e:
            self.logger.error(f"❌ [回撤市价平仓异常] {e}", exc_info=True)
            return False

    def check_timeout(self, pos: Position, ts: pd.Timestamp,
                      price: float) -> bool:
        """
        检查超时强制平仓

        Args:
            pos: 持仓对象
            ts: 当前时间
            price: 当前价格

        Returns:
            bool: 是否超时平仓
        """
        # 统一时区处理：将两者都转换为 naive 时间戳
        ts_naive = ts.tz_localize(None) if ts.tzinfo is not None else ts
        entry_time_naive = (
            pos.entry_time.tz_localize(None) 
            if hasattr(pos.entry_time, 'tzinfo') and pos.entry_time.tzinfo is not None 
            else pos.entry_time
        )
        minutes_in_position = (ts_naive - entry_time_naive).total_seconds() / 60

        if (
            minutes_in_position >= config.CLOSE_TIME_MINUTES and
            not pos.tp_activated
        ):
            self.logger.warning(
                f"⏰ [超时平仓触发] 持仓{minutes_in_position:.0f}分钟 "
                f"超过阈值 {config.CLOSE_TIME_MINUTES} 分钟 | "
                f"持仓ID={pos.id} | 方向={pos.side} | 数量={pos.contracts}张"
            )
            # 走市价平仓完整流程: 取消挂单 -> 核对持仓 -> 下市价单 -> 轮询成交 -> 更新内部状态
            return self._market_close_position(pos, ts, price, reason='timeout_close')

        return False

    def process_tick(self, ts, row: Dict, signal=None):
        """
        处理一个tick的数据

        Args:
            ts: 时间戳(pandas.Timestamp, str, or datetime)
            row: K线数据(包含价格和指标)
            signal: 交易信号(如果有)
        """
        # 转换时间戳为pandas.Timestamp
        if not isinstance(ts, pd.Timestamp):
            if isinstance(ts, str):
                ts = pd.to_datetime(ts)
            elif isinstance(ts, datetime):
                ts = pd.Timestamp(ts)
            else:
                try:
                    ts = pd.to_datetime(ts)
                except Exception as e:
                    self.logger.error(
                        f"无法转换时间戳: {ts}, 类型: {type(ts)}, 错误: {e}"
                    )
                    return

        # 📊 调试：针对特定时间添加详细日志
        ts_str = str(ts)
        debug_mode = '03:44' in ts_str or '19:39' in ts_str or '19:44' in ts_str

        # 【核心】每次处理K线前，先从交易所同步持仓，以交易所为准
        current_price = row.get('price', row.get('close'))
        try:
            self.sync_positions_from_exchange(ts, current_price)
        except Exception as sync_err:
            self.logger.warning(f"持仓同步失败: {sync_err}")
            
        # 定期巡检远端订单（挂单状态等）
        try:
            self._maybe_sync_remote_orders(ts, current_price)
        except Exception as sync_err:
            self.logger.warning(f"远端订单巡检失败: {sync_err}")

        if debug_mode:
            self.logger.info("=" * 80)
            self.logger.info(f"🔍 [process_tick] {ts_str}")
            self.logger.info(f"🔍 [process_tick] 信号={signal}")
            if signal:
                self.logger.info(f"🔍 [process_tick] 信号类型: {signal.action if hasattr(signal, 'action') else 'N/A'}")
                self.logger.info(f"🔍 [process_tick] 信号方向: {signal.side if hasattr(signal, 'side') else 'N/A'}")
                self.logger.info(f"🔍 [process_tick] 信号原因: {signal.reason if hasattr(signal, 'reason') else 'N/A'}")
            self.logger.info(f"🔍 [process_tick] 当前持仓数={len(self.positions)}")

        price = current_price
        high = row.get('high', price)
        low = row.get('low', price)

        # 📊 调试日志: 输出当前处理的数据行(每100条输出一次,或有信号时)
        self.processed_count += 1
        should_log = (
            self.processed_count % 100 == 0 or  # 每100条输出一次
            signal or  # 有信号时输出
            len(self.positions) > 0  # 有持仓时输出
        )

        if should_log:
            self.logger.debug("-" * 80)
            self.logger.debug(f"处理K线 #{self.processed_count} | 时间: {ts}")
            self.logger.debug(f"价格: {price:.2f} | 最高: {high:.2f} | 最低: {low:.2f}")
            if signal:
                self.logger.debug(f"信号: {signal.action} {signal.side if hasattr(signal, 'side') else ''}")
            if len(self.positions) > 0:
                self.logger.debug(f"当前持仓数: {len(self.positions)}")
                for idx, pos in enumerate(self.positions):
                    self.logger.debug(
                        f"  持仓{idx+1}: {pos.side} | "
                        f"入场={pos.entry_price:.2f} | "
                        f"数量={pos.contracts}张 | "
                        f"止盈级别={pos.tp_hit}"
                    )
            self.logger.debug("-" * 80)

        # 1. 处理现有持仓(止盈、止损、回撤、超时)
        positions_to_close = []
        remote_tp = self._uses_remote_take_profit()
        for pos in self.positions:
            if pos.tp_exit_pending:
                continue
            if remote_tp:
                self._ensure_single_take_profit_order(pos, ts)

            # 检查止盈
            if not remote_tp and self.apply_take_profit(pos, ts, price, row):
                positions_to_close.append(pos)
                continue

            # 检查止损
            if self.check_stop_loss(pos, ts, price, high, low):
                positions_to_close.append(pos)
                continue

            # 检查回撤
            if not remote_tp and self.check_drawdown(pos, ts, price, row):
                positions_to_close.append(pos)
                continue

            # 检查超时
            if self.check_timeout(pos, ts, price):
                positions_to_close.append(pos)
                continue

        # 2. 处理新开仓信号
        
        if not positions_to_close and not self.positions and signal and signal.action == 'open':
            self.signals_count += 1
            reason = (
                signal.reason if hasattr(signal, 'reason') else 'V5'
            )

            # 📊 输出当前数据行和信号信息
            self.logger.info("=" * 80)
            self.logger.info(f"📊 检测到开仓信号 #{self.signals_count}")
            self.logger.info(f"时间: {ts}")
            self.logger.info(f"信号方向: {signal.side}")
            self.logger.info(f"信号原因: {reason}")
            self.logger.info(f"当前价格: {price:.2f}")
            self.logger.info(f"最高价: {high:.2f}")
            self.logger.info(f"最低价: {low:.2f}")
            self.logger.info(f"可用资金: {self.realized_pnl:.6f} {self.display_asset}")
            self.logger.info(f"当前持仓数: {len(self.positions)}")
            # row已经是dict对象，直接输出
            if debug_mode:
                self.logger.info(f"K线数据键: {list(row.keys())}")
            if hasattr(signal, 'indicators') and signal.indicators:
                self.logger.info(f"指标数据: {signal.indicators}")
            self.logger.info("=" * 80)

            # 飞书开仓信号检测通知（仅表示检测到信号，尚未下单/成交）
            try:
                available_capital = max(0.0, self.realized_pnl - self.locked_capital)
                self.feishu_bot.send_open_signal_detected_notification(
                    symbol=config.SYMBOL,
                    side=signal.side,
                    close_price=row.get('close', price),
                    high_price=high,
                    low_price=low,
                    available_capital=available_capital,
                    capital_asset=self.display_asset,
                    signal_name=reason,
                    ts=ts.to_pydatetime() if hasattr(ts, 'to_pydatetime') else ts
                )
            except Exception as e:
                self.logger.warning(f"飞书开仓信号通知发送失败: {e}")

            # 🔍 调用开仓并记录结果
            success = self.open_position(ts, price, row, signal.side, reason)
            if not success:
                self.logger.error(f"❌❌❌ open_position() 返回 False - 开仓失败！时间: {ts}, 方向: {signal.side}, 价格: {price:.2f}")
            else:
                self.logger.info(f"✅ open_position() 返回 True - 开仓成功！")


    # ============================================================
    # 实时价格处理（用于socket推送）
    # ============================================================
