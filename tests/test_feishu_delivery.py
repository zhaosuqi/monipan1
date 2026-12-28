from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.config_hot_reload import ConfigHotReloader
from interaction_module.feishu_bot import FeishuBot


def make_bot(webhooks=("https://example.test/hook",)):
    bot = FeishuBot.__new__(FeishuBot)
    bot.logger = Mock()
    bot.webhooks = list(webhooks)
    bot.enabled = True
    bot.push_freq = "high"
    return bot


def test_webhook_http200_with_business_error_code_is_not_treated_as_success(monkeypatch):
    bot = make_bot()
    calls = []

    def fake_post(url, json=None, timeout=None):
        calls.append((url, json))
        return SimpleNamespace(status_code=200, text='{"code": 19021, "msg": "keyword not match"}', json=lambda: {"code": 19021, "msg": "keyword not match"})

    monkeypatch.setattr("interaction_module.feishu_bot.requests.post", fake_post)
    monkeypatch.setattr("interaction_module.feishu_bot.time.sleep", Mock())

    ok = bot._post_to_all_webhooks({"msg_type": "text"}, desc="测试")
    assert ok is False and len(calls) == 1
    assert bot.logger.error.called


def test_webhook_rate_limit_retries_once_and_succeeds(monkeypatch):
    bot = make_bot()
    responses = [
        SimpleNamespace(status_code=200, text="rate limit", json=lambda: {"code": 9499, "msg": "Too many requests"}),
        SimpleNamespace(status_code=200, text="ok", json=lambda: {"code": 0, "StatusCode": 0, "msg": "success"}),
    ]
    monkeypatch.setattr("interaction_module.feishu_bot.requests.post", lambda *a, **kw: responses.pop(0))
    sleep_mock = Mock()
    monkeypatch.setattr("interaction_module.feishu_bot.time.sleep", sleep_mock)

    assert bot._post_to_all_webhooks({"msg_type": "text"}) is True
    assert sleep_mock.call_count == 1 and responses == []


def test_send_rich_card_propagates_business_failure(monkeypatch):
    bot = make_bot()
    monkeypatch.setattr(
        "interaction_module.feishu_bot.requests.post",
        lambda *a, **kw: SimpleNamespace(status_code=200, text="err", json=lambda: {"StatusCode": 19001, "StatusMessage": "invalid card"}),
    )
    assert bot._send_rich_card({"header": {}}) is False


def test_report_all_params_chunks_and_uses_alert_category():
    reloader = ConfigHotReloader.__new__(ConfigHotReloader)
    reloader.logger = Mock()
    reloader.feishu_bot = Mock()
    reloader.feishu_bot.send_message.return_value = True
    reloader.last_params = {f"param_{i:03d}": i for i in range(190)}

    reloader.report_all_params(notify_feishu=True)

    calls = reloader.feishu_bot.send_message.call_args_list
    assert len(calls) == 3  # 80 + 80 + 30
    assert all(c.kwargs.get("category") == "alert" for c in calls)
    assert "param_000" in calls[0].args[0] and "param_189" in calls[2].args[0]


def test_report_all_params_logs_warning_when_delivery_fails():
    reloader = ConfigHotReloader.__new__(ConfigHotReloader)
    reloader.logger = Mock()
    reloader.feishu_bot = Mock()
    reloader.feishu_bot.send_message.return_value = False
    reloader.last_params = {"a": 1}

    reloader.report_all_params(notify_feishu=True)
    assert reloader.logger.warning.called
