"""Single-writer BTCUSDT execution. All writes have durable client IDs."""
from decimal import Decimal as D
import time

from core.usdm_ledger import uid
from exchange_layer.binance_usdm_exchange import (
    SYMBOL,
    Rejected,
    close_params,
    stop_params,
    number,
    rules,
)
from .usdm_math import size_btc, step_value, maker_limit
from .usdm_exits import stop_line, manage, target

TERMINAL = {"FILLED", "CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED", "FINISHED"}


class Engine:
    def __init__(self, settings, cfg, api, ledger, clock, notify):
        self.settings, self.cfg, self.api = settings, cfg, api
        self.ledger, self.clock, self.notify = ledger, clock, notify
        self.state = ledger.get("active")
        self.ready = False
        self.due = 0
        self.last_ok = 0
        self.filters = {}
        self.next_balance = 0
        self.blocked = self.state.get("blocked")
        self.shadow = settings.mode == "shadow"
        self.last_bar = self.state.get("risk_minute")
        self.error = ""

    @property
    def flat(self):
        return self.shadow or self.state.get("phase", "CLOSED") == "CLOSED"

    def save(self):
        self.ledger.save(self.state)

    def active(self, role):
        return [
            o
            for o in self.state.get("orders", [])
            if o["role"] == role and o["status"] not in TERMINAL
        ]

    def update(self, o, r):
        algo = o["kind"] == "algo"
        if (
            r.get("symbol", SYMBOL) != SYMBOL
            or r.get("clientAlgoId" if algo else "clientOrderId", o["id"]) != o["id"]
        ):
            raise ValueError("返回订单不匹配")
        o["oid"] = str(r["algoId" if algo else "orderId"])
        status = r["algoStatus" if algo else "status"]
        if algo:
            if r.get("actualOrderId") not in (None, 0, "", "0"):
                o["actual"] = str(r["actualOrderId"])
        else:
            filled = number(r.get("executedQty", 0))
            if filled < 0 or (status == "FILLED" and not filled):
                raise ValueError("成交量异常")
            o.update(
                filled=str(filled),
                avg=str(r.get("avgPrice", "0")),
                updated=int(r.get("updateTime", 0)),
            )
        o["status"] = status
        self.save()

    def send(self, role, params, cid):
        kind = "algo" if role == "sl" else "order"
        o = dict(
            kind=kind,
            role=role,
            id=cid,
            status="SUBMITTING",
            price=params.get("triggerPrice", params.get("price")),
            qty=params.get("quantity"),
        )
        self.state["orders"].append(o)
        self.ready = False
        self.save()
        try:
            r = self.api.submit(kind, params)
        except Rejected:
            o["status"] = "REJECTED"
            self.save()
            self.notify(f"{role} 委托被拒绝")
            return False
        if ("algoStatus" if kind == "algo" else "status") not in r:
            self.refresh(o)
        else:
            self.update(o, r)
        return o["status"] not in ("REJECTED", "EXPIRED", "CANCELED")

    def refresh(self, o):
        self.update(o, self.api.lookup(o["kind"], o["id"]))

    def cancel(self, o):
        if o["status"] not in TERMINAL:
            self.api.cancel(o["kind"], o["id"])
            self.refresh(o)
            if o["status"] not in TERMINAL:
                raise ValueError("撤单尚未确认")

    def refresh_rules(self):
        if self.shadow:
            return
        self.wallet, self.available = self.api.account(self.cfg.LEVERAGE)
        self.next_balance = time.monotonic() + 60
        self.filters = rules(self.api.client)

    def price(self, p, up):
        f = self.filters["PRICE_FILTER"]
        value = step_value(p, number(f["tickSize"]), up)
        if (
            value <= 0
            or value < number(f["minPrice"])
            or (number(f["maxPrice"]) and value > number(f["maxPrice"]))
        ):
            raise ValueError("价格越界")
        return value

    def try_open_once(self, signal, bar):
        cfg = self.cfg
        if signal.start != bar.start or not self.flat or self.blocked == bar.start:
            return

        def current():
            return (
                not self.settings.path.with_suffix(".pause").exists()
                and 0 <= self.clock.now_ms() - bar.start - 60000 < self.settings.ttl_ms
            )

        if not current():
            return
        mode = cfg.OPEN_TAKER_OR_MAKER.upper()
        if mode not in ("TAKER", "MAKER"):
            raise ValueError("未知开仓模式")
        maker = mode == "MAKER"
        if self.shadow:
            self.filters = rules(self.api)
        else:
            self.refresh_rules()
            self.reconcile()
            if not self.ready or not self.flat:
                return
        limit = None
        if maker:
            limit = self.price(
                maker_limit(
                    bar.close,
                    signal.side,
                    number(cfg.OPEN_MAKER_PRICE_OFFSET),
                    number(cfg.OPEN_MAKER_PRICE_RATIO),
                    number(self.filters["PRICE_FILTER"]["tickSize"]),
                ),
                signal.side == "short",
            )
        if self.shadow:
            cid = self.ledger.claim_entry(signal, bar, 0, limit)
            if cid:
                self.ledger.save(dict(id=cid, phase="SHADOW", blocked=bar.start))
            return
        if number(cfg.STOP_LOSS_POINTS) <= 0:
            raise ValueError("保护止损参数无效")
        price = limit
        if not maker:
            book = self.api.client.futures_orderbook_ticker(symbol=SYMBOL)
            price = number(book["askPrice" if signal.side == "long" else "bidPrice"]) * D("1.001")
        long = signal.side == "long"
        base = bar.close if self.settings.base == "KLINE_CLOSE" else price
        stop = self.price(stop_line(base, number(cfg.STOP_LOSS_POINTS), signal.side), long)
        if (long and stop >= min(base, price)) or (not long and stop <= max(base, price)):
            raise ValueError("保护价与入场价方向冲突")
        lot = self.filters["LOT_SIZE" if maker else "MARKET_LOT_SIZE"]
        budget = max(
            D(0), self.available - max(self.wallet, D(0)) * max(D(0), number(cfg.RESERVE_RATIO))
        )
        fee = max(number(cfg.MAKER_FEE_RATE), number(cfg.TAKER_FEE_RATE)) * 2
        qty = size_btc(
            budget,
            number(cfg.LEVERAGE),
            price,
            fee,
            self.settings.cap,
            number(lot["stepSize"]),
            number(lot["minQty"]),
            number(lot["maxQty"]),
            number(self.filters["MIN_NOTIONAL"]["notional"]),
        )
        if not qty or not current():
            return
        if self.api.position() is not None or self.api.pending() or not current():
            return
        cid = self.ledger.claim_entry(signal, bar, qty, limit)
        if not cid:
            return
        params = dict(
            symbol=SYMBOL,
            side="BUY" if signal.side == "long" else "SELL",
            type="MARKET",
            quantity=format(qty, "f"),
            newClientOrderId=cid,
        )
        if self.api.hedge:
            params["positionSide"] = signal.side.upper()
        if maker:
            params.update(type="LIMIT", price=format(limit, "f"), timeInForce="GTC")
        now = self.clock.now_ms()
        duration = max(1, int(cfg.OPEN_MAKER_DURATION_MINUTES)) * 60000 if maker else 10000
        self.state = dict(
            id=cid,
            phase="ENTRY",
            side=signal.side,
            orders=[],
            hit=[],
            deadline=now + duration,
            started=now,
            ref=str(bar.close),
            blocked=bar.start,
            base_mode=self.settings.base,
            hedge=self.api.hedge,
        )
        self.blocked = bar.start
        if not current():
            self.state["phase"] = "CLOSED"
            self.save()
            return
        self.send("open", params, cid)
        self.due = 0
        self.reconcile()

    def protect(self):
        s = self.state
        long = s["side"] == "long"
        points = number(self.cfg.STOP_LOSS_POINTS)
        if points <= 0:
            raise ValueError("止损参数无效，保留原保护单")
        price = self.price(stop_line(D(s["base"]), points, s["side"]), long)
        old = self.active("sl")
        if any(o["status"] != "NEW" for o in old):
            raise ValueError("保护单状态待核对")
        matching = next((o for o in old if number(o["price"]) == price), None)
        if matching:
            for o in old:
                if o != matching:
                    self.cancel(o)
            return
        for _ in range(2):
            cid = uid()
            if self.send("sl", stop_params(s["side"], price, cid, self.api.hedge), cid):
                if s["orders"][-1]["status"] != "NEW":
                    raise ValueError("保护单待核对")
                for o in old:
                    self.cancel(o)
                self.notify(f"保护止损已挂 {s['qty']} BTC，触发价 {price} USDT")
                return
            # Only an explicit rejection + confirmed absence permits another attempt.
            if old or any(k == "algo" for k, _ in self.api.pending()):
                raise ValueError("已有保护单，未替换")
            if self.api.position() is None:
                raise ValueError("挂保护时持仓已变化")
        self.exit("unprotected")

    def ensure_tp(self):
        s = self.state
        levels = self.cfg.TP_LEVELS
        price = None
        if len(levels) == 1:
            price = self.price(
                target(D(s["base"]), number(levels[0]), s["side"]), s["side"] == "long"
            )
        for o in self.active("tp"):
            if (
                price
                and number(o["price"]) == price
                and number(o["qty"]) - number(o.get("filled", 0)) == D(s["qty"])
            ):
                return
            self.cancel(o)
            return
        if price and not self.active("open"):
            if any(o["role"] == "tp" and o["status"] == "REJECTED" for o in s["orders"]):
                self.notify("止盈单被拒，保留保护止损并暂停重复挂单")
                return
            cid = uid()
            if not self.send(
                "tp", close_params(s["side"], D(s["qty"]), cid, self.api.hedge, price), cid
            ):
                raise ValueError("单档止盈下单失败")

    def exit(self, reason):
        s = self.state
        s.update(exit=reason, phase="EXIT")
        self.save()
        for role in ("open", "tp"):
            for o in self.active(role):
                self.cancel(o)
        if self.active("close"):
            return
        if any(o["role"] == "close" and o["status"] == "REJECTED" for o in s["orders"]):
            raise ValueError("退出被拒，禁止循环重发，请核对仓位")
        pos = self.api.position()
        if not pos:
            return
        if pos[0] != s["side"] or pos[1] > number(s["orders"][0]["filled"]):
            raise ValueError("退出前仓位不匹配")
        cid = uid()
        qty = min(pos[1], number(self.filters["MARKET_LOT_SIZE"]["maxQty"]))
        if not self.send("close", close_params(s["side"], qty, cid, self.api.hedge), cid):
            raise ValueError("只减仓退出被拒绝")
        self.notify(f"{reason} 退出委托 {qty} BTC")

    def collect(self):
        for o in self.state.get("orders", []):
            oid = o.get("actual") if o["kind"] == "algo" else o.get("oid")
            if not oid or o.get("recorded") or not (o.get("actual") or number(o.get("filled", 0))):
                continue
            trades = self.api.fills(oid)
            self.ledger.record(trades, [])
            if (
                trades
                and o["status"] in TERMINAL
                and sum(number(r["qty"]) for r in trades) >= number(o.get("filled", 0))
            ):
                o["recorded"] = True
                self.save()

    def reconcile(self):
        self.ready = False
        if self.shadow:
            self.ready = True
            return
        if not self.filters:
            # Existing positions still require protection if leverage changed.
            self.filters = rules(self.api.client)
            self.api.hedge = self.state.get("hedge", self.api.hedge)
            if hasattr(self.api, "mode"):
                self.api.hedge = self.api.mode()
        s = self.state
        now = self.clock.now_ms()
        if not self.flat and self.api.hedge != s["hedge"]:
            raise ValueError("账户模式已变化")
        for o in s.get("orders", []):
            if o["status"] not in TERMINAL:
                self.refresh(o)
        pending = self.api.pending()
        known = {(o["kind"], o["id"]) for o in s.get("orders", []) if o["status"] not in TERMINAL}
        if pending - known:
            raise ValueError("存在未识别的挂单")
        pos = self.api.position()
        if self.flat:
            if pending or pos:
                raise ValueError("存在外部持仓或订单")
            self.ready = True
            return
        opening = s["orders"][0]
        filled = number(opening.get("filled", 0))
        if self.active("open") and (
            now >= s["deadline"] or s.get("exit") or (not pos and s.get("entry_ms"))
        ):
            self.cancel(opening)
            return
        if not pos:
            if self.active("open"):
                return
            if filled and not s.get("entry_ms"):
                raise ValueError("存在成交但未确认真实仓位")
            for o in self.active("tp") + self.active("sl") + self.active("close"):
                self.cancel(o)
                return
            self.collect()
            if filled and not s.get("exit"):
                s["exit"] = (
                    "stop_loss"
                    if any(o.get("actual") for o in s["orders"])
                    else (
                        "tp"
                        if any(o["role"] == "tp" and o["status"] == "FILLED" for o in s["orders"])
                        else "external"
                    )
                )
            self.blocked = now // 60000 * 60000 - 60000
            s.update(phase="CLOSED", closed_ms=now, blocked=self.blocked)
            self.save()
            return
        side, qty, avg = pos
        closed = sum(
            number(o.get("filled", 0)) for o in s["orders"] if o["role"] in ("tp", "close")
        )
        triggered = any(o.get("actual") for o in s["orders"])
        if side != s["side"] or qty > filled or (not triggered and qty != filled - closed):
            raise ValueError("交易所仓位与本策略不符")
        s.setdefault("entry_ms", opening.get("updated") or s["started"])
        s.update(
            qty=str(qty), avg=str(avg), base=str(avg) if s["base_mode"] == "FILL_AVG" else s["ref"]
        )
        if s.get("exit"):
            self.exit(s["exit"])
            return
        s["phase"] = "OPEN"
        self.save()
        if triggered:
            self.exit("stop_loss")
            return
        self.protect()
        if qty * avg > self.settings.cap:
            self.notify("持仓名义金额超过设定上限，请核对")
        if not s.get("exit"):
            self.ensure_tp()
        self.collect()

    def reconcile_due(self):
        if time.monotonic() < self.due:
            return
        self.reconcile()
        if not self.shadow and time.monotonic() >= self.next_balance:
            self.wallet, self.available = self.api.balance()
            self.next_balance = time.monotonic() + 60
        self.due = time.monotonic() + (5 if self.flat else 1)
        self.last_ok = self.clock.now_ms()
        self.error = ""

    def timeout(self):
        s = self.state
        if not self.flat and s.get("entry_ms") and not s.get("exit") and not s["hit"]:
            if self.clock.now_ms() - s["entry_ms"] >= self.cfg.CLOSE_TIME_MINUTES * 60000:
                self.exit("timeout_close")

    def manage_existing(self, bar):
        if self.flat:
            return
        self.blocked = bar.start
        s = self.state
        if s.get("risk_minute", 0) >= bar.start or not s.get("entry_ms") or s.get("exit"):
            return
        if s["entry_ms"] >= bar.start + 60000:
            return
        reason = manage(s, bar, self.cfg)
        s.update(risk_minute=bar.start, blocked=bar.start)
        if reason:
            self.exit(reason)
        else:
            self.save()
