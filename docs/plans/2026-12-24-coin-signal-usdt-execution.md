# 币本位 V5 信号与 BTCUSDT 执行 Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 原样保留 BTCUSD_PERP 信号链路，用每分钟一次的 REST 行情驱动 BTCUSDT 定价与风控，以 USDT 结算。

**Architecture:** 币本位继续使用原 TradeEngine。U 本位新增独立执行器，复用信号计算、数据库读取和配置，隔离数量、账户、订单和账务。执行行情只保留最近已收盘的一根，不新增行情表、WebSocket 或常驻服务。

**Tech Stack:** Python 3.9+、pandas、Decimal、SQLite、python-binance 1.0.32、pytest、现有 systemd 服务。

---

2026-12-24 · 评审稿 v2 · 以下均为拟议改动。代码块给出主要函数、调用点和测试样例，未写入运行模块。确认本稿后实施和离线验证，测试网交易和实盘切换分开安排。按 AGENTS.md，涉及交易及信号模块的提交须经确认。

## 先看需要确认的行为

| 项目 | 建议值 | 实际影响 |
|---|---|---|
| 信号 | 继续读 `klines_1m_macd_smooth_ma` | V5、ATR、价格历史、前一行和滚动窗口均用币本位。候选信号应一致，实际交易次数可以不同 |
| 行情 | 每分钟收盘后按 UTC 开盘时间取同一分钟 BTCUSDT K 线 | 即使没有信号也能管仓。每分钟一次指正常 K 线请求，不含校时、重试、查单和查仓 |
| 开仓 | 同分钟收盘后 10 秒内允许首次发单，超时跳过 | 10 秒是试运行建议值，先看延迟分布。已有挂单按原 `OPEN_MAKER_DURATION_MINUTES` 到期，二者独立 |
| 定价 | MAKER 沿用偏移及 GTC，由 U 收盘价计算。TAKER 用 U 盘口估算数量 | GTC 可能吃单，按实际成交属性记费。首版不改为强制只挂单 |
| 止盈止损 | 默认 `FILL_AVG`，可选 `KLINE_CLOSE` | 前者用实际 U 成交均价，后者用发出信号那一分钟的 U 收盘价。均不取币本位价。持仓创建时记下基准方式 |
| 首版账户 | USDT 单资产、一个账户标识下策略独占 BTCUSDT，支持单向及双向模式下单边持仓 | 不自动切换持仓模式、杠杆或保证金。双向同时有仓或归属不明时禁止新开及自动接管 |
| 保护失败 | 确认无保护后补挂一次，仍明确失败且有仓，建议撤本策略开仓余单并只减仓退出 | **新增退出规则，需明确确认**。查询超时属于状态未知，先按客户单号核对，禁止盲目重发、清空本地仓位或反向开仓 |
| 风险限额 | 测试和实盘均需指定 `UM_MAX_NOTIONAL_USDT`，未设置只允许影子模式 | 不从旧的 100 美元面值或 BTC 余额推断用户的 USDT 风险预算。上限为名义金额，已经包含杠杆 |

**示例。** 12:00 UTC 的币本位 K 线在 12:01 收盘，V5 以 80,000 产生多头信号。U 收盘 80,035，挂单偏移 5，限价 80,030，实际成交均价 80,028。若止损 2%，成交均价模式的未对齐触发价为 78,427.44，U 收盘价模式为 78,434.30。远端触发看 U 标记价，成交价按交易所回报入账。

## 任务 1 · 配置与入口隔离

修改 `core/config.py:93`、`data/db_driven_trading.py:76-125,166-238,514-559`、`.env.example`。新增 `core/execution_settings.py`、`tests/test_execution_settings.py`。

1. 先写参数化测试，旧环境保持 CM，非法组合、误带 `--live`、交易模式无上限均拒绝启动。先运行 `python3 -m pytest -q tests/test_execution_settings.py`，预期新模块缺失。
2. 配置示例只放进示例文件。保留 `SYMBOL` 给采集、补数和原信号参数导出使用，不在运行中修改全局交易对。`TRADE_MARKET` 缺省为 `COIN_M`，旧配置走原流程。以下为主动启用 U 影子的示例。

