"""Read-only API projections for the BTCUSDT ledger."""
from datetime import datetime, timezone
import sqlite3
from decimal import Decimal as D
from core.usdm_ledger import report


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat() if ms else None


def read_view(path, view, limit):
    if view in ("summary", "fills"):
        return report(path, view, limit)
    h = report(path, "health")
    if view == "balance":
        return h.get("balance")
    if view == "events":
        return [
            dict(
                time=stamp(i["minute_ms"]),
                message=f"BTCUSDT {i['side']} {i['state']}",
                level="INFO",
            )
            for i in report(path, "signals", limit)
        ]
    if view == "signals":
        return [
            dict(
                trade_time=stamp(i["minute_ms"]),
                action="OPEN",
                side=i["side"],
                signal_close=i["signal_close"],
                exec_close=i["exec_close"],
                contracts=i["qty"],
            )
            for i in reversed(report(path, "signals", limit))
        ]
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        if view == "orders":
            rows = db.execute(
                """SELECT o.*,i.side,i.qty,i.limit_price FROM order_links o JOIN intents i
                ON i.client_id=o.position_id ORDER BY o.updated_ms DESC LIMIT ?""",
                (limit,),
            )
            return [
                dict(
                    order_id=r["exchange_id"] or r["client_id"],
                    time=stamp(r["updated_ms"]),
                    type=r["role"],
                    quantity=r["qty"] if r["role"] == "open" else r["filled_qty"],
                    side="BUY" if (r["side"] == "long") == (r["role"] == "open") else "SELL",
                    status=r["status"],
                    price=float(r["limit_price"] or 0) if r["role"] == "open" else None,
                    filled_price=float(r["avg_price"] or 0),
                )
                for r in rows
            ]
        positions = report(path, "positions", limit)
        if view == "positions":
            result = []
            for p in positions:
                if p["state"] == "CLOSED":
                    continue
                price = float(h["price"]) if h.get("price") else None
                entry = float(p["entry_avg"])
                qty = float(p["qty"])
                result.append(
                    dict(
                        symbol="BTCUSDT",
                        side=p["side"].upper(),
                        quantity=qty,
                        entry_price=entry,
                        current_price=price,
                        unrealized_pnl=(price - entry) * qty * (1 if p["side"] == "long" else -1)
                        if price
                        else None,
                    )
                )
            return result
        data = []
        for p in positions:
            fills = list(
                db.execute(
                    """SELECT f.*,o.role FROM order_links o JOIN fills f
                ON f.order_id=CASE WHEN o.kind='algo' THEN o.actual_order_id ELSE o.exchange_id END
                WHERE o.position_id=?""",
                    (p["position_id"],),
                )
            )
            exits = [f for f in fills if f["role"] != "open"]
            qty = sum(D(f["qty"]) for f in exits)
            opened = sum(D(f["qty"]) for f in fills if f["role"] == "open")
            complete = opened and opened == qty and p["state"] == "CLOSED"
            fees = (
                sum(D(f["fee"]) for f in fills)
                if complete and all(f["fee_asset"] == "USDT" for f in fills)
                else None
            )
            net = sum(D(f["realized_usdt"]) for f in fills) - fees if fees is not None else None
            data.append(
                dict(
                    order_id=p["position_id"],
                    side=p["side"],
                    symbol="BTCUSDT",
                    entry_time=stamp(p["entry_ms"]),
                    exit_time=stamp(p["closed_ms"]),
                    entry_price=float(p["entry_avg"]),
                    exit_price=float(sum(D(f["price"]) * D(f["qty"]) for f in exits) / qty)
                    if qty
                    else None,
                    entry_contracts=float(opened or p["qty"]),
                    exit_reason=p["exit_reason"],
                    signal_close=p["signal_close"],
                    exec_close=p["exec_close"],
                    status="CLOSED" if p["state"] == "CLOSED" else "OPEN",
                    net_pnl=float(net) if net is not None else None,
                    total_fee=float(fees) if fees is not None else None,
                )
            )
        return data
    finally:
        db.close()
