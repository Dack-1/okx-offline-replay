"""Causal signal lifecycle. ENTRY_INTENT is a research label, never an order."""

from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, localcontext

from .signal_data import bar_evidence
from .signal_rules import box, levels, pivot, require_visible, rr_details, rr_failure, sweep
from .storage import HOUR, decimal, encode, sha

TERMINAL = {"FILTERED", "MISSED", "EXPIRED", "ENTRY_INTENT"}
STATES = ("BOX_CANDIDATE", "BOX_CONFIRMED", "SWEEP_DETECTED", "RECLAIM_CONFIRMED",
          "WAITING_RETEST", "ENTRY_INTENT", "MISSED", "EXPIRED", "FILTERED")
PHASES = {stage: index for index, stage in enumerate(
    ("HOUR_RESULT", "CONTEXT", "SHAPE", "SCAN", "ACTIVATE", "SEGMENT_END"))}


@dataclass
class Candidate:
    candidate_id: str
    cluster_id: str
    anchor: int
    n: int
    next_bar: int
    state: str = ""
    sequence: int = 0
    geometry: dict = None
    motion: dict = None
    signal_time: int = None
    signal_known_at: int = None
    eligible: int = None
    deadline: int = None
    plan: dict = None
    frozen_terms: tuple = None
    last_bar: object = None
    late_cursor: int = None
    armed: bool = False
    instruction: dict = None
    late_checks: list = field(default_factory=list)


def terms_signature(version):
    terms = version.terms
    return tuple(terms.get(field) for field in ("tickSz", "lotSz", "minSz",
                 "ctVal", "ctMult", "ctValCcy", "base_units_per_contract"))


def metadata_evidence(version, time):
    return {"kind": "contract_version", "effective": version.effective,
            "effective_at_decision": time, "known_at": version.known_at, "ref": version.source}


def span(bars):
    return {"kind": "trade_window", "start": bars[0].start, "end": bars[-1].end,
            "known_at": max(bar.known_at for bar in bars)}