```ini
SYMBOL=BTCUSD_PERP
TRADE_MARKET=USD_M
TRADE_SYMBOL=BTCUSDT
MARGIN_ASSET=USDT
UM_MODE=shadow
UM_ACCOUNT_ID=demo01
UM_TP_SL_BASE=FILL_AVG
UM_ENTRY_TTL_SECONDS=10
UM_MAX_NOTIONAL_USDT=
```

3. 在 `_init_exchange()` 更改环境变量**之前**读取并冻结配置。`UM_MODE=shadow` 用生产公共行情，禁止私有请求。`testnet` 仅测试网，`live` 还要求显式 `--live`、实盘环境声明和专用实盘密钥。测试网同理核对环境，不回退到通用或实盘密钥。校验账户标识仅含字母数字下划线和短横线。禁止热更新路由、基准、账户及限额。原策略参数继续走现有热更新。

```python
# core/execution_settings.py
from decimal import Decimal, InvalidOperation

def validate_route(env, live):
    market = env.get("TRADE_MARKET", "COIN_M")
    if market == "COIN_M":
        return "coin"
    route = (market, env.get("SYMBOL", "BTCUSD_PERP"),
             env.get("TRADE_SYMBOL"), env.get("MARGIN_ASSET"))
    if route != ("USD_M", "BTCUSD_PERP", "BTCUSDT", "USDT"):
        raise ValueError("不支持的行情或执行组合")
    mode = env.get("UM_MODE", "shadow")
    if mode not in ("shadow", "testnet", "live") or live != (mode == "live"):
        raise ValueError("启动参数与 UM_MODE 冲突")
    if env.get("UM_TP_SL_BASE", "FILL_AVG") not in ("FILL_AVG", "KLINE_CLOSE"):
        raise ValueError("未知止盈止损基准")
    if not 0 < int(env.get("UM_ENTRY_TTL_SECONDS", "10")) < 60:
        raise ValueError("开仓时效必须小于一分钟")
    if mode != "shadow":
        if env.get("EXCHANGE_TYPE") != "binance_" + mode:
            raise ValueError("交易环境不一致")
        try:
            cap = Decimal(env.get("UM_MAX_NOTIONAL_USDT") or "0")
        except InvalidOperation as exc:
            raise ValueError("限额格式错误") from exc
        if not cap.is_finite() or cap <= 0:
            raise ValueError("必须设置正数名义上限")
    return mode
```

4. 在 `DBDrivenTrader.__init__` 用下列分支替换原先无条件构造交易引擎的两行。`build_um_runtime` 显式装配公共行情、交易适配器、独立账本及队列。影子实现不创建交易客户端，不启动旧订单线程，不调用交易或飞书写接口。`run`、启动报告、余额和退出汇总也按此分支处理，禁止 U 模式误调用旧 BTC 报告。

```python
self.mode = validate_route(os.environ, live=not self.use_testnet)
self.um = None
if self.mode == "coin":
    self._init_exchange()
    self.trade_engine = TradeEngine()
else:
    self.um = build_um_runtime(self.mode, config, dict(os.environ))
    self.trade_engine = self.um.engine
```

5. 重跑新测试及 `python3 -m pytest -q tests/test_db_driven_trading_startup.py`。预期原命令行、静默启动、CM 引擎构造不变，U 路径零次实例化原 TradeEngine。保存本阶段差异供评审。

## 任务 2 · 用 REST 精确取已收盘的 U 本位 K 线

新增 `exchange_layer/usdm_market.py`、`tests/test_usdm_market.py`。原 `data/realtime_kline_sync.py`、`data/sync_macd_indicators.py` 和 `data/kline_continuity_repair.py` 全部不动。

1. 先写下列测试。执行 `python3 -m pytest -q tests/test_usdm_market.py`，预期模块缺失。

```python
from decimal import Decimal
from unittest.mock import Mock
import pytest
from exchange_layer.usdm_market import read_closed_bar, BarUnavailable

def test_closed_bar_exact_minute():
    api = Mock()
    api.futures_klines.return_value = [
        [60000, "100", "105", "99", "104", "1", 119999, "0", 1, "0", "0", "0"]
    ]
    with pytest.raises(BarUnavailable):
        read_closed_bar(api, 60000, 119999)
    api.futures_klines.assert_not_called()
    assert read_closed_bar(api, 60000, 120001).close == Decimal("104")
    api.futures_klines.assert_called_once_with(
        symbol="BTCUSDT", interval="1m", startTime=60000, endTime=119999, limit=1)
    with pytest.raises(BarUnavailable):
        read_closed_bar(api, 120000, 180001)
```

