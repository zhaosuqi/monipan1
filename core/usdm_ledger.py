"""One execution ledger per environment/account. Never write the signal DB."""
import fcntl
import json
import sqlite3
import time
from decimal import Decimal as D
from pathlib import Path
from uuid import uuid4

SCHEMA = """
CREATE TABLE IF NOT EXISTS intents (
    symbol TEXT NOT NULL, minute_ms INTEGER NOT NULL, side TEXT NOT NULL,
    client_id TEXT PRIMARY KEY, state TEXT NOT NULL, signal_close TEXT NOT NULL,
    exec_close TEXT NOT NULL, qty TEXT NOT NULL, limit_price TEXT, reason TEXT NOT NULL,
    UNIQUE(symbol, minute_ms)
);
CREATE TABLE IF NOT EXISTS order_links (
    kind TEXT NOT NULL, client_id TEXT NOT NULL, exchange_id TEXT,
    actual_order_id TEXT, position_id TEXT, role TEXT NOT NULL, status TEXT NOT NULL,
    filled_qty TEXT NOT NULL, avg_price TEXT, updated_ms INTEGER NOT NULL,
    PRIMARY KEY(kind, client_id), UNIQUE(kind, exchange_id)
);
CREATE TABLE IF NOT EXISTS positions (
    position_id TEXT PRIMARY KEY, entry_client_id TEXT NOT NULL, side TEXT NOT NULL,
    qty TEXT NOT NULL, entry_avg TEXT NOT NULL, entry_ms INTEGER NOT NULL,
    base_mode TEXT NOT NULL, base_price TEXT NOT NULL, tp_state_json TEXT NOT NULL,
    state TEXT NOT NULL, exit_reason TEXT, closed_ms INTEGER
);
CREATE TABLE IF NOT EXISTS fills (
    symbol TEXT NOT NULL, trade_id TEXT NOT NULL, order_id TEXT NOT NULL,
    qty TEXT NOT NULL, price TEXT NOT NULL, realized_usdt TEXT NOT NULL,
    fee TEXT NOT NULL, fee_asset TEXT NOT NULL, time_ms INTEGER NOT NULL,
    PRIMARY KEY(symbol, trade_id)
);
CREATE TABLE IF NOT EXISTS checkpoints (
    name TEXT PRIMARY KEY, value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS income (
 income_type TEXT, tran_id TEXT, asset TEXT, amount TEXT, time_ms INTEGER,
 PRIMARY KEY(income_type,tran_id)
);
"""


def uid():
    return "um" + uuid4().hex


def checkpoint(db, key):
    row = db.execute("SELECT value_json FROM checkpoints WHERE name=?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


class Ledger:
    def __init__(self, path, *, owner=True):
        self.lock = None
        if owner:
            lock = open(str(path) + ".lock", "a")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except Exception:
                lock.close()
                raise
            self.lock = lock
        self.db = sqlite3.connect(path, timeout=3, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()
        if self.lock:
            self.lock.close()

    def get(self, key):
        return checkpoint(self.db, key)

    def put(self, key, value):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO checkpoints VALUES (?,?)",
                (key, json.dumps(value, default=str)),
            )

    def claim_entry(self, signal, bar, qty, limit):
        cid = uid()
        with self.db:
            row = self.db.execute(
                """INSERT INTO intents VALUES ('BTCUSDT',?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(symbol,minute_ms) DO NOTHING""",
                (
                    signal.start,
                    signal.side,
                    cid,
                    "CLAIMED",
                    signal.signal_close,
                    str(bar.close),
                    str(qty),
                    str(limit) if limit is not None else None,
                    signal.reason,
                ),
            )
        return cid if row.rowcount else None

    def save(self, state):
        """Persist intent, order mapping and recovery snapshot together before any write."""
        with self.db:
            for order in state.get("orders", []):
                self.db.execute(
                    """INSERT OR REPLACE INTO order_links VALUES
                     (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        order["kind"],
                        order["id"],
                        order.get("oid"),
                        order.get("actual"),
                        state["id"],
                        order["role"],
                        order["status"],
                        order.get("filled", "0"),
                        order.get("avg"),
                        int(time.time() * 1000),
                    ),
                )
            if state.get("id"):
                self.db.execute(
                    "UPDATE intents SET state=? WHERE client_id=?", (state["phase"], state["id"])
                )
            if state.get("entry_ms"):
                self.db.execute(
                    """INSERT OR REPLACE INTO positions VALUES
                       (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        state["id"],
                        state["id"],
                        state["side"],
                        state["qty"],
                        state["avg"],
                        state["entry_ms"],
                        state["base_mode"],
                        state["base"],
                        json.dumps([state["hit"], state.get("dd")]),
                        state["phase"],
                        state.get("exit"),
                        state.get("closed_ms"),
                    ),
                )
            self.db.execute(
                "INSERT OR REPLACE INTO checkpoints VALUES ('active',?)",
                (json.dumps(state, default=str),),
            )

    def record(self, trades, incomes):
        with self.db:
            for r in trades:
                if r["symbol"] != "BTCUSDT":
                    continue
                self.db.execute(
                    "INSERT OR IGNORE INTO fills VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        r["symbol"],
                        str(r["id"]),
                        str(r["orderId"]),
                        r["qty"],
                        r["price"],
                        r["realizedPnl"],
                        r["commission"],
                        r["commissionAsset"],
                        r["time"],
                    ),
                )
            for r in incomes:
                if r["symbol"] != "BTCUSDT" or r["incomeType"] != "FUNDING_FEE":
                    continue
                self.db.execute(
                    "INSERT OR IGNORE INTO income VALUES (?,?,?,?,?)",
                    (r["incomeType"], str(r["tranId"]), r["asset"], r["income"], r["time"]),
                )


def report(path, view, limit=100):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        if view == "health":
            return checkpoint(db, "health")
        if view == "summary":
            gross = fees = funding = D(0)
            pending = {}
            for r in db.execute("SELECT * FROM fills"):
                gross += D(r["realized_usdt"])
                a = r["fee_asset"]
                if a == "USDT":
                    fees += D(r["fee"])
                elif D(r["fee"]):
                    pending[a] = pending.get(a, D(0)) + D(r["fee"])
            for a, amount in db.execute("SELECT asset,amount FROM income"):
                if a == "USDT":
                    funding += D(amount)
                else:
                    pending[a] = pending.get(a, D(0)) - D(amount)
            return dict(
                gross_usdt=str(gross),
                fees_usdt=str(fees),
                funding_usdt=str(funding),
                unconverted={a: str(n) for a, n in pending.items()},
                net_usdt=None if pending else str(gross - fees + funding),
                sync=checkpoint(db, "sync"),
            )
        sql = {
            "orders": "SELECT * FROM order_links ORDER BY updated_ms DESC",
            "fills": "SELECT * FROM fills ORDER BY time_ms DESC",
            "signals": "SELECT * FROM intents ORDER BY minute_ms DESC",
            "positions": """SELECT p.*,i.signal_close,i.exec_close,i.minute_ms
                     FROM positions p JOIN intents i ON p.entry_client_id=i.client_id
                     ORDER BY entry_ms DESC""",
        }[view]
        return [dict(r) for r in db.execute(sql + " LIMIT ?", (max(1, min(limit, 5000)),))]
    finally:
        db.close()
