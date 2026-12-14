"""Offline views. Input schedules and ranks are supplied by the dataset."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from decimal import Decimal
from .candles import Candle, Candles, aggregate
from .signal_rules import require_visible
from .storage import DAY, HOUR, decimal


def bar_evidence(bar, full=False):
    result = {
        "kind": bar.stream, "start": bar.start, "end": bar.end, "known_at": bar.known_at,
        "knowledge": bar.knowledge, "refs": bar.refs or bar.components,
        "contract_refs": bar.metadata_refs, "publication_ref": bar.publication_ref or None,
    }
    if full:
        result["ohlc"] = [bar.open, bar.high, bar.low, bar.close]
        result["volumes"] = bar.volumes
    return result


class Market:
    def __init__(self, start, end, config, candles, history, rankings, funds, scheduled):
        self.start, self.end = start, end
        self.history, self.rankings, self.config = history, rankings, config
        self.preheat_start = start - config["calendar"]["warmup_days"] * DAY
        self.hour = config["calendar"]["execution_hours"]
        self.candles = {self.hour: candles}
        for hours in config["calendar"]["signal_hours"]:
            if hours == self.hour:
                continue
            derived = Candles()
            for bar in aggregate(candles, hours):
                if isinstance(bar, Candle):
                    derived.versions[bar.instId, bar.batch, bar.stream, bar.start][bar.known_at] = [bar]
                else:
                    derived.versions[bar["instId"], bar["batch"], bar["stream"], bar["start"]][
                        bar["known_at"]] = []
            self.candles[hours] = derived
        self.releases = defaultdict(set)
        for hours, layer in self.candles.items():
            for (inst, batch, stream, stamp), versions in layer.versions.items():
                if stream == "trade" and start <= stamp < end:
                    self.releases[(inst, batch), hours].update(
                        known for known in versions if stamp + hours * HOUR < known < end)
        self.scheduled = scheduled
        self.funds = defaultdict(dict)
        for row in funds:
            self.funds[tuple(row["key"])][row["funding_time"]] = row
        self.funding_times = {key: sorted(rows) for key, rows in self.funds.items()}

    def bar(self, key, hours, stream, start, decision, preheat=False):
        first = self.preheat_start if preheat else self.start
        if not first <= start < self.end or start + hours * HOUR > min(decision, self.end):
            return None
        bar = self.candles[hours].at(key, stream, start, decision)
        if bar is not None:
            if (bar.instId, bar.batch, bar.stream, bar.start, bar.end, bar.confirm) != (
                    *key, stream, start, start + hours * HOUR, "1"):
                raise ValueError("BAD_SIGNAL_BAR")
            require_visible(bar.known_at, decision, bar.end)
        return bar

    def window(self, key, hours, first, end, decision, preheat=False):
        return [self.bar(key, hours, "trade", stamp, decision, preheat)
                for stamp in range(first, end, hours * HOUR)]

    def rank(self, key, time, decision):
        row = self.rankings.get(time)
        if row is None:
            return {"kind": "universe", "cutoff": time, "known_at": None,
                    "rank": None, "sha256": None, "status": "RANK_UNKNOWN"}
        if row["cutoff"] != time:
            raise ValueError("RANKING_WRONG_CUTOFF")
        require_visible(row["known_at"], decision, time)
        status = row["status"]
        rank = row["ranks"].get(key)
        return {"kind": "universe", "cutoff": time, "known_at": row["known_at"],
                "rank": rank, "sha256": row["sha256"],
                "status": "RANK_OUT" if status == "OK" and rank is None else status}

    def terms(self, key, time, decision):
        row = self.history.at(key, time, decision)
        if row is not None:
            require_visible(row.known_at, decision)
        return row

    def reserve(self, key, version, direction, decision, hold_hours):
        cost = self.config["cost"]
        first = max(version.listed, decision - cost["funding_lookback_days"] * DAY)
        expected = set()
        for day in range(first // DAY * DAY, decision // DAY * DAY + DAY, DAY):
            schedule = self.scheduled.get((key, day))
            if schedule is None:
                return None, {"kind": "funding_coverage", "start": first, "end": decision,
                              "missing_schedule_day": day}
            expected.update(stamp for stamp in schedule if first <= stamp <= decision)
        actual = self.funds[key]
        times = self.funding_times.get(key, [])
        evidence = [{"kind": "funding_coverage", "start": first, "end": decision,
                     "known_at": decision, "expected_settlements": len(expected)}]
        rates = [cost["funding_min_reserve_rate"]]
        visible_times = set()
        for stamp in times[bisect_left(times, first):bisect_right(times, decision)]:
            row = actual[stamp]
            ready = row["known_at"]
            if ready is None or ready > decision:
                continue
            require_visible(ready, decision, stamp)
            visible_times.add(stamp)
            evidence.append({"kind": "realized_funding", "time": stamp, "known_at": ready,
                             "rate": row["realized_rate"], "refs": row["refs"]})
            rates.append(direction * row["realized_rate"])
        if expected != visible_times:
            return None, {"kind": "funding_coverage", "start": first, "end": decision,
                          "missing": sorted(expected - visible_times),
                          "unscheduled": sorted(visible_times - expected)}
        intervals = []
        for period in version.terms.get("funding_intervals", ()):
            if (period["known_at"] <= decision and period["start"] < decision + hold_hours * HOUR
                    and period["end"] > decision):
                if (not period["source"] or decimal(period["hours"]) <= 0
                        or period["start"] >= period["end"]):
                    raise ValueError("BAD_FUNDING_INTERVAL_EVIDENCE")
                intervals.append(period)
        interval = min((decimal(row["hours"]) for row in intervals),
                       default=Decimal(cost["funding_unknown_interval_hours"]))
        evidence.extend({"kind": "funding_interval", **row} for row in intervals)
        return (max(rates), interval, evidence), None