2. 实现以下无状态读取函数。时间统一为 UTC 毫秒。不能用 `limit=1` 不带时间范围的最新一根，避免取到正在形成的 K 线。

```python
# exchange_layer/usdm_market.py
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

class BarUnavailable(Exception):
    pass

@dataclass(frozen=True)
class Bar:
    start: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal

def read_closed_bar(api, start, now_ms):
    end = start + 59999
    if start % 60000 or now_ms <= end:
        raise BarUnavailable("分钟未对齐或尚未收盘")
    rows = api.futures_klines(symbol="BTCUSDT", interval="1m",
                              startTime=start, endTime=end, limit=1)
    try:
        if not isinstance(rows, list) or len(rows) != 1:
            raise BarUnavailable("K 线缺失")
        r = rows[0]
        if len(r) < 7 or int(r[0]) != start or int(r[6]) != end:
            raise BarUnavailable("K 线时间不匹配")
        o, h, l, c = (Decimal(str(v)) for v in r[1:5])
        if not all(x.is_finite() and x > 0 for x in (o, h, l, c)):
            raise BarUnavailable("价格无效")
        if not l <= min(o, c) <= max(o, c) <= h:
            raise BarUnavailable("OHLC 不一致")
    except (TypeError, ValueError, KeyError, IndexError, InvalidOperation) as exc:
        raise BarUnavailable("K 线解析失败") from exc
    return Bar(start, o, h, l, c)
```

3. 在交易进程内新增单独的行情读取工作线程。启动及定期用 `futures_time()` 估算交易所时间与本地单调时钟偏移，时钟无效暂停新开。每分钟目标为 `now_ms // 60000 * 60000 - 60000`。正常成功后缓存到下一分钟，数据库轮询不重复请求。设置连接与读取超时，网络错误、空响应和错分钟按 1、2、4 秒退避，遵守限流响应。超过开仓时效仍为已持仓继续重试至下一分钟。旧响应不得覆盖新分钟。
4. 重跑测试并覆盖 UTC 跨日、空数组、NaN、乱序、重复、超时和 429。预期无错配、不写 K 线表、失败时不回退到币本位价。保存阶段差异。

## 任务 3 · 拆开信号更新、持仓管理与开仓

修改 `data/db_driven_trading.py:377-489`。新增 `trade_module/usdm_runtime.py`、`tests/test_usdm_runtime.py`。

1. 先写假时钟测试，分别模拟 U 先到、币先到、信号断流、重复行、过期补数和该分钟刚平仓。执行 `python3 -m pytest -q tests/test_usdm_runtime.py`，预期缺少运行模块。
2. 保留原 `preload_data`、`_warm_up_signal_calculator` 和 `calculate_open_signal` 的入参及执行顺序。只替换 `process_new_data` 末尾的 `process_tick` 调用，后面的 `prev_row`、`rowList`、`last_processed_time` 仍按原方式推进。U 侧只接收不可变候选快照，不共享或覆盖原行。

```python
# data/db_driven_trading.py，在 calculate_open_signal 之后
if self.um is None:
    self.trade_engine.process_tick(ts=pd.to_datetime(open_time), row=row, signal=signal)
elif signal and signal.action == "open":
    self.um.offer_signal(
        start=int(pd.to_datetime(open_time, utc=True).value // 1_000_000),
        side=signal.side, reason=signal.reason, signal_close=str(close_price),
        indicators={k: row.get(k) for k in ("macd4h", "dif4h", "macd1h", "macd15m")},
    )
```

3. `run` 在预热前启动 U 订单恢复和行情工作线程，预热完成后才允许新开。数据库线程只提交候选信号，公共 REST 线程只提交行情。一个执行线程串行消费事件和巡检结果，空队列也定时唤醒，禁止多个线程直接改同一仓位。下面是可独立测试的开仓判断。

```python
# trade_module/usdm_runtime.py
def eligible(bar, signal, now_ms, ttl_ms, *, risk_done, blocked, flat, ready):
    if not ready or not flat or blocked or not risk_done:
        return False
    if bar is None or signal is None or bar.start != signal.start:
        return False
    age = now_ms - (bar.start + 60000)
    return 0 <= age < ttl_ms and signal.side in ("long", "short")
```

