"""U 本位定时日报（保活心跳）数据汇总。

只通过独立短连接读取账本文件，不复用 Ledger 的写连接游标，
避免与交易执行线程并发读写同一个 SQLite 连接。
"""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

REPORT_CHECKPOINT = "usdm_daily_report"
HEALTH_CHECKPOINT = "health"
TZ_EAST8 = timezone(timedelta(hours=8))

REASON_LABELS = {
    "tp": "止盈",
    "stop_loss": "止损",
    "stop_loss_close": "收盘止损",
    "drawdown": "回撤",
    "timeout_close": "超时",
    "unprotected": "无保护退出",
    "external": "外部/预挂单",
}


def _dec(val):
    try:
        return Decimal(str(val if val is not None else 0))
    except Exception:
        return Decimal(0)


def _fmt_md_hm(ms):
    if not ms:
        return "-"
    return datetime.fromtimestamp(ms / 1000, TZ_EAST8).strftime("%m-%d %H:%M")


def _fmt_full(ms):
    if not ms:
        return "-"
    return datetime.fromtimestamp(ms / 1000, TZ_EAST8).strftime("%Y-%m-%d %H:%M:%S")


def _ro_connect(db_path):
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def load_checkpoint(db_path, name):
    """只读读取 checkpoints 中的某个键；不存在或表未创建时返回 {}。"""
    try:
        conn = _ro_connect(db_path)
    except sqlite3.Error:
        return {}
    try:
        row = conn.execute(
            "SELECT value_json FROM checkpoints WHERE name=?", (name,)
        ).fetchone()
        return json.loads(row["value_json"]) if row else {}
    except (sqlite3.Error, ValueError):
        return {}
    finally:
        conn.close()


def save_checkpoint(db_path, name, value):
    """独立短写连接写入 checkpoint（不碰 Ledger 连接，WAL 下并发安全）。"""
    conn = sqlite3.connect(str(db_path), timeout=10)
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO checkpoints VALUES (?,?)",
                (name, json.dumps(value, ensure_ascii=False, default=str)),
            )
    finally:
        conn.close()


def build_daily_report(db_path, window_start_ms, window_end_ms, max_details=10):
    """汇总 [window_start_ms, window_end_ms) 内已平仓仓位及区间统计。

    口径与 usdm_engine._notify_position_closed 保持一致：
    - 平仓均价、毛盈亏只统计 role in ('sl','tp','close') 订单的成交；
    - 手续费统计该仓位所有关联订单的 USDT 手续费，非 USDT 手续费单独列出；
    - 明细最多展示 max_details 条，汇总统计覆盖窗口内全部平仓。
    """
    max_details = max(1, int(max_details or 10))
    conn = _ro_connect(db_path)
    try:
        positions = [
            dict(r)
            for r in conn.execute(
                """SELECT * FROM positions
                   WHERE state='CLOSED' AND closed_ms IS NOT NULL
                     AND closed_ms >= ? AND closed_ms < ?
                   ORDER BY closed_ms DESC, entry_ms DESC""",
                (int(window_start_ms), int(window_end_ms)),
            ).fetchall()
        ]

        links_by_pos = {}
        close_oids_by_pos = {}
        all_oids = set()
        pos_ids = [p["position_id"] for p in positions]
        if pos_ids:
            ph = ",".join("?" for _ in pos_ids)
            for r in conn.execute(
                f"SELECT kind, position_id, exchange_id, actual_order_id, role "
                f"FROM order_links WHERE position_id IN ({ph})",
                pos_ids,
            ).fetchall():
                # 与引擎一致：algo 条件单成交回报挂在触发后的 actual 单号，普通单挂在 exchange_id
                if r["kind"] == "algo":
                    oid = r["actual_order_id"] or r["exchange_id"]
                else:
                    oid = r["exchange_id"] or r["actual_order_id"]
                if not oid:
                    continue
                oid = str(oid)
                links_by_pos.setdefault(r["position_id"], set()).add(oid)
                all_oids.add(oid)
                if r["role"] in ("sl", "tp", "close"):
                    close_oids_by_pos.setdefault(r["position_id"], set()).add(oid)

        fills_by_oid = {}
        oid_list = sorted(all_oids)
        for i in range(0, len(oid_list), 500):
            chunk = oid_list[i : i + 500]
            ph = ",".join("?" for _ in chunk)
            for r in conn.execute(
                f"SELECT order_id, qty, price, realized_usdt, fee, fee_asset FROM fills "
                f"WHERE symbol='BTCUSDT' AND order_id IN ({ph})",
                chunk,
            ).fetchall():
                fills_by_oid.setdefault(r["order_id"], []).append(dict(r))

        funding = Decimal(0)
        try:
            for r in conn.execute(
                "SELECT asset, amount FROM income WHERE time_ms >= ? AND time_ms < ?",
                (int(window_start_ms), int(window_end_ms)),
            ).fetchall():
                if r["asset"] == "USDT":
                    funding += _dec(r["amount"])
        except sqlite3.Error:
            pass

        trades = []
        total_gross = Decimal(0)
        total_fee = Decimal(0)
        other_fees = {}
        win_count = 0

        for p in positions:
            close_oids = close_oids_by_pos.get(p["position_id"], set())
            pos_oids = links_by_pos.get(p["position_id"], set())
            close_qty = close_notional = gross = fee_usdt = Decimal(0)
            for oid in sorted(pos_oids):
                for f in fills_by_oid.get(oid, []):
                    q = _dec(f["qty"])
                    px = _dec(f["price"])
                    fv = _dec(f["fee"])
                    if f["fee_asset"] == "USDT":
                        fee_usdt += fv
                    elif fv:
                        other_fees[f["fee_asset"]] = (
                            other_fees.get(f["fee_asset"], Decimal(0)) + fv
                        )
                    if oid in close_oids:
                        close_qty += q
                        close_notional += q * px
                        gross += _dec(f["realized_usdt"])

            close_avg = close_notional / close_qty if close_qty > 0 else _dec(p["entry_avg"])
            net = gross - fee_usdt
            total_gross += gross
            total_fee += fee_usdt
            if net > 0:
                win_count += 1

            trades.append(
                dict(
                    exit_ms=p["closed_ms"],
                    exit_time=_fmt_md_hm(p["closed_ms"]),
                    side=p["side"],
                    qty=float(close_qty or _dec(p["qty"])),
                    entry_price=float(_dec(p["entry_avg"])),
                    exit_price=float(close_avg),
                    gross_pnl=float(gross),
                    fee=float(fee_usdt),
                    net_pnl=float(net),
                    reason=REASON_LABELS.get(p["exit_reason"], p["exit_reason"] or "平仓"),
                )
            )

        count = len(trades)
        total_net = total_gross - total_fee
        return dict(
            window_start_ms=int(window_start_ms),
            window_end_ms=int(window_end_ms),
            window_range_text=f"{_fmt_md_hm(window_start_ms)} ~ {_fmt_md_hm(window_end_ms)}",
            count=count,
            win_count=win_count,
            loss_count=count - win_count,
            gross_usdt=float(total_gross),
            fee_usdt=float(total_fee),
            net_usdt=float(total_net),
            funding_usdt=float(funding),
            other_fees={k: float(v) for k, v in other_fees.items()},
            trades=trades[:max_details],
            omitted=max(0, count - max_details),
            report_time_text=_fmt_full(window_end_ms),
        )
    finally:
        conn.close()
