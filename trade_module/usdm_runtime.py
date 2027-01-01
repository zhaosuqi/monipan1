"""Two input streams, a single execution owner, no historical entry replay."""
import queue
import re
import threading
import time
from dataclasses import dataclass
from requests.exceptions import RequestException
from core.execution_settings import Settings
from core.usdm_ledger import Ledger
from exchange_layer.binance_usdm_exchange import make_client, number
from exchange_layer.exchange_factory import create_usdm_exchange
from exchange_layer.usdm_market import ExchangeClock, MinuteFeed, read_closed_bar
from .usdm_engine import Engine
from .usdm_exits import manage

from core.logger import get_logger

log = get_logger(__name__)


def _env_int(env, key, default):
    raw = env.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(float(str(raw).strip()))
    except (TypeError, ValueError):
        log.warning("环境变量 %s=%r 非法，使用默认值 %s", key, raw, default)
        return default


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
        self._order_fail_count = 0
        self._order_fail_since = None
        self._order_alerted = False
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
        self._last_skip_key = None
        # 24 小时交易日报 / 保活心跳：默认 1440 分钟，设 0 关闭
        self.report_interval_ms = max(
            0, _env_int(env, "TRADE_HISTORY_REPORT_INTERVAL", 1440)
        ) * 60000
        self.report_count = max(1, _env_int(env, "TRADE_HISTORY_REPORT_COUNT", 10))
        self.report_startup_delay_sec = 30.0
        self._last_report_sent_ms = 0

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
            log.warning(
                "信号超时作废(不做补单) start=%s age=%sms ttl=%sms flat=%s phase=%s",
                sig.start, now - sig.start - 60000, self.settings.ttl_ms, e.flat, e.state.get("phase"),
            )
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
        else:
            if not self.warmed.is_set() or signal is None:
                # 无候选信号是常态，不打印 INFO 噪音；只有存在候选但没执行才说明原因
                return
            reason = self._skip_reason(bar, signal, e)
            key = (bar.start if bar else 0, reason)
            if self._last_skip_key != key:
                self._last_skip_key = key
                log.info("信号未执行原因: %s | 信号start=%s", reason, signal.start if signal else None)

    def _skip_reason(self, bar, signal, e):
        """仅用于日志解释 eligible() 未通过的原因，不参与任何交易判断。"""
        if not e.ready:
            return "账户未就绪(ready=False)"
        if not e.flat:
            return f"有挂单或持仓占位(phase={e.state.get('phase')})，不补单"
        if not bar:
            return "无行情bar"
        if bar.start != (self.clock.now_ms() // 60000 - 1) * 60000:
            return "行情bar非最新收盘分钟"
        if signal is None:
            return "无候选信号(策略未给出开仓信号)"
        if e.blocked == bar.start:
            return "本分钟处于平仓/交易封禁分钟(blocked)，等下一分钟新信号"
        if self.tried == bar.start:
            return "本分钟已尝试过(tried)"
        if bar.start != signal.start:
            return "候选信号非最新收盘分钟，不补历史单，等下一分钟新信号"
        age = self.clock.now_ms() - (bar.start + 60000)
        if not (0 <= age < self.settings.ttl_ms):
            return f"信号超TTL(age={age}ms, ttl={self.settings.ttl_ms}ms)，不补单"
        return "本分钟风控未完成(risk_done=False)"

    def run_market(self):
        while not self.stopped.is_set():
            try:
                delay = self.feed.poll()
            except Exception as exc:
                log.warning("BTCUSDT 分钟行情失败 %s", self._format_error(exc))
                delay = self.backoff(exc, self.feed.retry)
                self.feed.retry = min(4, self.feed.retry * 2)
            self.stopped.wait(delay)

    @staticmethod
    def _format_error(exc):
        text = f"{type(exc).__name__}: {exc}"
        # MaxRetryError 等异常文本会带完整请求 URL（含签名参数），入库与推送前脱敏
        text = re.sub(r"(signature=)[0-9A-Za-z]+", r"\1***", text)
        text = " ".join(text.split())
        return text[:200]

    def _reset_order_fails(self):
        alerted = self._order_alerted
        fail_since = self._order_fail_since
        self._order_fail_count = 0
        self._order_fail_since = None
        self._order_alerted = False
        return alerted, fail_since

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
                if self._order_fail_count:
                    alerted, fail_since = self._reset_order_fails()
                    self.last_health = 0  # 立即刷新 health 快照清空 reason
                    if alerted:
                        duration = time.monotonic() - (fail_since or time.monotonic())
                        self.notify(f"执行巡检已恢复，持续异常约 {int(duration)} 秒后恢复")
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
                e.error = self._format_error(exc)
                e.due = 0
                is_network = isinstance(exc, (RequestException, TimeoutError))
                now = time.monotonic()
                if is_network:
                    if self._order_fail_since is None:
                        self._order_fail_since = now
                    self._order_fail_count += 1
                    fail_duration = now - self._order_fail_since
                    log.warning(
                        "BTCUSDT 执行巡检网络异常(第%s次, 持续%.1fs): %s",
                        self._order_fail_count, fail_duration, e.error,
                    )
                    # 瞬时网络抖动先本地退避重试；连续 3 次或持续 15s 未恢复才推一次飞书
                    if not self._order_alerted and (
                        self._order_fail_count >= 3 or fail_duration >= 15
                    ):
                        self._order_alerted = True
                        self.notify("暂停新开，执行巡检异常 " + e.error)
                else:
                    self._reset_order_fails()
                    log.error("BTCUSDT 执行巡检业务异常: %s", e.error, exc_info=True)
                    self.notify("暂停新开，执行巡检异常 " + e.error)
                try:
                    previous = e.ledger.get("health")
                    previous.update(reason=e.error, heartbeat=int(time.time() * 1000))
                    e.ledger.put("health", previous)
                except Exception:
                    log.error("账本健康状态写入失败")
                delay = self.backoff(exc, 2)
                if is_network and delay == 2 and self._order_fail_count > 3:
                    # 无 Retry-After 的持续性网络故障渐进退避到 10s，避免刷日志/空转
                    delay = min(10.0, 2.0 * (self._order_fail_count - 2))
                self.stopped.wait(delay)

    def run_daily_report(self):
        """定时发送 U 本位日报/保活心跳（独立后台线程，不影响交易执行）。"""
        from core.usdm_report import REPORT_CHECKPOINT, load_checkpoint

        startup_delay = min(self.report_startup_delay_sec, max(1.0, self.report_interval_ms / 1000))
        if startup_delay > 0:
            self.stopped.wait(startup_delay)
        while not self.stopped.is_set():
            # 用系统时间而非 ExchangeClock（未校时前 now_ms()=0，不能用于周期调度）
            now_ms = int(time.time() * 1000)
            try:
                saved = load_checkpoint(self.settings.path, REPORT_CHECKPOINT) or {}
                last_sent = max(int(saved.get("last_sent_ms") or 0), self._last_report_sent_ms)
            except Exception as exc:
                log.warning("读取日报发送记录失败: %s", exc)
                last_sent = self._last_report_sent_ms

            due_ms = last_sent + self.report_interval_ms if last_sent else 0
            if last_sent and now_ms < due_ms:
                self.stopped.wait(max(0.1, (due_ms - now_ms) / 1000))
                continue

            if self._send_daily_report_once(now_ms, last_sent):
                # 成功后直接睡到下一个发送点，不回环紧转（即使时钟回拨或外部改动也无忙等）
                next_due = (now_ms + self.report_interval_ms) / 1000
                wait_sec = max(0.1, next_due - time.time())
                self.stopped.wait(wait_sec)
                continue
            retry_sec = min(300.0, max(5.0, self.report_interval_ms / 2000))
            log.warning("U本位日报发送未成功，将于 %.0f 秒后重试", retry_sec)
            self.stopped.wait(retry_sec)

    def _send_daily_report_once(self, now_ms, last_sent=0, bot=None):
        from core.usdm_report import (
            HEALTH_CHECKPOINT,
            REPORT_CHECKPOINT,
            build_daily_report,
            load_checkpoint,
            save_checkpoint,
        )

        try:
            e = self.engine
            s = e.state or {}
            max_span = max(self.report_interval_ms * 2, 3600000)
            if last_sent and 0 < now_ms - last_sent <= max_span:
                window_start = last_sent
            else:
                window_start = now_ms - max(self.report_interval_ms, 60000)

            data = build_daily_report(
                self.settings.path, window_start, now_ms, self.report_count
            )
            health = load_checkpoint(self.settings.path, HEALTH_CHECKPOINT) or {}

            if e.flat:
                pos_txt = "无持仓"
            else:
                side_cn = "多仓" if s.get("side") == "long" else "空仓"
                pos_txt = f"{side_cn} {s.get('qty', '-')} BTC @ 均价 {s.get('avg', '-')}"
                try:
                    if e.active("sl"):
                        pos_txt += "（保护止损已挂）"
                except Exception:
                    pass

            runtime_info = dict(
                balance=health.get("balance"),
                price=str(self.bar.close) if self.bar is not None else health.get("price"),
                phase=s.get("phase", "CLOSED"),
                position_text=pos_txt,
                ready=bool(getattr(e, "ready", False)),
                warmed=self.warmed.is_set(),
                paused=self.settings.path.with_suffix(".pause").exists(),
                expired=self.expired,
                bar_delay_ms=health.get("bar_delay_ms"),
                signal_delay_ms=health.get("signal_delay_ms"),
                reconciled=health.get("reconciled"),
                heartbeat=health.get("heartbeat"),
                reason=health.get("reason") or "",
            )

            if bot is None:
                from interaction_module.feishu_bot import FeishuBot

                bot = FeishuBot()

            sent = bool(bot.send_usdm_daily_report(data, self.settings.mode, runtime_info))
            if not sent:
                log.error("U本位日报飞书推送返回失败（详细原因见 feishu 日志）")
                return False

            self._last_report_sent_ms = now_ms
            try:
                save_checkpoint(self.settings.path, REPORT_CHECKPOINT, {"last_sent_ms": now_ms})
            except Exception as exc:
                log.warning("日报已发送，但持久化发送时间失败（本进程内仍按已发处理）: %s", exc)
            log.info("U本位24小时日报已发送（区间平仓 %s 笔）", data.get("count"))
            return True
        except Exception as exc:
            self.last_report_error = f"{type(exc).__name__}: {exc}"
            log.error("U本位日报生成/发送异常: %s", self.last_report_error)
            return False

    def run_notifications(self):
        from interaction_module.feishu_bot import FeishuBot

        bot = FeishuBot()
        # 启动自检：配置缺失/未启用必须打到 journald 可见的 ERROR 级，不能只在 DEBUG 静默跳过
        if not bot.enabled or not bot.webhooks:
            log.error(
                "U本位飞书通知不可用：enabled=%s, 已配置webhook数=%d。"
                "请在 systemd 加载的 .env.usdm 中设置 FEISHU_ENABLED=1 和 FEISHU_WEBHOOK 后重启服务",
                bot.enabled, len(bot.webhooks),
            )
        else:
            log.info("U本位飞书通知自检通过：push_freq=%s, webhook数=%d", bot.push_freq, len(bot.webhooks))

        while not self.stopped.is_set():
            try:
                msg = self.notices.get(timeout=1)
            except queue.Empty:
                continue
            sent = False
            try:
                sent = bool(bot.send_usdm_notice(self.settings.mode, msg))
            except Exception as exc:
                log.error("交易告警发送异常: %s", exc)
            if not sent:
                log.error("交易告警飞书未发送成功，2 秒后重试一次: %s", msg[:120])
                self.stopped.wait(2)
                if self.stopped.is_set():
                    return
                try:
                    if not bot.send_usdm_notice(self.settings.mode, msg):
                        log.error("交易告警重试仍失败，本条放弃（详见 feishu 日志）: %s", msg[:200])
                except Exception as exc:
                    log.error("交易告警重试异常: %s", exc)

    def start(self):
        tasks = [self.run_orders, self.run_market]
        if self.settings.mode != "shadow":
            tasks.append(self.run_notifications)
        if self.report_interval_ms > 0:
            tasks.append(self.run_daily_report)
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
