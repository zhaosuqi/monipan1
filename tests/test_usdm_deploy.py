"""U 本位部署与配置面：模板、示例环境文件、单元守卫。"""
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SYSTEMD = ROOT / "deploy" / "systemd"


def read_env(path):
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip()
    return values


def test_default_env_stays_coin_margined():
    """默认路由必须是币本位；.env.example 不入库，缺失时按代码默认值校验。"""
    from core.execution_settings import validate_route

    assert validate_route({}, live=True) == "coin"
    assert validate_route({"TRADE_MARKET": "COIN_M"}, live=False) == "coin"

    example = ROOT / ".env.example"
    if not example.exists():
        return
    values = read_env(example)
    assert values.get("TRADE_MARKET", "COIN_M") == "COIN_M"
    assert "UM_MODE" not in values
    assert "UM_MAX_NOTIONAL_USDT" not in values


def test_um_env_example_is_complete_and_secret_free():
    values = read_env(ROOT / ".env.usdm.example")
    assert values["TRADE_MARKET"] == "USD_M"
    assert values["SYMBOL"] == "BTCUSD_PERP"
    assert values["TRADE_SYMBOL"] == "BTCUSDT"
    assert values["MARGIN_ASSET"] == "USDT"
    assert values["UM_MODE"] in ("shadow", "testnet", "live")
    assert values["UM_ACCOUNT_ID"]
    assert values["UM_TP_SL_BASE"] in ("FILL_AVG", "KLINE_CLOSE")
    assert re.fullmatch(r"\d+", values["UM_ENTRY_TTL_SECONDS"])
    for key in (
        "BINANCE_TESTNET_API_KEY",
        "BINANCE_TESTNET_API_SECRET",
        "BINANCE_LIVE_API_KEY",
        "BINANCE_LIVE_API_SECRET",
    ):
        assert values[key] == "", key


def test_unit_templates_separate_markets():
    coin = (SYSTEMD / "db-driven-trading.service.in").read_text(encoding="utf-8")
    assert "--coin-only" in coin and "--live" in coin
    assert ".env.usdm" not in coin

    um = (SYSTEMD / "db-driven-trading-usdm.service.in").read_text(encoding="utf-8")
    assert "--um-only" in um and "--live" not in um
    assert "EnvironmentFile=@PROJECT_ROOT@/.env.usdm" in um

    um_live = (SYSTEMD / "db-driven-trading-usdm-live.service.in").read_text(encoding="utf-8")
    assert "--um-only" in um_live and "--live" in um_live

    for name in ("kline-web.service.in", "service-health-check.service.in"):
        text = (SYSTEMD / name).read_text(encoding="utf-8")
        assert "EnvironmentFile=-@PROJECT_ROOT@/.env.usdm" in text, name


def test_installer_keeps_um_units_optional():
    script = (ROOT / "scripts" / "install_services.sh").read_text(encoding="utf-8")
    assert "OPTIONAL_UNITS=(" in script
    assert "db-driven-trading-usdm.service" in script
    assert "db-driven-trading-usdm-live.service" in script
    default = script.split("OPTIONAL_UNITS=(")[0].split("UNIT_NAMES=(")[1].split(")")[0]
    assert "usdm" not in default


def test_config_exposes_um_settings():
    from core.config import Config

    config = Config.__new__(Config)
    Config._initialized = False
    import os

    saved = {k: os.environ.get(k) for k in ("MARGIN_ASSET", "UM_MODE", "UM_TP_SL_BASE")}
    try:
        os.environ.update(
            MARGIN_ASSET="USDT", UM_MODE="shadow", UM_TP_SL_BASE="KLINE_CLOSE"
        )
        config._load_env()
        assert config.MARGIN_ASSET == "USDT"
        assert config.UM_MODE == "shadow"
        assert config.UM_TP_SL_BASE == "KLINE_CLOSE"
        assert config.UM_ENTRY_TTL_SECONDS == 10
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_market_guards_reject_mismatch(monkeypatch):
    from data import db_driven_trading as db

    monkeypatch.setenv("TRADE_MARKET", "USD_M")
    with pytest.raises(SystemExit) as exc:
        db.main(["--coin-only"])
    assert exc.value.code == 3

    monkeypatch.setenv("TRADE_MARKET", "COIN_M")
    with pytest.raises(SystemExit) as exc:
        db.main(["--um-only"])
    assert exc.value.code == 3

    with pytest.raises(SystemExit) as exc:
        db.main(["--coin-only", "--um-only"])
    assert exc.value.code == 3
