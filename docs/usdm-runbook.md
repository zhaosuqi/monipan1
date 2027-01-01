# BTCUSD_PERP 信号与 BTCUSDT 执行

默认仍为币本位。原有采集、指标服务和 V5 读取的 SYMBOL 保持 BTCUSD_PERP。本次实现不自动部署，不涉及实盘资金迁移。独立进程只执行一个市场，每个测试网或实盘账户的 BTCUSDT 由一个策略独占。

## 进程与部署单元

| 单元 | 环境文件 | 启动参数 | 用途 |
|------|---------|---------|------|
| `db-driven-trading.service` | `.env` | `--coin-only --live` | 币本位生产交易 |
| `db-driven-trading-usdm.service` | `.env.usdm` | `--um-only` | U 本位影子/测试网 |
| `db-driven-trading-usdm-live.service` | `.env.usdm` | `--um-only --live` | U 本位实盘（需单独授权） |
| `kline-web.service` | `.env` + 可选 `.env.usdm` | - | Web 展示 |
| `service-health-check.service` | `.env` + 可选 `.env.usdm` | - | 健康检查 |

要点：

- 两个市场是两个进程、两份环境文件、两套账本。`.env` 保持 `TRADE_MARKET=COIN_M`，U 本位配置只写进 `.env.usdm`。
- `--coin-only` / `--um-only` 是单元与市场的硬绑定：单元与 `TRADE_MARKET` 不匹配时进程直接退出（退出码 3），不会误跑另一个市场。
- U 本位单元默认**不安装**，需显式指定：

```sh
sudo bash scripts/install_services.sh --only db-driven-trading-usdm.service
```

- 同一账户只能启用一个 U 本位单元（影子/测试网与实盘互斥），且不得与币本位交易单元同时接管同一账户。
- `.env.usdm` 存在时 Web 与健康检查会读取它：Web 切换到 U 本位视图，健康检查额外检查 U 本位账本新鲜度（仅 `UM_MODE` 非 shadow 时）。若只需要币本位展示，不要在主机上放 `.env.usdm`。
- 环境文件模板：`.env.usdm.example`（U 本位）与 `.env.example`（币本位，默认关闭 U 本位）。

## 离线检查

在独立工作区使用现有 Python 环境，不放交易密钥、通知地址和生产数据库。项目根目录执行以下命令。

```sh
python3 -m pytest -q tests
git diff --check
```

测试覆盖一分钟对齐、信号分发、余额预算、阶梯精度、条件单、拒单、未确认提交、部分成交、仓位恢复、回撤、账本、同步和 Web 查询。模拟成交无法验证测试网或实盘的实际撮合、网络中断时长和账户权限。

## 影子试跑

1. 用独立部署目录或工作树，参考 [环境示例](../.env.usdm.example) 配置独立的 `.env.usdm`（或影子用的 `.env`）。不要把实盘密钥写入影子环境。交易入口直接加载项目环境文件，不要依赖临时 shell 变量覆盖文件。为 Web 和交易进程提供相同环境。
2. 配置 DB_URI 指向包含币本位指标的数据库，默认 sqlite:///data/klines.db，按原流程保持行情与指标服务运行。数据库只读副本可用于回放，静态副本不会产生实时信号。影子模式用币安公共生产行情，不连接私有账户，不发单。仅有开仓候选时写入拟委托，数量为零，市价单不保存限价。
3. 后续经授权进行公共行情试跑时，从独立部署目录前台运行 `python3 data/db_driven_trading.py --silent-startup`。不要使用现有生产 unit，其 ExecStart 固定包含 --live。UM_MODE 和 CLI 冲突将拒绝启动。不要在同一个账户、同一个 BTCUSDT 上启动多个交易实例。
4. 新增数据位于 data/usdm_<模式>_<账户标识>.sqlite3，普通单和条件单分开，活动状态及最近健康快照位于 checkpoints。影子参数快照单独导出。用只读方式核对最近信号、延迟、价差和超时跳过数。

```sh
sqlite3 -readonly data/usdm_shadow_demo01.sqlite3 "SELECT minute_ms,side,signal_close,exec_close,limit_price,state FROM intents ORDER BY minute_ms DESC LIMIT 10"
sqlite3 -readonly data/usdm_shadow_demo01.sqlite3 "SELECT value_json FROM checkpoints WHERE name='health'"
```

## 执行行为

