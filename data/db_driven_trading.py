#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
数据驱动模拟盘交易系统

功能：
1. 启动时预加载 klines_1m_macd_smooth_ma 表最后1000条数据
2. 监控数据表，有新数据时执行交易逻辑
3. 使用币安BTCUSDT永续合约测试网接口进行交易

使用方法：
    python data/db_driven_trading.py
    
环境变量：
    BINANCE_TESTNET=1              # 使用测试网
    BINANCE_API_KEY=xxx            # API Key
    BINANCE_API_SECRET=xxx         # API Secret
    DB_URI=sqlite:///data/klines.db  # 数据库路径
"""

import argparse
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pandas as pd
from sqlalchemy import create_engine, text

# 添加项目根目录到路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 在 import config 之前加载 .env 文件
def _load_env_file():
    """加载 .env 文件到环境变量"""
    env_file = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env')
    if os.path.exists(env_file):
        with open(env_file, 'r') as f:
            for line in f:
                line = line.strip()
                # 跳过注释和空行
                if not line or line.startswith('#'):
                    continue
                # 解析 KEY=VALUE 格式
                if '=' in line:
                    key, value = line.split('=', 1)
                    os.environ[key.strip()] = value.strip()
        print(f"已加载 .env 文件: {env_file}")
    else:
        print(f"警告: .env 文件不存在: {env_file}")

_load_env_file()

from core.config import config
from core.execution_settings import validate_route
from core.config_hot_reload import ConfigHotReloader
from core.logger import get_logger
from exchange_layer import ExchangeType, create_exchange
from interaction_module.feishu_bot import FeishuBot
from signal_module.signal_calculator import SignalCalculator
from trade_module.trade_engine import TradeEngine

logger = get_logger('data.db_driven_trading')

# 监控间隔（秒）
POLL_INTERVAL = 0.2
# 预加载数据条数
PRELOAD_COUNT = 6000
# 余额同步间隔（秒）
BALANCE_SYNC_INTERVAL = 60


class DBDrivenTrader:
    """数据驱动交易器"""
    um = None
    
    def __init__(self, use_testnet: bool = True, silent_startup: bool = False):
        """
        初始化交易器
        
        Args:
            use_testnet: 是否使用测试网
            silent_startup: 是否跳过启动阶段的飞书通知
        """
        self.logger = logger
        self.use_testnet = use_testnet
        self.silent_startup = silent_startup
        
        # 数据库引擎
        self.engine = self._get_engine()
        
        # 最后处理的数据时间
        self.last_processed_time: Optional[str] = None
        
        # 价格历史（用于信号计算）
        self.price_history: List[float] = []
        self.max_price_history = 3000
        
        # 前一行数据（用于信号计算）
        self.prev_row: Optional[Dict] = None
        self.rowList: List[Dict] = []

        # 是否已输出启动参数报告
        self._params_reported: bool = False

        
        # 初始化信号计算器
        self.signal_calculator = SignalCalculator()
        
        # 初始化交易引擎（会自动根据配置选择交易所）
        self.mode = validate_route(os.environ,live=not self.use_testnet)
        self.um = None
        if self.mode == 'coin':
            self._init_exchange()
            self.trade_engine = TradeEngine()
        else:
            from trade_module.usdm_runtime import build_um_runtime
            self.um = build_um_runtime(self.mode, config, dict(os.environ))
            self.trade_engine = self.um.engine
            self.silent_startup = True

        # 飞书通知机器人
        self.feishu_bot = FeishuBot()

        # 初始化配置热加载器（每分钟检查 trading_params.json 变更）
        self.config_reloader = ConfigHotReloader(feishu_bot=None if self.mode=="shadow" else self.feishu_bot)

        self.logger.info("=" * 60)
        self.logger.info("数据驱动交易器初始化完成")
        self.logger.info(f"使用测试网: {self.use_testnet}")
        self.logger.info(f"交易对: {config.SYMBOL}")
        self.logger.info("=" * 60)

        self._send_startup_notifications()
        if self.um is not None:
            self.logger.info("执行市场 BTCUSDT | %s", self.mode)

    def _send_startup_notifications(self):
        """发送启动阶段飞书通知：启动卡片与交易历史报告分开控制。

        - FEISHU_NOTIFY_STARTUP（默认 1）：控制启动卡片，不受 --silent-startup 连坐影响；
        - --silent-startup 只抑制启动时的交易历史报告（防重启刷屏），U 本位本身无此报告。
        """
        notify_card = os.environ.get('FEISHU_NOTIFY_STARTUP', '1').strip().lower() in ('1', 'true', 'yes')
        if notify_card:
            try:
                mode_map = {'live': '实盘', 'testnet': '测试网', 'shadow': '影子'}
                if self.um is not None:
                    mode_str = mode_map.get(getattr(self, 'mode', ''), '实盘' if not self.use_testnet else '测试网')
                    symbol_str = os.environ.get('TRADE_SYMBOL', 'BTCUSDT')
                else:
                    mode_str = "测试网" if self.use_testnet else "实盘"
                    symbol_str = config.SYMBOL
                exchange_type = os.environ.get('EXCHANGE_TYPE', 'binance_live' if not self.use_testnet else 'binance_testnet')
                sent = self.feishu_bot.send_system_startup_notification(
                    system_name="数据驱动交易系统",
                    mode=mode_str,
                    symbol=symbol_str,
                    exchange_type=exchange_type
                )
                if not sent:
                    self.logger.warning("飞书启动卡片通知未发送成功（详见 feishu 日志）")
            except Exception as e:
                self.logger.warning(f"飞书启动通知发送失败: {e}")

        # 交易历史报告保持原有静默语义，U 本位无该报告
        if self.um is not None or self.silent_startup:
            self.logger.info("已跳过启动时交易历史报告")
            return

        self.logger.info("📊 准备发送启动时交易历史报告...")
        try:
            self.trade_engine._send_trade_history_report()
            self.logger.info("📊 启动时交易历史报告调用完成")
        except Exception as e:
            self.logger.warning(f"启动时发送交易历史报告失败: {e}", exc_info=True)

    def _report_startup_params(self):
        """记录首次全量参数，并按 FEISHU_NOTIFY_PARAMS（默认 1）决定是否同步到飞书。"""
        notify = os.environ.get('FEISHU_NOTIFY_PARAMS', '1').strip().lower() in ('1', 'true', 'yes')
        self.config_reloader.report_all_params(notify_feishu=notify)
    
    def _get_engine(self):
        """获取数据库引擎"""
        db_uri = os.environ.get("DB_URI") or "sqlite:///data/klines.db"
        return create_engine(db_uri)
    
    def _init_exchange(self):
        """初始化交易所连接"""
        # 设置环境变量以使用测试网或实盘
        if self.use_testnet:
            os.environ['BINANCE_TESTNET'] = '1'
            os.environ['EXCHANGE_TYPE'] = 'binance_testnet'
        else:
            os.environ['BINANCE_TESTNET'] = '0'
            os.environ['EXCHANGE_TYPE'] = 'binance_live'
        # 无论测试网还是实盘，都关闭回测模式
        os.environ['DB_SIM_MODE'] = '0'
        os.environ['REPLAY_MODE'] = '0'

        # 环境变量修改后需要刷新 config，否则 TradeEngine 会继续读取默认回测配置
        try:
            config._load_env()  # noqa: SLF001 — 内部刷新以应用最新环境变量
            self.logger.info("已刷新配置，交易所将按最新环境变量选择")
        except Exception as e:  # pragma: no cover - 防御性日志
            self.logger.warning(f"刷新配置失败: {e}")

        # 调试：打印配置值
        self.logger.info(f"=== 配置调试 ===")
        self.logger.info(f"  EXCHANGE_TYPE: {config.EXCHANGE_TYPE}")
        self.logger.info(f"  BINANCE_TESTNET: {config.BINANCE_TESTNET}")
        self.logger.info(f"  DB_SIM_MODE: {config.DB_SIM_MODE}")
        self.logger.info(f"  REPLAY_MODE: {config.REPLAY_MODE}")
        self.logger.info(f"  os.EXCHANGE_TYPE: {os.environ.get('EXCHANGE_TYPE', 'None')}")
        self.logger.info(f"  use_testnet: {self.use_testnet}")
        self.logger.info(f"==================")
        
        # 余额同步相关
        self.last_balance_sync = 0  # 上次同步时间戳
        self.current_balance = 0.0  # 当前BTC余额
        self.available_balance = 0.0  # 可用余额
        self.unrealized_pnl = 0.0  # 未实现盈亏
    
    def sync_balance(self):
        """
        从交易所同步BTC余额
        
        币本位合约使用BTC作为保证金
        """
        try:
            # 获取账户信息 - 根据配置的交易对获取对应资产
            # 从 SYMBOL (如 BTCUSD_PERP) 提取资产符号 (BTC)
            asset = config.SYMBOL.replace('USD_PERP', '').replace('USDT', '')
            account_info = self.trade_engine.exchange.get_account_info(asset=asset)
            
            self.current_balance = account_info.total_wallet_balance
            self.available_balance = account_info.available_balance
            self.unrealized_pnl = account_info.unrealized_pnl
            
            # 更新交易引擎的资金 - 使用可用余额而非总余额
            # 总余额包含了已占用的保证金，不能用于开仓
            self.trade_engine.realized_pnl = self.available_balance
            # 更新缓存的账户总余额（用于计算预留资金）
            self.trade_engine.cached_total_balance = self.current_balance
            
            self.logger.info(
                f"💰 余额同步 | "
                f"资产: {asset} | "
                f"总余额: {self.current_balance:.6f} {asset} | "
                f"可用: {self.available_balance:.6f} {asset} | "
                f"未实现盈亏: {self.unrealized_pnl:.6f} {asset}"
            )
            
            self.last_balance_sync = time.time()
            return True
            
        except Exception as e:
            self.logger.error(f"余额同步失败: {e}")
            return False
    
    def _should_sync_balance(self) -> bool:
        """检查是否需要同步余额"""
        return time.time() - self.last_balance_sync >= BALANCE_SYNC_INTERVAL
    
    # (tracker字段名, 行数据列名)，与原逐字段 tracker.update 映射完全一致
    WARMUP_TRACKER_FIELDS = (
        ('macd15m', 'macd15m'), ('dif15m', 'dif15m'), ('dea15m', 'dea15m'),
        ('macd15m_2', 'macd15m'), ('dif15m_2', 'dif15m'), ('dea15m_2', 'dea15m'),
        ('macd1h', 'macd1h'), ('dif1h', 'dif1h'), ('dea1h', 'dea1h'),
        ('macd1h_2', 'macd1h'), ('dif1h_2', 'dif1h'), ('dea1h_2', 'dea1h'),
        ('macd4h', 'macd4h'), ('dif4h', 'dif4h'), ('dea4h', 'dea4h'),
        ('macd4h_2', 'macd4h'), ('dif4h_2', 'dif4h'), ('dea4h_2', 'dea4h'),
        ('macd1d', 'macd1d'), ('dif1d', 'dif1d'), ('dea1d', 'dea1d'),
        ('macd1d_2', 'macd1d'), ('dif1d_2', 'dif1d'), ('dea1d_2', 'dea1d'),
    )

    def preload_data(self) -> pd.DataFrame:
        """
        预加载最后N条数据用于初始化信号计算器

        Returns:
            DataFrame: 预加载的数据
        """
        preload_count = int(os.environ.get('PRELOAD_COUNT', PRELOAD_COUNT))
        self.logger.info(f"预加载最后 {preload_count} 条数据...")

        with self.engine.connect() as conn:
            query = text(f"""
                SELECT * FROM klines_1m_macd_smooth_ma
                ORDER BY open_time DESC
                LIMIT {preload_count}
            """)
            df = pd.read_sql(query, conn)

        if df.empty:
            self.logger.warning("没有找到预加载数据")
            return df

        # 按时间升序排列
        df = df.sort_values('open_time').reset_index(drop=True)

        self.logger.info(f"预加载了 {len(df)} 条数据")
        self.logger.info(f"  时间范围: {df['open_time'].iloc[0]} ~ {df['open_time'].iloc[-1]}")

        # 记录最后处理的时间（直接使用数据库中的原始格式）
        last_time_raw = df['open_time'].iloc[-1]
        # 直接转换为字符串，保持数据库格式
        self.last_processed_time = str(last_time_raw).replace('T', ' ')[:19]

        self.logger.info(f"  最后处理时间（标准化）: {self.last_processed_time}")

        # 预热信号计算器（批量写入滚动窗口样本，避免每次重算全量 DataFrame）
        start_ts = time.time()
        self.logger.info("预热信号计算器...")
        timestamps = pd.to_datetime(df['open_time'])
        records = df.to_dict('records')
        total = len(records)
        tracker = self.signal_calculator.time_rolling_tracker
        for i, (ts, row_dict) in enumerate(zip(timestamps, records), 1):
            # 只更新移动平均值样本队列，不生成信号
            self._warm_up_signal_calculator(row_dict, ts=ts, _tracker=tracker)

            # 更新价格历史
            close_price = row_dict.get('close', 0)
            if close_price is not None and pd.notna(close_price) and close_price > 0:
                self.price_history.append(close_price)
                if len(self.price_history) > self.max_price_history:
                    self.price_history.pop(0)

            self.prev_row = row_dict
            self.rowList.append(row_dict)
            if i % 2000 == 0 and i < total:
                self.logger.info(f"预热进度: {i}/{total}（已耗时 {time.time() - start_ts:.2f} 秒）")

        self.logger.info(f"✓ 预热完成（耗时 {time.time() - start_ts:.2f} 秒）")
        return df

    def _warm_up_signal_calculator(self, row: Dict, ts=None, _tracker=None):
        """预热信号计算器：直接向 tracker 队列追加样本（与 update 入队副作用完全等价）。

        原实现对每行 24 个指标各调用一次 tracker.update()，每次把全量历史转成
        DataFrame 重算 rolling 均值并丢弃结果，复杂度 O(N^2)，6000 条需 15~40 分钟。
        预热返回值未被使用，最终状态完全由 times/values 队列决定，故直接入队即可。
        """
        if ts is None:
            ts = pd.to_datetime(row.get('open_time'))
        tracker = _tracker if _tracker is not None else self.signal_calculator.time_rolling_tracker

        for field_name, col_name in self.WARMUP_TRACKER_FIELDS:
            if field_name not in tracker.data:
                tracker.init_field(field_name, 60)
            data_dict = tracker.data[field_name]
            data_dict['times'].append(ts)
            data_dict['values'].append(row.get(col_name, 0))
    
    def get_new_data(self) -> List[Dict]:
        """
        获取新数据
        
        Returns:
            List[Dict]: 新数据列表
        """
        if self.last_processed_time is None:
            return []
        
        with self.engine.connect() as conn:
            # 直接使用保存的时间字符串（已经是数据库格式）
            last_time = self.last_processed_time
            
            # 调试：打印查询条件
            # self.logger.debug(f"查询条件: open_time > '{last_time}'")
            
            query = text("""
                SELECT * FROM klines_1m_macd_smooth_ma
                WHERE open_time > :last_time
                ORDER BY open_time ASC
            """)
            result = conn.execute(query, {"last_time": last_time+"+00:00"})
            rows = result.fetchall()
            columns = result.keys()
            
            # 调试：打印查询结果数量
            if rows:
                self.logger.debug(f"查询到 {len(rows)} 条新数据")
        
        if not rows:
            return []
        
        # 转换为字典列表
        new_data = []
        for row in rows:
            row_dict = dict(zip(columns, row))
            new_data.append(row_dict)
        
        return new_data
    
    def process_new_data(self, row: Dict, execute: bool = True):
        """
        处理新数据，执行交易逻辑
        
        使用 TradeEngine.process_tick() 来处理完整的交易逻辑，
        包括开仓、止盈、止损、回撤等。
        
        Args:
            row: 新的K线数据（含指标）
        """
        open_time = row.get('open_time')
        close_price = row.get('close', 0)
        
        self.logger.info(f"[{open_time}] 处理新数据 | 收盘价={close_price:.2f}")

        # 首次处理信号时，输出所有交易参数到日志和飞书
        if not self._params_reported:
            self._params_reported = True
            try:
                self._report_startup_params()
            except Exception as e:
                self.logger.warning(f"输出启动参数报告失败: {e}")

        # 更新价格历史
        if close_price > 0:
            self.price_history.append(close_price)
            if len(self.price_history) > self.max_price_history:
                self.price_history.pop(0)
        
        # 将价格历史转换为 pandas Series（signal_calculator 需要 .iloc 方法）
        state_prices_series = pd.Series(self.price_history) if self.price_history else None
        
        # 计算开仓信号
        signal = self.signal_calculator.calculate_open_signal(
            indicators=row,
            row_prev=self.prev_row,
            row_list=self.rowList,
            state_prices=state_prices_series
        )
        
        if signal:
            self.logger.info(f"🎯 检测到{signal.side}信号: {signal.reason}")
            if signal.details:
                self.logger.info(f"   详情: {signal.details}")
        
        # 使用 TradeEngine.process_tick() 处理完整的交易逻辑
        # 包括：开仓、止盈、止损、回撤、超时检查
        # V5 历史只保存币本位数据。
        if self.um is None:
            if execute:
                self.trade_engine.process_tick(ts=pd.to_datetime(open_time), row=row, signal=signal)
            else:
                # 积压历史行不做任何交易处理（不开仓、不拿历史价触发止盈止损平仓），
                # 上面的 calculate_open_signal 已照常更新滚动均值与价格窗口
                self.logger.info(
                    f"积压历史行跳过交易处理 | {open_time} 收盘价={close_price:.2f}"
                )
        elif signal and signal.action == "open":
            self.um.offer_signal(
                start=int(pd.to_datetime(open_time, utc=True).value // 1_000_000),
                side=signal.side, reason=signal.reason, signal_close=str(close_price),
                indicators={k: row.get(k) for k in ("macd4h", "dif4h", "macd1h", "macd15m")},
            )
        
        # 更新前一行数据
        self.prev_row = row
        self.rowList.append(row)
        # 保存时间，直接使用原始格式并标准化
        self.last_processed_time = str(open_time).replace('T', ' ')[:19]
        self.logger.debug(f"更新 last_processed_time = {self.last_processed_time}")
    
    def _plan_process_rows(self, new_data: List[Dict]) -> List[tuple]:
        """规划本批行的处理方式：返回 (row, 是否执行交易) 列表。

        币本位主循环同步处理，挂单未成交等阻塞恢复后可能一次取回多行积压数据。
        积压历史行不做任何交易处理（不补开仓、不拿历史价触发平仓），只补齐信号滚动窗口；
        只对最新一行按最新收盘价执行一次完整 process_tick 判断（持仓管理 + 开仓）。
        U 本位为异步执行器，offer_signal 只保留最新一根候选，保持逐行原样处理。
        """
        if self.um is None and len(new_data) > 1:
            return [(row, False) for row in new_data[:-1]] + [(new_data[-1], True)]
        return [(row, True) for row in new_data]

    def run(self):
        if self.um:
            self.um.start()
        try:
            self._run()
        finally:
            if self.um:
                self.um.stop()

    def _export_params(self):
        if self.um:
            path = self.um.settings.path
            SignalCalculator.export_signal_params(str(path.with_name(path.stem + "_params.json")))
        else:
            SignalCalculator.export_signal_params()

    def _ensure_db_integrity(self):
        """启动信号循环前检查信号库完整性与 K 线连续性，不连续/滞后先自动修复。

        修复未通过时周期重试（期间 U 本位 run_orders 线程仍在独立保护已有仓位），
        确保不会拿断档或陈旧的指标数据生成开仓信号。
        """
        if os.environ.get('SKIP_DB_INTEGRITY_CHECK', '0').strip().lower() in ('1', 'true', 'yes'):
            self.logger.warning('SKIP_DB_INTEGRITY_CHECK 已开启，跳过启动数据库完整性检查')
            return

        from data.startup_db_integrity import StartupDBIntegrityChecker, resolve_sqlite_path

        db_uri = os.environ.get('DB_URI') or 'sqlite:///data/klines.db'
        db_path = resolve_sqlite_path(db_uri)
        if db_path is None:
            self.logger.warning('DB_URI=%s 非本地 SQLite，跳过启动自动完整性修复（请人工保证数据连续）', db_uri)
            return

        preload_count = int(os.environ.get('PRELOAD_COUNT', PRELOAD_COUNT))
        check_minutes = int(os.environ.get('DB_INTEGRITY_CHECK_MINUTES', max(12000, preload_count * 2)))
        stale_minutes = int(os.environ.get('DB_INTEGRITY_STALE_MINUTES', '5'))
        retry_seconds = max(5, int(os.environ.get('DB_INTEGRITY_RETRY_SECONDS', '30')))
        checker = StartupDBIntegrityChecker(
            db_path,
            symbol=os.environ.get('SYMBOL', 'BTCUSD_PERP') or 'BTCUSD_PERP',
            check_minutes=check_minutes,
            stale_minutes=stale_minutes,
        )

        last_alert = None
        attempt = 0
        while True:
            attempt += 1
            try:
                ok, actions, msg = checker.check_and_repair()
            except Exception as exc:
                self.logger.exception('启动数据库完整性检查/修复出现异常')
                ok, actions, msg = False, [], f'{type(exc).__name__}: {exc}'
            if ok:
                return

            self.logger.error(
                '信号数据库完整性校验未通过（第 %d 次），%d 秒后重试（期间已有持仓继续由执行线程保护）: %s',
                attempt, retry_seconds, msg,
            )
            now_mono = time.monotonic()
            if last_alert is None or now_mono - last_alert >= 300:
                last_alert = now_mono
                try:
                    self.feishu_bot.send_message(
                        f'交易启动前数据库完整性异常，正在自动修复重试中（第 {attempt} 次）\n原因: {msg}',
                        category='alert',
                    )
                except Exception:
                    pass
            time.sleep(retry_seconds)

    def _run(self):
        """运行交易循环"""
        self.logger.info("=" * 60)
        self.logger.info("启动数据驱动交易系统")
        self.logger.info(f"启动时间: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
        self.logger.info("=" * 60)

        # 启动完整性检查：不连续/滞后先修复，通过后再预热
        self._ensure_db_integrity()

        # 预加载数据
        self.preload_data()

        # 预热完成后立即输出一次启动参数报告（受 FEISHU_NOTIFY_PARAMS 控制；未开启飞书时只写日志）
        if not getattr(self, '_params_reported', False):
            self._params_reported = True
            self._report_startup_params()

        # 首次同步余额
        if self.um:
            self.um.warmed.set()
        else:
            self.sync_balance()

        # 启动时导出运行时参数（供Web读取）
        try:
            self._export_params()
            self.logger.info("已导出当前执行环境参数")
        except Exception as e:
            self.logger.warning(f"导出运行时参数失败: {e}")

        self.logger.info("开始监控数据库...")
        self.logger.info(f"最后处理时间: {self.last_processed_time}")
        self.logger.info("按 Ctrl+C 停止")

        last_loop_alert = None
        try:
            while True:
                try:
                    # 获取新数据
                    new_data = self.get_new_data()

                    if new_data:
                        self.logger.info(f"发现 {len(new_data)} 条新数据")
                        plan = self._plan_process_rows(new_data)
                        if self.um is None and len(new_data) > 1:
                            self.logger.warning(
                                f"检测到 {len(new_data)} 根积压K线（{new_data[0].get('open_time')} ~ "
                                f"{new_data[-1].get('open_time')}），历史行跳过，仅对最新一行判断"
                            )
                        for row, execute in plan:
                            self.process_new_data(row, execute=execute)

                    # 定时同步余额
                    if self.um is None and self._should_sync_balance():
                        self.sync_balance()

                    # 检查交易参数热更新（内部自带 60 秒节流）
                    if self.config_reloader.check_and_reload():
                        # 热更新后重新导出运行时参数（供Web读取）
                        try:
                            self._export_params()
                        except Exception:
                            pass
                except Exception as exc:
                    # 信号源/指标数据异常不能拖垮整个进程（避免连带中断 U 本位持仓保护线程）
                    self.logger.exception(f"信号循环本轮异常（跳过本轮，继续运行）: {exc}")
                    now_mono = time.monotonic()
                    if last_loop_alert is None or now_mono - last_loop_alert >= 300:
                        last_loop_alert = now_mono
                        try:
                            self.feishu_bot.send_message(
                                f'信号读取/计算异常，暂停新开信号推送，持仓保护继续运行: {type(exc).__name__}: {exc}',
                                category='alert',
                            )
                        except Exception:
                            pass
                finally:
                    # 等待下一次轮询
                    time.sleep(POLL_INTERVAL)

        except KeyboardInterrupt:
            self.logger.info("\n停止交易系统")
            if self.um is None:
                self._print_summary()
    
    def _print_summary(self):
        """打印交易统计"""
        self.logger.info("=" * 60)
        self.logger.info("交易统计")
        self.logger.info("=" * 60)
        
        # 持仓统计
        self.logger.info(f"当前持仓: {len(self.trade_engine.positions)}")
        for pos in self.trade_engine.positions:
            self.logger.info(f"  - {pos.side} | 入场={pos.entry_price:.2f} | 数量={pos.contracts}")
        
        # 交易记录
        self.logger.info(f"总交易次数: {len(self.trade_engine.trades)}")
        
        # 盈亏统计
        total_pnl = sum(t.net_pnl for t in self.trade_engine.trades)
        self.logger.info(f"总盈亏: {total_pnl:.6f} BTC")
        
        # 最终余额
        self.sync_balance()
        self.logger.info(f"最终余额: {self.current_balance:.6f} BTC")


def parse_args(argv=None):
    """解析命令行参数。"""
    parser = argparse.ArgumentParser(description="数据驱动模拟盘交易系统")
    parser.add_argument(
        "--live",
        action="store_true",
        help="使用实盘（默认使用测试网）"
    )
    parser.add_argument(
        "--preload",
        type=int,
        default=6000,
        help="预加载数据条数（默认6000）"
    )
    parser.add_argument(
        "--silent-startup",
        action="store_true",
        help="静默启动，不发送启动阶段飞书通知"
    )
    parser.add_argument(
        "--coin-only",
        action="store_true",
        help="币本位单元专用：TRADE_MARKET 非 COIN_M 时拒绝启动"
    )
    parser.add_argument(
        "--um-only",
        action="store_true",
        help="U 本位单元专用：TRADE_MARKET 非 USD_M 时拒绝启动"
    )
    parser.add_argument(
        "--push-freq",
        choices=['high', 'low'],
        default=None,
        help="飞书推送频次: high=高频(全部推送，默认), low=低频(止盈回撤+平仓止损+交易报告+系统启动+异常告警)"
    )
    return parser.parse_args(argv)


def main(argv=None):
    """主函数"""
    args = parse_args(argv)

    global PRELOAD_COUNT
    PRELOAD_COUNT = args.preload

    # 单元与市场必须匹配，避免币本位进程误跑 U 本位（或反之）
    market = os.environ.get("TRADE_MARKET", "COIN_M")
    if args.coin_only and args.um_only:
        logger.error("--coin-only 与 --um-only 不能同时使用")
        raise SystemExit(3)
    if args.coin_only and market != "COIN_M":
        logger.error(
            "币本位单元检测到 TRADE_MARKET=%s，拒绝启动。"
            "U 本位请使用 db-driven-trading-usdm.service，切换步骤见 docs/usdm-runbook.md",
            market,
        )
        raise SystemExit(3)
    if args.um_only and market != "USD_M":
        logger.error(
            "U 本位单元检测到 TRADE_MARKET=%s，拒绝启动。"
            "请检查 .env.usdm 是否已配置 TRADE_MARKET=USD_M",
            market,
        )
        raise SystemExit(3)

    # 推送频次：启动参数优先于环境变量，需在创建任何 FeishuBot 之前设置
    if args.push_freq:
        config.FEISHU_PUSH_FREQ = args.push_freq
        logger.info(f"飞书推送频次: {args.push_freq} ({'全部推送' if args.push_freq == 'high' else '止盈回撤+平仓止损+交易报告+系统启动+异常告警'})")
    # 创建交易器
    trader = DBDrivenTrader(
        use_testnet=not args.live,
        silent_startup=args.silent_startup,
    )
    
    # 运行
    try:
        trader.run()
    except Exception:
        logger.exception("交易系统异常退出")
        raise


if __name__ == "__main__":
    main()
