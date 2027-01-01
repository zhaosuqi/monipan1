import queue
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest
from requests.exceptions import ReadTimeout

from exchange_layer.binance_usdm_exchange import Exchange, make_client
from trade_module.usdm_runtime import Runtime


def _serve(handler_cls):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def test_make_client_get_retries_but_post_never_retries():
    calls = {"get_time": 0, "get_balance": 0, "post": 0, "get_429": 0}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, body, code=200, headers=None):
            payload = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(payload)
            except Exception:
                pass

        def do_GET(self):
            if self.path.startswith("/fapi/v1/time"):
                calls["get_time"] += 1
                if calls["get_time"] == 1:
                    time.sleep(0.9)
                self._json('{"serverTime": 1234567890123}')
            elif self.path.startswith("/fapi/v1/limited"):
                calls["get_429"] += 1
                self._json('{"code":-1003,"msg":"too many"}', 429, {"Retry-After": "7"})
            else:
                self._json("[]")

        def do_POST(self):
            calls["post"] += 1
            time.sleep(0.9)
            self._json('{"orderId":1,"status":"NEW"}')

    srv = _serve(H)
    try:
        c = make_client("k", "s", False)
        c.FUTURES_URL = f"http://127.0.0.1:{srv.server_address[1]}/fapi"
        c._requests_params["timeout"] = (1, 0.4)

        # 第 1 次 GET /time 超时，第 2 次自动重试成功，无需上层介入
        assert c.futures_time()["serverTime"] == 1234567890123
        assert calls["get_time"] == 2

        # POST 超时不自动重发（只到达服务端 1 次即抛出 ReadTimeout）
        from binance.exceptions import BinanceAPIException

        with pytest.raises(Exception) as post_exc:
            c._request_futures_api(
                "post", "order", signed=True, version=1, data={"symbol": "BTCUSDT"}
            )
        assert not isinstance(post_exc.value, BinanceAPIException)
        time.sleep(1.2)  # 等待服务端慢响应线程收尾
        assert calls["post"] == 1

        # 429 不在底层重试，直接抛 BinanceAPIException 并保留 Retry-After 供上层退避
        with pytest.raises(BinanceAPIException) as exc_info:
            c._request_futures_api("get", "limited", signed=True, version=1, data={})
        assert exc_info.value.response.status_code == 429
        assert exc_info.value.response.headers.get("Retry-After") == "7"
        assert calls["get_429"] == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_exchange_account_caches_only_successful_static_checks():
    c = Mock()
    c.futures_get_multi_assets_mode.return_value = {"multiAssetsMargin": "false"}
    c.futures_get_position_mode.return_value = {"dualSidePosition": "false"}
    c.futures_symbol_config.return_value = [{"symbol": "BTCUSDT", "leverage": "5"}]
    c.futures_account_balance.return_value = [
        {"asset": "USDT", "balance": "1000", "availableBalance": "900", "crossUnPnl": "1"}
    ]
    ex = Exchange(c)
    ex.account(5)
    ex.account(5)
    assert c.futures_get_multi_assets_mode.call_count == 1
    assert c.futures_symbol_config.call_count == 1
    assert c.futures_get_position_mode.call_count == 2  # 模式与余额每次都实时查
    assert c.futures_account_balance.call_count == 2

    # 失败不缓存：每次开仓前检查都重查并拒绝
    bad = Mock()
    bad.futures_get_multi_assets_mode.return_value = {"multiAssetsMargin": "true"}
    ex2 = Exchange(bad)
    for _ in range(2):
        with pytest.raises(ValueError, match="不支持多资产保证金"):
            ex2.account(5)
    assert bad.futures_get_multi_assets_mode.call_count == 2


def _bare_runtime(tmp_path):
    rt = Runtime.__new__(Runtime)
    rt.settings = NS(
        mode="live", path=tmp_path / "usdm_live_test.sqlite3", ttl_ms=10000
    )
    rt.stopped = threading.Event()
    rt.notices = queue.Queue(maxsize=100)
    rt.last_alert = {}
    rt.last_health = time.monotonic()  # 测试里不让健康快照分支干扰
    rt._order_fail_count = 0
    rt._order_fail_since = None
    rt._order_alerted = False
    rt.bar = None
    rt.signal = None
    rt.last_bar_ms = 0
    rt.last_signal_ms = 0
    rt.expired = 0
    rt.wake = threading.Event()

    ledger_data = {"health": {"reason": "", "heartbeat": 0}}
    ledger = NS(
        get=lambda name: dict(ledger_data[name]),
        put=lambda name, val: ledger_data.__setitem__(name, dict(val)),
    )
    rt.engine = NS(
        ready=True,
        error="",
        due=0,
        last_ok=int(time.time() * 1000),
        ledger=ledger,
        state={"phase": "CLOSED"},
        active=lambda role: [],
        flat=True,
    )
    rt._ledger_data = ledger_data
    return rt


