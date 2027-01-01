#!/usr/bin/env python3
"""飞书通知机器人 - 支持开仓、平仓、止盈等交易事件通知"""
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import requests

from core.config import config
from core.logger import get_logger


def parse_webhooks(raw: str) -> List[str]:
    """解析逗号分隔的 webhook 配置，返回地址列表（每条消息推送到全部地址）。"""
    return [w.strip() for w in (raw or '').split(',') if w.strip()]


class FeishuBot:
    # 东八区时区
    TZ_EAST8 = timezone(timedelta(hours=8))

    # 推送频次模式
    PUSH_FREQ_HIGH = 'high'  # 高频：全部推送
    PUSH_FREQ_LOW = 'low'    # 低频：止盈回撤 + 平仓止损 + 交易报告 + 系统启动 + 异常告警

    # 低频模式下保留的平仓原因（止损平仓、回撤平仓）
    LOW_FREQ_CLOSE_REASONS = {'stop_loss', 'stop_loss_remote', 'drawdown_close'}

    @staticmethod
    def _resolve_display_asset(symbol: str) -> str:
        """从交易对中提取用于显示的基础币种，例如 XXXUSD_PERP -> XXX。"""
        symbol_upper = (symbol or '').upper()
        if not symbol_upper:
            return 'ASSET'

        symbol_main = symbol_upper.split('_', 1)[0]
        for quote_suffix in ('USDT', 'USDC', 'BUSD', 'FDUSD', 'TUSD', 'USD'):
            if symbol_main.endswith(quote_suffix) and len(symbol_main) > len(quote_suffix):
                return symbol_main[:-len(quote_suffix)]

        return symbol_main

    def __init__(self):
        self.logger = get_logger('interaction_module.feishu')
        self.webhook = config.FEISHU_WEBHOOK
        # 支持逗号分隔多个 webhook，每条消息推送到全部地址（实现多群同推）
        self.webhooks = parse_webhooks(self.webhook)
        self.enabled = config.FEISHU_ENABLED
        self.display_asset = self._resolve_display_asset(getattr(config, 'SYMBOL', ''))
        self.push_freq = getattr(config, 'FEISHU_PUSH_FREQ', self.PUSH_FREQ_HIGH).lower()

    def _should_push(self, category: str, reason: str = None) -> bool:
        """根据推送频次模式判断该类别消息是否应发送。

        高频(high): 全部放行。
        低频(low): 放行止盈回撤通知、止损/回撤导致的平仓通知、交易报告
        （含无交易心跳）、系统启动通知、异常告警。
        """
        if self.push_freq != self.PUSH_FREQ_LOW:
            return True

        if category == 'close_position':
            return (reason or '').lower() in self.LOW_FREQ_CLOSE_REASONS
        if category in ('tp_pullback', 'trade_report', 'no_trade',
                        'system_startup', 'alert'):
            return True

        self.logger.debug(f"低频推送模式，跳过 {category} 类消息")
        return False

    @staticmethod
    def _get_now_str() -> str:
        """获取当前东八区时间字符串"""
        return datetime.now(FeishuBot.TZ_EAST8).strftime("%Y-%m-%d %H:%M:%S")

    def send_usdm_notice(self, mode, message):
        if mode not in ("live", "testnet"):
            return False
        return self.send_message(f"[{mode}] BTCUSDT · USDT 保证金\n{message}", category="alert")

    def send_usdm_daily_report(self, report: dict, mode: str = "live", runtime: dict = None) -> bool:
        """发送 U 本位定时日报（兼保活心跳：无成交也发送，携带运行自检状态）。

        category 取 trade_report / no_trade，低频推送模式下均放行。
        """
        runtime = runtime or {}
        count = int(report.get('count', 0) or 0)
        category = 'trade_report' if count else 'no_trade'
        if not self._should_push(category):
            return False

        mode_cn = {'live': '实盘', 'testnet': '测试网', 'shadow': '影子'}.get(mode, str(mode))
        net = float(report.get('net_usdt', 0.0) or 0.0)
        gross = float(report.get('gross_usdt', 0.0) or 0.0)
        fee = float(report.get('fee_usdt', 0.0) or 0.0)
        funding = float(report.get('funding_usdt', 0.0) or 0.0)

        if count == 0:
            title = f"📊 U本位24小时日报 · 无交易心跳 💤 [{mode_cn}]"
            template = "blue"
        else:
            if net > 0:
                pnl_icon, template = "盈利 ✅", "green"
            elif net < 0:
                pnl_icon, template = "亏损 ❌", "red"
            else:
                pnl_icon, template = "平手 ➖", "blue"
            title = f"📊 U本位24小时日报 · {pnl_icon} [{mode_cn}]"

        win = int(report.get('win_count', 0) or 0)
        loss = int(report.get('loss_count', 0) or 0)
        win_rate = f"{win / count * 100:.1f}%" if count else "-"

        def md_field(label, value):
            return {"is_short": True, "text": {"tag": "lark_md", "content": f"**{label}**\n{value}"}}

        def md_div(content):
            return {"tag": "div", "text": {"tag": "lark_md", "content": content}}

        elements = [
            {
                "tag": "div",
                "fields": [
                    md_field("统计区间(北京)", report.get('window_range_text', '-')),
                    md_field("平仓笔数 / 胜率", f"{count} 笔 ({win}胜/{loss}负) · {win_rate}"),
                    md_field("区间净盈亏", f"{net:+.2f} USDT"),
                    md_field("毛盈亏 / 手续费", f"{gross:+.2f} / -{fee:.2f} USDT"),
                    md_field("资金费(收入+/支出-)", f"{funding:+.4f} USDT"),
                    md_field("净盈亏口径", "毛盈亏-手续费(资金费另计)"),
                ],
            },
            {"tag": "hr"},
        ]

        bal = runtime.get('balance') or {}
        wallet = f"{float(bal['total_wallet_balance']):.2f} USDT" if bal.get('total_wallet_balance') is not None else "-"
        avail = f"{float(bal['available_balance']):.2f} USDT" if bal.get('available_balance') is not None else "-"
        unr = f"{float(bal['unrealized_pnl']):+.2f} USDT" if bal.get('unrealized_pnl') is not None else "-"
        position_txt = runtime.get('position_text') or "空仓"
        elements.append(md_div(
            "**账户与当前持仓**\n"
            f"钱包余额: {wallet} ｜ 可用保证金: {avail}\n"
            f"未实现盈亏: {unr} ｜ 最新价: {runtime.get('price') or '-'} USDT\n"
            f"持仓/阶段: {position_txt} ({runtime.get('phase', 'CLOSED')})"
        ))
        elements.append({"tag": "hr"})

        now_ms = int(report.get('window_end_ms') or 0)
        hb = runtime.get('heartbeat')
        if hb:
            hb_lag = (now_ms - int(hb)) / 1000 if now_ms else 0
            hb_txt = f"{'✅' if 0 <= hb_lag <= 15 else '⚠️ 异常'} ({hb_lag:.0f}s 前更新)"
        else:
            hb_txt = "⚠️ 暂无账本心跳记录"
        rec = runtime.get('reconciled')
        rec_txt = f"{max(0, now_ms - int(rec)) / 1000:.0f}s 前" if rec and now_ms else "-"
        bar_delay = runtime.get('bar_delay_ms')
        sig_delay = runtime.get('signal_delay_ms')
        ready_txt = "✅ 就绪" if runtime.get('ready') else "⚠️ 未就绪"
        warm_txt = "✅ 已预热" if runtime.get('warmed') else "⚠️ 预热中"
        pause_txt = "⏸ 已暂停开仓" if runtime.get('paused') else "正常开仓"
        elements.append(md_div(
            "**保活自检（服务运行中）**\n"
            f"账本心跳: {hb_txt} ｜ 最近对账: {rec_txt}\n"
            f"账户就绪: {ready_txt} ｜ 信号预热: {warm_txt} ｜ 开仓状态: {pause_txt}\n"
            f"行情延迟: {bar_delay if bar_delay is not None else '-'}ms ｜ "
            f"信号延迟: {sig_delay if sig_delay is not None else '-'}ms ｜ "
            f"累计超时作废信号: {runtime.get('expired', 0)}"
        ))

        reason = (runtime.get('reason') or '').strip()
        if reason:
            elements.append(md_div(f"**⚠️ 异常提示**\n{reason[:500]}"))
        other_fees = report.get('other_fees') or {}
        if other_fees:
            fees_str = ", ".join(f"{k}: {v:.8f}" for k, v in other_fees.items())
            elements.append(md_div(f"另有未折算手续费（非USDT）：{fees_str}"))

        trades = report.get('trades') or []
        if trades:
            lines = []
            for i, t in enumerate(trades, 1):
                side_cn = "多" if t.get('side') == 'long' else "空"
                lines.append(
                    f"{i}. {t.get('exit_time', '-')} | {side_cn} | "
                    f"{t.get('entry_price', 0):.1f}→{t.get('exit_price', 0):.1f} | "
                    f"{t.get('net_pnl', 0):+.2f}U | 费{t.get('fee', 0):.2f} | {t.get('reason', '')}"
                )
            if report.get('omitted'):
                lines.append(f"... 其余 {report['omitted']} 笔已计入上方汇总，不再逐条展示")
            elements.append({"tag": "hr"})
            elements.append(md_div(
                f"**平仓明细（展示最近 {len(trades)} 条）**\n```\n" + "\n".join(lines) + "\n```"
            ))
        else:
            elements.append({"tag": "hr"})
            elements.append(md_div("💤 **本统计区间内无已平仓交易**，系统持续在线监控中。"))

        elements.append({"tag": "hr"})
        elements.append({
            "tag": "div",
            "fields": [
                md_field("报告时间(北京)", report.get('report_time_text') or self._get_now_str()),
                md_field("市场 / 标的", "BTCUSDT 永续 (U本位)"),
            ],
        })

        body = {
            "header": {"title": {"content": title, "tag": "plain_text"}, "template": template},
            "elements": elements,
        }
        return self._send_rich_card(body)

    def send_message(self, message: str, category: str = 'message') -> bool:
        """发送普通文本消息

        Args:
            message: 消息内容
            category: 消息类别，默认 'message'（低频模式下过滤）；
                      异常告警类文本消息可传 'alert'（低频模式放行）
        """
        if not self._should_push(category):
            return False
        if not self.enabled:
            self.logger.debug("飞书未启用 (FEISHU_ENABLED=0)，跳过发送")
            return False

        data = {
            "msg_type": "text",
            "content": {"text": message}
        }
        return self._post_to_all_webhooks(data, desc='文本消息')

    def _post_to_all_webhooks(self, data: Dict, desc: str = '消息') -> bool:
        """POST 到全部 webhook 地址（逗号分隔多地址时逐条推送）。

        单个地址失败不影响其他地址；全部成功才返回 True。
        """
        if not self.webhooks:
            self.logger.warning("飞书Webhook未配置 (FEISHU_WEBHOOK为空)，跳过发送")
            return False

        all_ok = True
        total = len(self.webhooks)
        for idx, webhook in enumerate(self.webhooks, 1):
            target = f"webhook {idx}/{total}"
            for attempt in (1, 2):
                try:
                    response = requests.post(webhook, json=data, timeout=5)
                    body = None
                    try:
                        body = response.json()
                    except Exception:
                        body = None

                    # 飞书自定义机器人业务错误（限流、关键词拦截、卡片字段非法等）也返回 HTTP 200，
                    # 必须检查 body 里的 code / StatusCode，不能只看 HTTP 200 就当作成功。
                    if response.status_code != 200:
                        ok = False
                        code = None
                        msg = f"HTTP {response.status_code}"
                    elif isinstance(body, dict):
                        code = body.get('code', body.get('StatusCode', 0))
                        msg = str(body.get('msg') or body.get('StatusMessage') or '')
                        ok = code in (0, '0', None)
                    else:
                        ok = True
                        code = None
                        msg = ''

                    if ok:
                        self.logger.debug(f"飞书{desc}发送成功 ({target})")
                        break

                    msg_lower = msg.lower()
                    is_rate_limit = (
                        response.status_code == 429
                        or code in (9499, 11232)
                        or 'rate limit' in msg_lower
                        or 'too many' in msg_lower
                    )
                    if is_rate_limit and attempt == 1:
                        self.logger.warning(
                            f"飞书{desc}触发平台限流 ({target}): code={code} msg={msg}，2 秒后重试一次"
                        )
                        time.sleep(2)
                        continue

                    self.logger.error(
                        f"飞书{desc}发送失败/被拒 ({target}): HTTP={response.status_code} "
                        f"code={code} msg={msg} body={response.text[:300]}"
                    )
                    all_ok = False
                    break
                except Exception as e:
                    self.logger.error(f"飞书{desc}发送异常 ({target}): {e}")
                    all_ok = False
                    break
        return all_ok

    def _send_rich_card(self, card: Dict) -> bool:
        """发送富文本卡片消息"""
        if not self.enabled:
            self.logger.debug("飞书未启用 (FEISHU_ENABLED=0)，跳过发送")
            return False

        data = {
            "msg_type": "interactive",
            "card": card
        }
        return self._post_to_all_webhooks(data, desc='卡片消息')

    def send_open_signal_detected_notification(
        self,
        symbol: str,
        side: str,
        close_price: float,
        high_price: float,
        low_price: float,
        available_capital: float,
        capital_asset: str,
        signal_name: str,
        ts: Optional[datetime] = None
    ) -> bool:
        """
        发送检测到开仓信号通知（尚未下单）
        """
        if not self._should_push('open_signal'):
            return False
        side_cn = "做多 📈" if side == 'long' else "做空 📉"
        side_color = "blue" if side == 'long' else "red"
        time_str = ts.strftime("%Y-%m-%d %H:%M:%S") if ts else datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        card = {
            "header": {
                "title": {
                    "content": f"检测到开仓信号 🎯 {side_cn}",
                    "tag": "plain_text"
                },
                "template": side_color
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**交易对**\n{symbol}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**信号方向**\n{side_cn}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**时间**\n{time_str}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**收盘价**\n${close_price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**最高价**\n${high_price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**最低价**\n${low_price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**可用资金**\n{available_capital:.6f} {capital_asset}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**信号来源**\n{signal_name}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**发送时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)

    def send_open_order_placed_notification(
        self,
        symbol: str,
        side: str,
        price: float,
        contracts: int,
        signal_name: str,
        order_id: str,
        ts: Optional[datetime] = None
    ) -> bool:
        """
        发送开仓挂单通知（富文本卡片）
        """
        if not self._should_push('open_placed'):
            return False
        side_cn = "做多 📈" if side == 'long' else "做空 📉"
        side_color = "blue"
        time_str = ts.strftime("%Y-%m-%d %H:%M:%S") if ts else datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        card = {
            "header": {
                "title": {
                    "content": f"开仓挂单 📝 {side_cn}",
                    "tag": "plain_text"
                },
                "template": side_color
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**交易对**\n{symbol}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**方向**\n{side_cn}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**挂单价格**\n${price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**挂单数量**\n{contracts}张"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**订单ID**\n{order_id}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**信号来源**\n{signal_name}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**挂单时间**\n{time_str}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**发送时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)

    def send_open_order_filled_notification(
        self,
        symbol: str,
        side: str,
        price: float,
        contracts: int,
        signal_name: str,
        ts: Optional[datetime] = None,
        tp1_price: Optional[float] = None,
        sl_price: Optional[float] = None
    ) -> bool:
        """
        发送开仓成交通知（富文本卡片）
        """
        if not self._should_push('open_filled'):
            return False
        side_cn = "做多 📈" if side == 'long' else "做空 📉"
        side_color = "green" if side == 'long' else "red"
        time_str = ts.strftime("%Y-%m-%d %H:%M:%S") if ts else datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        card = {
            "header": {
                "title": {
                    "content": f"开仓成交 ✅ {side_cn}",
                    "tag": "plain_text"
                },
                "template": side_color
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**交易对**\n{symbol}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**方向**\n{side_cn}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**成交价格**\n${price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**成交数量**\n{contracts}张"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**信号来源**\n{signal_name}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**成交时间**\n{time_str}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**一级止盈**\n${tp1_price:.2f}" if tp1_price else "**一级止盈**\n-"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**止损价格**\n${sl_price:.2f}" if sl_price else "**止损价格**\n-"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**发送时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)

    def send_open_order_canceled_notification(
        self,
        symbol: str,
        side: str,
        price: float,
        contracts: int,
        signal_name: str,
        order_id: str,
        reason: str,
        ts: Optional[datetime] = None
    ) -> bool:
        """
        发送开仓挂单撤回通知（未成交）
        """
        if not self._should_push('open_canceled'):
            return False
        side_cn = "做多 📈" if side == 'long' else "做空 📉"
        time_str = ts.strftime("%Y-%m-%d %H:%M:%S") if ts else datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        card = {
            "header": {
                "title": {
                    "content": f"挂单撤回 ↩️ {side_cn}",
                    "tag": "plain_text"
                },
                "template": "orange"
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**交易对**\n{symbol}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**方向**\n{side_cn}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**挂单价格**\n${price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**挂单数量**\n{contracts}张"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**订单ID**\n{order_id}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**原因**\n{reason}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**信号来源**\n{signal_name}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**撤单时间**\n{time_str}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**发送时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)

    def send_close_position_notification(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        close_price: float,
        contracts: int,
        entry_time: datetime,
        close_time: datetime,
        gross_btc: float,
        fee_btc: float,
        net_btc: float,
        reason: str,
        tp_hit: list = None,
        total_balance_btc: float = 0.0
    ) -> bool:
        """
        发送平仓通知（富文本卡片，含详细盈亏）

        Args:
            symbol: 交易对
            side: 方向 (long/short)
            entry_price: 开仓价格
            close_price: 平仓价格
            contracts: 合约数量
            entry_time: 开仓时间
            close_time: 平仓时间
            gross_btc: 毛盈亏(基础币种)
            fee_btc: 手续费(基础币种)
            net_btc: 净盈亏(基础币种)
            reason: 平仓原因
            tp_hit: 已触发的止盈级别
            total_balance_btc: 当前总余额(基础币种)
        """
        if not self._should_push('close_position', reason=reason):
            return False
        # 调试日志：检查传入的价格
        self.logger.info(f"[飞书平仓通知] entry_price={entry_price:.2f}, close_price={close_price:.2f}")

        # 中文方向显示
        side_cn = "做多" if side == 'long' else "做空"

        # 盈亏颜色和图标
        if net_btc > 0:
            pnl_color = "green"
            pnl_icon = "盈利 ✅"
        elif net_btc < 0:
            pnl_color = "red"
            pnl_icon = "亏损 ❌"
        else:
            pnl_color = "grey"
            pnl_icon = "平手 ➖"

        # 计算持仓时长
        duration = close_time - entry_time
        hours, remainder = divmod(duration.total_seconds(), 3600)
        minutes, _ = divmod(remainder, 60)
        duration_str = f"{int(hours)}h{int(minutes)}m"

        time_str = close_time.strftime("%Y-%m-%d %H:%M:%S")

        # 止盈级别显示
        tp_str = ", ".join([f"L{x}" for x in (tp_hit or [])]) if tp_hit else "无"

        # 原因标签
        reason_badge = self._get_reason_badge(reason)

        card = {
            "header": {
                "title": {
                    "content": f"平仓通知 - {pnl_icon}",
                    "tag": "plain_text"
                },
                "template": pnl_color
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**交易对**\n{symbol}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**方向**\n{side_cn}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**开仓价**\n${entry_price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**平仓价**\n${close_price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**合约数量**\n{contracts}张"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**持仓时长**\n{duration_str}"
                            }
                        }
                    ]
                },
                {
                    "tag": "hr"
                },
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**毛盈亏**\n{gross_btc:+.8f} {self.display_asset}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**手续费**\n-{fee_btc:.8f} {self.display_asset}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**净盈亏**\n**{net_btc:+.8f} {self.display_asset}**"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**当前总余额**\n**{total_balance_btc:.6f} {self.display_asset}** 💰"
                            }
                        }
                    ]
                },
                {
                    "tag": "hr"
                },
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**平仓原因**\n{reason_badge}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**止盈级别**\n{tp_str}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**平仓时间**\n{time_str}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**发送时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)

    def send_tp_hit_notification(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        current_price: float,
        tp_level: int,
        tp_price: float,
        contracts: int,
        unrealized_pnl: float
    ) -> bool:
        """
        发送止盈级别触发通知

        Args:
            symbol: 交易对
            side: 方向
            entry_price: 开仓价格
            current_price: 当前价格
            tp_level: 止盈级别 (1, 2, 3...)
            tp_price: 止盈价格
            contracts: 合约数量
            unrealized_pnl: 未实现盈亏(USD)
        """
        if not self._should_push('tp_hit'):
            return False
        side_cn = "做多 📈" if side == 'long' else "做空 📉"

        card = {
            "header": {
                "title": {
                    "content": f"止盈触发 🎯 - L{tp_level}",
                    "tag": "plain_text"
                },
                "template": "blue"
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**交易对**\n{symbol}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**方向**\n{side_cn}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**开仓价**\n${entry_price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**当前价**\n${current_price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**止盈级别**\nL{tp_level} (${tp_price:.2f})"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**未实现盈亏**\n${unrealized_pnl:+.2f}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**发送时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)

    def send_tp_pullback_notification(
        self,
        symbol: str,
        side: str,
        entry_price: float,
        current_price: float,
        highest_tp_level: int,
        pullback_price: float,
        unrealized_pnl: float,
        contracts: int
    ) -> bool:
        """
        发送止盈回撤通知

        Args:
            symbol: 交易对
            side: 方向
            entry_price: 开仓价格
            current_price: 当前价格
            highest_tp_level: 最高触及的止盈级别
            pullback_price: 回撤触发价格
            unrealized_pnl: 未实现盈亏(USD)
            contracts: 回撤的合约数量
        """
        if not self._should_push('tp_pullback'):
            return False
        side_cn = "做多" if side == 'long' else "做空"

        card = {
            "header": {
                "title": {
                    "content": f"止盈回撤 ⚠️ - L{highest_tp_level}后回撤",
                    "tag": "plain_text"
                },
                "template": "orange"
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**交易对**\n{symbol}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**方向**\n{side_cn}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**开仓价**\n${entry_price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**当前价**\n${current_price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**最高级别**\nL{highest_tp_level}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**回撤价**\n${pullback_price:.2f}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**回撤数量**\n{contracts}张"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**未实现盈亏**\n${unrealized_pnl:+.2f}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**发送时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)

    def _get_reason_badge(self, reason: str) -> str:
        """根据平仓原因返回对应的徽章"""
        reason_map = {
            "TP": "<font color=green>止盈</font>",
            "tp": "<font color=green>止盈</font>",
            "止盈": "<font color=green>止盈</font>",
            "SL": "<font color=red>止损</font>",
            "sl": "<font color=red>止损</font>",
            "止损": "<font color=red>止损</font>",
            "SIGNAL": "<font color=blue>信号</font>",
            "signal": "<font color=blue>信号</font>",
            "信号": "<font color=blue>信号</font>",
            "TIMEOUT": "<font color=grey>超时</font>",
            "timeout": "<font color=grey>超时</font>",
            "超时": "<font color=grey>超时</font>",
            "DIF15": "<font color=orange>反转</font>",
            "dif15": "<font color=orange>反转</font>",
        }
        return reason_map.get(reason, reason)


    def send_system_startup_notification(
        self,
        system_name: str,
        mode: str,
        symbol: str,
        exchange_type: str = None
    ) -> bool:
        """
        发送系统启动通知

        Args:
            system_name: 系统名称
            mode: 运行模式 (测试网/实盘)
            symbol: 交易对
            exchange_type: 交易所类型
        """
        if not self._should_push('system_startup'):
            return False
        mode_color = "blue" if mode == "测试网" else "red"
        mode_icon = "🧪" if mode == "测试网" else "🔴"

        card = {
            "header": {
                "title": {
                    "content": f"系统启动通知 {mode_icon}",
                    "tag": "plain_text"
                },
                "template": mode_color
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**系统名称**\n{system_name}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**运行模式**\n{mode}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**交易对**\n{symbol}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**交易所**\n{exchange_type or '币安'}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**启动时间**\n{self._get_now_str()}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**发送时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)

    def send_binance_error_notification(
        self,
        error_message: str,
        error_type: str = "连接异常",
        mode: str = "实盘"
    ) -> bool:
        """
        发送币安接口异常通知

        Args:
            error_message: 错误信息
            error_type: 错误类型 (连接异常/下单失败/查询失败等)
            mode: 运行模式 (实盘/测试网)
        """
        if not self._should_push('alert'):
            return False
        mode_color = "red" if mode == "实盘" else "orange"
        mode_icon = "🔴" if mode == "实盘" else "🧪"

        card = {
            "header": {
                "title": {
                    "content": f"币安接口异常 ⚠️ - {error_type}",
                    "tag": "plain_text"
                },
                "template": mode_color
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**运行模式**\n{mode_icon} {mode}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**错误类型**\n{error_type}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**错误信息**\n{error_message}"
                            }
                        },
                        {
                            "is_short": False,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**发生时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)


    def send_trade_history_report(
        self,
        trades: list,
        total_balance_btc: float = 0.0,
        weekly: list = None
    ) -> bool:
        """
        发送最近交易历史报告

        Args:
            trades: 交易记录列表，每个元素包含:
                - exit_time: 平仓时间
                - side: 方向 (long/short)
                - entry_price: 开仓价格
                - exit_price: 平仓价格
                - net_pnl_btc: 净盈亏(基础币种)
                - fee_btc: 手续费(基础币种)
            total_balance_btc: 当前总余额(基础币种)
            weekly: 周收益聚合列表(可选, aggregate_weekly_pnl_btc 返回)，
                    非空时在交易明细后追加文本柱状图区块
        """
        if not self._should_push('trade_report'):
            return False
        if not trades:
            return False

        # 统计汇总
        total_pnl = sum(t.get('net_pnl_btc', 0) or 0 for t in trades)
        total_fee = sum(t.get('fee_btc', 0) or 0 for t in trades)
        win_count = sum(1 for t in trades if (t.get('net_pnl_btc', 0) or 0) > 0)
        loss_count = len(trades) - win_count

        # 报告颜色
        if total_pnl > 0:
            pnl_color = "green"
            pnl_icon = "盈利 ✅"
        elif total_pnl < 0:
            pnl_color = "red"
            pnl_icon = "亏损 ❌"
        else:
            pnl_color = "grey"
            pnl_icon = "平手 ➖"

        # 构建交易明细文本
        trade_lines = []
        for i, t in enumerate(trades, 1):
            exit_time = t.get('exit_time', '')
            if hasattr(exit_time, 'strftime'):
                time_str = exit_time.strftime('%m-%d %H:%M')
            else:
                time_str = str(exit_time)[:16] if exit_time else '-'
            
            side = t.get('side', '')
            side_cn = "多" if side == 'long' else "空"
            entry_price = t.get('entry_price', 0) or 0
            exit_price = t.get('exit_price', 0) or 0
            net_pnl = t.get('net_pnl_btc', 0) or 0
            fee = t.get('fee_btc', 0) or 0
            
            pnl_sign = "+" if net_pnl >= 0 else ""
            trade_lines.append(
                f"{i}. {time_str} | {side_cn} | "
                f"{entry_price:.1f}→{exit_price:.1f} | "
                f"{pnl_sign}{net_pnl:.6f} {self.display_asset} | 费:{fee:.6f}"
            )

        trades_content = "\n".join(trade_lines) if trade_lines else "暂无交易记录"

        card = {
            "header": {
                "title": {
                    "content": f"📊 最近{len(trades)}笔交易报告 - {pnl_icon}",
                    "tag": "plain_text"
                },
                "template": pnl_color
            },
            "elements": [
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**成功/失败**\n{win_count}/{loss_count}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**胜率**\n{win_count/len(trades)*100:.1f}%" if trades else "**胜率**\n-"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**总盈亏**\n{total_pnl:+.6f} {self.display_asset}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**总手续费**\n-{total_fee:.6f} {self.display_asset}"
                            }
                        }
                    ]
                },
                {
                    "tag": "hr"
                },
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"**交易明细**\n```\n{trades_content}\n```"
                    }
                },
                *self._weekly_card_elements(weekly),
                {
                    "tag": "hr"
                },
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**当前余额**\n{total_balance_btc:.6f} {self.display_asset}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**报告时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)

    @staticmethod
    def _weekly_card_elements(weekly: list) -> list:
        """周收益文本柱状图卡片区块（webhook 自定义机器人不支持图片，用文字柱状图）"""
        if not weekly:
            return []
        try:
            from .weekly_chart import render_weekly_text_bars
            text_bars = render_weekly_text_bars(weekly)
        except Exception:
            return []
        if not text_bars:
            return []
        return [{
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**周收益(北京时间)**\n```\n{text_bars}\n```"
            }
        }]

    def send_no_trade_notification(self, total_balance_btc: float = 0.0) -> bool:
        """
        发送无交易心跳通知

        用于交易历史报告周期内没有任何成交的场景，避免静默跳过
        导致用户误以为服务异常。

        Args:
            total_balance_btc: 当前总余额(基础币种)
        """
        if not self._should_push('no_trade'):
            return False
        card = {
            "header": {
                "title": {
                    "content": "📊 交易报告 - 本周期无交易 💤",
                    "tag": "plain_text"
                },
                "template": "grey"
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": "本报告周期内**无成交记录**。\n系统运行正常，策略未触发完整交易。"
                    }
                },
                {
                    "tag": "hr"
                },
                {
                    "tag": "div",
                    "fields": [
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**当前余额**\n{total_balance_btc:.6f} {self.display_asset}"
                            }
                        },
                        {
                            "is_short": True,
                            "text": {
                                "tag": "lark_md",
                                "content": f"**报告时间**\n{self._get_now_str()}"
                            }
                        }
                    ]
                }
            ]
        }

        return self._send_rich_card(card)
