"""The paper account, rebuilt from the ledger every time it is read.

- It starts empty. Opening it records the first $100 deposit; after that $100
  arrives every Monday at 00:00 UTC (deposit day and time chosen in stage 4).
- Deposits never count as results: each one raises the peak and the day's
  starting equity by the same amount, so a deposit neither hides a losing
  streak nor sets off a halt (owner, stage 4).
- Limits come from the configuration the ledger has seen, and a changed value
  takes effect only after LIMIT_CHANGE_COOLDOWN, as the Risk Officer's prompt
  says. New values include the first ones. The cooldown that applies is the
  one already in force, so shortening it does not take effect early either.

Every figure here is simulated. Nothing is a guarantee or financial advice.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from desk import config as desk_config
from desk.formats import TradingDay
from desk.ledger import Ledger, LedgerError, Record
from desk.risk import AccountState, InstrumentEvent, Position

DEPOSIT_AMOUNT = Decimal(100)  # from the owner's brief: a $100 deposit each week
DEPOSIT_WEEKDAY = 0  # Monday
D0 = Decimal(0)


def _d(x: Any) -> Decimal:
    return Decimal(str(x))


# --- deposits ------------------------------------------------------------------

def _mondays_after(start: datetime, end: datetime) -> list[datetime]:
    """Every Monday 00:00 UTC strictly after `start` and at or before `end`."""
    s = start.astimezone(timezone.utc)
    day = s.replace(hour=0, minute=0, second=0, microsecond=0)
    day += timedelta(days=(DEPOSIT_WEEKDAY - day.weekday()) % 7)
    if day <= s:
        day += timedelta(days=7)
    out = []
    while day <= end:
        out.append(day)
        day += timedelta(days=7)
    return out


def open_account(ledger: Ledger, now: datetime) -> Record:
    """Open the paper account (once) with its first deposit."""
    if ledger.find("OPEN"):
        raise ValueError("the paper account is already open")
    rec = ledger.append("OPEN", {"note": "Paper account opened. Simulated money only."}, now)
    ledger.append("DEPOSIT", {"amount": str(DEPOSIT_AMOUNT), "for": now.date().isoformat(), "note": "first weekly deposit (simulated)"}, now)
    return rec


def apply_due_deposits(ledger: Ledger, now: datetime) -> list[Record]:
    """Record every weekly deposit that has come due. Safe to call any number of times."""
    opened = ledger.last("OPEN")
    if opened is None:
        return []
    done = {r.data["for"] for r in ledger.find("DEPOSIT")}
    out = []
    for monday in _mondays_after(opened.at, now):
        key = monday.date().isoformat()
        if key not in done:
            out.append(ledger.append("DEPOSIT", {"amount": str(DEPOSIT_AMOUNT), "for": key, "note": "weekly deposit (simulated)"}, max(monday, ledger.records()[-1].at)))
    return out


def next_deposit(ledger: Ledger, now: datetime) -> datetime | None:
    if ledger.last("OPEN") is None:
        return None
    return _mondays_after(now, now + timedelta(days=8))[0]


# --- configuration and the limit-change cooldown -----------------------------------

def _config_hash(values: dict) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def observe_config(ledger: Ledger, cfg: desk_config.DeskConfig, now: datetime) -> Record | None:
    """Record the configuration file's values if they changed since the last snapshot."""
    values = cfg.raw_values()
    h = _config_hash(values)
    last = ledger.last("CONFIG")
    if last is not None and last.data["hash"] == h:
        return None
    return ledger.append("CONFIG", {"hash": h, "values": values}, now)


@dataclass
class ConfigStatus:
    effective: desk_config.DeskConfig | None  # None: no snapshot has passed its cooldown yet
    effective_since: datetime | None
    pending_since: datetime | None  # a newer snapshot waiting for its cooldown
    pending_from: datetime | None  # when it takes effect, if known
    problem: str = ""
    effective_hash: str = ""  # fingerprint of the snapshot in force