- 两路行情使用相同 UTC 开盘毫秒。每分钟收盘后按需重试 U 本位 REST，不新增 K 线表。默认收盘后 10 秒内才接受该分钟的新委托。挂单等待时间由 OPEN_MAKER_DURATION_MINUTES 单独控制。GTC 可吃单。市价用盘口加 0.1% 估算名义金额，实际成交可能偏离上限。
- USDT 可用余额扣除预留和手续费预算，按杠杆、名义上限和交易所过滤器取较小数量。小于开仓门槛则跳过。交易所实际杠杆需与配置相同。不会自动调整账户设置。
- UM_TP_SL_BASE 默认 FILL_AVG，可选 KLINE_CLOSE，均取 BTCUSDT。成交所在分钟不以整根最高最低价判断成交后的触发。单档远端限价止盈，多档中间档更新回撤线，最后档全平。收盘价止损和回撤依赖 U 分钟行情。断流时本地检查降级，补数只恢复档位，不补开或按历史价格成交。
- MARK_PRICE 保护需在交易所确认。已知无保护且两次明确被拒时，撤开仓余单并发只减仓退出。未知回报先重查客户单号。超时、网络失败、账户模式异常和退出被拒时检查交易所持仓、普通挂单和条件挂单，及时人工处理。严禁直接清空账本或更改账户标识绕过状态锁。
- **保护失败退出规则（已确认）**：确认无保护、补挂一次仍被交易所明确拒绝且仍有仓位时，程序撤掉本策略开仓余单并只减仓退出（退出原因 `unprotected`）。该规则属于新增交易行为，已在本次改造中确认启用；查询超时属于状态未知，只重查不补挂。
- 单笔成交按交易所成交 ID 去重，Web 交易明细盈亏不含资金费。汇总只统计入库数据，非 USDT 手续费未折算时净值留空。资金费需使用辅助同步补齐，检查同步时间。当前持仓浮盈使用最近 U 收盘估算，不能代替交易所标记盈亏。
- REST 连接超时 3s、读取超时 6s；仅幂等 GET 查询在底层做有限重试（读超时 1 次、5xx 最多 2 次，429 交上层按 `Retry-After` 退避），POST/DELETE 下单撤单绝不自动重发。巡检网络类异常（超时/连接错误）先本地退避重试，连续 3 次或持续 15s 未恢复才推送一次“暂停新开”告警并在恢复后补发恢复通知；仓位不符、多资产模式等业务异常仍立即推送并打印完整堆栈。交易所过滤器 `exchangeInfo` 缓存 10 分钟，多资产模式与杠杆静态检查缓存 60s（检查失败不缓存）；`try_open_once` 放弃开仓时打印具体原因日志。

## 暂停开仓

在对应账本旁创建空的同名 .pause 文件可暂停新开仓，例如 data/usdm_testnet_demo01.pause。程序仍会管理持仓。已经提交的委托不会被此操作撤销，切换前须同时核对未成交委托及条件单。确认可以恢复后移走该标记。影子、测试网、实盘和不同账户的标记相互独立。

## 测试网验收与回退

须另行授权交易。测试网设置 UM_MODE=testnet、EXCHANGE_TYPE=binance_testnet、BINANCE_TESTNET=1、独立 UM_ACCOUNT_ID、明确的正数 UM_MAX_NOTIONAL_USDT 和专用 BINANCE_TESTNET_API_KEY、BINANCE_TESTNET_API_SECRET。不得填入实盘密钥。单资产 USDT 账户，单向或双向模式仅管理单侧持仓。测试网执行行情与测试网订单同源，信号仍来自原币本位数据。

逐项验证合约过滤器、下单与查单、首笔成交保护、撤余、条件单触发及 actualOrderId 关联、只减仓退出、重启恢复、无孤单和账务核对。python-binance 1.0.32 使用封装的私有方法访问 algoOrder 和 openAlgoOrders，升级 SDK 必须复核。现有币本位行情采集依赖 binance.cm_futures，独立新环境先核对原有采集依赖。

测试网只读同步使用 `python3 scripts/sync_trades_from_binance.py --testnet --hours 24`。支持 --year、--start、--end、--summary、--daemon、--export-monthly-excel。--sync-positions 只查询，不能替换活动仓位。历史数据范围受交易所可查询窗口限制，导出前与账户流水核对。