class ChainReplay:
    def __init__(self, market, config, config_sha, key, hours):
        self.market, self.cfg, self.config_sha = market, config, config_sha
        self.key, self.hours, self.width = key, hours, hours * HOUR
        self.hour = config["calendar"]["execution_hours"]
        self.active = None
        self.events = []
        self.last_context = None

    def record(self, c, state, time, phase, rank=None, bar=None, reason=None, details=None,
               dependencies=(), reference=None, event_time=None, price_source=None):
        evidence = list(dependencies)
        if bar is not None:
            evidence.append(bar_evidence(bar, full=True))
            c.last_bar = bar
        for dependency in evidence:
            if dependency.get("known_at") is not None:
                require_visible(dependency["known_at"], time,
                                dependency["end"] if dependency["kind"] in {
                                    "trade", "mark", "trade_window"} else None)
        if rank and rank["known_at"] is not None:
            require_visible(rank["known_at"], time, rank["cutoff"])
        price = reference if reference is not None else (bar.close if bar is not None else None)
        nulls = {"quantity_before": "M2_NO_EXECUTION", "quantity_after": "M2_NO_EXECUTION"}
        for name, missing, why in (
            ("signal_time", c.signal_time is None, "D_NOT_CONFIRMED"),
            ("signal_known_at", c.signal_known_at is None, "D_NOT_CONFIRMED"),
            ("entry_eligible_time", c.eligible is None, "D_NOT_CONFIRMED"),
            ("direction", c.motion is None or c.motion["direction"] is None, "DIRECTION_UNDEFINED"),
            ("price", price is None, "NO_PRICE_REQUIRED_OR_AVAILABLE"),
            ("rank", not rank or rank["rank"] is None,
             rank["status"] if rank and rank["status"] != "OK" else "NO_DECISION_RANK"),
            ("reason", reason is None, "NO_REJECTION"),
            ("rank_time", rank is None, "NO_DECISION_RANK"),
            ("parent_sequence", c.sequence == 0, "FIRST_EVENT"),
            ("previous_state", not c.state, "FIRST_EVENT"),
        ):
            if missing:
                nulls[name] = why
        c.sequence += 1
        self.events.append({
            "candidate_id": c.candidate_id, "cluster_id": c.cluster_id, "sequence": c.sequence,
            "parent_sequence": c.sequence - 1 or None, "instId": self.key[0], "batch": self.key[1],
            "hours": self.hours, "segment": self.cfg["segment"], "anchor": c.anchor, "n": c.n,
            "state": state, "previous_state": c.state or None, "event_time": (
                time if event_time is None else event_time), "known_at": time,
            "decision_time": time, "phase": PHASES[phase], "signal_time": c.signal_time,
            "signal_known_at": c.signal_known_at, "entry_eligible_time": c.eligible,
            "rank_time": rank["cutoff"] if rank else None, "rank": rank["rank"] if rank else None,
            "ranking": rank, "reason": reason, "price": price,
            "price_source": price_source or ("FROZEN_LEVEL" if reference is not None else (
                bar.stream + "_close" if bar is not None else None)),
            "direction": c.motion["direction"] if c.motion else None, "dependencies": evidence,
            "details": details or {}, "null_reasons": nulls,
            "quantity_before": None, "quantity_after": None,
            "rule_version": self.cfg["rule_version"], "spec_version": self.cfg["spec_version"],
            "config_sha256": self.config_sha, "cost": self.cfg["cost"]["scenario"],
            "experiment": self.cfg["experiment"],
        })
        c.state = state
        if state in TERMINAL and c is self.active:
            self.active = None

    def context(self, when, asof):
        version = self.market.terms(self.key, when, asof)
        rank = self.market.rank(self.key, when // HOUR * HOUR, asof)
        if version is None:
            reason = "DATA_GAP"
        elif version.state != "live":
            reason = "HALTED" if version.state == "suspended" else "DELISTED"
        elif not version.terms_complete:
            reason = "DATA_GAP"
        else:
            reason = None if rank["status"] == "OK" else rank["status"]
        return rank, version, reason

    def scan(self, time):
        rank = self.market.rank(self.key, time, time)
        if rank["status"] != "OK":
            return
        cfg = self.cfg["box"]
        max_count = max(cfg["windows"])
        bars = self.market.window(self.key, self.hours, time - max_count * self.width, time, time)
        latest = bars[-1]
        _, version, bad_context = self.context(time, time)
        listed = version.listed if version else self.market.start
        first_box = max(self.market.start, listed)
        first_atr = time - (cfg["atr_bars"] + 1) * self.width
        if first_atr >= self.market.start and len(bars) >= cfg["atr_bars"] + 1:
            atr = bars[-(cfg["atr_bars"] + 1):]
        else:
            atr = self.market.window(self.key, self.hours, first_atr, time, time, preheat=True)
        cluster = "AMD:" + sha(encode([*self.key, self.hours, time]))
        qualified = []
        for n in cfg["windows"]:
            c = Candidate(f"{cluster}:{n}", cluster, time, n, time)
            sample = bars[-n:]
            first_sample = time - n * self.width
            warmup = first_sample < first_box or first_atr < max(listed, self.market.preheat_start)
            data_reason = ("WARMUP" if warmup else
                           "BAD_DATA" if bad_context or None in sample or None in atr else None)
            self.record(c, "BOX_CANDIDATE", time, "SCAN", rank, latest, details={
                "window": [first_sample, time],
                "atr_window": [first_atr, time],
                "data_status": data_reason or "COMPLETE",
            })
            if data_reason:
                self.record(c, "FILTERED", time, "SCAN", rank, latest, data_reason,
                            {"context_reason": bad_context,
                             "required_from": min(first_sample, first_atr)})
                continue
            c.geometry, reasons = box(sample, atr, cfg)
            evidence = (span(sample), {**span(atr), "purpose": "atr"},
                        metadata_evidence(version, time))
            info = {"box": c.geometry, "other_reasons": reasons[1:]}
            if reasons:
                self.record(c, "FILTERED", time, "SCAN", rank, latest, reasons[0], info, evidence)
                continue
            self.record(c, "BOX_CONFIRMED", time, "SCAN", rank, latest, details=info,
                        dependencies=evidence)
            qualified.append(c)
        if qualified:
            winner = max(qualified, key=lambda item: item.n)
            for c in qualified:
                if c is not winner:
                    self.record(c, "FILTERED", time, "SCAN", rank, latest, "WINDOW_DUPLICATE",
                                {"winner": winner.candidate_id})
            if self.active:
                self.record(winner, "FILTERED", time, "SCAN", rank, latest, "CHAIN_BUSY",
                            {"active": self.active.candidate_id})
            else:
                self.active = winner

    def advance(self, time, rank, version):
        c = self.active
        while self.active is c and c.state != "WAITING_RETEST":
            nominal_close = c.next_bar + self.width
            if nominal_close > time:
                return
            bar = self.market.bar(self.key, self.hours, "trade", c.next_bar, time)
            if bar is None:
                # An unpublished row cannot participate. Keep the cursor for an evidenced
                # delayed first release and fail closed once retroactive entry is impossible.
                seen = c.motion["bars"] if c.motion else 0
                max_following = self.cfg["sweep"]["max_bars"] - seen - 1
                horizon = nominal_close + (max_following + self.cfg["retest"]["valid_bars"]) * self.width
                if time >= horizon:
                    self.record(c, "FILTERED", time, "SHAPE", rank, reason="DATA_GAP",
                                details={"missing_signal_interval": [c.next_bar, nominal_close]})
                return
            if c.motion is None and c.next_bar >= c.anchor + (
                    self.cfg["box"]["sweep_start_bars"] * self.width):
                self.record(c, "EXPIRED", time, "SHAPE", rank, bar, "NO_SWEEP",
                            event_time=bar.end)
                return
            motion, reason = sweep(bar, c.geometry, c.motion, self.cfg["sweep"], self.cfg["reclaim"])
            if motion is None:
                self.record(c, "EXPIRED", time, "SHAPE", rank, bar, reason, event_time=bar.end)
                return
            c.motion = motion
            self.record(c, "SWEEP_DETECTED", time, "SHAPE", rank, bar,
                        details={"motion": motion, "box": c.geometry}, event_time=bar.end)
            if reason:
                self.record(c, "EXPIRED" if reason == "NO_RECLAIM" else "FILTERED",
                            time, "SHAPE", rank, bar, reason, {"motion": motion}, event_time=bar.end)
                return
            c.next_bar += self.width
            if motion["reclaimed"]:
                self.reclaim(c, bar, time, rank, version)
                return

    def reclaim(self, c, bar, time, rank, version):
        c.signal_time, c.signal_known_at = bar.end, time
        c.eligible = ((max(bar.end, time) + HOUR - 1) // HOUR) * HOUR
        c.deadline = bar.end + self.cfg["retest"]["valid_bars"] * self.width
        c.late_cursor = bar.end
        direction = c.motion["direction"]
        opposite = c.geometry["upper" if direction == 1 else "bottom"]
        first = max(self.market.start, version.listed)
        first = max(((first + self.width - 1) // self.width) * self.width,
                    bar.end - self.cfg["reclaim"]["pivot_lookback"] * self.width)
        bars = self.market.window(self.key, self.hours, first, bar.end, time)
        # The exact D version used by the state machine is also the pivot's last bar.
        if bars:
            bars[-1] = bar
        evidence = [metadata_evidence(version, time)]
        selected = None
        reason = None
        risk = None
        tick = decimal(version.terms["tickSz"])
        if None in bars:
            reason = "DATA_GAP"
        else:
            evidence.append(span(bars))
            selected = pivot(bars, opposite, direction, self.cfg["reclaim"]["pivot_neighbors"], time)
            if selected is None:
                reason = "NO_PIVOT"
        c.plan = levels(c.geometry, c.motion, selected, tick)
        c.plan["target_fractions"] = self.cfg["cost"]["target_fractions"]
        c.frozen_terms = terms_signature(version)
        c.armed = direction * (bar.close - c.plan["x"]) > 0
        if reason is None:
            risk, risk_evidence, reason = self.precheck(c, version, time)
            evidence.extend(risk_evidence)
        info = {"box": c.geometry, "motion": c.motion, "plan": c.plan, "risk": risk,
                "deadline": c.deadline, "armed": c.armed, "pivot_window": [first, bar.end]}
        self.record(c, "RECLAIM_CONFIRMED", time, "SHAPE", rank, bar, details=info,
                    dependencies=evidence, event_time=bar.end)
        if reason:
            self.record(c, "FILTERED", time, "SHAPE", rank, bar, reason, info)
        elif c.eligible >= c.deadline:
            # Still record a known earlier missed touch when there was a closed hour to inspect.
            if self.late_hours(c, time):
                self.record(c, "EXPIRED", time, "SHAPE", rank, reason="NO_RETEST",
                            details={**info, "late_checks": c.late_checks})
        elif self.late_hours(c, time):
            self.record(c, "WAITING_RETEST", time, "SHAPE", rank, bar, details={
                **info, "late_checks": c.late_checks,
                "half_band": c.geometry["width"] * self.cfg["retest"]["half_band"]})
        c.late_checks = []

    def precheck(self, c, version, time):
        cost = self.cfg["cost"]
        funding, gap = self.market.reserve(
            self.key, version, c.motion["direction"], time, cost["max_hold_bars"] * self.hours)
        if gap:
            return None, [gap], "DATA_GAP"
        rate, interval, evidence = funding
        risk = rr_details(c.plan, c.motion["direction"], self.hours, rate, interval, cost)
        opposite = c.geometry["upper" if c.motion["direction"] == 1 else "bottom"]
        return risk, evidence, rr_failure(c.plan, risk, opposite, c.motion["direction"],
                                         self.cfg["reclaim"]["min_net_rr"])

    def late_hours(self, c, time):
        while c.late_cursor + HOUR <= min(time, c.eligible, c.deadline):
            hour = c.late_cursor
            old_rank, version, rejection = self.context(hour, hour)
            bars = self.hour_bars(hour, time)
            rejection = rejection if bars else (
                rejection if rejection in {"HALTED", "DELISTED"} else "DATA_GAP")
            if rejection is None and terms_signature(version) != c.frozen_terms:
                rejection = "META_CHANGED"
            if rejection:
                self.record(c, "FILTERED", time, "SHAPE", old_rank, reason=rejection,
                            details={"late_hour": [hour, hour + HOUR], "late_checks": c.late_checks})
                return False
            self.observe(c, bars, old_rank, time, "SHAPE", late=True)
            if self.active is None:
                return False
            c.late_cursor += HOUR
        return True

    def hour_bars(self, hour, decision):
        rows = tuple(self.market.bar(self.key, self.hour, stream, hour, decision)
                     for stream in ("trade", "mark"))
        return rows if None not in rows else None

    def observe(self, c, bars, rank, time, phase, late=False, instruction=None):
        trade, mark = bars
        d = c.motion["direction"]
        x, stop, target = (c.plan[name] for name in ("x", "stop", "tp1"))
        band = c.geometry["width"] * self.cfg["retest"]["half_band"]
        volume = trade.volumes[0] > 0
        touched = c.armed and volume and trade.low <= x <= trade.high
        through_open = d * (trade.open - x) < 0
        mark_extreme = mark.low if d == 1 else mark.high
        target_extreme = trade.high if d == 1 else trade.low
        adverse = d * (mark_extreme - stop) <= 0
        now_at_target = volume and d * (trade.open - target) >= 0
        ran = volume and d * (target_extreme - target) >= 0
        skipped_at_open = c.armed and volume and through_open and abs(trade.open - x) > band
        inside_band_skip = c.armed and volume and through_open and not touched
        state, reason, event_time = None, None, trade.end
        price = price_source = None
        details = {"hour": [trade.start, trade.end], "x": x, "stop": stop, "target": target,
                   "band": band, "armed_at_start": c.armed, "volume_positive": volume,
                   "touch": touched, "mark_stop": adverse, "tp1_reached": ran, "late": late,
                   "attempt_limit": self.cfg["retest"]["max_attempts"]}
        evidence = [bar_evidence(mark, full=True)]
        if d * (mark.open - stop) <= 0:
            state, reason, event_time, price = "FILTERED", "STOP_INVALID", trade.start, mark.open
            price_source = "mark_open"
        elif now_at_target:
            state, reason, event_time, price = "MISSED", "RAN_TO_TP1", trade.start, trade.open
            price_source = "trade_open"
        elif skipped_at_open:
            state, reason, event_time, price = "MISSED", "GAP_OVER_EDGE", trade.start, trade.open
            price_source = "trade_open"
        elif adverse and not touched:
            state, reason, price = "FILTERED", "STOP_INVALID", stop
        elif inside_band_skip:
            state, reason, price = "MISSED", "GAP_OVER_EDGE", trade.open
            price_source = "trade_open"
        elif touched:
            price = x
            if late:
                state, reason = "MISSED", "LATE_SIGNAL"
            else:
                risk, refs, reason = self.precheck(c, instruction["version"], trade.start)
                evidence.extend(refs)
                evidence.append(metadata_evidence(instruction["version"], trade.start))
                details["precheck"] = risk
                details["precheck_asof"] = trade.start
                if reason:
                    state = "FILTERED"
                elif abs(risk["entry_price_model"] - x) > band:
                    state, reason = "MISSED", "FILL_OUT_OF_BAND"
                else:
                    state = "ENTRY_INTENT"
        elif ran:
            state, reason, price = "MISSED", "RAN_TO_TP1", target
        if state:
            if late:
                details["late_checks"] = c.late_checks
            self.record(c, state, time, phase, rank, trade, reason, details, evidence,
                        reference=price, event_time=event_time, price_source=price_source)
        else:
            c.armed = c.armed or volume and d * (trade.close - x) > 0
            if late:
                c.late_checks.append({**details, "armed_next_hour": c.armed, "ranking": rank,
                                      "trade": bar_evidence(trade, full=True), "mark": evidence[0]})
            else:
                self.record(c, "WAITING_RETEST", time, phase, rank, trade, details={
                    **details, "armed_next_hour": c.armed}, dependencies=evidence,
                            event_time=event_time)

    def settle_hour(self, time):
        c = self.active
        if not c or c.instruction is None:
            return
        instruction = c.instruction
        if instruction["hour"] + HOUR != time:
            return
        c.instruction = None
        bars = self.hour_bars(instruction["hour"], time)
        if not bars:
            self.record(c, "FILTERED", time, "HOUR_RESULT", instruction["rank"], reason="DATA_GAP",
                        details={"hour": [instruction["hour"], time]})
        else:
            self.observe(c, bars, instruction["rank"], time, "HOUR_RESULT", instruction=instruction)

    def run(self, through=None):
        start, end = self.market.start, self.market.end
        limit = end if through is None else min(end, through)
        ticks = set(range(start, limit + 1, HOUR))
        ticks.update(time for time in self.market.releases[self.key, self.hours] if time <= limit)
        for time in sorted(ticks):
            grid = time % HOUR == 0
            if grid:
                self.settle_hour(time)
            if time == end:
                if through is None and self.active:
                    c = self.active
                    self.record(c, "EXPIRED", time, "SEGMENT_END", self.last_context,
                                c.last_bar, "SEGMENT_END", {"cutoff": end})
                yield from self.events
                return
            shape_tick = self.active and self.active.state != "WAITING_RETEST"
            if shape_tick or grid and (self.active or time > start and time % self.width == 0):
                rank, version, reason = self.context(time, time)
                self.last_context = rank
                if self.active:
                    c = self.active
                    if reason:
                        self.record(c, "FILTERED", time, "CONTEXT", rank, reason=reason,
                                    dependencies=([metadata_evidence(version, time)]
                                                  if version else ()))
                    elif c.state == "WAITING_RETEST":
                        if terms_signature(version) != c.frozen_terms:
                            self.record(c, "FILTERED", time, "CONTEXT", rank, reason="META_CHANGED",
                                        dependencies=(metadata_evidence(version, time),))
                        elif time >= c.eligible and not self.late_hours(c, time):
                            pass
                        elif time >= c.deadline:
                            self.record(c, "EXPIRED", time, "CONTEXT", rank, c.last_bar,
                                        "NO_RETEST", {"deadline": c.deadline})
                    else:
                        self.advance(time, rank, version)
                if grid and time > start and time % self.width == 0:
                    self.scan(time)
                c = self.active
                if grid and c and c.state == "WAITING_RETEST" and (
                        c.eligible <= time < c.deadline and time + HOUR <= min(c.deadline, end)):
                    c.instruction = {"hour": time, "rank": rank, "version": version}
                    self.record(c, "WAITING_RETEST", time, "ACTIVATE", rank, details={
                        "hour": [time, time + HOUR], "armed": c.armed, "late_checks": c.late_checks,
                        "x": c.plan["x"], "stop": c.plan["stop"], "tp1": c.plan["tp1"],
                        "deadline": c.deadline,
                    }, dependencies=(metadata_evidence(version, time),), reference=c.plan["x"])
                    c.late_checks = []
            yield from self.events
            self.events.clear()


def replay(market, config, config_sha, hours, through=None):
    with localcontext() as context:
        context.prec = config["cost"]["decimal_precision"]
        context.rounding = ROUND_HALF_EVEN
        for key in sorted(market.history.versions):
            yield from ChainReplay(market, config, config_sha, key, hours).run(through)
