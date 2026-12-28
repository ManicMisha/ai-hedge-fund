"""The broker interface, and its only implementation: a paper broker.

There is no live broker. Nothing in this package can place a real order, and
no exchange or wallet key is read or stored anywhere. A live adapter would be
a separate change the owner asks for explicitly.

The paper broker fills simulated orders from live prices, charging the fee
model and the expected slippage from config/desk.yaml. Before any entry it
checks, itself and at that moment, the Execution agent's checks A to D:

A. the ledger holds the risk engine's own APPROVE or APPROVE_REDUCED for this
   exact ticket, the ticket has not been re-recorded since, and the size placed
   is exactly the approved size;
B. the ledger holds the owner's approval of this exact ticket, recorded after
   the risk decision and through the one approval path the desk accepts;
C. the ticket has not expired, counting from the earlier of its EXPIRES_AT and
   the risk decision plus TICKET_EXPIRY, and no HALT is in force;
D. the live price is fresh and inside the entry zone, the simulated fill
   lands inside the zone, and expected slippage is within MAX_SLIPPAGE_PCT.

Just before filling, it also runs the risk engine again on the account and
the reports as they are at that moment, so an approval cannot outlive what it
was based on: a fuller account, an older signal, a drawdown since. If any check
fails it places nothing and records a HOLD with the reason. It never resizes,
reinterprets or repairs a ticket, and a repeated request for a ticket that
already filled never becomes a second order.

A close needs authority: a recorded RISK_ORDER with RISK_EXIT_MODE set to
PRE_AUTHORISED, or the owner's recorded order through the approval path.

Paper limits: long positions only (a short needs borrowing the paper account
does not model), and a ticket's targets are exited in equal parts, the last
part at the final target. Every fill is simulated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from typing import Protocol

from desk import account as acct_mod
from desk import config as desk_config
from desk import risk
from desk.config import parse_duration
from desk.formats import parse_fee_model
from desk.ledger import Ledger, LedgerConflict, Record
from desk.risk import LivePrice, RiskRequest, RiskResult
from desk.schemas import parse

HUNDRED = Decimal(100)
APPROVAL_VIA = "github-label"  # the only approval path (stage 7): the repository owner's "approved" label


@dataclass
class ExecutionResult:
    ticket_id: str
    status: str  # FILLED | HOLD | MISSED | EXITED | ALREADY_DONE
    checks: dict[str, str]
    reason: str = ""
    units: Decimal | None = None
    price: Decimal | None = None
    fee: Decimal | None = None
    report: str = ""  # the EXECUTION_REPORT text, validated


class Broker(Protocol):
    """What the Execution agent may call. Every implementation is checked against A to D."""

    def place_entry(self, ticket_id: str, live: LivePrice, now: datetime) -> ExecutionResult: ...
    def on_price(self, live: LivePrice, now: datetime) -> list[ExecutionResult]: ...
    def close(self, ticket_id: str, reason: str, live: LivePrice, now: datetime) -> ExecutionResult: ...
    def expire(self, now: datetime) -> list[ExecutionResult]: ...


def _q(x: Decimal) -> str:
    return f"{x.quantize(Decimal('0.0001')).normalize():f}"


def record_risk_result(ledger: Ledger, request: RiskRequest, result: RiskResult, now: datetime, ticket_record: Record, exit_mode: str = "ASK_OWNER") -> None:
    """Store the engine's result, bound to the exact ticket record it checked, and its RISK_DECISION message; on a halt, a HALT."""
    t = request.ticket
    terms = {f: t.raw.get(f) for f in ("INSTRUMENT", "DIRECTION", "ENTRY_ZONE", "STOP", "TARGETS")}
    ledger.append("RISK_RESULT", {
        "ticket_id": result.ticket_id,
        "ticket_hash": ticket_record.hash,
        "instrument": t["INSTRUMENT"],
        "decision": result.decision,
        "approved_units": str(result.approved_units) if result.approved_units is not None else None,
        "max_loss": str(result.max_loss) if result.max_loss is not None else None,
        "checks": {str(n): [c.status, c.figure] for n, c in result.checks.items()},
        "halt": result.halt,
        "terms": terms,
        "flags": result.discipline_flags,
        "notes": result.notes,
    }, now)
    ledger.record_message(result.to_message_text(), now)
    if result.halt:
        ledger.append("HALT", {"reason": "drawdown limit L12 reached (rule 15)", "ticket_id": result.ticket_id}, now)
        held = sorted({p.ticket_id for p in (request.account.open_positions if request.account else ())})
        ledger.record_message("\n".join([
            "MESSAGE_TYPE: RISK_ORDER", "LABEL: PROPOSED ACTION", "PRIORITY: URGENT", "ORDER: CLOSE",
            f"POSITIONS: {', '.join(held) or 'NONE'}", "RULE: 15 (drawdown from peak reached L12)",
            f"CARRIED_OUT_UNDER: {exit_mode}", f"ACCOUNT_STATE: {result.account_line}", f"DATA_AS_OF: {now.isoformat()}",
            "NOTE: Risk-reducing action. Not a guarantee and not financial advice.",
        ]), now)


