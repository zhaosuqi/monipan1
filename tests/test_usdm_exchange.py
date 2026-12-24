from decimal import Decimal as D
from unittest.mock import Mock
import pytest
from exchange_layer.binance_usdm_exchange import Exchange, stop_params, close_params, make_client


def test_algo_separation():
    c = Mock()
    api = Exchange(c)
    params = stop_params("long", D("123.4"), "sl123", True)
    assert params["positionSide"] == "LONG" and params["side"] == "SELL"
    assert not {"quantity", "timeInForce", "reduceOnly"} & params.keys()
    api.submit("algo", params)
    c._request_futures_api.assert_called_once_with(
        "post", "algoOrder", signed=True, version=1, data=params
    )
    api.lookup("algo", "sl123")
    api.cancel("algo", "sl123")
    assert c._request_futures_api.call_args.args == ("delete", "algoOrder")
    assert not c.futures_cancel_order.called
    assert close_params("short", D(".05"), "tp123", False)["reduceOnly"] == "true"
    assert "reduceOnly" not in close_params("short", D(".05"), "tp123", True)
    assert "demo-fapi" in make_client(None, None, True)._create_futures_api_uri("order")


def test_no_assumed_flat():
    api = Exchange(Mock())
    api.client.futures_position_information.return_value = None
    with pytest.raises(ValueError):
        api.position()
    api.client.futures_position_information.return_value = [
        dict(symbol="BTCUSDT", positionAmt="-0.05", entryPrice="80000", positionSide="BOTH")
    ]
    assert api.position() == ("short", D(".05"), D(80000))
    api.client.futures_position_information.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        api.position()
