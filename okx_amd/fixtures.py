"""Deterministic fabricated OHLC data. No historical exchange data."""
from dataclasses import asdict
from decimal import Decimal
from itertools import cycle, islice
from .candles import Candle, Candles
from .history import History, Version
from .signal_data import Market
from .signal_rules import load_config
from .storage import DAY, HOUR, encode, sha, timestamp

START = timestamp("2024-01-01")
TERMS = {
    "ctVal": "1", "ctMult": "1", "ctValCcy": "BASE", "tickSz": "0.01",
    "lotSz": "0.01", "minSz": "0.01", "base_units_per_contract": "1",
    "limits": {"test": True}, "margin": "isolated", "leverage": "10",
}
NEUTRAL = (110, 112, 108, 110)
BOX = ((110, 112, 100, 110), NEUTRAL, (110, 120, 108, 110), NEUTRAL)
SWEEP = (110, 111, "98.8", 110)
TOUCH = (110, 112, 100, 110)


def mirror(values, direction):
    o, h, l, c = map(Decimal, values)
    return (o, h, l, c) if direction == 1 else (220 - o, 220 - l, 220 - h, 220 - c)


def fixture_bar(key, stamp, values, stream, delay=0, tag="base"):
    return Candle(*key, stream, stamp, stamp + HOUR, *map(Decimal, values),
                  (Decimal(1),) * 3 if stream == "trade" else (), "1", stamp + HOUR + delay,
                  "published" if delay else "close_model",
                  (f"fixture:{key[0]}:{stream}:{stamp}:{tag}",),
                  ("fixture:metadata",), publication_ref="fixture:late-release" if delay else "")


def build_fixture(specs, config, end=None):
    candles = Candles()
    versions, ranks, schedule = [], {}, {}
    grid_h = 24 * 4
    signal_anchor = START + grid_h * HOUR
    end = end or (signal_anchor + 24 * HOUR)
    labels = {}
    for index, (hours, direction, kwargs) in enumerate(specs):
        key = f"SYN{index:02}-USDT-SWAP", "fixture"
        width = hours * HOUR
        first = signal_anchor - 24 * width
        labels[key] = (hours, direction)
        version = Version(*key, first, first, first, end, "live", "fixture:metadata", TERMS, key[0])
        versions.append(version)
        pivot_bar = (110, 130, 108, 110) if kwargs.get("pivot", True) else NEUTRAL
        base = [NEUTRAL, NEUTRAL, pivot_bar, NEUTRAL, *islice(cycle(BOX), 20)]
        values = [*base, kwargs.get("sweep", SWEEP)]
        for stamp in range(first, end, HOUR):
            number, offset = divmod(stamp - first, width)
            part = offset // HOUR
            if number < len(values):
                row = values[number] if part == 0 else (110, 110, 110, 110)
                if number == 24 and kwargs.get("close_at_edge"):
                    row = (102, 103, "98.8" if part == 0 else 100,
                           100 if part == hours - 1 else 102)
            else:
                delta = (stamp - signal_anchor - width) // HOUR
                row = kwargs.get("after", [TOUCH])[delta] if delta < len(
                    kwargs.get("after", [TOUCH])) else NEUTRAL
            for stream in ("trade", "mark"):
                stream_row = row
                if stream == "mark" and number > 24 and kwargs.get("mark_after"):
                    stream_row = kwargs["mark_after"].get(delta, row)
                delay = kwargs.get("delay", 0) if stream == "trade" and number == 24 and part == hours - 1 else 0
                bar = fixture_bar(key, stamp, mirror(stream_row, direction), stream, delay)
                candles.versions[(*key, stream, stamp)][bar.known_at] = [bar]
        for day in range(first // DAY * DAY, end // DAY * DAY + DAY, DAY):
            schedule[key, day] = set()
    for stamp in range(START, end, HOUR):
        keys = [version.key for version in versions if version.listed <= stamp]
        ranks[stamp] = {
            "cutoff": stamp, "known_at": stamp, "sha256": sha(encode([stamp, keys])),
            "status": "OK", "ranks": {key: rank for rank, key in enumerate(keys, 1)}, "outside": [],
            "known_candidates": len(keys), "unknown_instrument_hours": 0, "inventory_complete": True,
        }
    market = Market(START, end, config, candles, History(versions), ranks, [], schedule)
    return market, labels, signal_anchor


def example_document():
    cfg, _ = load_config()
    market, _, _ = build_fixture([(4, 1, {}), (4, -1, {"delay": 1})], cfg)
    return {
        "schema": 1, "start": market.start, "end": market.end,
        "instruments": [asdict(v) for rows in market.history.versions.values() for v in rows],
        "candles": [asdict(bar) for bar in market.candles[1].rows()],
        "rankings": [{**{k: v for k, v in row.items() if k in ("cutoff", "known_at", "status")},
                       "ranks": [[*key, rank] for key, rank in row["ranks"].items()]}
                      for row in market.rankings.values()],
        "expected_funding": [[*key, day, sorted(stamps)]
                             for (key, day), stamps in sorted(market.scheduled.items())],
        "realized_funding": [],
    }