def effective_config(ledger: Ledger, now: datetime) -> ConfigStatus:
    """The settings in force at `now`.

    Each saved snapshot takes effect after the LIMIT_CHANGE_COOLDOWN that was in
    force when it was saved (its own, if nothing was in force yet), and never
    before an earlier snapshot takes effect: a snapshot is a full copy, so it also
    carries every earlier change. A snapshot saved while no cooldown is known never
    takes effect on its own.
    """
    snaps = ledger.find("CONFIG")
    loaded = [desk_config.load_data(r.data["values"]) for r in snaps]
    starts: list[datetime | None] = []
    for i, rec in enumerate(snaps):
        in_force = None
        for j in range(i - 1, -1, -1):
            if starts[j] is not None and starts[j] <= rec.at:
                in_force = loaded[j]
                break
        wait = (in_force or loaded[i]).states["LIMIT_CHANGE_COOLDOWN"]
        if wait.status != "filled":
            starts.append(None)
            continue
        earlier = [t for t in starts if t is not None]
        starts.append(max([rec.at + wait.value] + earlier))
    eff_i = next((i for i in range(len(snaps) - 1, -1, -1) if starts[i] is not None and starts[i] <= now), None)
    pend_i = len(snaps) - 1 if snaps and (eff_i is None or eff_i < len(snaps) - 1) else None
    return ConfigStatus(
        effective=loaded[eff_i] if eff_i is not None else None,
        effective_since=starts[eff_i] if eff_i is not None else None,
        pending_since=snaps[pend_i].at if pend_i is not None else None,
        pending_from=starts[pend_i] if pend_i is not None else None,
        problem="" if eff_i is not None else "no configuration has passed the limit-change cooldown yet",
        effective_hash=snaps[eff_i].data["hash"] if eff_i is not None else "",
    )


# --- replay ---------------------------------------------------------------------

@dataclass
class OpenPosition:
    ticket_id: str
    instrument: str
    direction: str
    units: Decimal
    initial_units: Decimal
    entry_price: Decimal
    entry_fee: Decimal
    stop: Decimal
    targets: list[Decimal]
    targets_hit: int
    time_stop_at: datetime
    opened_at: datetime
    last_price: Decimal
    last_price_at: datetime
    realised: Decimal = D0  # from partial exits so far

    def as_risk_position(self) -> Position:
        return Position(self.ticket_id, self.instrument, self.direction, self.units, self.entry_price, self.stop, self.last_price)

    @property
    def value(self) -> Decimal:
        return self.units * self.last_price

    @property
    def unrealised(self) -> Decimal:
        sign = 1 if self.direction == "LONG" else -1
        return sign * (self.last_price - self.entry_price) * self.units


@dataclass
class ClosedTrade:
    ticket_id: str
    instrument: str
    opened_at: datetime
    closed_at: datetime
    realised: Decimal  # after every fee
    fees: Decimal
    exit_reason: str


@dataclass
class AccountView:
    opened: bool
    cash: Decimal = D0
    deposits: Decimal = D0
    fees: Decimal = D0
    positions: dict[str, OpenPosition] = field(default_factory=dict)
    closed: list[ClosedTrade] = field(default_factory=list)
    peak: Decimal = D0  # deposit-adjusted
    halted: bool = False
    halt_reason: str = ""
    events: list[InstrumentEvent] = field(default_factory=list)
    entry_times: list[datetime] = field(default_factory=list)
    vetoed_tickets: list[dict] = field(default_factory=list)
    # the current trading day (needs TRADING_DAY)
    day_start: datetime | None = None
    day_start_equity: Decimal | None = None
    day_realised: Decimal = D0
    entries_today: int = 0
    as_of: datetime | None = None

    @property
    def equity(self) -> Decimal:
        return self.cash + sum((p.value for p in self.positions.values()), D0)

    @property
    def exposure(self) -> Decimal:
        return sum((p.value for p in self.positions.values()), D0)

    def to_risk_state(self, now: datetime) -> AccountState:
        if not self.opened:
            raise ValueError("the paper account is not open")
        if self.day_start_equity is None:
            raise ValueError("TRADING_DAY is not set, so the day's figures cannot be worked out")
        marks = [p.last_price_at for p in self.positions.values()]
        return AccountState(
            equity=self.equity,
            peak_equity=max(self.peak, self.equity),
            day_start_equity=self.day_start_equity,
            day_realised=self.day_realised,
            open_positions=tuple(p.as_risk_position() for p in self.positions.values()),
            entries_today=self.entries_today,
            events=tuple(self.events),
            halted=self.halted,
            as_of=min(marks) if marks else now,  # an open position priced long ago makes the state stale
            vetoed_tickets=tuple(self.vetoed_tickets),
        )


def _observed(d: dict, fallback: datetime) -> datetime:
    """When the price behind a record was observed (fills and exits keep it); else the record time."""
    return datetime.fromisoformat(d["observed_at"]) if d.get("observed_at") else fallback