4. 以下为执行线程的主调用点。`reconcile_due` 依据挂单、在仓、空仓状态设定查询间隔，交易写入使用同一线程。`ready` 同时要求校时、余额、规则、持仓和两类挂单查询成功，且无未决委托、人工干预、缺口或告警锁。发单前再次校验时间和状态。

```python
def advance(self):
    self.engine.reconcile_due()
    bar = self.latest_bar
    now = self.clock.now_ms()
    if bar is None or bar.start != (now // 60000 - 1) * 60000:
        return
    if self.risk_minute != bar.start:
        result = self.engine.manage_existing(bar)
        if not result.complete:
            return
        self.risk_minute = bar.start
        if result.had_position or result.exit_requested:
            self.blocked_minute = bar.start
    signal = self.candidates.get(bar.start)
    if eligible(bar, signal, self.clock.now_ms(), self.ttl_ms,
                risk_done=self.risk_minute == bar.start,
                blocked=self.blocked_minute == bar.start,
                flat=self.engine.flat, ready=self.engine.ready):
        self.engine.try_open_once(signal, bar)
```

5. 持仓或挂单变化发生在行情到达前后均要记录当分钟禁开标记，含交易所止损、撤单中、已触发未结算。订单巡检独立于 `advance` 中的行情判断。时间间隔只保留最新候选和对应行情。缺 K 线时远端保护继续有效的前提是已确认挂单成功，**本地收盘止损、回撤和高低点止盈会降级**。超时退出按实际成交时间独立巡检。若持仓期间跨分钟丢失数据，告警、暂停新开，REST 按缺口补取仅用于重建档位并核对当前仓位，禁止按历史价成交或补开。无法恢复时维持保护并请求人工核对。
6. 重跑测试，断言每分钟管理至多一次成功、最多一次开仓意图。相同历史输入的 V5 候选序列按 UTC、方向、原因逐条等于旧版。保存阶段差异。

## 任务 4 · BTC 数量、价格步长和 USDT 账务

新增 `trade_module/usdm_math.py`、`tests/test_usdm_math.py`。U 路径独立使用 Decimal，不继承 `trade_module/trade_engine.py:588,1258,1449-1456,2648,2913` 的整张取整，也不经过 `exchange_layer/models.py` 的 float 订单解析。

1. 先写计算测试。执行 `python3 -m pytest -q tests/test_usdm_math.py`，预期模块缺失。

```python
from decimal import Decimal as D
from trade_module.usdm_math import size_btc, gross_usdt

def test_fractional_position():
    q = size_btc(D("2000"), D("3"), D("80000"), D("0.0006"),
                 D("4000"), D("0.001"), D("0.001"), D("10"), D("100"))
    assert q == D("0.050")
    assert gross_usdt("long", q, D("80000"), D("81000")) == D("50")
    assert gross_usdt("short", q, D("80000"), D("81000")) == D("-50")
```

2. 读取可用 USDT，扣除按钱包余额计算的预留及尚未反映到交易所可用额的冻结，不重复扣除。上限和费用都计入计算。实际交易所杠杆与设定不同则停止新开。用合约规则中的价格步长、限价或市价数量步长及名义限制，不能硬编码示例值。

```python
# trade_module/usdm_math.py
from decimal import Decimal as D, ROUND_DOWN, ROUND_UP

def step_value(value, step, up=False):
    if not value.is_finite() or not step.is_finite() or value < 0 or step <= 0:
        raise ValueError("无效金额或步长")
    rounding = ROUND_UP if up else ROUND_DOWN
    return (value / step).to_integral_value(rounding=rounding) * step

def size_btc(budget, leverage, price, fee, cap, step, min_qty, max_qty, min_value):
    values = (budget, leverage, price, fee, cap, step, min_qty, max_qty, min_value)
    if not all(v.is_finite() for v in values) or min(values) < 0:
        raise ValueError("无效资金或交易规则")
    if leverage < 1 or min(price, step, cap, max_qty) <= 0 or min_qty > max_qty:
        raise ValueError("杠杆或交易规则不可用")
    notional = min(cap, budget / (D(1) / leverage + fee))
    qty = step_value(min(max_qty, notional / price), step)
    if qty <= 0 or qty < min_qty or qty * price < min_value:
        return D(0)
    return qty

def gross_usdt(side, qty, entry, exit_price):
    sign = {"long": D(1), "short": D(-1)}[side]
    return sign * qty * (exit_price - entry)

def maker_limit(close, side, offset, ratio, tick):
    if side not in ("long", "short") or min(offset, ratio) < 0:
        raise ValueError("方向或挂单偏移无效")
    delta = offset if offset >= 1 else close * (offset or ratio)
    price = close - delta if side == "long" else close + delta
    if price <= 0:
        raise ValueError("挂单价格无效")
    return step_value(price, tick, up=side == "short")
```