def _run_orders_steps(rt, outcomes):
    """把 advance() 依次替换为 outcomes 中的行为，并在跑完指定步数后停止循环。"""
    seq = list(outcomes)
    calls = []

    def advance():
        if len(calls) >= len(seq):
            rt.stopped.set()
            return
        item = seq[len(calls)]
        calls.append(1)
        if isinstance(item, Exception):
            raise item
        rt.engine.ready = True
        rt.engine.error = ""

    rt.advance = advance
    rt.stopped.wait = lambda timeout: False
    rt.wake = NS(wait=lambda t: False, clear=lambda: None, set=lambda: None)
    rt.run_orders()
    return len(calls)


def _drain(q):
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def test_transient_network_error_silent_and_recovers(tmp_path):
    rt = _bare_runtime(tmp_path)
    err = ReadTimeout("HTTPSConnectionPool(host='fapi.binance.com'): Read timed out.")
    _run_orders_steps(rt, [err, "ok"])
    assert _drain(rt.notices) == []  # 单次网络抖动不发飞书
    assert rt.engine.ready is True and rt.engine.error == ""
    assert rt._ledger_data["health"]["reason"] == ""


def test_persistent_network_error_alerts_once_then_recovers(tmp_path):
    rt = _bare_runtime(tmp_path)
    err = ReadTimeout("timeout url https://fapi.binance.com/fapi/v1/xxx?signature=deadbeef1234&ts=1")
    # 连续 4 次失败（第 3 次触发告警，第 4 次不重复告警），随后恢复 1 次（发 1 条恢复通知）
    _run_orders_steps(rt, [err, err, err, err, "ok", "ok"])
    msgs = _drain(rt.notices)
    assert len(msgs) == 2
    assert msgs[0].startswith("暂停新开，执行巡检异常 ReadTimeout")
    assert "deadbeef1234" not in msgs[0] and "signature=***" in msgs[0]
    assert "已恢复" in msgs[1]
    assert rt.engine.ready is True
    assert rt._ledger_data["health"]["reason"] == ""


def test_business_value_error_alerts_immediately(tmp_path):
    rt = _bare_runtime(tmp_path)
    _run_orders_steps(rt, [ValueError("不支持多资产保证金"), "ok"])
    msgs = _drain(rt.notices)
    assert msgs == ["暂停新开，执行巡检异常 ValueError: 不支持多资产保证金"]


def test_ensure_filters_caches_exchange_info(tmp_path):
    cfg = NS(
        data_dir=tmp_path,
        OPEN_TAKER_OR_MAKER="MAKER",
        OPEN_MAKER_PRICE_OFFSET=5,
        OPEN_MAKER_PRICE_RATIO=0,
        STOP_LOSS_POINTS=500,
    )
    rt = Runtime.__new__(Runtime)
    # 直接构造轻量 Engine 验证 _ensure_filters 缓存
    from trade_module.usdm_engine import Engine

    api = Mock()
    api.futures_exchange_info.return_value = {
        "symbols": [
            dict(
                symbol="BTCUSDT",
                status="TRADING",
                contractType="PERPETUAL",
                marginAsset="USDT",
                baseAsset="BTC",
                filters=[
                    dict(
                        filterType="PRICE_FILTER",
                        tickSize=".1",
                        minPrice="0",
                        maxPrice="1000000",
                    )
                ],
            )
        ]
    }
    ledger = Mock()
    ledger.get.return_value = {"phase": "CLOSED"}
    clock = Mock()
    clock.now_ms.return_value = 121000
    settings = NS(mode="shadow", path=tmp_path / "usdm_shadow_t.sqlite3", ttl_ms=10000, base="KLINE_CLOSE", cap=1000)
    eng = Engine(settings, cfg, api, ledger, clock, lambda m: None)
    eng._ensure_filters()
    eng._ensure_filters()
    assert api.futures_exchange_info.call_count == 1
    eng.filters_ts -= 601
    eng._ensure_filters()
    assert api.futures_exchange_info.call_count == 2
