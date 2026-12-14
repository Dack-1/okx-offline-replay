"""Pure, point-in-time calculations for the A/M/D research example."""

import json
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

from .storage import json_value, sha

BASELINE = Path(__file__).with_name("example_config.json")


def canonical_config(value):
    if isinstance(value, dict):
        return "{" + ",".join(canonical_config(key) + ":" + canonical_config(value[key])
                              for key in sorted(value)) + "}"
    if isinstance(value, list):
        return "[" + ",".join(map(canonical_config, value)) + "]"
    if isinstance(value, Decimal):
        return json_value(value)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def load_config():
    config = json.loads(BASELINE.read_bytes(), parse_float=Decimal)
    return config, sha(canonical_config(config).encode())


def require_visible(known_at, decision, end=None):
    if known_at is None or known_at > decision or end is not None and (
            end > decision or known_at < end):
        raise ValueError("FUTURE_OR_UNVERIFIED_DEPENDENCY")


def quantile(values, fraction):
    ordered = sorted(values)
    position = fraction * (len(ordered) - 1)
    index = int(position)
    offset = position - index
    return ordered[index] + offset * (ordered[min(index + 1, len(ordered) - 1)] - ordered[index])


def touches(bars, bottom, upper):
    low, high = [], []
    on_low = on_high = False
    for bar in bars:
        contains_low = bar.low <= bottom <= bar.high
        contains_high = bar.low <= upper <= bar.high
        if contains_low and contains_high:
            continue
        if contains_low and not on_low:
            low.append(bar.start)
        if contains_high and not on_high:
            high.append(bar.start)
        on_low, on_high = contains_low, contains_high
    return low, high


def box(bars, atr_history, config):
    n = len(bars)
    bottom = quantile([bar.low for bar in bars], config["low_quantile"])
    upper = quantile([bar.high for bar in bars], config["high_quantile"])
    width = upper - bottom
    trs = [max(current.high - current.low, abs(current.high - prior.close),
               abs(current.low - prior.close)) for prior, current in zip(atr_history, atr_history[1:])]
    atr = sum(trs) / Decimal(len(trs))
    inside = sum(bottom <= bar.close <= upper for bar in bars)
    required = int((config["inside_fraction"] * n).to_integral_value(rounding=ROUND_CEILING))
    mean_index = Decimal(n - 1) / 2
    offsets = [index - mean_index for index in range(n)]
    slope = sum(offset * bar.close for offset, bar in zip(offsets, bars)) / sum(
        offset ** 2 for offset in offsets)
    low_touches, high_touches = touches(bars, bottom, upper)
    width_atr = width / atr if atr else None
    normalized_slope = abs(slope) * (n - 1) / width if width else None
    checks = [
        ("BAD_WIDTH", width <= 0 or width_atr is None or not
         config["min_width_atr"] <= width_atr <= config["max_width_atr"]),
        ("CLOSE_RATIO", inside < required),
        ("SLOPE", normalized_slope is not None and normalized_slope > config["max_normalized_slope"]),
        ("TOUCH_LOW", len(low_touches) < config["min_touches_per_side"]),
        ("TOUCH_HIGH", len(high_touches) < config["min_touches_per_side"]),
    ]
    return {
        "bottom": bottom, "upper": upper, "width": width, "atr": atr, "width_atr": width_atr,
        "inside": inside, "required": required, "slope": slope, "normalized_slope": normalized_slope,
        "low_touches": low_touches, "high_touches": high_touches,
    }, [reason for reason, failed in checks if failed]