class PaperBroker:
    def __init__(self, ledger: Ledger, owner: str | None) -> None:
        """`owner` is the repository owner's GitHub login, the only approver. Without it the
        broker still manages open positions and expiries, but places no entry."""
        if owner is not None and not owner.strip():
            raise ValueError("the owner's login cannot be blank")
        self.ledger = ledger
        self.owner = owner

    # --- helpers -----------------------------------------------------------------

    def _config(self, now: datetime) -> desk_config.DeskConfig:
        status = acct_mod.effective_config(self.ledger, now)
        if status.effective is None:
            raise _Hold(f"no configuration in force: {status.problem}")
        names = ("FEE_MODEL", "EXPECTED_SLIPPAGE_PCT", "MAX_SLIPPAGE_PCT", "MAX_SIGNAL_AGE", "TRADING_DAY", "TICKET_EXPIRY")
        try:
            status.effective.require(names)
        except desk_config.MissingConfig as exc:
            raise _Hold(str(exc)) from exc
        return status.effective

    def _view(self, cfg: desk_config.DeskConfig, now: datetime) -> acct_mod.AccountView:
        from desk.formats import parse_trading_day

        return acct_mod.replay(self.ledger.records(), now, parse_trading_day(cfg.states["TRADING_DAY"].value))

    def _report(self, ticket_id: str, status: str, checks: dict[str, str], now: datetime, **f: str) -> str:
        lines = [
            "MESSAGE_TYPE: EXECUTION_REPORT", "LABEL: ANALYSIS", f"TICKET_ID: {ticket_id}", f"STATUS: {status}",
            "CHECKS: " + ", ".join(f"{k} {checks.get(k, 'FAIL')}" for k in "ABCD"),
            f"ORDERS: {f.get('orders', '')}", f"FILLS: {f.get('fills', '')}", f"SLIPPAGE_VS_TICKET: {f.get('slippage', '')}",
            f"STOP_STATUS: {f.get('stop', '')}", f"EXIT_REASON: {f.get('exit_reason', '')}", f"REALISED_RESULT: {f.get('result', '')}",
            f"REASON: {f.get('reason', '')}", f"DATA_AS_OF: {now.isoformat()}",
            "NOTE: Factual report of what was done. Not a recommendation, a guarantee or financial advice.",
        ]
        text = "\n".join(lines)
        parse(text)
        return text

    def _hold(self, ticket_id: str, checks: dict[str, str], reason: str, now: datetime) -> ExecutionResult:
        report = self._report(ticket_id, "HOLD", checks, now, reason=reason)
        self.ledger.record_message(report, now)
        return ExecutionResult(ticket_id, "HOLD", checks, reason=reason, report=report)

    # --- entries -----------------------------------------------------------------

    def place_entry(self, ticket_id: str, live: LivePrice, now: datetime) -> ExecutionResult:
        checks = {k: "FAIL" for k in "ABCD"}
        if self.ledger.find("FILL", ticket_id=ticket_id):
            return ExecutionResult(ticket_id, "ALREADY_DONE", {k: "PASS" for k in "ABCD"}, reason="this ticket already filled; no second order")
        try:
            cfg = self._config(now)
        except _Hold as h:
            return self._hold(ticket_id, checks, h.reason, now)

        ticket_rec = self.ledger.last("TRADE_TICKET", ticket_id=ticket_id)
        if ticket_rec is None:
            return self._hold(ticket_id, checks, "no ticket with this TICKET_ID in the ledger", now)
        ticket = ticket_rec.message()

        # A. the engine's own approval, for this ticket
        result = self.ledger.last("RISK_RESULT", ticket_id=ticket_id)
        if result is None or result.data["decision"] not in ("APPROVE", "APPROVE_REDUCED") or not result.data.get("approved_units"):
            return self._hold(ticket_id, checks, "no risk-engine approval for this ticket", now)
        if result.data.get("ticket_hash") != ticket_rec.hash:
            return self._hold(ticket_id, checks, "the ticket was changed after the risk decision; a changed ticket needs a new risk check", now)
        units = Decimal(result.data["approved_units"])
        checks["A"] = "PASS"

        # B. the owner's approval, recorded after the risk decision, through the one accepted path
        approval = self.ledger.last("APPROVAL", ticket_id=ticket_id)
        decline = self.ledger.last("DECLINE", ticket_id=ticket_id)
        if approval is None or approval.seq < result.seq:
            return self._hold(ticket_id, checks, "no owner approval recorded after the risk decision", now)
        if self.owner is None:
            return self._hold(ticket_id, checks, "the repository owner's login is not known, so no approval can be checked", now)
        if approval.data.get("approver") != self.owner or approval.data.get("via") != APPROVAL_VIA:
            return self._hold(ticket_id, checks, f"approval is not from the repository owner through the {APPROVAL_VIA} path", now)
        if decline is not None and decline.seq > approval.seq:
            return self._hold(ticket_id, checks, "the owner declined this ticket", now)
        checks["B"] = "PASS"

        # C. in force
        view = self._view(cfg, now)
        deadline, why = _deadline(ticket, result, cfg)
        if now >= deadline:
            return self._hold(ticket_id, checks, f"ticket expired at {deadline.isoformat()} ({why})", now)
        if view.halted:
            return self._hold(ticket_id, checks, f"a HALT is in force: {view.halt_reason}", now)
        checks["C"] = "PASS"

        # D. still valid at this moment
        low, high = ticket["ENTRY_ZONE"]
        slip = Decimal(str(cfg.states["EXPECTED_SLIPPAGE_PCT"].value))
        max_slip = Decimal(str(cfg.states["MAX_SLIPPAGE_PCT"].value))
        fee_model = parse_fee_model(cfg.states["FEE_MODEL"].value)
        age = now - live.as_of
        if ticket["DIRECTION"] != "LONG":
            return self._hold(ticket_id, checks, "the paper broker takes long positions only", now)
        if live.instrument != ticket["INSTRUMENT"]:
            return self._hold(ticket_id, checks, f"live price is for {live.instrument}", now)
        if live.as_of > now or age > cfg.states["MAX_SIGNAL_AGE"].value:
            return self._hold(ticket_id, checks, f"live price is stale or future-dated ({live.as_of.isoformat()})", now)
        if not (low <= live.price <= high):
            return self._hold(ticket_id, checks, f"live price {_q(live.price)} is outside the entry zone {_q(low)} to {_q(high)}", now)
        fill = live.price * (1 + slip / HUNDRED)
        if fill > high:
            return self._hold(ticket_id, checks, f"a fill at {_q(fill)} after slippage would land outside the entry zone", now)
        if slip > max_slip:
            return self._hold(ticket_id, checks, f"expected slippage {slip}% is above MAX_SLIPPAGE_PCT {max_slip}%", now)
        try:
            time_stop = parse_duration(ticket["TIME_STOP"])
        except ValueError:
            return self._hold(ticket_id, checks, f'TIME_STOP "{ticket["TIME_STOP"]}" is not a duration, so the exit plan is ambiguous', now)
        fee = fee_model.fee(units * fill)
        if units * fill + fee > view.cash:
            return self._hold(ticket_id, checks, f"cash {_q(view.cash)} does not cover {_q(units * fill + fee)} (no leverage, no resizing)", now)
        _, again, _, _ = _run_engine(self.ledger, ticket_id, live, now)
        if not again.approved:
            checks["A"] = "FAIL"
            why = "; ".join(f"rule {r}" for r in again.veto_reasons)
            return self._hold(ticket_id, checks, f"the risk engine, run again at fill time, vetoes it: {why}", now)
        if again.approved_units < units:
            checks["A"] = "FAIL"
            return self._hold(ticket_id, checks, f"the limits now allow {_q(again.approved_units)} units, less than the approved {_q(units)}; a ticket is never resized", now)
        checks["D"] = "PASS"

        def no_fill_yet(records: list) -> str | None:  # checked under the ledger lock
            return "already filled" if any(r.kind == "FILL" and r.data.get("ticket_id") == ticket_id for r in records) else None

        try:
            self.ledger.append("FILL", {
                "ticket_id": ticket_id, "instrument": ticket["INSTRUMENT"], "direction": "LONG", "units": str(units),
                "price": str(fill), "fee": str(fee), "stop": str(ticket["STOP"]), "targets": [str(x) for x in ticket["TARGETS"]],
                "time_stop_at": (now + time_stop).isoformat(), "live_price": str(live.price), "observed_at": live.as_of.isoformat(), "simulated": True,
            }, now, guard=no_fill_yet)
        except LedgerConflict:
            return ExecutionResult(ticket_id, "ALREADY_DONE", {k: "PASS" for k in "ABCD"}, reason="this ticket already filled; no second order")
        report = self._report(
            ticket_id, "FILLED", checks, now,
            orders=f"paper limit buy {_q(units)} at up to {_q(high)}, ref PAPER-{ticket_id}",
            fills=f"{_q(fill)} average, {_q(units)} units, fees {_q(fee)} (simulated)",
            slippage=f"{_q(slip)}% vs live {_q(live.price)}",
            stop=f"SYNTHETIC at {_q(ticket['STOP'])}",
        )
        self.ledger.record_message(report, now)
        return ExecutionResult(ticket_id, "FILLED", checks, units=units, price=fill, fee=fee, report=report)

    # --- managing positions ---------------------------------------------------------

    def _exit(self, pos: acct_mod.OpenPosition, units: Decimal, price: Decimal, reason: str, now: datetime, cfg, target_hit: bool = False, observed: datetime | None = None) -> ExecutionResult:
        fee = parse_fee_model(cfg.states["FEE_MODEL"].value).fee(units * price)
        self.ledger.append("EXIT", {"ticket_id": pos.ticket_id, "units": str(units), "price": str(price), "fee": str(fee), "reason": reason,
                                    "target_hit": target_hit, "observed_at": (observed or now).isoformat(), "simulated": True}, now)
        share_fee = pos.entry_fee * units / pos.initial_units
        result = (price - pos.entry_price) * units - fee - share_fee
        full = units >= pos.units
        checks = {k: "PASS" for k in "ABCD"}
        report = ""
        if full:  # the design document's EXECUTION_REPORT covers the final exit; partial target exits are in the ledger
            total = pos.realised + result
            report = self._report(
                pos.ticket_id, "EXITED", checks, now,
                orders=f"paper sell {_q(units)} at {_q(price)}", fills=f"{_q(price)} average, {_q(units)} units, fees {_q(fee)} (simulated)",
                slippage="0 (limit at target)" if target_hit else f"{reason.lower()} at observed price less expected slippage",
                stop=f"SYNTHETIC at {_q(pos.stop)}", exit_reason=reason, result=f"{_q(total)}, simulated, costs included",
            )
            self.ledger.record_message(report, now)
        return ExecutionResult(pos.ticket_id, "EXITED" if full else "PARTIAL_EXIT", checks, units=units, price=price, fee=fee, report=report)

    def _exit_config(self, now: datetime) -> desk_config.DeskConfig:
        try:
            return self._config(now)
        except _Hold as h:
            raise BrokerError(f"URGENT: cannot protect open positions: {h.reason}") from h

    def on_price(self, live: LivePrice, now: datetime) -> list[ExecutionResult]:
        """Record a price and carry out each open position's own exit plan: stop, targets, time stop."""
        if live.as_of > now:
            raise ValueError(f"price observed at {live.as_of.isoformat()} is in the future")
        cfg = self._exit_config(now)
        held = [p for p in self._view(cfg, now).positions.values() if p.instrument == live.instrument]
        seen = {p.ticket_id: p.last_price_at for p in held}
        if not held or any(live.as_of > t for t in seen.values()):
            self.ledger.append("PRICE", {"instrument": live.instrument, "price": str(live.price), "observed_at": live.as_of.isoformat()}, now)
        slip = Decimal(str(cfg.states["EXPECTED_SLIPPAGE_PCT"].value))
        out = []
        for pos in list(self._view(cfg, now).positions.values()):
            if pos.instrument != live.instrument:
                continue
            if live.as_of <= seen.get(pos.ticket_id, live.as_of):
                # Not newer than a price already used, so it cannot trigger a stop or a target.
                # The time stop is about time, not price: it still fires, at the last known price.
                if now >= pos.time_stop_at:
                    out.append(self._exit(pos, pos.units, pos.last_price * (1 - slip / HUNDRED), "TIME_STOP", now, cfg, observed=pos.last_price_at))
                continue
            p = live.price
            if p <= pos.stop:
                out.append(self._exit(pos, pos.units, p * (1 - slip / HUNDRED), "STOP", now, cfg, observed=live.as_of))
                continue
            if now >= pos.time_stop_at:
                out.append(self._exit(pos, pos.units, p * (1 - slip / HUNDRED), "TIME_STOP", now, cfg, observed=live.as_of))
                continue
            # targets: equal parts, the last part takes whatever is left
            n = len(pos.targets)
            hit = pos.targets_hit
            remaining = pos.units
            while hit < n and p >= pos.targets[hit] and remaining > 0:
                part = remaining if hit == n - 1 else (pos.initial_units / n).quantize(Decimal("0.00000001"), rounding=ROUND_DOWN)
                part = min(part, remaining)
                out.append(self._exit(pos, part, pos.targets[hit], "TARGET", now, cfg, target_hit=True, observed=live.as_of))
                remaining -= part
                hit += 1
                pos = self._view(cfg, now).positions.get(pos.ticket_id) or pos
        return out

    def close(self, ticket_id: str, reason: str, live: LivePrice, now: datetime) -> ExecutionResult:
        """Close a position at once: a risk order or the owner's instruction. Only ever reduces risk."""
        if reason not in ("RISK_ORDER", "OWNER_INSTRUCTION"):
            raise ValueError("a close is a RISK_ORDER or an OWNER_INSTRUCTION")
        cfg = self._exit_config(now)
        pos = self._view(cfg, now).positions.get(ticket_id)
        if pos is None:
            raise ValueError(f"no open position for {ticket_id}")
        if live.instrument != pos.instrument:
            raise ValueError(f"live price is for {live.instrument}, position is {pos.instrument}")
        self._close_authorised(ticket_id, reason, cfg)
        slip = Decimal(str(cfg.states["EXPECTED_SLIPPAGE_PCT"].value))
        return self._exit(pos, pos.units, live.price * (1 - slip / HUNDRED), reason, now, cfg, observed=live.as_of)

    def _owner_order(self, ticket_id: str, after_seq: int = 0):
        if self.owner is None:
            raise Refused("the repository owner's login is not known, so no owner order can be checked")
        for rec in reversed(self.ledger.find("OWNER_ORDER", ticket_id=ticket_id)):
            if rec.seq > after_seq and rec.data.get("approver") == self.owner and rec.data.get("via") == APPROVAL_VIA and rec.data.get("action") in ("CLOSE", "REDUCE"):
                return rec
        return None

    def _close_authorised(self, ticket_id: str, reason: str, cfg) -> None:
        if reason == "OWNER_INSTRUCTION":
            if self._owner_order(ticket_id) is None:
                raise Refused(f"no order from the repository owner to close {ticket_id} (through the {APPROVAL_VIA} path)")
            return
        orders = []
        for rec in self.ledger.find("RISK_ORDER"):
            m = rec.message()
            listed = {x.strip() for x in m["POSITIONS"].replace(";", ",").split(",")}
            if m["ORDER"] in ("REDUCE", "CLOSE") and (ticket_id in listed or "ALL" in listed):
                orders.append(rec)
        if not orders:
            raise Refused(f"no RISK_ORDER in the ledger covers {ticket_id}")
        mode = cfg.states["RISK_EXIT_MODE"].value if cfg.states["RISK_EXIT_MODE"].status == "filled" else "ASK_OWNER"
        if mode == "PRE_AUTHORISED":
            return
        if self._owner_order(ticket_id, after_seq=orders[-1].seq) is None:
            raise Refused(f"RISK_EXIT_MODE is ASK_OWNER: the risk order for {ticket_id} waits for the owner's approval; the position's own stop stays in force")

    def expire(self, now: datetime) -> list[ExecutionResult]:
        """Mark approved tickets that passed their expiry unfilled as MISSED. A miss is left alone."""
        out = []
        filled = {r.data["ticket_id"] for r in self.ledger.find("FILL")}
        missed = {r.data.get("ticket_id") for r in self.ledger.find("EVENT") if r.data["event"] in ("MISSED", "EXPIRED")}
        latest = {}
        for r in self.ledger.find("RISK_RESULT"):
            latest[r.data["ticket_id"]] = r
        for tid, rec in latest.items():
            if rec.data["decision"] == "VETO" or tid in filled or tid in missed:
                continue
            t = self.ledger.last("TRADE_TICKET", ticket_id=tid)
            if t is None:
                continue
            try:
                cfg = self._config(now)
            except _Hold:
                cfg = None
            if now < _deadline(t.message(), rec, cfg)[0]:
                continue
            appr = self.ledger.last("APPROVAL", ticket_id=tid)
            approved = appr is not None and appr.seq > rec.seq
            if not approved:  # risk-approved but the owner never approved it: expired, not missed
                self.ledger.append("EVENT", {"event": "EXPIRED", "ticket_id": tid, "instrument": rec.data["instrument"]}, now)
                missed.add(tid)
                out.append(ExecutionResult(tid, "EXPIRED", {}, reason="expired without the owner's approval"))
                continue
            self.ledger.append("EVENT", {"event": "MISSED", "ticket_id": tid, "instrument": rec.data["instrument"]}, now)
            report = self._report(tid, "MISSED", {"A": "PASS", "B": "PASS", "C": "FAIL", "D": "FAIL"}, now, reason="ticket expired before it could be filled")
            self.ledger.record_message(report, now)
            missed.add(tid)
            out.append(ExecutionResult(tid, "MISSED", {}, reason="expired unfilled", report=report))
        return out