实盘另行批准后才可设置 UM_MODE=live、EXCHANGE_TYPE=binance_live、BINANCE_TESTNET=0、专用 BINANCE_LIVE_API_KEY 和 BINANCE_LIVE_API_SECRET、独立账户标识及名义限额，同时要求 --live。原服务与新服务不得重叠接管。切换前停止接受新信号，保留执行进程管理退出，查证原市场空仓、无挂单、无条件单、无未决请求，备份账本后再切换。回退也遵循同样步骤，移除 U 专属配置，恢复原币本位配置并重启。未平仓时不可直接切换或删除账本。

## 单元切换步骤

```sh
# 1. 准备 U 本位环境文件（仅测试网/影子，不需要填实盘密钥）
cp .env.usdm.example .env.usdm
chmod 600 .env.usdm
sudo chown "$SERVICE_USER" .env.usdm

# 2. 停掉币本位交易单元（先确认无仓、无本策略挂单与条件单）
sudo systemctl stop db-driven-trading.service

# 3. 安装并启动 U 本位单元（影子/测试网）
sudo bash scripts/install_services.sh --only db-driven-trading-usdm.service
sudo systemctl status db-driven-trading-usdm.service

# 4. 回退：停 U 本位单元，改回 .env 的 TRADE_MARKET=COIN_M，重启币本位单元
sudo systemctl stop db-driven-trading-usdm.service
sudo systemctl start db-driven-trading.service
```

账本按环境与账户隔离：`data/usdm_<mode>_<account_id>.sqlite3`，切换不会覆盖币本位库。

## 24小时日报（保活心跳）

U 本位执行进程内置独立的日报线程（不影响 `run_orders` 交易执行），由 `TRADE_HISTORY_REPORT_INTERVAL` 控制（分钟，默认 `1440`，设 `0` 关闭）：

- 到点必发：即使周期内没有任何平仓交易，也会发送“无交易心跳”卡片，附带钱包/可用保证金、当前持仓与保护状态、账本心跳新鲜度、最近对账时间、行情/信号延迟、暂停开仓开关与异常原因。推送类别为 `trade_report` / `no_trade`，低频推送（`FEISHU_PUSH_FREQ=low`）下也会送达。
- 盈亏口径：统计窗口内已平仓仓位，口径与单笔平仓通知一致（毛盈亏按平仓单成交汇总，净盈亏为毛盈亏减 USDT 手续费；资金费单列；非 USDT 手续费单独提示）。明细最多展示 `TRADE_HISTORY_REPORT_COUNT` 条，汇总覆盖全部窗口内平仓。
- 重启与失败处理：上次发送时间持久化在账本 `checkpoints` 表。重启后未到原定发送点不重发；停机跨过发送点时恢复后补发一次；发送失败不更新时间戳，5 分钟后自动重试。首次上线启动约 30 秒后发送第一张日报以验证飞书链路。
- 改完 `.env.usdm` 后需重启 `db-driven-trading-usdm.service`（或 `-live`）生效。

## 配置参考

| 变量 | 默认 | 说明 |
|------|------|------|
| `TRADE_MARKET` | `COIN_M` | `COIN_M` 币本位；`USD_M` 触发 U 本位路由 |
| `SYMBOL` | `BTCUSD_PERP` | 信号来源，永不改成 BTCUSDT |
| `TRADE_SYMBOL` | - | U 本位交易对，固定 `BTCUSDT` |
| `MARGIN_ASSET` | - | 保证金币种，固定 `USDT` |
| `UM_MODE` | `shadow` | `shadow` / `testnet` / `live` |
| `UM_ACCOUNT_ID` | `demo` | 账户标识，决定账本文件名与账户隔离 |
| `UM_TP_SL_BASE` | `FILL_AVG` | `FILL_AVG` 或 `KLINE_CLOSE` |
| `UM_ENTRY_TTL_SECONDS` | `10` | 开仓时效，必须小于 60 |
| `UM_MAX_NOTIONAL_USDT` | - | 名义上限（已含杠杆），testnet/live 必填正数 |
| `TRADE_HISTORY_REPORT_INTERVAL` | `1440` | 日报/保活心跳间隔（分钟），`0` 关闭 |
| `TRADE_HISTORY_REPORT_COUNT` | `10` | 日报平仓明细最多展示条数 |

以上变量均在启动时冻结，不参与热更新；V5 策略参数仍走原有热更新通道。
