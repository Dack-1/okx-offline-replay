"""Point-in-time lifecycle records and versioned contract terms."""

from bisect import bisect_right
from collections import defaultdict
from functools import lru_cache
from dataclasses import dataclass

import re
from .storage import decimal, ms

def inst_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9]+-USDT-SWAP", value):
        raise ValueError("expected an instrument such as SYN00-USDT-SWAP")
    return value


REQUIRED_TERMS = ("ctVal", "ctMult", "ctValCcy", "tickSz", "lotSz", "minSz",
                  "base_units_per_contract", "limits", "margin", "leverage")


@dataclass(frozen=True)
class Version:
    instId: str
    batch: str
    listed: int
    effective: int
    known_at: int
    valid_to: int
    state: str
    source: str
    terms: dict
    underlying: str = ""

    @property
    def key(self):
        return self.instId, self.batch

    @property
    def terms_complete(self):
        if any(self.terms.get(key) in (None, "", {}, []) for key in REQUIRED_TERMS):
            return False
        return all(decimal(self.terms[key]) > 0 for key in (
            "ctVal", "ctMult", "tickSz", "lotSz", "minSz", "base_units_per_contract", "leverage"
        ))


class History:
    def __init__(self, versions, coverage=()):
        self.versions = defaultdict(list)
        for version in versions:
            inst_id(version.instId)
            for value in (version.listed, version.effective, version.known_at, version.valid_to):
                ms(value)
            if (not version.batch or not version.source
                    or not version.listed <= version.effective < version.valid_to
                    or version.state not in {"live", "suspended", "delisted"}):
                raise ValueError("invalid historical instrument version")
            if version.terms:
                version.terms_complete  # Validate numeric terms when supplied.
            same = self.versions[version.key]
            if same and same[0].listed != version.listed:
                raise ValueError("different listing times for the same batch")
            same.append(version)
        self.releases = {key: sorted({row.known_at for row in rows})
                         for key, rows in self.versions.items()}
        self.coverage = tuple(coverage)
        for item in self.coverage:
            if ms(item["start"]) >= ms(item["end"]) or not item["source"]:
                raise ValueError("invalid historical registry coverage")

    @classmethod
    def from_document(cls, document):
        # Contracts with non-USDT settlement, quote or inverse face value are out of scope.
        versions = []
        for item in document["versions"]:
            if (item["instType"], item["ctType"], item["quoteCcy"], item["settleCcy"]) != (
                    "SWAP", "linear", "USDT", "USDT"):
                continue
            if not item["underlying"]:
                raise ValueError("missing contract underlying")
            versions.append(Version(**{key: item[key] for key in Version.__dataclass_fields__}))
        return cls(versions, document.get("registry_coverage", ()))

    def registry_scope(self, start, end):
        ranges = sorted((item["start"], item["end"], item["source"])
                        for item in self.coverage if item["start"] < end and item["end"] > start)
        cursor = start
        for first, last, _ in ranges:
            if first > cursor:
                break
            cursor = max(last, cursor)
        return cursor >= end, sorted({source for _, _, source in ranges})

    def at(self, key, when, asof):
        choices = [v for v in self.versions.get(key, ()) if v.effective <= when and v.known_at <= asof]
        if not choices:
            return None
        priority = max((v.effective, v.known_at) for v in choices)
        latest = [v for v in choices if (v.effective, v.known_at) == priority]
        if any((v.state, v.terms, v.valid_to) !=
               (latest[0].state, latest[0].terms, latest[0].valid_to) for v in latest):
            return None
        winner = min(latest, key=lambda v: v.source)
        return winner if when < winner.valid_to else None

    def intervals(self, key, start, end, asof):
        releases = self.releases[key]
        visible = bisect_right(releases, asof)
        return self._intervals(key, start, end, releases[visible - 1] if visible else 0)

    @lru_cache(maxsize=131_072)
    def _intervals(self, key, start, end, asof):
        return tuple(self._interval_rows(key, start, end, asof))

    def _interval_rows(self, key, start, end, asof):
        versions = self.versions[key]
        listed = versions[0].listed
        # Avoid using even the listing date until a version of this batch was known.
        visible = [v for v in versions if v.known_at <= asof]
        edges = {start, end}
        for version in visible:
            edges.update(value for value in (listed, version.effective, version.valid_to)
                         if start < value < end)
        edges = sorted(edges)
        for a, b in zip(edges, edges[1:]):
            if not visible:
                yield a, b, "unknown", None
            elif a < listed:
                yield a, b, "not_listed", min(visible, key=lambda v: (v.known_at, v.source))
            else:
                version = self.at(key, a, asof)
                yield a, b, version.state if version else "unknown", version
