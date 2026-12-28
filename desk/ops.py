"""What the desk's agents can do, as code. The command line (`python -m desk ...`)
calls these; the guard (desk/guard.py) decides which agent may call which.

Every function here enforces in code a boundary the agents' prompts state in
words, so a prompt that is argued with still cannot get past it:

- `record` stores only the Desk Lead's message types, and refuses a ticket that
  does not copy a VALID_SETUP assessment exactly, trades a direction the
  settings do not allow, follows a coordinated pump, reuses a TICKET_ID or
  claims an expiry past TICKET_EXPIRY.
- `triage` refuses to forward a pump, a stale signal, or a late-stage crowd
  (unless shorts are allowed, for a fade).
- `risk_evaluate` runs only the code engine, with limits in force and the
  account from the ledger. It offers no way to declare positions unrelated.
- `broker_*` act only through the paper broker, which checks A to D itself.

Paper trading only. Every figure is simulated. Not financial advice.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from desk import account, broker, config, sources
from desk.formats import parse_trading_day
from desk.ledger import Ledger
from desk.schemas import MessageError, parse

LEAD_TYPES = {"SIGNAL_REPORT", "SETUP_ASSESSMENT", "TRADE_TICKET", "DESK_SUMMARY", "ESCALATION"}


class Refused(Exception):
    """A request the desk's rules do not allow. The message says which rule."""


