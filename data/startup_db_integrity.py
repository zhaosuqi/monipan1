#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""交易程序启动前的数据库完整性与 K 线连续性检查/修复。

检查范围聚焦交易预热所需窗口（默认 max(12000, preload_count*2) 分钟），
不做全库历史截断，避免误清无关历史数据。只依赖 python-binance（U 本位运行必备），
不依赖 binance-connector（binance.cm_futures）。

检查项：
1. klines_1m / klines_1m_macd_smooth_ma 表存在且有数据；
2. klines_1m 窗口内相邻 1 分钟 K 线严格间隔 1 分钟（无内部断点）；
3. 最新 K 线新鲜（滞后不超过 stale_minutes 分钟）；
4. 指标表覆盖窗口内所有 klines_1m 时间点。

修复策略（复用连续性修复脚本的核心原理：MACD 基于连续序列递推，断档后指标不可信）：
- klines_1m 内部断点：删除最早断点之后两表数据，从币安公共 REST 重拉并重算指标；
- 尾部滞后（如库几天/几周未更新）：从最后一条 K 线向后补拉到当前已收盘分钟再增量重算；
- klines_1m 连续但指标表内部缺失：仅删除指标表自最早缺失点起的数据再增量重算；
- 表为空：按预热窗口从币安 REST 引导补入最近 check_minutes 的 K 线并重算指标。

所有时间统一按 UTC epoch 分钟比较，兼容 'T'/空格分隔及微秒/时区后缀。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from core.logger import get_logger

logger = get_logger("data.startup_db_integrity")

PROJECT_ROOT = Path(__file__).resolve().parents[1]

KLINE_TABLE = "klines_1m"
MACD_TABLE = "klines_1m_macd_smooth_ma"
VALID_TABLES = (KLINE_TABLE, MACD_TABLE)


def resolve_sqlite_path(db_uri: str) -> Optional[str]:
    """从 DB_URI 解析本地 SQLite 文件绝对路径；非 SQLite URI 返回 None。"""
    value = (db_uri or "").strip()
    if not value:
        value = "sqlite:///data/klines.db"
    if "://" not in value:
        return os.path.abspath(value)
    if not value.startswith("sqlite:"):
        return None
    try:
        from sqlalchemy.engine import make_url

        url = make_url(value)
        if url.get_backend_name() != "sqlite" or not url.database:
            return None
        return os.path.abspath(url.database)
    except Exception:
        rest = value.split("://", 1)[-1]
        return os.path.abspath(rest) if rest else None


@dataclass
class Inspection:
    db_exists: bool = False
    tables_ok: bool = False
    kline_count: int = 0
    macd_count: int = 0
    kline_gaps: List[Tuple[int, int]] = field(default_factory=list)
    missing_indicator_mins: List[int] = field(default_factory=list)
    last_kline_min: Optional[int] = None
    last_macd_min: Optional[int] = None
    lag_minutes: Optional[int] = None
    stale: bool = True

    @property
    def healthy(self) -> bool:
        return (
            self.db_exists
            and self.tables_ok
            and self.kline_count > 0
            and self.macd_count > 0
            and not self.kline_gaps
            and not self.missing_indicator_mins
            and not self.stale
        )