def replay(records: list[Record], now: datetime, trading_day: TradingDay | None = None) -> AccountView:
    v = AccountView(opened=any(r.kind == "OPEN" for r in records))
    current_day: datetime | None = None
    day_start_equity: Decimal | None = None
    day_realised = D0
    entries_today = 0

    def roll(at: datetime) -> None:
        nonlocal current_day, day_start_equity, day_realised, entries_today
        if trading_day is None:
            return
        day = trading_day.start_of_day(at)
        if current_day is None or day > current_day:
            current_day, day_start_equity, day_realised, entries_today = day, v.equity, D0, 0

    def mark() -> None:
        v.peak = max(v.peak, v.equity)

    for r in records:
        roll(r.at)
        d = r.data
        if r.kind == "DEPOSIT":
            amt = _d(d["amount"])
            v.cash += amt
            v.deposits += amt
            v.peak += amt
            if day_start_equity is not None:
                day_start_equity += amt
            mark()
        elif r.kind == "FILL":
            units, price, fee = _d(d["units"]), _d(d["price"]), _d(d["fee"])
            v.cash -= units * price + fee
            v.fees += fee
            v.positions[d["ticket_id"]] = OpenPosition(
                ticket_id=d["ticket_id"], instrument=d["instrument"], direction=d["direction"], units=units, initial_units=units,
                entry_price=price, entry_fee=fee, stop=_d(d["stop"]), targets=[_d(x) for x in d["targets"]], targets_hit=0,
                time_stop_at=datetime.fromisoformat(d["time_stop_at"]), opened_at=r.at, last_price=price, last_price_at=_observed(d, r.at),
            )
            v.entry_times.append(r.at)
            entries_today += 1
            mark()
        elif r.kind == "PRICE":
            price = _d(d["price"])
            observed = datetime.fromisoformat(d["observed_at"]) if d.get("observed_at") else r.at
            for p in v.positions.values():
                if p.instrument == d["instrument"] and observed >= p.last_price_at:
                    p.last_price, p.last_price_at = price, observed
            mark()
        elif r.kind == "EXIT":
            p = v.positions.get(d["ticket_id"])
            if p is None:
                raise LedgerError(f"record {r.seq} exits {d['ticket_id']}, which has no open position")
            units, price, fee = _d(d["units"]), _d(d["price"]), _d(d["fee"])
            share_of_entry_fee = p.entry_fee * units / p.initial_units
            sign = 1 if p.direction == "LONG" else -1
            result = sign * (price - p.entry_price) * units - fee - share_of_entry_fee
            v.cash += units * price - fee
            v.fees += fee
            p.units -= units
            p.realised += result
            p.last_price, p.last_price_at = price, max(p.last_price_at, _observed(d, r.at))
            if d.get("target_hit"):
                p.targets_hit += 1
            if d.get("new_stop"):
                p.stop = _d(d["new_stop"])
            day_realised += result
            if p.units <= 0:
                del v.positions[p.ticket_id]
                fees = p.entry_fee + sum((_d(x.data["fee"]) for x in records if x.kind == "EXIT" and x.data["ticket_id"] == p.ticket_id and x.seq <= r.seq), D0)
                v.closed.append(ClosedTrade(p.ticket_id, p.instrument, p.opened_at, r.at, p.realised, fees, d["reason"]))
                v.events.append(InstrumentEvent(p.instrument, "EXITED", r.at, losing=p.realised < 0))
            mark()
        elif r.kind == "EVENT":
            v.events.append(InstrumentEvent(d["instrument"], d["event"], r.at))
        elif r.kind == "DECLINE":
            if d.get("instrument"):
                v.events.append(InstrumentEvent(d["instrument"], "DECLINED", r.at))
        elif r.kind == "RISK_RESULT":
            if d["decision"] == "VETO":
                v.events.append(InstrumentEvent(d["instrument"], "VETOED", r.at))
                v.vetoed_tickets.append(d["terms"])
            if d.get("halt"):
                v.halted, v.halt_reason = True, "drawdown limit L12 reached"
        elif r.kind == "HALT":
            v.halted, v.halt_reason = True, d.get("reason", "")
        elif r.kind == "RESUME":
            v.halted, v.halt_reason = False, ""

    roll(now)
    v.day_start, v.day_start_equity, v.day_realised, v.entries_today = current_day, day_start_equity, day_realised, entries_today
    v.as_of = now
    return v