def _deadline(ticket, risk_record, cfg) -> tuple[datetime, str]:
    """The earlier of the ticket's own EXPIRES_AT and the risk decision plus TICKET_EXPIRY.

    The Desk Lead writes EXPIRES_AT, so it alone cannot be trusted to respect
    TICKET_EXPIRY; counting from the risk decision is the stricter reading.
    """
    deadline, why = ticket["EXPIRES_AT"], "the ticket's EXPIRES_AT"
    if cfg is not None and cfg.states["TICKET_EXPIRY"].status == "filled":
        capped = risk_record.at + cfg.states["TICKET_EXPIRY"].value
        if capped < deadline:
            deadline, why = capped, "risk decision plus TICKET_EXPIRY"
    return deadline, why


class Refused(ValueError):
    """An action the desk's rules do not authorise. The message says which rule."""


class BrokerError(Exception):
    """The broker cannot do what it must, such as protect an open position. Escalate URGENT."""


class _Hold(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def evaluate_ticket(ledger: Ledger, ticket_id: str, live: LivePrice, now: datetime, related_ticket_ids: tuple[str, ...] | None = None) -> RiskResult:
    """Run the risk engine on a ticket already in the ledger, with the configuration in force, and record the result.

    The engine reads limits only from configuration that has passed its cooldown,
    and the account state only from the ledger. Nothing else feeds it.
    """
    request, result, t_rec, status = _run_engine(ledger, ticket_id, live, now, related_ticket_ids)
    mode = "ASK_OWNER"
    if status.effective is not None and status.effective.states["RISK_EXIT_MODE"].status == "filled":
        mode = status.effective.states["RISK_EXIT_MODE"].value
    record_risk_result(ledger, request, result, now, t_rec, mode)
    return result


def _run_engine(ledger: Ledger, ticket_id: str, live: LivePrice, now: datetime, related_ticket_ids: tuple[str, ...] | None = None):
    """The engine's decision on a ticket from the ledger and the settings in force, without recording it."""
    t_rec = ledger.last("TRADE_TICKET", ticket_id=ticket_id)
    if t_rec is None:
        raise ValueError(f"no ticket {ticket_id} in the ledger")
    ticket = t_rec.message()
    s_rec = ledger.last("SIGNAL_REPORT", candidate_id=ticket["CANDIDATE_ID"])
    a_rec = ledger.last("SETUP_ASSESSMENT", candidate_id=ticket["CANDIDATE_ID"])
    status = acct_mod.effective_config(ledger, now)
    state = None
    if status.effective is not None and status.effective.states["TRADING_DAY"].status == "filled":
        from desk.formats import parse_trading_day

        view = acct_mod.replay(ledger.records(), now, parse_trading_day(status.effective.states["TRADING_DAY"].value))
        state = view.to_risk_state(now) if view.opened else None
    request = RiskRequest(
        ticket=ticket,
        signal=s_rec.message() if s_rec else None,
        assessment=a_rec.message() if a_rec else None,
        account=state,
        live=live,
        now=now,
        related_ticket_ids=related_ticket_ids,
    )
    if status.effective is None:
        result = risk.evaluate(request, None, [status.problem])
    else:
        result = risk.evaluate_with_config(request, status.effective)
    return request, result, t_rec, status
