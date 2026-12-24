#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
配置管理模块
"""

import json
import os
from pathlib import Path
from typing import Any, Dict


def _safe_int(value: str, default: int) -> int:
    """Parse an integer without letting a bad env value break the process."""
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


class Config:
    """配置管理类"""

    _instance = None
    _initialized = False

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if Config._initialized:
            return

        # 基础路径
        self.base_dir = Path(__file__).parent.parent
        self.data_dir = self.base_dir / 'data'
        self.config_file = self.base_dir / 'config.json'

        # 确保数据目录存在
        self.data_dir.mkdir(exist_ok=True)

        # 加载配置
        self._load_config()
        self._load_env()

        Config._initialized = True

    def _load_config(self):
        """从JSON文件加载配置"""
        if self.config_file.exists():
            with open(self.config_file, 'r', encoding='utf-8') as f:
                self.config_data = json.load(f)
        else:
            self.config_data = {}

    def _load_env(self):
        """加载环境变量"""
        # 数据库配置
        self.DB_PATH = os.getenv('DB_PATH', str(self.data_dir / 'klines.db'))
        self.HIST_DB_PATH = os.getenv('HIST_DB_PATH', str(self.data_dir / 'klines.db'))  # 历史数据也在data/klines.db
        self.HIST_TABLE = os.getenv('HIST_TABLE', 'klines_1m')
        self.SIM_LOG_TABLE = os.getenv('SIM_LOG_TABLE', 'sim_log')
        self.MACD_OUTPUT_TABLE = os.getenv('MACD_OUTPUT_TABLE', 'klines_1m_macd_calc')

        # Binance API
        # 测试网API密钥
        self.BINANCE_TESTNET_API_KEY = os.getenv(
            'BINANCE_TESTNET_API_KEY', ''
        )
        self.BINANCE_TESTNET_API_SECRET = os.getenv(
            'BINANCE_TESTNET_API_SECRET', ''
        )

        # 实盘API密钥
        self.BINANCE_LIVE_API_KEY = os.getenv(
            'BINANCE_LIVE_API_KEY', ''
        )
        self.BINANCE_LIVE_API_SECRET = os.getenv(
            'BINANCE_LIVE_API_SECRET', ''
        )

        # 当前使用的API密钥（根据BINANCE_TESTNET自动选择）
        self.BINANCE_API_KEY = os.getenv('BINANCE_API_KEY', '')
        self.BINANCE_API_SECRET = os.getenv('BINANCE_API_SECRET', '')
        self.BINANCE_TESTNET = os.getenv('BINANCE_TESTNET', '1').lower() in ('1', 'true', 'yes')
        self.BINANCE_PROXY = os.getenv('BINANCE_PROXY', '')

        # 交易所配置 - 新增
        # 可选值: MOCK_LOCAL, BINANCE_TESTNET, BINANCE_LIVE
        # 如果不设置，则根据 REPLAY_MODE 和 BINANCE_TESTNET 自动检测
        self.EXCHANGE_TYPE = os.getenv('EXCHANGE_TYPE', '')

        # 本地虚拟币安API服务器配置
        self.MOCK_SERVER_HOST = os.getenv('MOCK_SERVER_HOST', '127.0.0.1')
        self.MOCK_SERVER_PORT = int(os.getenv('MOCK_SERVER_PORT', '8080'))
        self.MOCK_SERVER_ENABLED = os.getenv('MOCK_SERVER_ENABLED', '0').lower() in ('1', 'true', 'yes')

        # 交易对
        self.SYMBOL = os.getenv('SYMBOL', 'BTCUSD_PERP')
        self.TRADE_MARKET = os.getenv('TRADE_MARKET', 'COIN_M')
        self.TRADE_SYMBOL = os.getenv('TRADE_SYMBOL', self.SYMBOL)

        # U 本位执行配置（仅 TRADE_MARKET=USD_M 时生效，启动时冻结，不参与热更新）
        self.MARGIN_ASSET = os.getenv('MARGIN_ASSET', '')
        self.UM_MODE = os.getenv('UM_MODE', '')
        self.UM_ACCOUNT_ID = os.getenv('UM_ACCOUNT_ID', '')
        self.UM_TP_SL_BASE = os.getenv('UM_TP_SL_BASE', 'FILL_AVG')
        self.UM_ENTRY_TTL_SECONDS = _safe_int(os.getenv('UM_ENTRY_TTL_SECONDS', '10'), 10)
        self.UM_MAX_NOTIONAL_USDT = os.getenv('UM_MAX_NOTIONAL_USDT', '')

        # 模式
        self.REPLAY_MODE = os.getenv('REPLAY_MODE', '1').lower() in ('1', 'true', 'yes')  # 默认为回测模式
        self.DB_SIM_MODE = os.getenv('DB_SIM_MODE', '1').lower() in ('1', 'true', 'yes')  # 默认为数据库模拟
        self.REPLAY_START = os.getenv('REPLAY_START', '2024-01-01 00:00:00')
        self.REPLAY_END = os.getenv('REPLAY_END', '2024-01-03 23:59:59')
        self.REPLAY_WARM_DAYS = int(os.getenv('REPLAY_WARM_DAYS', '200'))  # 至少200天以支持1天MACD
        self.REPLAY_CHUNK = int(os.getenv('REPLAY_CHUNK', '2000'))

        # 数据获取
        self.KLINE_INTERVAL = os.getenv('KLINE_INTERVAL', '1m')
        self.KLINE_LIMIT = int(os.getenv('KLINE_LIMIT', '1000'))

        # 指标计算
        self.MACD_FAST = int(os.getenv('MACD_FAST', '12'))
        self.MACD_SLOW = int(os.getenv('MACD_SLOW', '26'))
        self.MACD_SIGNAL = int(os.getenv('MACD_SIGNAL', '9'))

        # 仓位配置
        self.POSITION_BTC = float(os.getenv('POSITION_BTC', '1.0'))
        self.CONTRACT_NOTIONAL = float(os.getenv('CONTRACT_NOTIONAL', '100'))
        self.LEVERAGE = float(os.getenv('LEVERAGE', '3'))

        # V5 T0参数 - 15分钟
        self.T0_HIST15_LIMIT = float(os.getenv('T0_HIST15_LIMIT', '9999'))
        self.T0_HIST15_LIMIT_MIN = float(os.getenv('T0_HIST15_LIMIT_MIN', '0'))
        self.T0_DIF15_LIMIT = float(os.getenv('T0_DIF15_LIMIT', '1000'))
        self.T0_DIF15_LIMIT_MIN = float(os.getenv('T0_DIF15_LIMIT_MIN', '-9999'))

        # V5 T0参数 - 1小时
        self.T0_HIST1H_LIMIT = float(os.getenv('T0_HIST1H_LIMIT', '9999'))
        self.T0_HIST1H_LIMIT_MIN = float(os.getenv('T0_HIST1H_LIMIT_MIN', '0'))
        self.T0_DIF1H_LIMIT = float(os.getenv('T0_DIF1H_LIMIT', '1000'))
        self.T0_DIF1H_LIMIT_MIN = float(os.getenv('T0_DIF1H_LIMIT_MIN', '-9999'))

        # V5 T0参数 - 4小时
        self.T0_HIST4_LIMIT = float(os.getenv('T0_HIST4_LIMIT', '9999'))
        self.T0_HIST4_LIMIT_MIN = float(os.getenv('T0_HIST4_LIMIT_MIN', '0'))
        self.T0_DIF4_LIMIT = float(os.getenv('T0_DIF4_LIMIT', '1000'))
        self.T0_DIF4_LIMIT_MIN = float(os.getenv('T0_DIF4_LIMIT_MIN', '-9999'))

        # V5 T0参数 - 1天
        self.T0_HIST1D_LIMIT = float(os.getenv('T0_HIST1D_LIMIT', '9999'))
        self.T0_HIST1D_LIMIT_MIN = float(os.getenv('T0_HIST1D_LIMIT_MIN', '-9999'))
        self.T0_DIF1D_LIMIT = float(os.getenv('T0_DIF1D_LIMIT', '9999'))
        self.T0_DIF1D_LIMIT_MIN = float(os.getenv('T0_DIF1D_LIMIT_MIN', '-9999'))

        # V5 T0参数 - J指标（多）
        self.T0_J15M_LIMIT = float(os.getenv('T0_J15M_LIMIT', '999'))
        self.T0_J1H_LIMIT = float(os.getenv('T0_J1H_LIMIT', '999'))
        self.T0_J4H_LIMIT = float(os.getenv('T0_J4H_LIMIT', '113'))

        # V5 T0参数 - J指标（空）
        self.T0_J15M_LIMIT_KONG = float(os.getenv('T0_J15M_LIMIT_KONG', '-999'))
        self.T0_J1H_LIMIT_KONG = float(os.getenv('T0_J1H_LIMIT_KONG', '-999'))
        self.T0_J4H_LIMIT_KONG = float(os.getenv('T0_J4H_LIMIT_KONG', '-13'))

        # V5 均值参数 - 第一组 (15分钟)
        self.MEANS_HIST15_COUNT = int(os.getenv('MEANS_HIST15_COUNT', '5'))
        self.HIST15_MEANS_LIMIT = float(os.getenv('HIST15_MEANS_LIMIT', '1'))
        self.MEANS_DIF15_COUNT = int(os.getenv('MEANS_DIF15_COUNT', '5'))
        self.DIF15_MEANS_LIMIT = float(os.getenv('DIF15_MEANS_LIMIT', '1'))
        self.MEANS_DEA15_COUNT = int(os.getenv('MEANS_DEA15_COUNT', '5'))
        self.DEA15_MEANS_LIMIT = float(os.getenv('DEA15_MEANS_LIMIT', '1'))

        # V5 均值参数 - 第一组 (1小时)
        self.MEANS_HIST1H_COUNT = int(os.getenv('MEANS_HIST1H_COUNT', '5'))
        self.HIST1H_MEANS_LIMIT = float(os.getenv('HIST1H_MEANS_LIMIT', '1'))
        self.MEANS_DIF1H_COUNT = int(os.getenv('MEANS_DIF1H_COUNT', '5'))
        self.DIF1H_MEANS_LIMIT = float(os.getenv('DIF1H_MEANS_LIMIT', '1'))
        self.MEANS_DEA1H_COUNT = int(os.getenv('MEANS_DEA1H_COUNT', '5'))
        self.DEA1H_MEANS_LIMIT = float(os.getenv('DEA1H_MEANS_LIMIT', '1'))

        # V5 均值参数 - 第一组 (4小时)
        self.MEANS_HIST4_COUNT = int(os.getenv('MEANS_HIST4_COUNT', '5'))
        self.HIST4_MEANS_LIMIT = float(os.getenv('HIST4_MEANS_LIMIT', '1'))
        self.MEANS_DIF4_COUNT = int(os.getenv('MEANS_DIF4_COUNT', '5'))
        self.DIF4_MEANS_LIMIT = float(os.getenv('DIF4_MEANS_LIMIT', '1'))
        self.MEANS_DEA4_COUNT = int(os.getenv('MEANS_DEA4_COUNT', '5'))
        self.DEA4_MEANS_LIMIT = float(os.getenv('DEA4_MEANS_LIMIT', '1'))

        # V5 均值参数 - 第一组 (1天)
        self.MEANS_HIST1D_COUNT = int(os.getenv('MEANS_HIST1D_COUNT', '360'))
        self.HIST1D_MEANS_LIMIT = float(os.getenv('HIST1D_MEANS_LIMIT', '0'))
        self.MEANS_DIF1D_COUNT = int(os.getenv('MEANS_DIF1D_COUNT', '0'))
        self.DIF1D_MEANS_LIMIT = float(os.getenv('DIF1D_MEANS_LIMIT', '0'))
        self.MEANS_DEA1D_COUNT = int(os.getenv('MEANS_DEA1D_COUNT', '0'))
        self.DEA1D_MEANS_LIMIT = float(os.getenv('DEA1D_MEANS_LIMIT', '0'))

        # V5 均值参数 - 第二组 (15分钟)
        self.MEANS_HIST15_COUNT_2 = int(os.getenv('MEANS_HIST15_COUNT_2', '10'))
        self.HIST15_MEANS_LIMIT_2 = float(os.getenv('HIST15_MEANS_LIMIT_2', '1'))
        self.MEANS_DIF15_COUNT_2 = int(os.getenv('MEANS_DIF15_COUNT_2', '30'))
        self.DIF15_MEANS_LIMIT_2 = float(os.getenv('DIF15_MEANS_LIMIT_2', '1'))
        self.MEANS_DEA15_COUNT_2 = int(os.getenv('MEANS_DEA15_COUNT_2', '10'))
        self.DEA15_MEANS_LIMIT_2 = float(os.getenv('DEA15_MEANS_LIMIT_2', '1'))

        # V5 均值参数 - 第二组 (1小时)
        self.MEANS_HIST1H_COUNT_2 = int(os.getenv('MEANS_HIST1H_COUNT_2', '10'))
        self.HIST1H_MEANS_LIMIT_2 = float(os.getenv('HIST1H_MEANS_LIMIT_2', '1'))
        self.MEANS_DIF1H_COUNT_2 = int(os.getenv('MEANS_DIF1H_COUNT_2', '10'))
        self.DIF1H_MEANS_LIMIT_2 = float(os.getenv('DIF1H_MEANS_LIMIT_2', '1'))
        self.MEANS_DEA1H_COUNT_2 = int(os.getenv('MEANS_DEA1H_COUNT_2', '15'))
        self.DEA1H_MEANS_LIMIT_2 = float(os.getenv('DEA1H_MEANS_LIMIT_2', '1'))

        # V5 均值参数 - 第二组 (4小时)
        self.MEANS_HIST4_COUNT_2 = int(os.getenv('MEANS_HIST4_COUNT_2', '10'))
        self.HIST4_MEANS_LIMIT_2 = float(os.getenv('HIST4_MEANS_LIMIT_2', '1'))
        self.MEANS_DIF4_COUNT_2 = int(os.getenv('MEANS_DIF4_COUNT_2', '10'))
        self.DIF4_MEANS_LIMIT_2 = float(os.getenv('DIF4_MEANS_LIMIT_2', '1'))
        self.MEANS_DEA4_COUNT_2 = int(os.getenv('MEANS_DEA4_COUNT_2', '10'))
        self.DEA4_MEANS_LIMIT_2 = float(os.getenv('DEA4_MEANS_LIMIT_2', '-3'))

        # V5 均值参数 - 第二组 (1天)
        self.MEANS_HIST1D_COUNT_2 = int(os.getenv('MEANS_HIST1D_COUNT_2', '0'))
        self.HIST1D_MEANS_LIMIT_2 = float(os.getenv('HIST1D_MEANS_LIMIT_2', '0'))
        self.MEANS_DIF1D_COUNT_2 = int(os.getenv('MEANS_DIF1D_COUNT_2', '120'))
        self.DIF1D_MEANS_LIMIT_2 = float(os.getenv('DIF1D_MEANS_LIMIT_2', '0'))
        self.MEANS_DEA1D_COUNT_2 = int(os.getenv('MEANS_DEA1D_COUNT_2', '0'))
        self.DEA1D_MEANS_LIMIT_2 = float(os.getenv('DEA1D_MEANS_LIMIT_2', '0'))

        # V5 均值参数 - 第三组 (1天)
        # 对齐 bigtree/macd_refactor.py: MEANS_DEA1D_COUNT_3 / DEA1D_MEANS_LIMIT_3
        # COUNT=0 表示该组不参与开仓判定（bigtree 默认即 0）
        self.MEANS_DEA1D_COUNT_3 = int(os.getenv('MEANS_DEA1D_COUNT_3', '0'))
        self.DEA1D_MEANS_LIMIT_3 = float(os.getenv('DEA1D_MEANS_LIMIT_3', '999'))

        # ========== V5.0 完整参数集 ==========

        # T1参数 (T0变体)
        self.T1_T0_HIST_CHANGE = float(os.getenv('T1_T0_HIST_CHANGE', '15'))
        self.T1_T0_DIF_CHANGE = float(os.getenv('T1_T0_DIF_CHANGE', '15'))
        self.T1_T0_DEA_CHANGE = float(os.getenv('T1_T0_DEA_CHANGE', '-9999'))
        self.T1_T0_HIST_LIMIT = float(os.getenv('T1_T0_HIST_LIMIT', '-9999'))
        self.T1_HIST15_LIMIT = float(os.getenv('T1_HIST15_LIMIT', '30'))
        self.T1_HIST15_MAX = float(os.getenv('T1_HIST15_MAX', '50'))
        self.T1_DIF4_LIMIT = float(os.getenv('T1_DIF4_LIMIT', '1200'))
        self.T0_DEA4_LIMIT = float(os.getenv('T0_DEA4_LIMIT', '-9999'))
        self.T0_HIST15_COUNT = int(os.getenv('T0_HIST15_COUNT', '7'))
        self.T0_HIST15_LIMIT_MAX = float(os.getenv('T0_HIST15_LIMIT_MAX', '-9999'))

        # 价格变化参数
        self.PRICE_CHANGE_LIMIT = float(os.getenv('PRICE_CHANGE_LIMIT', '0.02'))
        self.PRICE_CHANGE_COUNT = int(os.getenv('PRICE_CHANGE_COUNT', '5'))
        self.PRICE_CHANGE_LIMIT_B = float(os.getenv('PRICE_CHANGE_LIMIT_B', '0.025'))
        self.PRICE_CHANGE_COUNT_B = int(os.getenv('PRICE_CHANGE_COUNT_B', '10'))
        self.PRICE_CHANGE_LIMIT_C = float(os.getenv('PRICE_CHANGE_LIMIT_C', '0.03'))
        self.PRICE_CHANGE_COUNT_C = int(os.getenv('PRICE_CHANGE_COUNT_C', '60'))
        self.PRICE_CHANGE_LIMIT_D = float(os.getenv('PRICE_CHANGE_LIMIT_D', '0.01'))
        self.PRICE_CHANGE_COUNT_D = int(os.getenv('PRICE_CHANGE_COUNT_D', '0'))
        self.PRICE_CHANGE_LIMIT_E = float(os.getenv('PRICE_CHANGE_LIMIT_E', '0.01'))
        self.PRICE_CHANGE_COUNT_E = int(os.getenv('PRICE_CHANGE_COUNT_E', '0'))
        # F/G组: 新增测试组，默认0=关闭，等待热更新打开
        self.PRICE_CHANGE_LIMIT_F = float(os.getenv('PRICE_CHANGE_LIMIT_F', '0'))
        self.PRICE_CHANGE_COUNT_F = int(os.getenv('PRICE_CHANGE_COUNT_F', '0'))
        self.PRICE_CHANGE_LIMIT_G = float(os.getenv('PRICE_CHANGE_LIMIT_G', '0'))
        self.PRICE_CHANGE_COUNT_G = int(os.getenv('PRICE_CHANGE_COUNT_G', '0'))
        self.PRICE_CHANGE_MODE = os.getenv('PRICE_CHANGE_MODE', 'group')
        self.PRICE_CHANGE_FUNC_WINDOW_MIN = int(os.getenv('PRICE_CHANGE_FUNC_WINDOW_MIN', '5'))
        self.PRICE_CHANGE_FUNC_WINDOW_MAX = int(os.getenv('PRICE_CHANGE_FUNC_WINDOW_MAX', '20'))
        self.PRICE_CHANGE_FUNC_STEPS = int(os.getenv('PRICE_CHANGE_FUNC_STEPS', '10'))
        # 函数模式下价格变化阈值的计算表达式（可用变量: window_size；可用函数: log）
        # 仅允许 数字 / window_size / + - * / ** / 括号 / log，保存时做 AST 白名单校验
        self.PRICE_CHANGE_FUNC_EXPRESSION = os.getenv(
            'PRICE_CHANGE_FUNC_EXPRESSION',
            '0.003584 * window_size ** 0.261502 * log(window_size) ** 0.808209',
        )
        self.M_PRICE_CHANGE = float(os.getenv('M_PRICE_CHANGE', '0.0025'))
        self.M_PRICE_CHANGE_MINUTES = int(os.getenv('M_PRICE_CHANGE_MINUTES', '1'))    # A组回溯分钟数，1=前一分钟，2=前两分钟，以此类推
        self.M_PRICE_CHANGE_B = float(os.getenv('M_PRICE_CHANGE_B', '0.013'))        # B组: 分钟前后价格变化率，防止插针。
        self.M_PRICE_CHANGE_MINUTES_B = int(os.getenv('M_PRICE_CHANGE_MINUTES_B', '5'))  # B组回溯分钟数
        self.M_PRICE_CHANGE_C = float(os.getenv('M_PRICE_CHANGE_C', '0.007'))        # C组: 分钟前后价格变化率，防止插针。
        self.M_PRICE_CHANGE_MINUTES_C = int(os.getenv('M_PRICE_CHANGE_MINUTES_C', '3'))  # C组回溯分钟数
        self.M_PRICE_CHANGE_D = float(os.getenv('M_PRICE_CHANGE_D', '0.9999'))        # D组: 分钟前后价格变化率
        self.M_PRICE_CHANGE_MINUTES_D = int(os.getenv('M_PRICE_CHANGE_MINUTES_D', '30'))  # D组回溯分钟数
        self.M_PRICE_CHANGE_E = float(os.getenv('M_PRICE_CHANGE_E', '0.9999'))        # E组: 分钟前后价格变化率
        self.M_PRICE_CHANGE_MINUTES_E = int(os.getenv('M_PRICE_CHANGE_MINUTES_E', '60'))  # E组回溯分钟数
        # F/G组: 新增测试组，默认0=关闭，等待热更新打开
        self.M_PRICE_CHANGE_F = float(os.getenv('M_PRICE_CHANGE_F', '0'))            # F组: 分钟前后价格变化率
        self.M_PRICE_CHANGE_MINUTES_F = int(os.getenv('M_PRICE_CHANGE_MINUTES_F', '0'))  # F组回溯分钟数
        self.M_PRICE_CHANGE_G = float(os.getenv('M_PRICE_CHANGE_G', '0'))            # G组: 分钟前后价格变化率
        self.M_PRICE_CHANGE_MINUTES_G = int(os.getenv('M_PRICE_CHANGE_MINUTES_G', '0'))  # G组回溯分钟数

        # 安全范围检查（对齐 V5.0）：价格从前期锚点M摆动≥swing后又弹回M±near内时放弃追多（空头镜像）。
        # 共 A/B/C 三组，同判断逻辑；每组内任一参数<=0该组关闭；所有启用的组都通过才放行
        # 默认0=关闭，等待热更新打开
        self.SAFE_RANGE_WINDOW_HOURS = float(os.getenv('SAFE_RANGE_WINDOW_HOURS', '0'))    # A组：向前回溯窗口（小时）
        self.SAFE_RANGE_SWING_RATIO = float(os.getenv('SAFE_RANGE_SWING_RATIO', '0'))      # A组：摆动幅度（找低点L和高点H的比例）
        self.SAFE_RANGE_NEAR_RATIO = float(os.getenv('SAFE_RANGE_NEAR_RATIO', '0'))        # A组：锚定点M附近的判定范围（小数，0.001 表示 ±0.1%）
        self.SAFE_RANGE_WINDOW_HOURS_B = float(os.getenv('SAFE_RANGE_WINDOW_HOURS_B', '0'))  # B组：向前回溯窗口（小时）
        self.SAFE_RANGE_SWING_RATIO_B = float(os.getenv('SAFE_RANGE_SWING_RATIO_B', '0'))    # B组：摆动幅度
        self.SAFE_RANGE_NEAR_RATIO_B = float(os.getenv('SAFE_RANGE_NEAR_RATIO_B', '0'))      # B组：锚定点附近范围
        self.SAFE_RANGE_WINDOW_HOURS_C = float(os.getenv('SAFE_RANGE_WINDOW_HOURS_C', '0'))  # C组：向前回溯窗口（小时）
        self.SAFE_RANGE_SWING_RATIO_C = float(os.getenv('SAFE_RANGE_SWING_RATIO_C', '0'))    # C组：摆动幅度
        self.SAFE_RANGE_NEAR_RATIO_C = float(os.getenv('SAFE_RANGE_NEAR_RATIO_C', '0'))      # C组：锚定点附近范围

        # 安全范围模式：group=A/B/C固定组；linear=按小时线性切分，全部档位通过才放行
        self.SAFE_RANGE_MODE = os.getenv('SAFE_RANGE_MODE', 'group')
        self.SAFE_RANGE_LINEAR_HOURS = int(os.getenv('SAFE_RANGE_LINEAR_HOURS', '100'))
        self.SAFE_RANGE_LINEAR_A = float(os.getenv('SAFE_RANGE_LINEAR_A', '1800'))
        self.SAFE_RANGE_LINEAR_B = float(os.getenv('SAFE_RANGE_LINEAR_B', '36000'))

        # 整数关口过滤
        self.ROUND_LEVEL_STEP = int(os.getenv('ROUND_LEVEL_STEP', '10000'))
        self.ROUND_LEVEL_DEV_RATIO = float(os.getenv('ROUND_LEVEL_DEV_RATIO', '0'))
        self.ROUND_LEVEL_SINGLE_SIDE = os.getenv('ROUND_LEVEL_SINGLE_SIDE', 'true').lower() in ('1', 'true', 'yes')

        # 15m ATR14 / 当前1m收盘价上限（0.01=1%），<=0关闭；启用后数据无效时不开仓
        self.ATR14_15M_CLOSE_RATIO_LIMIT = float(os.getenv('ATR14_15M_CLOSE_RATIO_LIMIT', '0'))

        # ===== 开仓叠加过滤（移植自 bigtree overlay_entries_pass / range_volume_filter_pass）=====
        # BB: 典型价格偏离带内的成交量占比过滤
        self.BB_ENABLED = os.getenv('BB_ENABLED', 'false').lower() in ('1', 'true', 'yes')
        self.BB_MINUTES = int(os.getenv('BB_MINUTES', '1440'))
        self.BB_BAND = float(os.getenv('BB_BAND', '0.01'))
        self.BB_CAP = float(os.getenv('BB_CAP', '0.29'))

        # CCC: 相邻量能腿过滤
        self.CCC_ENABLED = os.getenv('CCC_ENABLED', 'false').lower() in ('1', 'true', 'yes')
        self.CCC_DAY_MINUTES = int(os.getenv('CCC_DAY_MINUTES', '1800'))
        self.CCC_MINUTES = int(os.getenv('CCC_MINUTES', '15'))
        self.CCC_POSITION = float(os.getenv('CCC_POSITION', '0.95'))
        self.CCC_VOLUME = float(os.getenv('CCC_VOLUME', '1.25'))
        self.CCC_PROGRESS = float(os.getenv('CCC_PROGRESS', '0.75'))

        # 区间边缘缩量过滤
        self.RANGE_VOLUME_FILTER_ENABLED = os.getenv(
            'RANGE_VOLUME_FILTER_ENABLED', 'false').lower() in ('1', 'true', 'yes')
        self.RANGE_LOOKBACK_HOURS = float(os.getenv('RANGE_LOOKBACK_HOURS', '24'))
        self.RANGE_POSITION_THRESHOLD = float(os.getenv('RANGE_POSITION_THRESHOLD', '0.95'))
        self.VOLUME_WINDOW_MIN = int(os.getenv('VOLUME_WINDOW_MIN', '60'))
        self.VOLUME_WINDOW_MAX = int(os.getenv('VOLUME_WINDOW_MAX', '120'))
        self.VOLUME_REFERENCE_MINUTES = int(os.getenv('VOLUME_REFERENCE_MINUTES', '240'))
        self.MEAN_VOLUME_RATIO_THRESHOLD = float(os.getenv('MEAN_VOLUME_RATIO_THRESHOLD', '1.0'))

        # 4H特殊参数
        self.HIST4_EXTREME_LIMIT = float(os.getenv('HIST4_EXTREME_LIMIT', '9999'))
        self.HIST4_NEUTRAL_BAND = float(os.getenv('HIST4_NEUTRAL_BAND', '0'))
        self.DIF4_T0_MIN_CHANGE = float(os.getenv('DIF4_T0_MIN_CHANGE', '9999'))

        # MA5/MA10开关
        self.ENABLE_MA5_MA10 = os.getenv('ENABLE_MA5_MA10', 'false').lower() in ('1', 'true', 'yes')

        # 止损持仓时间
        self.STOP_LOSS_HOLD_TIME = int(os.getenv('STOP_LOSS_HOLD_TIME', '0'))

        # T0锁仓
        self.T0_LOCK_ENABLED = os.getenv('T0_LOCK_ENABLED', 'false').lower() in ('1', 'true', 'yes')

        # 仓位限制
        self.NO_LIMIT_POS = os.getenv('NO_LIMIT_POS', 'false').lower() in ('1', 'true', 'yes')
        self.POSITION_NOMINAL = float(os.getenv('POSITION_NOMINAL', '10000.0'))
        # 开仓预留安全垫比例（占账户总余额），用于覆盖手续费等，避免满仓导致开仓失败
        self.RESERVE_RATIO = float(os.getenv('RESERVE_RATIO', '0.008'))

        # 订单类型
        self.OPEN_TAKER_OR_MAKER = os.getenv('OPEN_TAKER_OR_MAKER', 'MAKER')
        self.OPEN_MAKER_PRICE_RATIO = float(os.getenv('OPEN_MAKER_PRICE_RATIO', '0.0'))
        # MAKER 挂单价偏移（相对信号收盘价）：
        #   >=1    绝对点数， 多头 signal_close - offset / 空头 signal_close + offset
        #   0<x<1  比例，     多头 signal_close * (1 - x)  / 空头 signal_close * (1 + x)
        #   =0     回退使用 OPEN_MAKER_PRICE_RATIO（按比例）
        self.OPEN_MAKER_PRICE_OFFSET = float(os.getenv('OPEN_MAKER_PRICE_OFFSET', '0.0'))
        self.OPEN_MAKER_DURATION_MINUTES = int(os.getenv('OPEN_MAKER_DURATION_MINUTES', '5'))

        # 手续费率
        self.MAKER_FEE_RATE = float(os.getenv('MAKER_FEE_RATE', '0.0002'))
        self.TAKER_FEE_RATE = float(os.getenv('TAKER_FEE_RATE', '0.0006'))
        self.FEE_RATE = float(os.getenv('FEE_RATE', '0.0004'))

        # 回测时间范围
        self.DATE_FROM = os.getenv('DATE_FROM', '2024-1-1 00:00:00')
        self.DATE_TO = os.getenv('DATE_TO', '2024-1-10 23:59:59')

        # 止损止盈 (更新默认值)
        self.STOP_LOSS_POINTS = float(os.getenv('STOP_LOSS_POINTS', '0.02'))
        # 收盘价止损（程序侧第二道独立止损），0=关闭；
        # <1 按基准价比例，>=1 按固定点数。
        # 与交易所 STOP_MARKET 条件单分工：条件单负责盘中影线触发（按止损价成交），
        # 本项负责"用 1m 收盘价判断止损"（按收盘价平仓）。
        self.STOP_LOSS_CLOSE_POINTS = float(os.getenv('STOP_LOSS_CLOSE_POINTS', '0'))
        self.TP_LEVELS = json.loads(os.getenv('TP_LEVELS', '[1.006, 1.012, 1.018, 1.024, 1.03]'))
        self.TP_RATIO_PER_LEVEL = float(os.getenv('TP_RATIO_PER_LEVEL', '0.0'))
        self.DRAWDOWN_POINTS = float(os.getenv('DRAWDOWN_POINTS', '0.0002'))
        self.CLOSE_TIME_MINUTES = float(os.getenv('CLOSE_TIME_MINUTES', '9999'))
        self.CLOSE_DECAY_POINTS = float(os.getenv('CLOSE_DECAY_POINTS', '9999'))
        self.TIMEOUT_CLOSE_RATIO = float(os.getenv('TIMEOUT_CLOSE_RATIO', '0.0001'))

        # 止盈止损基准价开关: true=信号收盘价(程序主动开仓,即挂单价)/币安持仓均价(同步仓),
        # false=实际成交价entry_price(旧行为)。
        # 注意: 持仓中途切换会使在仓持仓的止盈止损基准跳变, 并与已挂出的远端止损单失配,
        #       建议在空仓时或重启后切换
        self.TP_SL_BASE_ON_ORDER_PRICE = os.getenv('TP_SL_BASE_ON_ORDER_PRICE', 'true').lower() in ('1', 'true', 'yes')

        # T0 特殊参数
        self.T0_HIST_1D_LIMIT = float(os.getenv('T0_HIST_1D_LIMIT', '-999'))

        # 版本标识
        self.VERSION = os.getenv('VERSION', 'V5.0')

        # 订单巡检与反向同步
        self.ORDER_SYNC_INTERVAL = int(os.getenv('ORDER_SYNC_INTERVAL', '120'))
        self.ORDER_SYNC_LOG_LIMIT = int(os.getenv('ORDER_SYNC_LOG_LIMIT', '5'))

        # 飞书机器人
        self.FEISHU_WEBHOOK = os.getenv('FEISHU_WEBHOOK', '')
        self.FEISHU_ENABLED = os.getenv('FEISHU_ENABLED', '0').lower() in ('1', 'true', 'yes')
        # 飞书推送频次: high=高频(全部推送), low=低频(止盈回撤+平仓止损+交易报告+系统启动+异常告警)
        self.FEISHU_PUSH_FREQ = os.getenv('FEISHU_PUSH_FREQ', 'high').lower()
        # 交易历史报告发送间隔（分钟），0表示禁用
        self.TRADE_HISTORY_REPORT_INTERVAL = int(os.getenv('TRADE_HISTORY_REPORT_INTERVAL', '0'))
        # 交易历史报告显示最近几次交易
        self.TRADE_HISTORY_REPORT_COUNT = int(os.getenv('TRADE_HISTORY_REPORT_COUNT', '10'))

        # 交易报告数据源: db=本地position_records(默认), api=币安API重建(旧行为, 回退用)
        self.TRADE_REPORT_SOURCE = os.getenv('TRADE_REPORT_SOURCE', 'db').lower()
        # 交易报告周收益统计周数（北京时间周一为界）
        self.TRADE_REPORT_WEEKLY_WEEKS = int(os.getenv('TRADE_REPORT_WEEKLY_WEEKS', '8'))

        # Web服务
        self.WEB_HOST = os.getenv('WEB_HOST', '0.0.0.0')
        self.WEB_PORT = int(os.getenv('WEB_PORT', '8076'))
        self.WEB_ENABLED = os.getenv('WEB_ENABLED', '1').lower() in ('1', 'true', 'yes')

        # 登录白名单（逗号分隔的手机号列表）
        self.ALLOWED_PHONES = [
            phone.strip()
            for phone in os.getenv('ALLOWED_PHONES', '18600028001').split(',')
            if phone.strip()
        ]

        # 日志文件路径（用于Web日志页面）
        self.TRADING_LOG_PATH = os.getenv('TRADING_LOG_PATH', str(self.base_dir / 'trading.log'))

    def get(self, key: str, default: Any = None) -> Any:
        """获取配置值"""
        return self.config_data.get(key, default)

    def set(self, key: str, value: Any):
        """设置配置值"""
        self.config_data[key] = value
        self.save()

    def save(self):
        """保存配置到文件"""
        with open(self.config_file, 'w', encoding='utf-8') as f:
            json.dump(self.config_data, f, indent=2, ensure_ascii=False)

    def reload(self):
        """重新加载配置"""
        self._load_config()
        self._load_env()


# 全局配置实例
config = Config()
