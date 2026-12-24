"""Immutable execution route. Read before any legacy environment mutation."""
from dataclasses import dataclass
from pathlib import Path
import re
from decimal import Decimal, InvalidOperation


def validate_route(env, live):
    market = env.get("TRADE_MARKET", "COIN_M")
    if market == "COIN_M":
        if env.get("TRADE_SYMBOL", env.get("SYMBOL", "BTCUSD_PERP")) != env.get(
            "SYMBOL", "BTCUSD_PERP"
        ) or env.get("UM_MODE"):
            raise ValueError("U 本位配置不完整，拒绝回退到币本位")
        return "coin"
    route = (
        market,
        env.get("SYMBOL", "BTCUSD_PERP"),
        env.get("TRADE_SYMBOL"),
        env.get("MARGIN_ASSET"),
    )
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


@dataclass(frozen=True)
class Settings:
    mode: str
    path: Path
    ttl_ms: int
    base: str
    cap: Decimal

    @classmethod
    def read(cls, env, live, data_dir):
        mode = validate_route(env, live)
        account = env.get("UM_ACCOUNT_ID", "demo" if mode == "shadow" else "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", account):
            raise ValueError("UM_ACCOUNT_ID 无效")
        if mode in ("testnet", "live"):
            if env.get("BINANCE_TESTNET", "1" if mode == "testnet" else "0").lower() not in (
                ("1", "true", "yes") if mode == "testnet" else ("0", "false", "no")
            ):
                raise ValueError("BINANCE_TESTNET 与交易环境不一致")
        return cls(
            mode,
            Path(data_dir) / f"usdm_{mode}_{account}.sqlite3",
            int(env.get("UM_ENTRY_TTL_SECONDS", "10")) * 1000,
            env.get("UM_TP_SL_BASE", "FILL_AVG"),
            Decimal(env.get("UM_MAX_NOTIONAL_USDT") or "0") if mode != "shadow" else Decimal(0),
        )


def selected_path(env, data_dir):
    if env.get("TRADE_MARKET", "COIN_M") == "COIN_M":
        return None
    return Settings.read(env, env.get("UM_MODE") == "live", data_dir).path
