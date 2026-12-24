from decimal import Decimal as D
from trade_module.usdm_math import size_btc, gross_usdt


def test_fractional_position():
    q = size_btc(
        D("2000"),
        D("3"),
        D("80000"),
        D("0.0006"),
        D("4000"),
        D("0.001"),
        D("0.001"),
        D("10"),
        D("100"),
    )
    assert q == D("0.050")
    assert gross_usdt("long", q, D("80000"), D("81000")) == D("50")
    assert gross_usdt("short", q, D("80000"), D("81000")) == D("-50")


def test_limit_and_rules():
    from trade_module.usdm_math import maker_limit, step_value

    assert maker_limit(D(80035), "long", D(5), D(0), D(".1")) == D(80030)
    assert step_value(D("1.08"), D(".05")) == D("1.05")
    assert size_btc(*map(D, ["1", "2", "80000", "0", "4000", ".001", ".001", "10", "100"])) == 0
