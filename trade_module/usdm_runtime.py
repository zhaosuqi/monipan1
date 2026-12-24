"""Two input streams, a single execution owner, no historical entry replay."""
import queue
import threading
import time
from dataclasses import dataclass
from core.execution_settings import Settings
from core.usdm_ledger import Ledger
from exchange_layer.binance_usdm_exchange import make_client, number
from exchange_layer.exchange_factory import create_usdm_exchange
from exchange_layer.usdm_market import ExchangeClock, MinuteFeed, read_closed_bar
from .usdm_engine import Engine
from .usdm_exits import manage

from core.logger import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class Candidate:
    start: int
    side: str
    reason: str
    signal_close: str
    indicators: tuple


# trade_module/usdm_runtime.py
def eligible(bar, signal, now_ms, ttl_ms, *, risk_done, blocked, flat, ready):
    if not ready or not flat or blocked or not risk_done:
        return False
    if bar is None or signal is None or bar.start != signal.start:
        return False
    age = now_ms - (bar.start + 60000)
    return 0 <= age < ttl_ms and signal.side in ("long", "short")


class Runtime:
    def __init__(self, settings, cfg, env):
        self.settings = settings
        self.clock = ExchangeClock()
        self.stopped = threading.Event()
        self.warmed = threading.Event()
        self.wake = threading.Event()
        self.notices = queue.Queue(maxsize=100)
        self.bar = self.signal = None
        self.threads = []
        self.last_alert = {}
        self.last_health = 0
        self.last_signal_ms = 0
        self.last_bar_ms = 0
        self.expired = 0
        self.feed = MinuteFeed(
            make_client(None, None, settings.mode == "testnet"), self.clock, self.publish
        )
        self.history = make_client(None, None, settings.mode == "testnet")
        api = self.history if settings.mode == "shadow" else create_usdm_exchange(settings, env)
        self.engine = Engine(settings, cfg, api, Ledger(settings.path), self.clock, self.notify)
        self.minute = self.engine.last_bar
        self.tried = None

    def notify(self, msg):
        log.warning("BTCUSDT %s", msg)
        if (
            self.settings.mode != "shadow"
            and time.monotonic() - self.last_alert.get(msg, -600) > 60
        ):
            self.last_alert[msg] = time.monotonic()
            try:
                self.notices.put_nowait(msg)
            except queue.Full:
                log.error("通知队列已满")

    def publish(self, bar):
        if self.bar is None or bar.start > self.bar.start:
            self.last_bar_ms = self.clock.now_ms()
            self.bar = bar
            self.wake.set()

    def offer_signal(self, start, side, reason, signal_close, indicators):
        if self.signal is None or self.signal.start < start:
            self.last_signal_ms = self.clock.now_ms()
            self.signal = Candidate(
                start, side, str(reason), str(signal_close), tuple(indicators.items())
            )
            self.wake.set()

    def advance(self):
        e = self.engine
        e.reconcile_due()
        now = self.clock.now_ms()
        bar = self.bar
        sig = self.signal
        if sig and self.tried != sig.start and now >= sig.start + 60000 + self.settings.ttl_ms:
            self.tried = sig.start
            self.expired += 1
            log.warning("跳过过期信号 %s", sig.start)
        if not now or not bar or bar.start != (now // 60000 - 1) * 60000:
            e.timeout()
            return
        if self.minute != bar.start:
            if not e.flat:
                e.reconcile()
            if not e.flat:
                # Rebuild only the hit levels. Never send an exit at an old price.
                s = e.state
                if s.get("entry_ms") and not s.get("exit"):
                    previous = s.get("risk_minute", s["entry_ms"] // 60000 * 60000 - 60000)
                    if previous + 60000 < bar.start:
                        missing = read_closed_bar(self.history, previous + 60000, now)
                        manage(s, missing, e.cfg)
                        s.update(risk_minute=missing.start, blocked=bar.start)
                        e.save()
                        e.timeout()
                        return
                e.manage_existing(bar)
            self.minute = bar.start
        e.timeout()
        signal = self.signal
        if self.warmed.is_set() and eligible(
            bar,
            signal,
            self.clock.now_ms(),
            self.settings.ttl_ms,
            risk_done=self.minute == bar.start,
            blocked=e.blocked == bar.start or self.tried == bar.start,
            flat=e.flat,
            ready=e.ready,
        ):
            log.info(
                "BTCUSDT V5 %s 延迟 %sms 价差 %s",
                signal.side,
                self.clock.now_ms() - bar.start - 60000,
                bar.close - number(signal.signal_close),
            )
            self.tried = bar.start
            e.try_open_once(signal, bar)

    def run_market(self):
        while not self.stopped.is_set():
            try:
                delay = self.feed.poll()
            except Exception as exc:
                log.warning("BTCUSDT 分钟行情失败 %s", type(exc).__name__)
                delay = self.backoff(exc, self.feed.retry)
                self.feed.retry = min(4, self.feed.retry * 2)
            self.stopped.wait(delay)

    @staticmethod
    def backoff(exc, default):
        headers = getattr(getattr(exc, "response", None), "headers", {})
        val = str(headers.get("Retry-After", ""))
        return max(default, int(val) if val.isdigit() else 0)

    def run_orders(self):
        e = self.engine
        while not self.stopped.is_set():
            try:
                self.advance()
                if time.monotonic() - self.last_health >= 5:
                    bar = self.bar
                    balance = None
                    if hasattr(e, "wallet"):
                        pnl = float(getattr(e.api, "unrealized", 0))
                        balance = dict(
                            total_wallet_balance=float(e.wallet),
                            available_balance=float(e.available),
                            unrealized_pnl=pnl,
                            margin_balance=float(e.wallet) + pnl,
                        )
                    e.ledger.put(
                        "health",
                        dict(
                            minute=bar.start if bar else 0,
                            balance=balance,
                            price=str(bar.close) if bar else None,
                            heartbeat=int(time.time() * 1000),
                            bar_delay_ms=self.last_bar_ms - bar.start - 60000 if bar else None,
                            signal_delay_ms=self.last_signal_ms - self.signal.start - 60000
                            if self.signal
                            else None,
                            reconciled=e.last_ok,
                            protected=bool(e.active("sl")) if not e.flat else None,
                            paused=self.settings.path.with_suffix(".pause").exists(),
                            expired=self.expired,
                            reason=e.error,
                            phase=e.state.get("phase", "CLOSED"),
                        ),
                    )
                    self.last_health = time.monotonic()
                self.wake.wait(0.25)
                self.wake.clear()
            except Exception as exc:
                e.ready = False
                e.error = type(exc).__name__ + (f" {exc}" if type(exc) is ValueError else "")
                self.notify("暂停新开，执行巡检异常 " + e.error)
                e.due = 0
                try:
                    previous = e.ledger.get("health")
                    previous.update(reason=e.error, heartbeat=int(time.time() * 1000))
                    e.ledger.put("health", previous)
                except Exception:
                    log.error("账本健康状态写入失败")
                self.stopped.wait(self.backoff(exc, 2))

    def run_notifications(self):
        from interaction_module.feishu_bot import FeishuBot

        bot = FeishuBot()
        while not self.stopped.is_set():
            try:
                msg = self.notices.get(timeout=1)
            except queue.Empty:
                continue
            try:
                bot.send_usdm_notice(self.settings.mode, msg)
            except Exception:
                log.error("交易告警发送失败")

    def start(self):
        tasks = [self.run_orders, self.run_market]
        if self.settings.mode != "shadow":
            tasks.append(self.run_notifications)
        for task in tasks:
            t = threading.Thread(target=task, daemon=True)
            self.threads.append(t)
            t.start()

    def stop(self):
        self.stopped.set()
        self.wake.set()
        for t in self.threads:
            t.join(timeout=8)
        if not any(t.is_alive() for t in self.threads):
            self.engine.ledger.close()


def build_um_runtime(mode, cfg, env):
    settings = Settings.read(env, mode == "live", cfg.data_dir)
    return Runtime(settings, cfg, env)
