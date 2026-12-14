"""Deserialize local snapshots and return a reproducible signal ledger."""
from collections import Counter
from dataclasses import replace

from .candles import Candles, parse_row
from .history import History, Version
from .signal_data import Market
from .signal_rules import load_config
from .signals import replay
from .storage import DAY, HOUR, decimal, encode, ms, sha


def load_market(document, config):
    if document.get("schema") != 1:
        raise ValueError("unsupported dataset schema")
    start, end = ms(document["start"]), ms(document["end"])
    if (start % HOUR or end % HOUR or not start < end
            or end - start > 90 * DAY):
        raise ValueError("expected a UTC-hour range of at most 90 days")
    history = History(Version(**row) for row in document["instruments"])
    if not history.versions:
        raise ValueError("expected at least one instrument version")
    candles = Candles()
    for index, row in enumerate(document["candles"]):
        key = (row["instId"], row["batch"])
        t, known = ms(row["start"]), ms(row["known_at"])
        if key not in history.versions or not start - config["calendar"]["warmup_days"] * DAY <= t < end:
            raise ValueError("candle is outside the input scope")
        if known < t + HOUR or ms(row["end"]) != t + HOUR:
            raise ValueError("candle cannot be known before its hour closes")
        raw = [t, row["open"], row["high"], row["low"], row["close"],
               *row["volumes"], row["confirm"]]
        versions = list(history.intervals(key, t, t + HOUR, known))
        if not versions or any(state != "live" or not v.terms_complete for _, _, state, v in versions):
            raise ValueError("candle has no matching known contract metadata")
        if known > t + HOUR and not row.get("publication_ref"):
            raise ValueError("late candle requires a publication reference")
        bar = parse_row(*key, row["stream"], raw, f"snapshot:candle:{index}",
                        known if known > t + HOUR else None)
        bar = replace(bar, metadata_refs=tuple(sorted({v.source for _, _, _, v in versions})),
                      publication_ref=row.get("publication_ref", ""))
        candles.versions[(*key, bar.stream, t)][known].append(bar)
    candles.finalize()
    rankings, supplied_cutoffs = {}, set()
    for row in document["rankings"]:
        cutoff, known = ms(row["cutoff"]), ms(row["known_at"])
        # A post-cutoff snapshot is unavailable to this hourly decision. Treat it as missing.
        if cutoff in supplied_cutoffs or cutoff % HOUR or not start <= cutoff < end or known < cutoff:
            raise ValueError("incorrect or duplicate ranking snapshot")
        supplied_cutoffs.add(cutoff)
        ranking = {}
        for ident, batch, rank in row["ranks"]:
            key = (ident, batch)
            if key not in history.versions or key in ranking or type(rank) is not int or rank < 1:
                raise ValueError("invalid ranking entry")
            ranking[key] = rank
        if len(set(ranking.values())) != len(ranking) or row["status"] not in {"OK", "RANK_UNKNOWN"}:
            raise ValueError("invalid ranking snapshot")
        if known > cutoff:
            continue
        status = row["status"]
        rankings[cutoff] = {"cutoff": cutoff, "known_at": cutoff,
                            "sha256": sha(encode(row)), "ranks": ranking if status == "OK" else {},
                            "status": status}
    scheduled = {}
    for ident, batch, day, times in document["expected_funding"]:
        key, day = (ident, batch), ms(day)
        times = set(map(ms, times))
        if (key not in history.versions or (key, day) in scheduled or day % DAY
                or any(not day <= t < day + DAY for t in times)):
            raise ValueError("invalid or duplicate funding schedule")
        scheduled[key, day] = times
    funds, seen = [], set()
    for row in document["realized_funding"]:
        key = tuple(row["key"])
        time, known = ms(row["funding_time"]), ms(row["known_at"])
        if key not in history.versions or (key, time) in seen or known < time:
            raise ValueError("invalid or duplicate funding settlement")
        seen.add((key, time))
        funds.append(dict(key=key, funding_time=time, known_at=known,
                          realized_rate=decimal(row["realized_rate"]), refs=row["refs"]))
    return Market(start, end, config, candles, history, rankings, funds, scheduled)


def run_document(document, source_kind="USER_SUPPLIED_UNVERIFIED"):
    config, config_hash = load_config()
    market = load_market(document, config)
    rows = list(replay(market, config, config_hash, 4))
    return {"schema": 1, "interpretation": "SIGNAL_REPLAY_ONLY", "source": source_kind,
            "input_sha256": sha(encode(document)), "config_sha256": config_hash,
            "events_sha256": sha(encode(rows)), "states": dict(Counter(r["state"] for r in rows)),
            "fills_simulated": 0, "pnl_computed": False, "events": rows}
