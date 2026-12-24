# trade_module/usdm_exits.py
from decimal import Decimal as D, ROUND_HALF_EVEN


def one(x):
    return x.quantize(D("0.1"), rounding=ROUND_HALF_EVEN)


def target(base, level, side):
    distance = one(base * level) if level < 1 else (one(base * (level - 1)) if level < 2 else level)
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


def manage(pos, bar, cfg):
    """Examine one closed candle. The caller persists hits with the minute."""
    side, base = pos["side"], D(pos["base"])
    levels = list(map(lambda v: D(str(v)), cfg.TP_LEVELS))
    long = side == "long"
    if len(levels) > 1:
        ref = bar.high if long else bar.low
        if pos["entry_ms"] > bar.start:
            ref = bar.close
        for i, lvl in enumerate(levels):
            line = target(base, lvl, side)
            if str(lvl) in pos["hit"] or (ref < line if long else ref > line):
                continue
            if i == len(levels) - 1:
                return "tp"
            pos["hit"].append(str(lvl))
            dd = D(str(cfg.DRAWDOWN_POINTS))
            if dd > 0:
                delta = dd if dd > 1 else one(line * dd)
                pos["dd"] = str(one(line - delta if long else line + delta))
                break
    dd = D(pos["dd"]) if len(levels) > 1 and pos.get("dd") else None
    return close_reason(
        side, base, bar.close, D(str(cfg.STOP_LOSS_POINTS)), D(str(cfg.STOP_LOSS_CLOSE_POINTS)), dd
    )