3. `budget` 取扣减后的非负值。限价以委托价预估，市价以最新对手价含滑点预算预估，开仓再按交易所对应规则核验名义金额。市价实际名义可能偏离估算，成交后复核并告警。GTC 开仓按较高手续费预算，费用预算为费率合计。无效规则拒单。平仓单独按实际剩余量和减仓限制校验，不套开仓最小金额门槛，不放大数量。
4. 重跑测试并覆盖非十进制幂步长、低于限额、部分成交、负持仓取绝对值、0.05 BTC 全平及费用不足。预期不会把小数仓位截为零。保存阶段差异。

## 任务 5 · 普通单、保护单和账户适配

新增 `exchange_layer/binance_usdm_exchange.py`、`tests/test_usdm_exchange.py`，在 `exchange_layer/exchange_factory.py` 新增专用 `create_usdm_exchange`，原 `create_exchange` 保持 CM 兼容。通过组合封装 SDK，不复用原 `BinanceExchange` 的 CM 连接、`/dapi` 查单和失败返回空仓语义。

1. 用 Mock 校验请求路径和参数，断言影子模式不能写入、测试网绝不请求实盘、条件单禁止传数量。执行 `python3 -m pytest -q tests/test_usdm_exchange.py`，预期缺少适配器。
2. 本地 `python-binance==1.0.32` 有普通委托和持仓方法，未发现公开的 `futures_*algo*` 封装。将其私有调用限制在一个方法内，并固定版本及请求契约测试。测试网按[币安通用说明](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/general-info)显式配置，校验实际请求 URL。不同工作线程使用各自客户端。

```python
# exchange_layer/binance_usdm_exchange.py
from binance.client import Client

def make_client(key, secret, testnet):
    client = Client(api_key=key, api_secret=secret, testnet=testnet,
                    ping=False, requests_params={"timeout": (2, 3)})
    if testnet:
        client.FUTURES_TESTNET_URL = "https://demo-fapi.binance.com/fapi"
    return client

def algo_request(client, method, params, *, listing=False):
    path = "openAlgoOrders" if listing else "algoOrder"
    if method not in ("post", "get", "delete") or (listing and method != "get"):
        raise ValueError("无效条件单请求")
    return client._request_futures_api(method, path, signed=True, version=1,
                                       data=dict(params))

def stop_params(side, trigger, client_id, hedge):
    params = dict(symbol="BTCUSDT", algoType="CONDITIONAL", type="STOP_MARKET",
                  side={"long": "SELL", "short": "BUY"}[side],
                  workingType="MARK_PRICE", closePosition="true",
                  triggerPrice=format(trigger, "f"), clientAlgoId=client_id)
    if hedge:
        params["positionSide"] = side.upper()
    return params

def close_params(side, qty, client_id, hedge, limit=None):
    if not qty.is_finite() or qty <= 0:
        raise ValueError("无效平仓量")
    p = dict(symbol="BTCUSDT", side={"long": "SELL", "short": "BUY"}[side],
             type="MARKET", quantity=format(qty, "f"), newClientOrderId=client_id)
    if hedge:
        p["positionSide"] = side.upper()
    else:
        p["reduceOnly"] = "true"
    if limit is not None:
        p.update(type="LIMIT", price=format(limit, "f"), timeInForce="GTC")
    return p
```

3. 实现映射及原始回报校验。请求异常、缺字段、非预期账户模式须返回明确的未知状态或抛异常，不得包装成空列表或零余额。