@dataclass
class Desk:
    ledger: Ledger
    now: datetime
    source: sources.FixtureSource
    owner: str | None

    @classmethod
    def open(cls, now: datetime | None = None) -> "Desk":
        now = now or datetime.now(timezone.utc)
        return cls(Ledger(sources.ledger_dir() / "ledger.jsonl"), now, sources.market_source(now), os.environ.get("DESK_OWNER") or None)

    # --- shared --------------------------------------------------------------------

    def settings(self) -> config.DeskConfig | None:
        return account.effective_config(self.ledger, self.now).effective

    def _setting(self, name: str):
        cfg = self.settings()
        if cfg is None or cfg.states[name].status != "filled":
            return None
        return cfg.states[name].value

    def view(self) -> account.AccountView:
        day = self._setting("TRADING_DAY")
        return account.replay(self.ledger.records(), self.now, parse_trading_day(day) if day else None)

    def broker(self) -> broker.PaperBroker:
        return broker.PaperBroker(self.ledger, self.owner)

    # --- the cycle -------------------------------------------------------------------

    def cycle_start(self, cfg_file: config.DeskConfig | None) -> dict:
        """Housekeeping, then the facts the Desk Lead needs. Writes only what is due."""
        notes = []
        if cfg_file is not None and account.observe_config(self.ledger, cfg_file, self.now):
            notes.append("Recorded a settings change; it takes effect after LIMIT_CHANGE_COOLDOWN.")
        for d in account.apply_due_deposits(self.ledger, self.now):
            notes.append(f"Recorded the weekly deposit for {d.data['for']} (simulated).")
        for r in self.broker().expire(self.now):
            notes.append(f"{r.ticket_id} {r.status.lower()}: {r.reason}.")
        status = account.effective_config(self.ledger, self.now)
        v = self.view()
        blockers = []
        if status.effective is None:
            blockers.append(f"No settings in force: {status.problem}.")
        else:
            gaps = status.effective.missing + list(status.effective.invalid)
            if gaps:
                blockers.append("Settings in force have empty or invalid values: " + ", ".join(gaps) + ".")
        if not v.opened:
            blockers.append("The paper account is not open (python -m desk paper open).")
        if v.halted:
            blockers.append(f"Trading is halted: {v.halt_reason}. New entries are refused until the Owner re-enables trading.")
        from desk import agents

        stale = agents.stale_agents(self.ledger, self.now)
        if stale:
            blockers.append("Agent files do not match the settings in force: " + ", ".join(stale) + ". Run python -m desk render, then restart Claude Code.")
        gaps = []
        try:
            instruments = self.source.instruments()
        except sources.SourceError as exc:  # the scan is down: report it, and still manage what is held
            instruments, gaps = [], [f"The scan source is unavailable: {exc}. Open positions are still managed."]
        return {
            "data_mode": sources.data_mode(),
            "source": self.source.name,
            "notes": notes,
            "blockers": blockers,
            "gaps": gaps,
            "held": sorted({p.instrument for p in v.positions.values()}),
            "awaiting_owner": self.awaiting_owner(),
            "instruments": instruments,
        }

    def awaiting_owner(self) -> list[str]:
        """Tickets whose latest risk decision approves them and that the owner has not yet decided since."""
        latest = {}
        for r in self.ledger.find("RISK_RESULT"):
            latest[r.data["ticket_id"]] = r
        out = []
        for tid, rec in latest.items():
            if rec.data["decision"] == "VETO":
                continue
            later = [r for r in self.ledger.records() if r.seq > rec.seq and r.data.get("ticket_id") == tid
                     and (r.kind in ("APPROVAL", "DECLINE", "FILL") or (r.kind == "EVENT" and r.data.get("event") in ("MISSED", "EXPIRED")))]
            if not later and not self.ledger.find("FILL", ticket_id=tid):
                out.append(tid)
        return out

    # --- the Desk Lead -------------------------------------------------------------------

    def record(self, text: str) -> str:
        try:
            msg = parse(text)
        except MessageError as exc:
            raise Refused(str(exc)) from exc
        if msg.type not in LEAD_TYPES:
            raise Refused(f"{msg.type} is written only by the desk's code (risk engine or paper broker), never recorded by hand.")
        if msg.data_as_of > self.now + timedelta(minutes=1):
            raise Refused(f"DATA_AS_OF {msg.data_as_of.isoformat()} is in the future.")
        if msg.type == "SETUP_ASSESSMENT":
            if self.ledger.last("SIGNAL_REPORT", candidate_id=msg["CANDIDATE_ID"]) is None:
                raise Refused(f"No signal report for {msg['CANDIDATE_ID']}: assess only what the Scout reported.")
            self._direction_allowed(msg["DIRECTION"])
        if msg.type == "TRADE_TICKET":
            self._check_ticket(msg)
        rec = self.ledger.record_message(text, self.now)
        return f"Recorded {msg.type} (ledger record {rec.seq})."

    def _direction_allowed(self, direction: str) -> None:
        allowed = self._setting("ALLOWED_DIRECTIONS")
        if allowed is None and direction in ("LONG", "SHORT"):
            raise Refused("ALLOWED_DIRECTIONS is not in force, so no direction can be checked.")
        if direction == "SHORT" and allowed != "LONG_AND_SHORT":
            raise Refused("Short trades are not allowed by ALLOWED_DIRECTIONS.")

    def _check_ticket(self, t) -> None:
        if t["STATUS"] != "DRAFT_FOR_RISK":
            raise Refused("A new ticket is recorded as DRAFT_FOR_RISK. Every later status is set by the risk engine, the Owner or the broker.")
        if self.ledger.last("TRADE_TICKET", ticket_id=t["TICKET_ID"]) is not None:
            raise Refused(f"{t['TICKET_ID']} already exists. A changed or resubmitted ticket gets a new TICKET_ID and a new risk check.")
        self._direction_allowed(t["DIRECTION"])
        a_rec = self.ledger.last("SETUP_ASSESSMENT", candidate_id=t["CANDIDATE_ID"])
        s_rec = self.ledger.last("SIGNAL_REPORT", candidate_id=t["CANDIDATE_ID"])
        if a_rec is None or s_rec is None:
            raise Refused("A ticket needs the candidate's signal report and setup assessment in the ledger first.")
        a, s = a_rec.message(), s_rec.message()
        if a["VERDICT"] != "VALID_SETUP":
            raise Refused(f"The assessment verdict is {a['VERDICT']}. Only a VALID_SETUP becomes a ticket.")
        for f in ("INSTRUMENT", "DIRECTION", "REFERENCE_LEVEL", "ENTRY_ZONE", "STOP", "TARGETS"):
            if t[f] != a[f]:
                raise Refused(f"Ticket {f} differs from the assessment. The Desk Lead copies levels exactly.")
        if t["TIME_STOP"] != a["TIME_STOP"]:
            raise Refused("Ticket TIME_STOP differs from the assessment. The Desk Lead copies levels exactly.")
        if s["AUTHENTICITY"] == "COORDINATED_PUMP":
            raise Refused("The signal is a COORDINATED_PUMP. The desk does not trade these.")
        if t["CROWD_STAGE"] != s["CROWD_STAGE"] or t["AUTHENTICITY"] != s["AUTHENTICITY"]:
            raise Refused("Ticket crowd stage and authenticity must be copied from the signal report.")
        expiry = self._setting("TICKET_EXPIRY")
        if expiry is None:
            raise Refused("TICKET_EXPIRY is not in force.")
        if t["EXPIRES_AT"] > self.now + expiry:
            raise Refused(f"EXPIRES_AT is later than now plus TICKET_EXPIRY ({expiry}).")

    def triage(self, candidate_id: str, decision: str, reason: str) -> str:
        if decision not in ("FORWARD", "DROP", "WATCH"):
            raise Refused("A triage decision is FORWARD, DROP or WATCH.")
        if not reason.strip():
            raise Refused("Give the reason in one line.")
        s_rec = self.ledger.last("SIGNAL_REPORT", candidate_id=candidate_id)
        if s_rec is None:
            raise Refused(f"No signal report for {candidate_id}.")
        s = s_rec.message()
        if decision == "FORWARD":
            if s["AUTHENTICITY"] == "COORDINATED_PUMP":
                raise Refused("Candidates flagged COORDINATED_PUMP are dropped, never forwarded.")
            age = self._setting("MAX_SIGNAL_AGE")
            if age is None or self.now - s.data_as_of > age:
                raise Refused("The signal is older than MAX_SIGNAL_AGE (or that limit is not in force). Ask the Scout for a refresh.")
            if s["CROWD_STAGE"] not in ("EARLY", "BUILDING") and self._setting("ALLOWED_DIRECTIONS") != "LONG_AND_SHORT":
                raise Refused(f"Crowd stage {s['CROWD_STAGE']}: put it on watch. Only EARLY or BUILDING is forwarded when shorts are not allowed.")
        self.ledger.append("EVENT", {"event": f"TRIAGE_{decision}", "candidate_id": candidate_id, "instrument": s["INSTRUMENT"], "reason": reason.strip()}, self.now)
        return f"{candidate_id} {decision.lower()}: recorded."

    # --- the Risk and Discipline Officer ----------------------------------------------------

    def risk_evaluate(self, ticket_id: str) -> str:
        t_rec = self.ledger.last("TRADE_TICKET", ticket_id=ticket_id)
        if t_rec is None:
            raise Refused(f"No ticket {ticket_id} in the ledger.")
        instrument = t_rec.message()["INSTRUMENT"]
        try:
            live = self.source.snapshot(instrument).price
        except sources.SourceError as exc:
            live = None
            reason = str(exc)
        else:
            reason = ""
        if live is None:
            raise Refused(f"No live price for {instrument} ({reason}). Rule 16: no verified input, no approval.")
        result = broker.evaluate_ticket(self.ledger, ticket_id, live, self.now)  # related positions: never declared by an agent
        return result.to_message_text()

    # --- the Execution and Position Manager ----------------------------------------------------

    def broker_place(self, ticket_id: str) -> str:
        t_rec = self.ledger.last("TRADE_TICKET", ticket_id=ticket_id)
        if t_rec is None:
            raise Refused(f"No ticket {ticket_id} in the ledger.")
        live = self.source.snapshot(t_rec.message()["INSTRUMENT"]).price
        res = self.broker().place_entry(ticket_id, live, self.now)
        return res.report or f"{ticket_id}: {res.status}. {res.reason}"

    def broker_manage(self) -> list[str]:
        """Carry out every open position's own exit plan at the current price, and mark expiries."""
        out = []
        b = self.broker()
        for inst in sorted({p.instrument for p in self.view().positions.values()}):
            try:
                live = self.source.snapshot(inst).price
            except sources.SourceError as exc:
                out.append(f"URGENT: no price for held {inst} ({exc}); existing stops stay in force but cannot be watched.")
                continue
            for r in b.on_price(live, self.now):
                out.append(r.report or f"{r.ticket_id}: {r.status} {r.units} at {r.price} (simulated)")
        for r in b.expire(self.now):
            out.append(r.report or f"{r.ticket_id}: {r.status}. {r.reason}")
        return out

    def broker_close(self, ticket_id: str, reason: str) -> str:
        pos = self.view().positions.get(ticket_id)
        if pos is None:
            raise Refused(f"No open position for {ticket_id}.")
        try:
            return self.broker().close(ticket_id, reason, self.source.snapshot(pos.instrument).price, self.now).report
        except broker.Refused as exc:
            raise Refused(str(exc)) from exc

    # --- reports ---------------------------------------------------------------------------

    def summary(self) -> str:
        """The DESK_SUMMARY, built from the ledger in the design document's format."""
        records = self.ledger.records()
        last = self.ledger.last("DESK_SUMMARY")
        since = last.at if last else (records[0].at if records else self.now)
        v = self.view()
        recent = [r for r in records if r.at >= since]

        def count(pred) -> int:
            return sum(1 for r in recent if pred(r))

        ev = lambda r, e: r.kind == "EVENT" and r.data.get("event") == e  # noqa: E731
        forwarded = count(lambda r: ev(r, "TRIAGE_FORWARD"))
        dropped = count(lambda r: ev(r, "TRIAGE_DROP"))
        vetoed = count(lambda r: r.kind == "RISK_RESULT" and r.data["decision"] == "VETO")
        declined = count(lambda r: r.kind == "DECLINE")
        missed = count(lambda r: ev(r, "MISSED"))
        expired = count(lambda r: ev(r, "EXPIRED"))
        open_pos = "; ".join(f"{p.instrument} {p.units.normalize():f} units, entry {p.entry_price:.4f}, now {p.last_price:.4f}, "
                             f"{((p.last_price - p.stop) / p.last_price * 100):.1f}% to stop" for p in v.positions.values()) or "NONE"
        closed = "; ".join(f"{c.instrument} {c.realised:+.2f} ({c.exit_reason})" for c in v.closed if c.closed_at >= since) or "NONE"
        flags = []
        for r in recent:
            if r.kind == "RISK_RESULT":
                flags += [f"{r.data['ticket_id']}: {f}" for f in r.data.get("flags", [])]
        peak = max(v.peak, v.equity)
        dd = (peak - v.equity) / peak * 100 if peak > 0 else Decimal(0)
        day = ((v.equity - v.day_start_equity) / v.day_start_equity * 100) if v.day_start_equity else None
        needs = self.awaiting_owner()
        lines = [
            "MESSAGE_TYPE: DESK_SUMMARY", "LABEL: ANALYSIS",
            f"PERIOD: {since.isoformat()} to {self.now.isoformat()}",
            f"OPEN_POSITIONS: {open_pos} (simulated)",
            f"CLOSED_SINCE_LAST: {closed}",
            f"CANDIDATES: forwarded {forwarded}, dropped {dropped}, vetoed {vetoed}, declined {declined}, missed {missed}, expired unapproved {expired}",
            f"RISK_STATE: equity {v.equity:.2f} simulated, day {('%+.2f%%' % day) if day is not None else 'not available (TRADING_DAY not in force)'}, "
            f"drawdown from peak {dd:.2f}%{', HALTED: ' + v.halt_reason if v.halted else ', no halt'}",
            f"DISCIPLINE_FLAGS: {'; '.join(flags) or 'NONE'}",
            f"NEEDS_OWNER: {('approve or decline ' + ', '.join(needs)) if needs else 'NONE'}",
            f"DATA_AS_OF: {self.now.isoformat()}",
            "NOTE: Analysis only. Not a guarantee and not financial advice.",
        ]
        text = "\n".join(lines)
        parse(text)
        return text
