import pytest
from core.execution_settings import validate_route, Settings


def test_default_and_shadow(tmp_path):
    assert validate_route({}, True) == "coin"
    e = dict(TRADE_MARKET="USD_M", TRADE_SYMBOL="BTCUSDT", MARGIN_ASSET="USDT")
    assert validate_route(e, False) == "shadow"
    with pytest.raises(ValueError):
        validate_route(e, True)
    for bad in [
        dict(TRADE_SYMBOL="ETHUSDT"),
        dict(UM_MODE="live"),
        dict(UM_MODE="testnet", EXCHANGE_TYPE="binance_testnet"),
        dict(UM_ENTRY_TTL_SECONDS=60),
        dict(UM_ACCOUNT_ID="../foo"),
    ]:
        with pytest.raises(ValueError):
            Settings.read({**e, **bad}, False, tmp_path)
    e.update(
        UM_MODE="testnet",
        EXCHANGE_TYPE="binance_testnet",
        UM_MAX_NOTIONAL_USDT="1000",
        UM_ACCOUNT_ID="x",
    )
    assert Settings.read(e, False, tmp_path).cap == 1000
    with pytest.raises(ValueError):
        Settings.read(dict(e, BINANCE_TESTNET="0"), False, tmp_path)


def test_trade_symbol_alone_can_never_enable_new_market():
    with pytest.raises(ValueError):
        validate_route(dict(TRADE_SYMBOL="BTCUSDT"), True)
    with pytest.raises(ValueError):
        validate_route(dict(UM_MODE="shadow"), False)
