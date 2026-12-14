"""Normalize OKX candle rows while preserving duplicates and revision lineage."""

from collections import defaultdict
from dataclasses import dataclass, replace
from decimal import InvalidOperation

from .storage import CONFIG, HOUR, decimal, ms


@dataclass(frozen=True)
class Candle:
    instId: str
    batch: str
    stream: str
    start: int
    end: int
    open: object
    high: object
    low: object
    close: object
    volumes: tuple
    confirm: str
    known_at: int
    knowledge: str
    refs: tuple
    metadata_refs: tuple = ()
    components: tuple = ()
    publication_ref: str = ""

    @property
    def values(self):
        return self.open, self.high, self.low, self.close, self.volumes, self.confirm


def parse_row(inst, batch, stream, raw, ref, released=None):
    if stream not in {"trade", "mark"} or len(raw) != (9 if stream == "trade" else 6):
        raise ValueError("BAD_SCHEMA")
    start = ms(raw[0])
    if start % HOUR:
        raise ValueError("UTC_GRID")
    if raw[-1] != "1":
        raise ValueError("UNCONFIRMED" if raw[-1] == "0" else "BAD_CONFIRM")
    try:
        opening, high, low, close = map(decimal, raw[1:5])
        volume = tuple(map(decimal, raw[5:-1]))
    except (ValueError, InvalidOperation) as exc:
        raise ValueError("BAD_NUMBER") from exc
    if low <= 0 or not (low <= opening <= high and low <= close <= high):
        raise ValueError("BAD_OHLC")
    if any(value < 0 for value in volume):
        raise ValueError("NEGATIVE_VOLUME_OR_TURNOVER")
    end = start + HOUR
    known_at = max(end, ms(released)) if released is not None else end
    return Candle(inst, batch, stream, start, end, opening, high, low, close, volume,
                  "1", known_at, "published" if released is not None else "close_model", (ref,))


class Candles:
    def __init__(self):
        self.versions = defaultdict(lambda: defaultdict(list))
        self.issues = []

    def add_page(self, inst, stream, shard, rows, history, releases=None):
        releases = releases or {}
        batch_keys = [key for key in history.versions if key[0] == inst]
        previous = None
        for index, raw in enumerate(rows):
            ref = f"{shard}:{index}"
            try:
                start = ms(raw[0])
                if previous is not None and start > previous:
                    self.issue(inst, stream, start, "SOURCE_ORDER", ref)
                previous = start
                evidence = releases.get(ref)
                candle = parse_row(inst, "", stream, raw, ref, evidence[0] if evidence else None)
                if evidence:
                    candle = replace(candle, publication_ref=evidence[1])
            except (IndexError, TypeError, ValueError) as exc:
                self.issue(inst, stream, previous, str(exc), ref)
                continue
            matches = []
            for key in batch_keys:
                intervals = list(history.intervals(key, candle.start, candle.end, candle.known_at))
                if any(state == "live" for _, _, state, _ in intervals):
                    matches.append((key, intervals))
            if len(matches) != 1 or any(item[2] == "unknown" for item in matches[0][1]):
                self.issue(inst, stream, start, "METADATA_UNALIGNED", ref)
                continue
            key, intervals = matches[0]
            if any(state != "live" for _, _, state, _ in intervals):
                self.issue(inst, stream, start, "LIFECYCLE_PARTIAL", ref)
                continue
            refs = tuple(sorted({v.source for _, _, _, v in intervals}))
            if not all(v.terms_complete for _, _, _, v in intervals):
                self.issue(inst, stream, start, "METADATA_TERMS_INCOMPLETE", ref)
            candle = replace(candle, batch=key[1], metadata_refs=refs)
            self.versions[(inst, key[1], stream, start)][candle.known_at].append(candle)
            if stream == "trade" and not any(candle.volumes):
                self.issue(inst, stream, start, "EXCHANGE_ZERO_VOLUME", ref)

    def issue(self, inst, stream, start, code, ref):
        self.issues.append((inst, stream, start, code, ref))

    def finalize(self):
        for (inst, _, stream, start), releases in self.versions.items():
            for known_at, versions in sorted(releases.items()):
                same = defaultdict(list)
                for candle in versions:
                    same[candle.values].append(candle)
                merged = []
                for copies in same.values():
                    representative = min(copies, key=lambda row: row.refs)
                    refs = tuple(sorted(ref for candle in copies for ref in candle.refs))
                    merged.append(replace(representative, refs=refs))
                    if len(copies) > 1:
                        self.issue(inst, stream, start, "IDENTICAL_DUPLICATE", " ".join(refs))
                releases[known_at] = sorted(merged, key=lambda candle: candle.refs)
                if len(merged) > 1:
                    self.issue(inst, stream, start, "CONFLICT_UNKNOWN_ORDER",
                               " ".join(ref for candle in merged for ref in candle.refs))
                if known_at != min(releases):
                    self.issue(inst, stream, start, "LATER_VERSION",
                               " ".join(ref for candle in merged for ref in candle.refs))

    def at(self, key, stream, start, asof):
        releases = self.versions.get((*key, stream, start), {})
        last = max((known for known in releases if known <= asof), default=None)
        if last is not None and len(releases[last]) == 1:
            return releases[last][0]
        return None

    def rows(self):
        for key, releases in sorted(self.versions.items()):
            for _, versions in sorted(releases.items()):
                yield from versions


def aggregate(candles, hours):
    if hours not in CONFIG["aggregation_hours"]:
        raise ValueError("unsupported aggregation period")
    candidates = defaultdict(set)
    width = hours * HOUR
    for inst, batch, stream, start in candles.versions:
        candidates[(inst, batch, stream)].add(start // width * width)
    for (inst, batch, stream), starts in sorted(candidates.items()):
        for start in sorted(starts):
            end = start + width
            stamps = range(start, end, HOUR)
            releases = sorted({end} | {
                known for stamp in stamps
                for known in candles.versions.get((inst, batch, stream, stamp), {}) if known > end
            })
            previous = None
            for known_at in releases:
                parts = [candles.at((inst, batch), stream, stamp, known_at) for stamp in stamps]
                if any(part is None for part in parts):
                    if previous is not None:
                        # Keep a time-stamped invalidation so a later reader cannot
                        # implicitly reuse the older aggregate after a conflict.
                        yield {"instId": inst, "batch": batch, "stream": stream, "start": start,
                               "end": end, "known_at": known_at, "status": "INVALIDATED"}
                        previous = None
                    continue
                components = tuple(part.refs for part in parts)
                if components == previous:
                    continue
                previous = components
                yield Candle(
                    inst, batch, stream, start, end, parts[0].open, max(p.high for p in parts),
                    min(p.low for p in parts), parts[-1].close,
                    tuple(sum(column) for column in zip(*(p.volumes for p in parts))),
                    "1", known_at, "derived", (),
                    tuple(sorted({ref for p in parts for ref in p.metadata_refs})), components,
                )