class _SQLiteKlineRepairer:
    """本地 SQLite 补数与指标重算器（默认用 python-binance 公共行情，测试中可替换 fetch/重算钩子）。"""

    def __init__(self, db_path: str, symbol: str, interval: str = "1m"):
        self.db_path = db_path
        self.symbol = symbol
        self.interval = interval
        self._client = None

    def _get_client(self):
        if self._client is None:
            from binance.client import Client

            # 币安公共 K 线接口无需鉴权，ping=False 避免初始化时联网
            self._client = Client(
                api_key=None, api_secret=None, ping=False, requests_params={"timeout": (3, 10)}
            )
        return self._client

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def get_last_kline_time(self) -> Optional[datetime]:
        conn = self._connect()
        try:
            row = conn.execute(f"SELECT MAX(open_time) FROM {KLINE_TABLE}").fetchone()
            if not row or not row[0]:
                return None
            t = datetime.fromisoformat(str(row[0]).strip())
            return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)
        finally:
            conn.close()

    def fetch_klines_rest(self, start_time: datetime, end_time: datetime, limit: int = 1000) -> List[dict]:
        """拉取币本位 1m K 线；网络/API 异常直接抛出，绝不把失败窗口当空数据跳过。"""
        klines = self._get_client().futures_coin_klines(
            symbol=self.symbol,
            interval=self.interval,
            startTime=int(start_time.timestamp() * 1000),
            endTime=int(end_time.timestamp() * 1000),
            limit=limit,
        )
        result = []
        for k in klines or []:
            result.append({
                "symbol": self.symbol,
                "interval": self.interval,
                "open_time": datetime.fromtimestamp(k[0] / 1000, tz=timezone.utc),
                "open": float(k[1]),
                "high": float(k[2]),
                "low": float(k[3]),
                "close": float(k[4]),
                "volume": float(k[5]),
                "close_time": datetime.fromtimestamp(k[6] / 1000, tz=timezone.utc),
                "quote_asset_volume": float(k[7]),
                "number_of_trades": int(k[8]),
                "taker_buy_base": float(k[9]),
                "taker_buy_quote": float(k[10]),
            })
        return result

    def save_klines_to_db(self, klines: List[dict]) -> int:
        if not klines:
            return 0
        conn = self._connect()
        try:
            saved = 0
            with conn:
                for k in klines:
                    cur = conn.execute(
                        """INSERT OR REPLACE INTO klines_1m
                        (symbol, interval, open_time, open, high, low, close, volume,
                         close_time, quote_asset_volume, number_of_trades,
                         taker_buy_base, taker_buy_quote)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (
                            k["symbol"], k["interval"], k["open_time"].strftime("%Y-%m-%d %H:%M:%S"),
                            k["open"], k["high"], k["low"], k["close"], k["volume"],
                            k["close_time"].strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
                            k["quote_asset_volume"], k["number_of_trades"],
                            k["taker_buy_base"], k["taker_buy_quote"],
                        ),
                    )
                    saved += max(cur.rowcount, 0)
            return saved
        finally:
            conn.close()

    def backfill_range(self, start_dt: datetime, end_dt: datetime) -> int:
        """从 start_dt 分批拉取到 end_dt（仅已收盘 K 线），严格推进、失败抛错。"""
        total = 0
        current = start_dt
        minutes_total = max(1, int((end_dt - start_dt).total_seconds() // 60))
        max_batches = minutes_total // 500 + 50
        batches = 0

        while current < end_dt:
            batches += 1
            if batches > max_batches:
                raise RuntimeError("补数批次超过预期上限，终止补数以避免死循环")
            batch_end = min(current + timedelta(minutes=900), end_dt)
            klines = self.fetch_klines_rest(current, batch_end, limit=1000)
            finished = [k for k in (klines or []) if k["close_time"] < end_dt]
            if not finished:
                # 若后面仍是远早于 end_dt 的空档，推进批次游标继续探测；接近末尾则结束
                if batch_end >= end_dt:
                    break
                current = batch_end
                continue

            self.save_klines_to_db(finished)
            total += len(finished)
            last_open = finished[-1]["open_time"]
            next_start = last_open + timedelta(minutes=1)
            current = next_start if next_start > current else batch_end
            time.sleep(0.05)
        return total

    def delete_after_breakpoint(self, breakpoint_time: datetime) -> Tuple[int, int]:
        """删除断点后第一条起的 klines_1m 与指标表数据。"""
        bp_str = breakpoint_time.strftime("%Y-%m-%d %H:%M:%S")
        conn = self._connect()
        try:
            with conn:
                k = conn.execute(
                    f"DELETE FROM {KLINE_TABLE} WHERE REPLACE(open_time, 'T', ' ') >= ?", (bp_str,)
                ).rowcount
                m = conn.execute(
                    f"DELETE FROM {MACD_TABLE} WHERE REPLACE(open_time, 'T', ' ') >= ?", (bp_str,)
                ).rowcount
            return max(k, 0), max(m, 0)
        finally:
            conn.close()

    def sync_historical_klines(self) -> int:
        last_time = self.get_last_kline_time()
        if last_time is None:
            return 0
        now = datetime.now(timezone.utc)
        if last_time + timedelta(minutes=1) >= now:
            return 0
        return self.backfill_range(last_time + timedelta(minutes=1), now)

    def run_macd_sync(self) -> bool:
        script_path = str(PROJECT_ROOT / "data" / "sync_macd_indicators.py")
        env = dict(os.environ)
        # sync_macd_indicators.py 用 config.DB_PATH 建引擎；显式传 env 确保写同一个库
        env["DB_PATH"] = self.db_path
        env["HIST_DB_PATH"] = self.db_path
        env["DB_URI"] = f"sqlite:///{self.db_path}"
        env["PYTHONPATH"] = str(PROJECT_ROOT) + os.pathsep + env.get("PYTHONPATH", "")

        logger.info("调用 sync_macd_indicators.py（单次增量模式）补算指标，目标库=%s", self.db_path)
        try:
            result = subprocess.run(
                [sys.executable, script_path],
                cwd=str(PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=1800,
            )
        except subprocess.TimeoutExpired:
            logger.error("指标补算超时（1800 秒）")
            return False
        except Exception as exc:
            logger.error("指标补算子进程启动失败: %s", exc)
            return False

        lines = (result.stdout or "").strip().splitlines()
        if result.returncode != 0:
            logger.error("sync_macd_indicators.py 失败 (code=%s)", result.returncode)
            for line in (result.stderr or "").strip().splitlines()[-30:]:
                logger.error("[sync_macd stderr] %s", line)
            for line in lines[-20:]:
                logger.error("[sync_macd stdout] %s", line)
            return False

        for line in lines[-8:]:
            logger.info("[sync_macd] %s", line)
        return True


class StartupDBIntegrityChecker:
    def __init__(
        self,
        db_path: str,
        *,
        symbol: str = "BTCUSD_PERP",
        check_minutes: int = 12000,
        stale_minutes: int = 5,
        repairer=None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ):
        self.db_path = os.path.abspath(db_path)
        self.symbol = symbol or "BTCUSD_PERP"
        self.check_minutes = max(600, int(check_minutes))
        self.stale_minutes = max(1, int(stale_minutes))
        self._repairer = repairer
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        now = self._now_fn()
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _get_repairer(self) -> _SQLiteKlineRepairer:
        if self._repairer is None:
            self._repairer = _SQLiteKlineRepairer(self.db_path, self.symbol)
        return self._repairer

    def _connect_readonly(self) -> Optional[sqlite3.Connection]:
        path = Path(self.db_path)
        if not path.exists():
            return None
        uri = path.resolve().as_uri() + "?mode=ro"
        return sqlite3.connect(uri, uri=True, timeout=10.0)

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        return row is not None

    @staticmethod
    def _epoch_minutes(conn: sqlite3.Connection, table: str, since_str: str) -> List[int]:
        if table not in VALID_TABLES:
            raise ValueError(f"不允许的表名: {table}")
        rows = conn.execute(
            f"SELECT open_time FROM {table} WHERE REPLACE(open_time, 'T', ' ') >= ?",
            (since_str,),
        ).fetchall()
        mins = set()
        for (raw,) in rows:
            if raw is None:
                continue
            try:
                t = datetime.fromisoformat(str(raw).strip())
            except ValueError:
                continue
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
            else:
                t = t.astimezone(timezone.utc)
            mins.add(int(t.timestamp() // 60))
        return sorted(mins)

    @staticmethod
    def _find_gaps(mins: List[int]) -> List[Tuple[int, int]]:
        gaps = []
        for prev_m, cur_m in zip(mins, mins[1:]):
            if cur_m - prev_m > 1:
                gaps.append((prev_m, cur_m))
        return gaps

    def inspect(self, now: Optional[datetime] = None) -> Inspection:
        now = now or self._now()
        last_closed_open_min = int((now - timedelta(minutes=1)).timestamp() // 60)
        cutoff_min = last_closed_open_min - self.check_minutes
        since_str = datetime.fromtimestamp(cutoff_min * 60, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

        res = Inspection()
        conn = self._connect_readonly()
        if conn is None:
            return res
        try:
            res.db_exists = True
            if not (self._table_exists(conn, KLINE_TABLE) and self._table_exists(conn, MACD_TABLE)):
                return res
            res.tables_ok = True
            k_mins = self._epoch_minutes(conn, KLINE_TABLE, since_str)
            m_mins = self._epoch_minutes(conn, MACD_TABLE, since_str)
            res.kline_count = len(k_mins)
            res.macd_count = len(m_mins)
            res.kline_gaps = self._find_gaps(k_mins)

            m_set = set(m_mins)
            res.missing_indicator_mins = [m for m in k_mins if m not in m_set]

            res.last_kline_min = k_mins[-1] if k_mins else None
            res.last_macd_min = m_mins[-1] if m_mins else None
            latest_usable = [
                x for x in (res.last_kline_min, res.last_macd_min) if x is not None
            ]
            ref_latest = min(latest_usable) if (latest_usable and res.kline_count and res.macd_count) else None
            if ref_latest is not None:
                res.lag_minutes = last_closed_open_min - ref_latest
                res.stale = res.lag_minutes > self.stale_minutes
            else:
                res.stale = True
            return res
        finally:
            conn.close()

    @staticmethod
    def _min_to_dt(epoch_min: int) -> datetime:
        return datetime.fromtimestamp(epoch_min * 60, tz=timezone.utc)

    def _delete_macd_from(self, minute: int) -> None:
        bp_str = self._min_to_dt(minute).strftime("%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect(self.db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            with conn:
                conn.execute(
                    f"DELETE FROM {MACD_TABLE} WHERE REPLACE(open_time, 'T', ' ') >= ?",
                    (bp_str,),
                )
        finally:
            conn.close()

    def check_and_repair(self) -> Tuple[bool, List[str], str]:
        now = self._now()
        actions: List[str] = []
        before = self.inspect(now)
        if before.healthy:
            logger.info(
                "✓ 启动数据库完整性检查通过：%s 窗口内 %d 根 K 线连续，最新滞后 %s 分钟",
                self.db_path, before.kline_count, before.lag_minutes,
            )
            return True, actions, "healthy"

        if not before.tables_ok:
            msg = f"数据库缺少 {KLINE_TABLE} 或 {MACD_TABLE} 表，需先启动/核对上游行情与指标服务: {self.db_path}"
            logger.error(msg)
            return False, actions, msg

        logger.warning(
            "检测到数据库完整性/连续性问题：klines=%s(mac=%s), 断点=%d, 指标缺失=%d, 滞后=%s 分钟，开始自动修复",
            before.kline_count, before.macd_count, len(before.kline_gaps),
            len(before.missing_indicator_mins), before.lag_minutes,
        )
        repairer = self._get_repairer()
        last_closed_open_min = int((now - timedelta(minutes=1)).timestamp() // 60)
        last_closed_open_dt = self._min_to_dt(last_closed_open_min)

        # 1. 原始 K 线内部断点：从最早断点之后截断两表数据
        if before.kline_gaps:
            _, first_cur = before.kline_gaps[0]
            logger.warning("klines_1m 发现 %d 处内部断点，从 %s 起截断重拉", len(before.kline_gaps), self._min_to_dt(first_cur))
            try:
                dk, dm = repairer.delete_after_breakpoint(self._min_to_dt(first_cur))
                actions.append(f"截断断点后K线{dk}条/指标{dm}条")
            except Exception as exc:
                logger.error("删除断点后数据失败: %s", exc)
                return False, actions, f"删除断点后数据失败: {exc}"

        # 2. 补齐原始 K 线（空表引导 / 截断后 / 尾部滞后）
        try:
            mid = self.inspect(now)
            if mid.kline_count == 0 or mid.last_kline_min is None:
                start_dt = self._min_to_dt(last_closed_open_min - self.check_minutes + 1)
                n = repairer.backfill_range(start_dt, now)
                actions.append(f"引导补K线{n}条")
            else:
                tail_start_min = mid.last_kline_min + 1
                if tail_start_min <= last_closed_open_min:
                    n = repairer.backfill_range(self._min_to_dt(tail_start_min), now)
                    actions.append(f"尾部补K线{n}条")
        except Exception as exc:
            logger.error("补拉 K 线失败: %s", exc)
            return False, actions, f"补拉 K 线失败: {exc}"

        # 3. 指标表内部空洞：早于指标表末尾的缺失点，增量同步看不到，先清掉指标尾部再统一重算
        try:
            after_k = self.inspect(self._now())
            if after_k.tables_ok and after_k.kline_count and after_k.macd_count:
                tail_missing = [m for m in after_k.missing_indicator_mins if m < (after_k.last_macd_min or 0)]
                if tail_missing:
                    earliest = min(tail_missing)
                    logger.warning("指标表内部缺失 %d 个时间点，从最早缺失点起删除指标尾部后重算", len(tail_missing))
                    self._delete_macd_from(earliest)
                    actions.append(f"清理指标内部缺失尾部自{self._min_to_dt(earliest).isoformat()}起")
        except Exception as exc:
            logger.error("清理指标缺失尾部失败: %s", exc)
            return False, actions, f"清理指标缺失尾部失败: {exc}"

        # 4. 增量重算/补齐指标（单次模式子进程）
        try:
            macd_ok = repairer.run_macd_sync()
        except Exception as exc:
            logger.error("调用指标重算失败: %s", exc)
            macd_ok = False
        if not macd_ok:
            return False, actions, "指标重算子进程执行失败"
        actions.append("指标增量重算完成")

        # 5. 修复后复核（使用最新当前时间）
        after = self.inspect(self._now())
        if after.healthy:
            logger.info(
                "✓ 数据完整性修复完成并复核通过：K线 %d 根连续，指标覆盖完整，滞后 %s 分钟。动作=%s",
                after.kline_count, after.lag_minutes, actions,
            )
            logger.warning("提示：若本次是尾部/断档补数，持续实时信号仍依赖上游采集与指标服务持续运行。")
            return True, actions, "repaired"

        msg = (
            f"修复后仍未通过校验：断点={len(after.kline_gaps)}, 指标缺失={len(after.missing_indicator_mins)}, "
            f"滞后={after.lag_minutes}分钟(容忍{self.stale_minutes})"
        )
        logger.error(msg)
        return False, actions, msg