| 用途 | SDK 或 REST | 主要限制 |
|---|---|---|
| 行情、合约规则 | `futures_klines`、`futures_exchange_info`、`futures_orderbook_ticker` | 检查交易状态、永续、币种和过滤器。参考[行情接口](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data) |
| 资产与模式 | `futures_account_balance`、`futures_get_position_mode`、`futures_get_multi_assets_mode`、`futures_symbol_config` | 读取 USDT 的 `balance`、`availableBalance` 和实际杠杆 |
| 持仓 | `futures_position_information(symbol="BTCUSDT")` | 严格解析所有非零 `positionAmt`，保留方向与小数。查询失败保留本地状态 |
| 开仓、单档止盈、主动退出 | `futures_create_order`、`futures_get_order`、`futures_get_open_orders`、`futures_cancel_order` | 以客户单号重查。双向模式传 positionSide，普通单与条件单独立撤查 |
| 保护止损 | `POST/GET/DELETE /fapi/v1/algoOrder`、`GET /fapi/v1/openAlgoOrders` | `closePosition=true` 不传 quantity、reduceOnly 或 timeInForce。关联 clientAlgoId、algoId 和 actualOrderId。参考[交易接口](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade) |
| 成交与资金费 | `futures_account_trades`、`futures_income_history` | 按实际普通单号匹配多笔成交，逐笔入账 |

4. 重跑测试。预期同一编号的普通单与条件单互不混淆，超时发单只进入核查状态，禁止自动再次 POST。保存阶段差异。

## 任务 6 · U 本位执行器与退出规则

新增 `trade_module/usdm_engine.py`、`trade_module/usdm_exits.py`、`tests/test_usdm_lifecycle.py`、`tests/test_usdm_exits.py`。保留 `trade_module/trade_engine.py` 本体，避免同时改变原币本位记账和恢复流程。

1. 先把 `trade_engine.py:295-361,1937-2126,2408-2576,2797-2860,3029-3179` 的触发样例固定为测试。执行 `python3 -m pytest -q tests/test_usdm_lifecycle.py tests/test_usdm_exits.py`，预期新模块缺失。
2. 每个市场、账户、环境、交易对及信号分钟只允许一个持久化开仓意图。订单提交前落库。下列代码为 `try_open_once` 的提交段，`qty` 与 `limit` 已经过任务 4 处理，`None` 表示市价。客户单号由账本预先生成并保存，重启后不可重新生成。

```python
def submit_entry(self, signal, bar, qty, limit):
    if qty <= 0 or not self.refresh_entry_checks(signal, bar):
        return
    intent = self.ledger.claim_entry(signal, bar, qty, limit)
    if intent is None:
        return
    p = dict(symbol="BTCUSDT", side={"long": "BUY", "short": "SELL"}[signal.side],
             type="MARKET", quantity=format(qty, "f"), newClientOrderId=intent.client_id)
    if self.hedge:
        p["positionSide"] = signal.side.upper()
    if limit is not None:
        p.update(type="LIMIT", timeInForce="GTC", price=format(limit, "f"))
    if not self.within_ttl(bar):
        self.ledger.mark_expired(intent)
        return
    self.ledger.mark_submitting(intent)
    try:
        response = self.exchange.create_order(**p)
    except Exception:
        self.freeze_and_reconcile(intent)
        return
    self.accept_order_update(intent, response)
```

3. 不复用原 `open_position` 的分钟级阻塞等待。订单状态机按下表处理，每次只执行一次有界查询或动作，提交后的成交与持仓按累计量核对，禁止使用委托量冒充成交量。

| 状态 | 下一步 |
|---|---|
| 已登记、提交结果未知 | 用原客户单号查单，同时核对成交和持仓。若无法判定，锁定新仓并告警，不能自动重发 |
| NEW | 定时查单。到期只撤本策略余单，撤后再查最终成交 |
| PARTIALLY_FILLED | 第一次发现成交即挂保护。继续更新实际均价与数量。若已退出立即撤剩余开仓单，防止再次建仓 |
| FILLED 或部分成交后撤单 | 用累计成交均价和真实数量确认持仓。更新保护单和单档止盈量，更换保护前确保已有保护，不能先无条件撤掉唯一保护 |
| 保护单触发 | 用 actualOrderId 跟踪普通成交，未确认空仓前禁止记作全平。触发后部分成交仍须管理剩余风险 |
| 准备主动平仓 | 取消开仓余单并确认，查剩余仓，处理冲突的止盈单，保留远端保护。收到平仓回报再查仓，确认空仓后清理本策略残单。若撤单中发生新成交立即重查保护与余仓 |
| 保护单不可确认 | 停新开、告警、按客户条件单号核对。若明确有仓且无保护，按评审确认的补挂及失败退出规则执行 |
| 进程重启 | 先恢复未决意图、入场时间、基准、已触发档位、回撤线、保护单和止盈单。对账完成前禁开。非本策略仓位禁止盲目撤平 |

