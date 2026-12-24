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
