#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
同步 klines_1m 表和 klines_1m_macd_smooth_ma 表的数据。

功能：
1. 对比两个表的最后数据
2. 如果 klines_1m 中有数据但 klines_1m_macd_smooth_ma 中没有
3. 使用 compute_1m_macd_smooth_ma 的算法计算指标并追加写入

使用方法：
    python data/sync_macd_indicators.py          # 单次执行
    python data/sync_macd_indicators.py --loop   # 持续运行，每分钟多次执行
"""

import argparse
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view
from dotenv import load_dotenv
from sqlalchemy import create_engine, text

load_dotenv()

# 添加项目根目录到路径（确保能找到 core 与 data_module 等包）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.config import config
from core.logger import get_logger

logger = get_logger('sync_macd')

# 将 print 重定向到 logger
original_print = print
def print(*args, **kwargs):
    msg = " ".join(map(str, args))
    logger.info(msg)
    # original_print(*args, **kwargs) # 可选：同时也打印到控制台，但在后台运行时不需要

try:
    import db_compat
except ImportError:
    db_compat = None

# 每分钟执行的秒数（保留 13/20/23 兜底触发，确保漏触发也能在本分钟内补齐）
TRIGGER_SECONDS = [2, 4, 6, 13, 20, 23]

# 每次同步额外校验最近 N 小时的中间缺行（走时间索引，成本毫秒级，替代全表 COUNT）
GAP_CHECK_WINDOW_HOURS = 6


def _norm_open_time(value) -> str:
    """统一规范化为无时区 UTC 字符串 '%Y-%m-%d %H:%M:%S'，兼容带T/空格/时区的混合格式。"""
    return pd.to_datetime(value, utc=True).strftime('%Y-%m-%d %H:%M:%S')


def _norm_many(values, since=None) -> set:
    """批量向量化规范化时间字符串集合（避免大批量补数时逐行 pd.to_datetime 耗时上百秒）。

    since: 可选下限（tz-aware UTC Timestamp），解析成真实时间后精确比较，
           不受库内 open_time 混用 'T' / 空格 / 时区后缀影响（字符串 'T' > ' ' 会导致 SQL 字符串比较失真）。
    """
    vals = list(values)
    if not vals:
        return set()
    ts = pd.to_datetime(pd.Index(vals), utc=True, format="mixed")
    if since is not None:
        ts = ts[ts >= since]
    if len(ts) == 0:
        return set()
    return set(ts.strftime('%Y-%m-%d %H:%M:%S'))


def get_engine():
    """获取数据库引擎"""
    db_uri = (config.DB_PATH or '').strip()

    # 如果未配置协议，按本地sqlite文件处理
    if '://' not in db_uri:
        db_uri = f"sqlite:///{os.path.abspath(db_uri or 'data/klines.db')}"

    return create_engine(db_uri)


def ensure_table_exists(engine):
    """确保目标表存在"""
    is_sqlite = engine.url.get_backend_name() == "sqlite"
    if is_sqlite:
        ddl = """
        CREATE TABLE IF NOT EXISTS klines_1m_macd_smooth_ma (
            open_time DATETIME PRIMARY KEY,
            close_time DATETIME,
            "open" REAL,
            high REAL,
            low REAL,
            close REAL,
            volume REAL,
            macd15m REAL,
            macd4h REAL,
            dif15m REAL,
            dea15m REAL,
            dif4h REAL,
            dea4h REAL,
            macd1d REAL,
            dif1d REAL,
            dea1d REAL,
            macd1h REAL,
            dif1h REAL,
            dea1h REAL,
            k_15 REAL,
            d_15 REAL,
            j_15 REAL,
            k_1h REAL,
            d_1h REAL,
            j_1h REAL,
            k_4h REAL,
            d_4h REAL,
            j_4h REAL,
            vol_ma1 REAL,
            vol_ma5 REAL,
            vol_ma10 REAL,
            vol_ma30 REAL
        )
        """
    else:
        ddl = """
        CREATE TABLE IF NOT EXISTS `klines_1m_macd_smooth_ma` (
            `open_time` DATETIME NOT NULL,
            `close_time` DATETIME NULL,
            `open` DOUBLE NULL,
            `high` DOUBLE NULL,
            `low` DOUBLE NULL,
            `close` DOUBLE NULL,
            `volume` DOUBLE NULL,
            `macd15m` DOUBLE NULL,
            `macd4h` DOUBLE NULL,
            `dif15m` DOUBLE NULL,
            `dea15m` DOUBLE NULL,
            `dif4h` DOUBLE NULL,
            `dea4h` DOUBLE NULL,
            `macd1d` DOUBLE NULL,
            `dif1d` DOUBLE NULL,
            `dea1d` DOUBLE NULL,
            `macd1h` DOUBLE NULL,
            `dif1h` DOUBLE NULL,
            `dea1h` DOUBLE NULL,
            `k_15` DOUBLE NULL,
            `d_15` DOUBLE NULL,
            `j_15` DOUBLE NULL,
            `k_1h` DOUBLE NULL,
            `d_1h` DOUBLE NULL,
            `j_1h` DOUBLE NULL,
            `k_4h` DOUBLE NULL,
            `d_4h` DOUBLE NULL,
            `j_4h` DOUBLE NULL,
            `vol_ma1` DOUBLE NULL,
            `vol_ma5` DOUBLE NULL,
            `vol_ma10` DOUBLE NULL,
            `vol_ma30` DOUBLE NULL,
            PRIMARY KEY (`open_time`)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
        """
    with engine.begin() as conn:
        conn.execute(text(ddl))


def _ewm_matrix(mat, alpha):
    """二维矩阵 (n_steps, n_groups) 沿时间轴做无 NaN 的 ewm(adjust=False) 递推（一次步进更新所有列）。"""
    n_steps = mat.shape[0]
    out = np.empty(mat.shape, dtype=float)
    if n_steps == 0:
        return out
    acc = mat[0].astype(float).copy()
    out[0] = acc
    inv = 1.0 - alpha
    for t in range(1, n_steps):
        acc = inv * acc + alpha * mat[t]
        out[t] = acc
    return out


def _strided_slice_indicators(df, interval_minutes, calc_kdj):
    """余数切片 + 每组 pandas ewm/rolling：逐位与原版 groupby 严格相等，适合组数少(15/60)的周期。"""
    n = len(df)
    dif = np.empty(n, dtype=float)
    dea = np.empty(n, dtype=float)
    macd = np.empty(n, dtype=float)
    if calc_kdj:
        k_arr = np.empty(n, dtype=float)
        d_arr = np.empty(n, dtype=float)
    close = df["close"]
    low = df["low"]
    high = df["high"]

    for r in range(interval_minutes):
        sl = slice(r, n, interval_minutes)
        c = close.iloc[sl]
        e12 = c.ewm(span=12, adjust=False).mean()
        e26 = c.ewm(span=26, adjust=False).mean()
        d_i = (e12 - e26).to_numpy()
        dea_i = pd.Series(d_i).ewm(span=9, adjust=False).mean().to_numpy()
        dif[sl] = d_i
        dea[sl] = dea_i
        macd[sl] = d_i - dea_i

        if calc_kdj:
            lmin = low.iloc[sl].rolling(window=9, min_periods=1).min()
            hmax = high.iloc[sl].rolling(window=9, min_periods=1).max()
            denom = (hmax - lmin).replace(0, np.nan)
            rsv = ((c - lmin) / denom * 100).fillna(50)
            k_s = rsv.ewm(alpha=1.0 / 3.0, adjust=False).mean()
            d_s = k_s.ewm(alpha=1.0 / 3.0, adjust=False).mean()
            k_arr[sl] = k_s.to_numpy()
            d_arr[sl] = d_s.to_numpy()

    result = pd.DataFrame({"dif": dif, "dea": dea, "macd": macd}, index=df.index)
    if calc_kdj:
        result["k"] = k_arr
        result["d"] = d_arr
        result["j"] = 3 * k_arr - 2 * d_arr
    return result


def _strided_matrix_indicators(df, interval_minutes, calc_kdj):
    """矩阵向量化：每列一个分组链，时间步进循环（步数=行数/interval，4h/1d 只有 1200/200 步）。"""
    n = len(df)
    n_steps = (n + interval_minutes - 1) // interval_minutes
    padded_n = n_steps * interval_minutes

    def to_mat(arr):
        buf = np.full(padded_n, np.nan, dtype=float)
        buf[:n] = arr
        return buf.reshape(n_steps, interval_minutes)

    close_m = to_mat(df["close"].to_numpy())
    e12 = _ewm_matrix(close_m, 2.0 / 13.0)
    e26 = _ewm_matrix(close_m, 2.0 / 27.0)
    dif_m = e12 - e26
    dea_m = _ewm_matrix(dif_m, 2.0 / 10.0)
    macd_m = dif_m - dea_m

    out = pd.DataFrame({
        "dif": dif_m.reshape(-1)[:n],
        "dea": dea_m.reshape(-1)[:n],
        "macd": macd_m.reshape(-1)[:n],
    }, index=df.index)
    if calc_kdj:
        low_m = to_mat(df["low"].to_numpy())
        high_m = to_mat(df["high"].to_numpy())
        lmin = sliding_window_view(np.pad(low_m, ((8, 0), (0, 0)), constant_values=np.inf), 9, axis=0).min(axis=-1)
        hmax = sliding_window_view(np.pad(high_m, ((8, 0), (0, 0)), constant_values=-np.inf), 9, axis=0).max(axis=-1)
        den = np.where((hmax - lmin) == 0, np.nan, hmax - lmin)
        rsv = (close_m - lmin) / den * 100.0
        rsv = np.where(np.isnan(rsv), 50.0, rsv)
        k_m = _ewm_matrix(rsv, 1.0 / 3.0)
        d_m = _ewm_matrix(k_m, 1.0 / 3.0)
        out["k"] = k_m.reshape(-1)[:n]
        out["d"] = d_m.reshape(-1)[:n]
        out["j"] = (3 * k_m - 2 * d_m).reshape(-1)[:n]
    return out


def compute_strided_indicators(df, interval_minutes, calc_kdj=False):
    """
    计算分时指标（MACD/KDJ）

    Args:
        df: 包含 close, high, low 列的 DataFrame
        interval_minutes: 时间间隔（分钟）
        calc_kdj: 是否计算 KDJ

    Returns:
        包含 dif, dea, macd 以及可选 k, d, j 的 DataFrame
    """
    if interval_minutes <= 60:
        # 15m/60m 切片法与原版 groupby 逐位严格相等且速度快
        return _strided_slice_indicators(df, interval_minutes, calc_kdj)
    # 4h/1d 矩阵向量化，避免 240/1440 次 pandas 小对象循环，误差在 1e-13 浮点尾差级
    return _strided_matrix_indicators(df, interval_minutes, calc_kdj)


def get_missing_times(engine):
    """
    获取 klines_1m 中有但 klines_1m_macd_smooth_ma 中没有的时间点

    - 尾部增量：open_time > macd_last（避免全表扫描）
    - 近期窗口差集：最近 GAP_CHECK_WINDOW_HOURS 小时两表 open_time 左差集，
      补查中间偶发缺行（替代每分钟全表 COUNT(*) 校验，成本低且真正能驱动补写）

    Returns:
        list: 规范化为 '%Y-%m-%d %H:%M:%S' 且升序去重的 open_time 字符串列表
    """
    with engine.connect() as conn:
        row = conn.execute(text("SELECT MAX(open_time) FROM klines_1m")).fetchone()
        klines_1m_last = row[0] if row else None

        row = conn.execute(text("SELECT MAX(open_time) FROM klines_1m_macd_smooth_ma")).fetchone()
        macd_last = row[0] if row else None

        print(f"klines_1m 最后时间: {klines_1m_last}")
        print(f"klines_1m_macd_smooth_ma 最后时间: {macd_last}")

        if klines_1m_last is None:
            print("klines_1m 表为空")
            return []

        if macd_last is None:
            # MACD 表为空，需要计算所有数据
            print("MACD表为空，将计算所有数据...")
            result = conn.execute(text("SELECT open_time FROM klines_1m"))
            return sorted(_norm_many(r[0] for r in result.fetchall()))

        macd_last_ts = pd.to_datetime(macd_last, utc=True)
        # SQL 用索引粗筛（可能因 'T' > ' ' 多带出同分钟或同日早些时候的 'T' 格式行），在 Python 按真实时间精确过滤
        result = conn.execute(text("""
            SELECT open_time
            FROM klines_1m
            WHERE open_time >= :macd_last
        """), {"macd_last": macd_last})
        raw_tail = [r[0] for r in result.fetchall()]
        missing_set = _norm_many(raw_tail, since=None)
        # 精确排除 <= macd_last 的已同步分钟
        if raw_tail and missing_set:
            ts_tail = pd.to_datetime(pd.Index(list(missing_set)), utc=True)
            missing_set = set(ts_tail[ts_tail > macd_last_ts].strftime('%Y-%m-%d %H:%M:%S'))

        # 最近窗口中间缺口检查（索引粗筛 + Python 真实时间精确过滤后做差集）
        win_start_ts = pd.to_datetime(klines_1m_last, utc=True) - pd.Timedelta(hours=GAP_CHECK_WINDOW_HOURS)
        win_start_str = win_start_ts.strftime('%Y-%m-%d %H:%M:%S')
        k_win = _norm_many((r[0] for r in conn.execute(text(
            "SELECT open_time FROM klines_1m WHERE open_time >= :w"
        ), {"w": win_start_str}).fetchall()), since=win_start_ts)
        m_win = _norm_many((r[0] for r in conn.execute(text(
            "SELECT open_time FROM klines_1m_macd_smooth_ma WHERE open_time >= :w"
        ), {"w": win_start_str}).fetchall()), since=win_start_ts)
        missing_set.update(k_win - m_win)

        return sorted(missing_set)


# 进程内 K 线缓存护栏参数：每 30 分钟强制全量刷新；每轮重叠重读最近 15 分钟刷新覆盖写/迟到补写
KLINE_CACHE_TTL_SECONDS = 1800
KLINE_CACHE_OVERLAP_MINUTES = 15
_KLINE_CACHE = {"url": None, "df": None, "full_at": 0.0}


def _parse_klines_df(df):
    df = df.copy()
    df["open_time"] = pd.to_datetime(df["open_time"], utc=True, format="mixed")
    df = df.set_index("open_time").sort_index()
    return df[~df.index.duplicated(keep="last")]


def _full_load_klines_df(engine, start_ts):
    with engine.connect() as conn:
        query = text("""
            SELECT open_time, close, high, low, volume, `open`
            FROM klines_1m
            WHERE open_time >= :start
            ORDER BY open_time ASC
        """)
        raw = pd.read_sql(query, conn, params={"start": start_ts.strftime("%Y-%m-%dT%H:%M:%S")})
    df = _parse_klines_df(raw)
    _KLINE_CACHE.update(url=str(engine.url), df=df, full_at=time.monotonic())
    return df


def _read_klines_for_sync(engine, start_ts):
    """读取 [start_ts, 最新] 的 K 线（带护栏的缓存 + 定期全量刷新兜底）。

    护栏：
    1. SYNC_READ_MODE=full 可一键切回每次全量读；
    2. 每 KLINE_CACHE_TTL_SECONDS（30分钟）强制全量刷新一次，长时间外的补数最终也回到库真值；
    3. 每轮重叠重读最近 KLINE_CACHE_OVERLAP_MINUTES（15分钟）并整段替换缓存尾部，
       窗口内的覆盖写、删除、迟到补数都会立即生效；
    4. 增量结果异常（如库回滚）时自动降级为全量重载。
    """
    url_key = str(engine.url)
    mode = os.getenv("SYNC_READ_MODE", "cache").strip().lower()
    now_mono = time.monotonic()
    cache_ok = (
        mode != "full"
        and _KLINE_CACHE["df"] is not None
        and _KLINE_CACHE["url"] == url_key
        and (now_mono - _KLINE_CACHE["full_at"]) < KLINE_CACHE_TTL_SECONDS
    )

    if not cache_ok:
        df = _full_load_klines_df(engine, start_ts)
        print(f"读库方式: 全量加载（{len(df)} 行）")
        return df

    cached = _KLINE_CACHE["df"]
    overlap_start_ts = max(start_ts, cached.index.max() - pd.Timedelta(minutes=KLINE_CACHE_OVERLAP_MINUTES))
    # 用空格格式做下界字符串比较是已证明的超集（'T' >= ' '），不会漏掉窗口内任何格式的行
    sql_lower = overlap_start_ts.strftime("%Y-%m-%d %H:%M:%S")
    with engine.connect() as conn:
        query = text("""
            SELECT open_time, close, high, low, volume, `open`
            FROM klines_1m
            WHERE open_time >= :start
        """)
        recent_raw = pd.read_sql(query, conn, params={"start": sql_lower})

    recent = _parse_klines_df(recent_raw)
    if not recent.empty:
        recent = recent[recent.index >= overlap_start_ts]

    if recent.empty or recent.index.max() < cached.index.max() - pd.Timedelta(minutes=2):
        # 库被回滚/替换等异常：立即全量刷新
        df = _full_load_klines_df(engine, start_ts)
        print(f"读库方式: 增量异常触发全量重载（{len(df)} 行）")
        return df

    older = cached[cached.index < overlap_start_ts]
    merged = pd.concat([older, recent])
    merged = merged[~merged.index.duplicated(keep="last")].sort_index()
    _KLINE_CACHE["df"] = merged
    df = merged[merged.index >= start_ts]
    print(f"读库方式: 增量缓存（总缓存{len(merged)}行，本轮读最近{len(recent)}行）")
    return df


def compute_and_insert_indicators(engine, missing_times):
    """
    计算缺失时间点的指标并插入数据库
    
    为了保证指标计算的准确性，需要加载足够的历史数据来预热指标
    """
    if not missing_times:
        print("没有需要同步的数据")
        return
    
    is_sqlite = engine.url.get_backend_name() == "sqlite"
    
    # 获取最早的缺失时间
    if isinstance(missing_times[0], str):
        earliest_missing = pd.to_datetime(missing_times[0])
    else:
        earliest_missing = pd.to_datetime(missing_times[0])
    
    # 为了准确计算1d MACD指标，需要加载足够的历史数据
    # 1d MACD 使用 EMA26，为了EMA收敛需要至少 26*3=78 天
    # 参考原始算法 compute_1m_macd_smooth_ma.py 使用 200 天预热
    # 200天 = 200 * 1440 = 288000 分钟
    warmup_days = 200
    warmup_minutes = 1440 * warmup_days
    start_time = earliest_missing - timedelta(minutes=warmup_minutes)
    start_ts = pd.to_datetime(start_time, utc=True)

    print(f"加载从 {start_time} 开始的数据用于计算...")

    df = _read_klines_for_sync(engine, start_ts)

    if df.empty:
        print("没有找到数据")
        return

    print(f"加载了 {len(df)} 条记录")
    
    # 重采样确保连续性
    print("重采样确保时间连续性...")
    df_resampled = df.resample("1min").ffill().dropna(subset=["close"])
    original_index = df.index
    
    print(f"重采样后: {len(df_resampled)} 条记录")
    
    # 计算各时间周期的指标
    print("计算 15m 指标...")
    res15 = compute_strided_indicators(df_resampled, 15, calc_kdj=True)
    
    print("计算 1h 指标...")
    res1h = compute_strided_indicators(df_resampled, 60, calc_kdj=True)
    
    print("计算 4h 指标...")
    res4h = compute_strided_indicators(df_resampled, 240, calc_kdj=True)
    
    print("计算 1d 指标...")
    res1d = compute_strided_indicators(df_resampled, 1440, calc_kdj=False)
    
    # 合并结果：列指标仍按全量连续网格计算，只对缺失行按时间标签取值合并，
    # 避免每次都对约 28.8 万行做多次整表 .loc 拷贝（数值与原全量合并完全一致）
    print("合并指标结果...")
    # 向量化批量解析（避免大批量补数时逐个 pd.to_datetime 造成数十秒 CPU 开销）
    ts_values = pd.to_datetime(pd.Index(list(missing_times)), utc=True, format="mixed").unique()
    target_index = original_index[original_index.isin(ts_values)]

    export_df = df_resampled.loc[target_index].copy()

    # 15m 指标
    export_df["macd15m"] = res15["macd"].loc[target_index]
    export_df["dif15m"] = res15["dif"].loc[target_index]
    export_df["dea15m"] = res15["dea"].loc[target_index]
    export_df["k_15"] = res15["k"].loc[target_index]
    export_df["d_15"] = res15["d"].loc[target_index]
    export_df["j_15"] = res15["j"].loc[target_index]

    # 4h 指标
    export_df["macd4h"] = res4h["macd"].loc[target_index]
    export_df["dif4h"] = res4h["dif"].loc[target_index]
    export_df["dea4h"] = res4h["dea"].loc[target_index]
    export_df["k_4h"] = res4h["k"].loc[target_index]
    export_df["d_4h"] = res4h["d"].loc[target_index]
    export_df["j_4h"] = res4h["j"].loc[target_index]

    # 1d 指标
    export_df["macd1d"] = res1d["macd"].loc[target_index]
    export_df["dif1d"] = res1d["dif"].loc[target_index]
    export_df["dea1d"] = res1d["dea"].loc[target_index]

    # 1h 指标
    export_df["macd1h"] = res1h["macd"].loc[target_index]
    export_df["dif1h"] = res1h["dif"].loc[target_index]
    export_df["dea1h"] = res1h["dea"].loc[target_index]
    export_df["k_1h"] = res1h["k"].loc[target_index]
    export_df["d_1h"] = res1h["d"].loc[target_index]
    export_df["j_1h"] = res1h["j"].loc[target_index]

    # 成交量均线（仍按完整连续窗口 rolling 后取缺失行）
    vol = df_resampled["volume"]
    export_df["vol_ma1"] = vol.rolling(window=1, min_periods=1).mean().loc[target_index]
    export_df["vol_ma5"] = vol.rolling(window=5, min_periods=1).mean().loc[target_index]
    export_df["vol_ma10"] = vol.rolling(window=10, min_periods=1).mean().loc[target_index]
    export_df["vol_ma30"] = vol.rolling(window=30, min_periods=1).mean().loc[target_index]
    
    if export_df.empty:
        print("过滤后没有需要插入的数据")
        return
    
    print(f"需要插入 {len(export_df)} 条记录")
    
    # 写入数据库
    columns = "(open_time, close_time, `open`, `high`, `low`, `close`, `volume`, macd15m, macd4h, dif15m, dea15m, dif4h, dea4h, macd1d, dif1d, dea1d, macd1h, dif1h, dea1h, k_15, d_15, j_15, k_1h, d_1h, j_1h, k_4h, d_4h, j_4h, vol_ma1, vol_ma5, vol_ma10, vol_ma30)"
    placeholders = ("?," * 32).rstrip(',') if is_sqlite else ("%s," * 32).rstrip(',')
    
    if is_sqlite:
        insert_sql = f"INSERT OR REPLACE INTO klines_1m_macd_smooth_ma {columns} VALUES ({placeholders})"
    else:
        insert_sql = (
            "INSERT INTO `klines_1m_macd_smooth_ma` "
            f"{columns} "
            f"VALUES ({placeholders}) "
            "ON DUPLICATE KEY UPDATE "
            "macd15m=VALUES(macd15m), macd4h=VALUES(macd4h), "
            "dif15m=VALUES(dif15m), dea15m=VALUES(dea15m), "
            "dif4h=VALUES(dif4h), dea4h=VALUES(dea4h), "
            "macd1d=VALUES(macd1d), dif1d=VALUES(dif1d), dea1d=VALUES(dea1d), "
            "macd1h=VALUES(macd1h), dif1h=VALUES(dif1h), dea1h=VALUES(dea1h), "
            "k_15=VALUES(k_15), d_15=VALUES(d_15), j_15=VALUES(j_15), "
            "k_1h=VALUES(k_1h), d_1h=VALUES(d_1h), j_1h=VALUES(j_1h), "
            "k_4h=VALUES(k_4h), d_4h=VALUES(d_4h), j_4h=VALUES(j_4h), "
            "vol_ma1=VALUES(vol_ma1), vol_ma5=VALUES(vol_ma5), "
            "vol_ma10=VALUES(vol_ma10), vol_ma30=VALUES(vol_ma30)"
        )
    
    export_df = export_df.replace({np.nan: None})
    batch = []
    count = 0
    batch_size = 1000
    
    raw_conn = engine.raw_connection()
    cursor = raw_conn.cursor()
    
    try:
        for row in export_df.itertuples():
            ot = row.Index.to_pydatetime()
            ct = ot + timedelta(seconds=59, microseconds=999000)
            # 避免 sqlite 默认 datetime 适配器弃用警告，显式转为字符串
            ot_str = ot.strftime('%Y-%m-%d %H:%M:%S')
            ct_str = ct.strftime('%Y-%m-%d %H:%M:%S')
            params = (
                ot_str, ct_str,
                row.open, row.high, row.low, row.close, row.volume,
                row.macd15m, row.macd4h, row.dif15m, row.dea15m, row.dif4h, row.dea4h,
                row.macd1d, row.dif1d, row.dea1d,
                row.macd1h, row.dif1h, row.dea1h,
                row.k_15, row.d_15, row.j_15,
                row.k_1h, row.d_1h, row.j_1h,
                row.k_4h, row.d_4h, row.j_4h,
                row.vol_ma1, row.vol_ma5, row.vol_ma10, row.vol_ma30,
            )
            batch.append(params)
            
            if len(batch) >= batch_size:
                if db_compat:
                    db_compat.execute_many_compatible(raw_conn, insert_sql, batch)
                else:
                    cursor.executemany(insert_sql, batch)
                raw_conn.commit()
                count += len(batch)
                print(f"已插入 {count} 条记录...")
                batch = []
        
        if batch:
            if db_compat:
                db_compat.execute_many_compatible(raw_conn, insert_sql, batch)
            else:
                cursor.executemany(insert_sql, batch)
            raw_conn.commit()
            count += len(batch)
        
        print(f"同步完成，共插入 {count} 条记录")
        
    finally:
        cursor.close()
        raw_conn.close()


def verify_sync(engine):
    """验证同步结果（轻量版：只比最后时间，不再每分钟全表 COUNT(*) 扫描；
    近期中间缺行由 get_missing_times 的窗口差集直接补写）"""
    with engine.connect() as conn:
        klines_last = conn.execute(text("SELECT MAX(open_time) FROM klines_1m")).fetchone()[0]
        macd_last = conn.execute(text("SELECT MAX(open_time) FROM klines_1m_macd_smooth_ma")).fetchone()[0]

        print("\n=== 同步验证 ===")
        print(f"klines_1m 最后时间: {klines_last}")
        print(f"klines_1m_macd_smooth_ma 最后时间: {macd_last}")

        if klines_last is not None and macd_last is not None and _norm_open_time(klines_last) == _norm_open_time(macd_last):
            print("✅ 两表最后时间已同步")
        else:
            print("⚠️ 两表最后时间不一致，下轮触发继续按差集补写")


def check_last_time_match(engine):
    """
    检查两个表的最后一条数据 open_time 是否一致
    
    Returns:
        (bool, str, str): (是否一致, klines_1m最后时间, macd表最后时间)
    """
    with engine.connect() as conn:
        # 获取 klines_1m 的最后时间
        result = conn.execute(text(
            "SELECT MAX(open_time) as last_time FROM klines_1m"
        ))
        row = result.fetchone()
        klines_1m_last = row[0] if row else None
        
        # 获取 klines_1m_macd_smooth_ma 的最后时间
        result = conn.execute(text(
            "SELECT MAX(open_time) as last_time FROM klines_1m_macd_smooth_ma"
        ))
        row = result.fetchone()
        macd_last = row[0] if row else None
        
        # 标准化时间格式进行比较
        if klines_1m_last is not None and macd_last is not None:
            # 统一转换为 pandas Timestamp 再比较
            # 处理不同格式: "2026-01-09T14:01:00" vs "2026-01-09 14:01:00+00:00"
            try:
                k_time = pd.to_datetime(klines_1m_last)
                m_time = pd.to_datetime(macd_last)
                # 移除时区信息进行比较（两者都是UTC）
                if k_time.tzinfo is not None:
                    k_time = k_time.tz_localize(None)
                if m_time.tzinfo is not None:
                    m_time = m_time.tz_localize(None)
                is_match = (k_time == m_time)
            except Exception:
                # 降级到字符串比较
                k_str = str(klines_1m_last).replace('T', ' ')[:19]
                m_str = str(macd_last).replace('T', ' ')[:19]
                is_match = (k_str == m_str)
        else:
            is_match = False
        
        return is_match, klines_1m_last, macd_last


def run_sync():
    """执行一次同步"""
    now_utc = datetime.now(timezone.utc)
    print(f"\n[{now_utc.strftime('%Y-%m-%d %H:%M:%S')} UTC] 开始同步...")
    
    engine = get_engine()
    
    # 确保目标表存在
    ensure_table_exists(engine)

    # 刚收盘 K 线若尚未落库，短轮询等待（上限约 0.8s），减少触发空转掉到下一触发秒
    target_open = pd.Timestamp(now_utc).replace(second=0, microsecond=0) - pd.Timedelta(minutes=1)
    for attempt in range(4):
        try:
            with engine.connect() as conn:
                raw_last = conn.execute(text("SELECT MAX(open_time) FROM klines_1m")).fetchone()[0]
            if raw_last is not None and pd.to_datetime(raw_last, utc=True) >= target_open:
                break
        except Exception:
            break
        if attempt < 3:
            time.sleep(0.2)

    # 最后时间是否一致仅作日志参考；缺失与否统一以 get_missing_times 差集为准
    # （避免 MAX(open_time) 一致时跳过最近窗口的中间缺行补写）
    is_match, klines_last, macd_last = check_last_time_match(engine)
    if is_match:
        print(f"✓ 两表最后时间一致: {klines_last}（继续检查近期窗口缺口）")
    else:
        print(f"klines_1m 最后: {klines_last}")
        print(f"macd 表最后: {macd_last}")
    
    # 获取缺失的时间点
    missing_times = get_missing_times(engine)
    
    if missing_times:
        print(f"发现 {len(missing_times)} 条缺失记录")
        if len(missing_times) <= 5:
            for t in missing_times:
                print(f"  - {t}")
        else:
            print(f"  首条: {missing_times[0]}, 末条: {missing_times[-1]}")
        
        # 计算并插入指标
        compute_and_insert_indicators(engine, missing_times)
        verify_sync(engine)
    else:
        print("✓ 两表数据已同步")
    
    now_str = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    print(f"[{now_str} UTC] 同步完成")


def wait_for_next_trigger():
    """等待下一个触发时间点"""
    while True:
        now = datetime.now(timezone.utc)
        current_second = now.second
        
        # 找到下一个触发秒数
        next_trigger = None
        for s in TRIGGER_SECONDS:
            if s > current_second:
                next_trigger = s
                break
        
        if next_trigger is None:
            # 当前秒数已超过所有触发点，等到下一分钟的第一个触发点
            wait_seconds = (60 - current_second) + TRIGGER_SECONDS[0]
        else:
            wait_seconds = next_trigger - current_second
        
        # 减去当前的毫秒部分以更精确
        wait_seconds -= now.microsecond / 1_000_000
        
        if wait_seconds > 0:
            time.sleep(wait_seconds)
        
        return datetime.now(timezone.utc).second


def run_timer_loop():
    """固定秒数触发模式（SYNC_TRIGGER_MODE=timer 时使用，作为回退方案）"""
    print("=" * 50)
    print("MACD 指标同步工具 - 持续运行模式（定时模式）")
    print("=" * 50)
    print(f"启动时间: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"触发秒数: {TRIGGER_SECONDS}")
    print("按 Ctrl+C 停止")
    print("=" * 50)

    last_run_key = None

    try:
        while True:
            now = datetime.now(timezone.utc)
            current_second = now.second

            if current_second in TRIGGER_SECONDS:
                run_key = (now.hour, now.minute, current_second)
                if run_key != last_run_key:
                    last_run_key = run_key
                    try:
                        run_sync()
                    except Exception as e:
                        print(f"❌ 同步出错: {e}")

            wait_for_next_trigger()

    except KeyboardInterrupt:
        print("\n\n停止运行")


# 监听模式参数：0.1s 轻查询最新一行标识；定时兜底秒防止漏触发并做窗口缺口自愈
WATCH_POLL_SECONDS = 0.1
FALLBACK_TRIGGER_SECONDS = [15, 35, 50]


def _latest_kline_marker(engine):
    """读取最新插入行的 (rowid, open_time) 标识。

    走 rowid 索引只取末尾一行（<0.2ms），且元组比较不受 open_time 混合格式影响。
    """
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT rowid, open_time FROM klines_1m ORDER BY rowid DESC LIMIT 1"
        )).fetchone()
    return (row[0], str(row[1])) if row else None


def run_watch_loop():
    """入库监听模式（默认）：检测到新 K 行提交立即同步 + 定时兜底。

    只负责调度触发，真正的补数逻辑仍由 run_sync() 内的差集幂等完成，通知/唤醒本身丢失也不丢数据。
    """
    engine = get_engine()
    print("=" * 50)
    print("MACD 指标同步工具 - 持续运行模式（入库监听 + 定时兜底）")
    print("=" * 50)
    print(f"启动时间: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"监听间隔: {WATCH_POLL_SECONDS}s, 定时兜底秒数: {FALLBACK_TRIGGER_SECONDS}")
    print("按 Ctrl+C 停止")
    print("=" * 50)

    last_marker = None
    last_fallback_key = None
    initialized = False

    try:
        while True:
            try:
                now = datetime.now(timezone.utc)
                fb_key = (now.hour, now.minute, now.second)
                is_fallback = now.second in FALLBACK_TRIGGER_SECONDS and fb_key != last_fallback_key
                if is_fallback:
                    last_fallback_key = fb_key

                marker = _latest_kline_marker(engine)
                has_new = marker is not None and marker != last_marker

                if not initialized or has_new or is_fallback:
                    try:
                        run_sync()
                    except Exception as sync_err:
                        print(f"❌ 同步出错: {sync_err}")
                    initialized = True
                    # 同步完成后重新对齐基准（运行期间新落库的行下一轮会立即感知）
                    try:
                        last_marker = _latest_kline_marker(engine)
                    except Exception:
                        last_marker = marker
                    now_after = datetime.now(timezone.utc)
                    if now_after.second in FALLBACK_TRIGGER_SECONDS:
                        last_fallback_key = (now_after.hour, now_after.minute, now_after.second)
            except Exception as exc:
                print(f"❌ 监听循环异常: {exc}")
                time.sleep(1.0)

            time.sleep(WATCH_POLL_SECONDS)
    except KeyboardInterrupt:
        print("\n\n停止运行")


def run_loop():
    """持续运行入口：默认入库监听模式；设置 SYNC_TRIGGER_MODE=timer 回退固定秒数触发"""
    if os.getenv("SYNC_TRIGGER_MODE", "watch").strip().lower() == "timer":
        run_timer_loop()
    else:
        run_watch_loop()


def main():
    """主函数"""
    parser = argparse.ArgumentParser(description="MACD 指标同步工具")
    parser.add_argument(
        "--loop", 
        action="store_true", 
        help="持续运行模式，每分钟在指定秒数执行"
    )
    args = parser.parse_args()
    
    if args.loop:
        run_loop()
    else:
        # 单次执行模式
        print("=" * 50)
        print("MACD 指标同步工具")
        print("=" * 50)
        run_sync()


if __name__ == "__main__":
    main()