4. 退出判断顺序保持多档止盈 → 收盘止损 → 回撤 → 超时。单档继续由交易所挂只减仓限价单，本地跳过多档与回撤。止损基准 `base` 由持仓保存。下面是多档目标与收盘退出核心，全部输入取 U 本位。现有策略计算中的一位小数在 Decimal 中用半偶舍入复现，并用边界样本核对浮点差异。实际发单再对齐交易所 tick。

```python
# trade_module/usdm_exits.py
from decimal import Decimal as D, ROUND_HALF_EVEN

def one(x):
    return x.quantize(D("0.1"), rounding=ROUND_HALF_EVEN)

def target(base, level, side):
    distance = one(base * level) if level < 1 else (
        one(base * (level - 1)) if level < 2 else level)
    return one(base + distance if side == "long" else base - distance)

def stop_line(base, points, side):
    distance = one(base * points) if points < 1 else points
    return base - distance if side == "long" else base + distance

def close_reason(side, base, close, stop, extra, drawdown):
    levels = [("stop_loss", stop_line(base, stop, side))]
    if extra > 0:
        levels.append(("stop_loss_close", stop_line(base, extra, side)))
    choose = max if side == "long" else min
    reason, line = choose(levels, key=lambda item: item[1])
    def breached(p):
        return close <= p if side == "long" else close >= p
    if breached(line):
        return reason
    if drawdown is not None and breached(drawdown):
        return "drawdown"
    return None
```

5. 多档按配置顺序跳过已命中档位。多头用最高价、空头用最低价。中间档只激活止盈并记录回撤线，无分批卖出。回撤参数大于 1 用固定点数，否则按已确认目标价比例，关闭回撤时不生成回撤线。启用回撤时每根只推进第一个新档位，关闭时按原循环继续检查。最后档触发市价全平。成交所在分钟若包含入场前价格，不用整根高低点推断成交后触发，可用收盘价判断，随后完整分钟恢复正常。实际成交起算超时，仅 `not tp_activated` 时执行。若超时与正常收盘同到，先完成本分钟退出判断。每个持仓只允许一个未决主动退出。
6. 重跑测试并逐项模拟连续多档、回撤关闭、两条止损线、超时、SL 与 TP 竞态、断网、重启、挂单部分成交和残余量。预期零重复退出、零反向开仓、不会因查询失败清空本地仓位。保存阶段差异。

## 任务 7 · 持久化、同步与展示

新增 `core/usdm_ledger.py`、`tests/test_usdm_ledger.py`、`tests/test_usdm_reporting.py`。修改 `scripts/sync_trades_from_binance.py:158-205,251-414,730-896`、`web/kline_viewer.py:523-633,770-789,1009-1115`、`web/templates/kline_chart.html`、`web/templates/trade_params.html`、`interaction_module/feishu_bot.py` 和 `scripts/service_health_check.py`。

1. 先用临时 SQLite 库编写重复意图、相同 ID 不同订单类型、重启恢复和逐笔成交去重测试。执行 `python3 -m pytest -q tests/test_usdm_ledger.py tests/test_usdm_reporting.py`，预期新模块缺失。
2. 新增独立交易库 `data/usdm_<mode>_<account_id>.sqlite3`，显式传入连接，测试网、实盘和影子隔离。用 `.gitignore` 忽略数据库、WAL、锁和健康状态。原库 `orders.order_id`、`trade_records.trade_id` 全局唯一且已有单例连接，原数据和建表逻辑保持不变。首版每个库只对应一个 BTCUSDT 策略实例，进程启动获取独占锁。核心建表 SQL 如下。

```sql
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
```