def sweep(bar, geometry, previous, config, reclaim):
    lower, upper, width = (geometry[name] for name in ("bottom", "upper", "width"))
    down, up = bar.low < lower, bar.high > upper
    if previous is None and not (down or up):
        return None, "NO_SWEEP"
    if previous is None and down and up:
        return {"direction": None, "bar": bar.start, "low": bar.low, "high": bar.high}, "TWO_SIDES"
    direction = previous["direction"] if previous else (1 if down else -1)
    extreme = bar.low if direction == 1 else bar.high
    edge = lower if direction == 1 else upper
    opposing = up if direction == 1 else down
    extreme_time = bar.start
    if previous and direction * (previous["extreme"] - extreme) <= 0:
        extreme, extreme_time = previous["extreme"], previous["extreme_time"]
    outside = not lower <= bar.close <= upper
    bars = (previous["bars"] if previous else 0) + 1
    outside_count = (previous["outside_count"] if previous else 0) + outside
    thickness = bar.high - bar.low
    wick = min(bar.open, bar.close) - bar.low if direction == 1 else bar.high - max(bar.open, bar.close)
    tail = wick / thickness if not outside and thickness else None
    depth = direction * (edge - extreme) / width
    result = {"direction": direction, "extreme": extreme, "extreme_time": extreme_time,
              "depth": depth, "bars": bars, "outside_count": outside_count, "tail": tail,
              "reclaimed": not outside}
    checks = (
        (opposing, "TWO_SIDES"),
        (depth < config["min_depth"], "SHALLOW"),
        (depth > config["max_depth"], "DEEP"),
        (outside_count > config["max_outside_closes"], "OUTSIDE_COUNT"),
        (not outside and (tail is None or tail < reclaim["min_tail"]), "NO_TAIL"),
        (bars > config["max_bars"] or outside and bars == config["max_bars"], "NO_RECLAIM"),
    )
    reasons = [reason for failed, reason in checks if failed]
    return {**result, "also_failed": reasons[1:]}, reasons[0] if reasons else None


def pivot(bars, edge, direction, neighbors, decision):
    best = None
    for bar in bars:
        require_visible(bar.known_at, decision, bar.end)
    for index in range(neighbors, len(bars) - neighbors):
        center = bars[index]
        peak = center.high if direction == 1 else center.low
        wings = bars[index-neighbors:index] + bars[index+1:index+neighbors+1]
        if direction * (peak - edge) <= 0 or any(
                direction * (peak - (bar.high if direction == 1 else bar.low)) <= 0 for bar in wings):
            continue
        rank = (direction * (peak - edge), -center.start)
        if best is None or rank < best[0]:
            best = rank, {"price": peak, "center": center.start,
                          "right_end": wings[-1].end, "known_at": max(
                              bar.known_at for bar in [center, *wings]),
                          "interval": [wings[0].start, wings[-1].end]}
    return best[1] if best else None


def tick_round(value, tick, mode):
    return (value / tick).to_integral_value(rounding=mode) * tick


def levels(geometry, motion, selected, tick):
    direction = motion["direction"]
    lower, upper = geometry["bottom"], geometry["upper"]
    edge, opposite = (lower, upper) if direction == 1 else (upper, lower)
    toward = ROUND_FLOOR if direction == 1 else ROUND_CEILING
    away = ROUND_CEILING if direction == 1 else ROUND_FLOOR
    return {
        "x": edge, "stop": tick_round(motion["extreme"], tick, away) - direction * tick,
        "tp1": tick_round(opposite, tick, toward),
        "tp2": tick_round(selected["price"], tick, toward) if selected else None,
        "pivot": selected, "tick": tick,
    }


def rr_details(plan, direction, hours, reserve_rate, interval_hours, cost):
    tick = plan["tick"]
    s = cost["taker_slippage"]
    p = tick_round(plan["x"] * (1 + direction * s), tick,
                   ROUND_CEILING if direction == 1 else ROUND_FLOOR)
    z = tick_round(plan["stop"] * (1 - direction * s), tick,
                   ROUND_FLOOR if direction == 1 else ROUND_CEILING)
    y = plan["tp1"]
    count = int((Decimal(cost["max_hold_bars"] * hours) / interval_hours).to_integral_value(
        rounding=ROUND_CEILING))
    reserve = p * count * reserve_rate
    f = cost["taker_fee"]
    loss = direction * (p - z) + f * (p + z) + reserve
    gain = direction * (y - p) - f * p - cost["target_fee"] * y - reserve
    return {"entry_price_model": p, "stop_price_model": z, "target_price_model": y,
            "funding_rate": reserve_rate, "interval_hours": interval_hours, "settlements": count,
            "funding_reserve": reserve, "gain": gain, "loss": loss,
            "net_rr": gain / loss if loss > 0 else None}


def rr_failure(plan, risk, opposite, direction, minimum):
    next_target = plan["tp2"]
    prices = (plan["stop"], risk["entry_price_model"], plan["tp1"], next_target)
    if (next_target is None or direction * (next_target - opposite) <= 0 or min(prices) <= 0
            or any(direction * (y - x) <= 0 for x, y in zip(prices, prices[1:]))):
        return "BAD_LEVELS"
    if risk["net_rr"] is None or risk["net_rr"] < minimum:
        return "RR_LOW"
    return None
