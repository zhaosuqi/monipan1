"""BTCUSDT execution only. Failed write requests propagate, including ambiguous writes."""
import time
from decimal import Decimal as D
from binance.exceptions import BinanceAPIException
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# exchange_layer/binance_usdm_exchange.py
from binance.client import Client


def make_client(key, secret, testnet):
    client = Client(
        api_key=key,
        api_secret=secret,
        testnet=testnet,
        ping=False,
        requests_params={"timeout": (3, 6)},
    )
    # 只对幂等 GET 查询做有限重试；POST/DELETE 下单撤单绝不重发，超时仍抛给上层按 clientOrderId 对账。
    # 429 不在这里重试，保留 Retry-After 交给上层 backoff 处理；5xx 重试耗尽后不包装异常。
    retry = Retry(
        total=3,
        connect=2,
        read=1,
        status=2,
        allowed_methods=frozenset(["GET"]),
        status_forcelist=(500, 502, 503, 504),
        backoff_factor=0.3,
        raise_on_status=False,
        respect_retry_after_header=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    client.session.mount("https://", adapter)
    client.session.mount("http://", adapter)
    if testnet:
        client.FUTURES_TESTNET_URL = "https://demo-fapi.binance.com/fapi"
    return client


def algo_request(client, method, params, *, listing=False):
    path = "openAlgoOrders" if listing else "algoOrder"
    if method not in ("post", "get", "delete") or (listing and method != "get"):
        raise ValueError("无效条件单请求")
    return client._request_futures_api(method, path, signed=True, version=1, data=dict(params))


def stop_params(side, trigger, client_id, hedge):
    params = dict(
        symbol="BTCUSDT",
        algoType="CONDITIONAL",
        type="STOP_MARKET",
        side={"long": "SELL", "short": "BUY"}[side],
        workingType="MARK_PRICE",
        closePosition="true",
        triggerPrice=format(trigger, "f"),
        clientAlgoId=client_id,
    )
    if hedge:
        params["positionSide"] = side.upper()
    return params


def close_params(side, qty, client_id, hedge, limit=None):
    if not qty.is_finite() or qty <= 0:
        raise ValueError("无效平仓量")
    p = dict(
        symbol="BTCUSDT",
        side={"long": "SELL", "short": "BUY"}[side],
        type="MARKET",
        quantity=format(qty, "f"),
        newClientOrderId=client_id,
    )
    if hedge:
        p["positionSide"] = side.upper()
    else:
        p["reduceOnly"] = "true"
    if limit is not None:
        p.update(type="LIMIT", price=format(limit, "f"), timeInForce="GTC")
    return p


SYMBOL = "BTCUSDT"


class Rejected(Exception):
    """A definitive order refusal, never a timeout."""


def number(value):
    result = D(str(value))
    if not result.is_finite():
        raise ValueError("non-finite exchange data")
    return result


def boolean(value):
    if str(value).lower() not in ("true", "false"):
        raise ValueError("unknown mode")
    return str(value).lower() == "true"


def rules(client):
    symbol = next(s for s in client.futures_exchange_info()["symbols"] if s["symbol"] == SYMBOL)
    if (symbol["status"], symbol["contractType"], symbol["marginAsset"], symbol["baseAsset"]) != (
        "TRADING",
        "PERPETUAL",
        "USDT",
        "BTC",
    ):
        raise ValueError("BTCUSDT 合约不可用")
    return {f["filterType"]: f for f in symbol["filters"]}


class Exchange:
    def __init__(self, client):
        self.client = client
        self.hedge = False
        self._static_check_ts = None

    def account(self, leverage):
        # 多资产模式与杠杆属静态账户配置，60 秒内复用检查结果；检查失败不缓存，每次都重查。
        # 持仓方向模式 mode() 与余额 balance() 每次实时查询。
        c = self.client
        now = time.monotonic()
        if self._static_check_ts is None or now - self._static_check_ts >= 60:
            if boolean(c.futures_get_multi_assets_mode()["multiAssetsMargin"]):
                raise ValueError("不支持多资产保证金")
            info = next(s for s in c.futures_symbol_config(symbol=SYMBOL) if s["symbol"] == SYMBOL)
            if number(info["leverage"]) != number(leverage):
                raise ValueError("交易所杠杆与配置不一致")
            self._static_check_ts = now
        self.hedge = self.mode()
        return self.balance()

    def mode(self):
        return boolean(self.client.futures_get_position_mode()["dualSidePosition"])

    def balance(self):
        asset = next(s for s in self.client.futures_account_balance() if s["asset"] == "USDT")
        self.unrealized = number(asset.get("crossUnPnl", 0))
        return number(asset["balance"]), number(asset["availableBalance"])

    def position(self):
        rows = self.client.futures_position_information(symbol=SYMBOL)
        if not isinstance(rows, list):
            raise ValueError("持仓查询失败")
        found = []
        for row in rows:
            if row["symbol"] != SYMBOL:
                raise ValueError("持仓交易对异常")
            amt = number(row["positionAmt"])
            if amt:
                side = "long" if amt > 0 else "short"
                price = number(row["entryPrice"])
                if price <= 0 or row["positionSide"] != (side.upper() if self.hedge else "BOTH"):
                    raise ValueError("仓位或账户模式不一致")
                found.append((side, abs(amt), price))
        if len(found) > 1:
            raise ValueError("发现双边持仓")
        return found[0] if found else None

    def pending(self):
        regular = self.client.futures_get_open_orders(symbol=SYMBOL)
        algo = algo_request(self.client, "get", dict(symbol=SYMBOL), listing=True)
        if not isinstance(regular, list) or not isinstance(algo, list):
            raise ValueError("挂单查询异常")
        return {("order", r["clientOrderId"]) for r in regular} | {
            ("algo", a["clientAlgoId"]) for a in algo
        }

    def submit(self, kind, params):
        try:
            if kind == "algo":
                return algo_request(self.client, "post", params)
            return self.client.futures_create_order(**params)
        except BinanceAPIException as exc:
            # Transport errors, duplicate IDs and unknown outcomes must be reconciled.
            if exc.status_code == 400 and exc.code in (
                -1102,
                -1106,
                -1111,
                -2019,
                -2021,
                -2022,
                -4003,
                -4014,
                -4164,
            ):
                raise Rejected(str(exc.code)) from exc
            raise

    def lookup(self, kind, cid):
        if kind == "algo":
            return algo_request(self.client, "get", {"clientAlgoId": cid})
        return self.client.futures_get_order(symbol=SYMBOL, origClientOrderId=cid)

    def cancel(self, kind, cid):
        if kind == "algo":
            return algo_request(self.client, "delete", {"clientAlgoId": cid})
        return self.client.futures_cancel_order(symbol=SYMBOL, origClientOrderId=cid)

    def fills(self, oid):
        return self.client.futures_account_trades(symbol=SYMBOL, orderId=int(oid), limit=1000)