3. `claim_entry` 以 `INSERT ... ON CONFLICT(symbol,minute_ms) DO NOTHING` 竞争唯一键，检查 `rowcount==1` 且事务持久提交后才允许发单。普通订单 ID 不冒充成交 ID。按成交唯一键写入，更新档位、剩余数量和退出状态使用一个本地事务。同步脚本只补成交及资金流水，活动仓位由运行中的执行器独占写入。同步游标写入各自 checkpoints，资金流水另建 `income(income_type, tran_id, asset, amount, time_ms)`，以类型和流水号联合去重。
4. 报表用成交 `realizedPnl` 汇总毛盈亏，减已折算的开平手续费，加带符号的资金费收入。未折算费用单列并标记净值待核对。禁止将 USDT 再乘除 BTC 价格。币本位图保留，按时间标信号，浮层分别显示信号收盘、U 参考收盘、成交价、BTC 数量和 USDT 盈亏。无 U 历史行情时不绘制 U K 线。健康检查新增最近执行分钟、行情延迟、对账时间、保护状态和禁开原因，复用原告警冷却。影子不发送真实通知。
5. 重跑测试，预期重复同步不改变账务，查询失败不会把仓位标记 CLOSED，CM 历史仍可读。保存阶段差异。

## 任务 8 · 回归、影子对照与切换

新增 `tests/test_usdm_replay.py`、`docs/usdm-runbook.md`。核对 `deploy/systemd/db-driven-trading.service.in` 和 `scripts/start_db_trading_bg.sh` 的实际启动参数。无需新增常驻服务。

1. 固定原版本、策略参数和同一份已脱敏的历史指标切片。用相同 6000 行预热，回放后续数据。先写一条错换价格会导致信号差异的反例，再校验两条路径的候选时间、方向、原因与次数完全一致。执行行情取按分钟配对的离线样本。成交、价差、成本和回撤分列，对无法判定先后顺序的分钟线样本单独标注。测试网只用于功能验证，收益对照使用同期同环境市场数据。
2. 以下为实施后的离线回归命令。用临时目录、模拟 SDK、假时钟及禁用外发的通知替身，禁止加载实盘凭据。预期所有列出的测试通过，原币本位行为保持基线。

```bash
python3 -m pytest -q tests/test_execution_settings.py tests/test_usdm_*.py
python3 -m pytest -q tests/test_db_driven_trading_startup.py tests/test_remote_stop_loss.py \
  tests/test_stop_loss_close.py tests/test_timeout_close.py tests/test_tp_sl_base_price.py \
  tests/test_signal_overlay_filters.py tests/test_signal_v5_new_filters.py \
  tests/test_hot_reload_rolling_mean.py tests/test_trade_history_report.py \
  tests/test_binance_trade_excel_export.py tests/test_service_health_check.py
git diff --check
```

3. 影子模式只读取公共行情和原信号库，隔离运行参数导出文件，不覆盖生产 `data/running_signal_params.json`。记录每分钟两路到达时间、价差、拟下单价、时效超限次数。验收要求私有请求为零、无错配、无历史补开。按实际延迟分布评估 10 秒时效。
4. 测试网在独立环境启动，严禁直接套用已有带 `--live` 的生产模板。逐项验证开多、开空、部分成交撤余、重启恢复、远端止损、单档止盈、多档回撤、超时、模拟接口失败和重复同步。未实际验证项单独列出。实际测试订单需另行授权。
5. 切换前备份配置及交易库。旧执行器停止新开，待确认交易所空仓、无本策略普通单及条件单、无未决请求，再停旧执行器，并在明确授权后切换。回退顺序相同。持仓未平时保留原执行器管理，禁止直接改市场重启。新进程先核对账户和订单再开放新开。没有自动实盘切换。
6. 每阶段完成后检查 `git diff` 和新增文件，记录测试结果和待核实项。涉及交易与信号模块的改动按 AGENTS.md 确认后再提交。建议按配置与行情、执行与风控、账务与展示、回归与运维分组，避免夹带本地数据。

## 确认范围

建议确认后先在本会话完成上述代码与离线测试。也可在独立会话按本稿逐项执行。默认保留原币本位配置，U 入口只在显式选择时启用。需要单独选择的交易行为是保护单明确补挂失败后是否只减仓退出。未选定时不开放 U 交易模式。实盘名义金额上限在实际启用前指定，编写代码和离线测试无需用户提供额度或密钥。
