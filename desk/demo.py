"""A demo trade simulation: one full pass through the desk's gates, on paper.

    python -m desk demo

Everything here is a DEMO:
- It runs on its own ledger (desk-data/demo/, wiped at each run). Your
  settings in config/desk.yaml and your paper account are never read or touched.
- The limits are DEMO values taken from the desk's own tests, shown at the top
  of the output. They are not suggestions for your settings.
- The price at entry is a live price from the data adapter (desk/live.py) when reachable, and
  recorded test data otherwise. Every price after entry is a SIMULATED path,
  not market data.
- The agents' messages (signal, assessment, ticket) are scripted to show the
  flow; in a real cycle the agents write them. Every check, size, fill and
  exit below is made by the desk's real code: the same record checks, risk
  engine and paper broker the agents use.
- The owner's approval is SIMULATED with a demo approval record. Real
  approvals come only from the repository owner's GitHub label.

Paper trading only. Every figure is simulated. Not a guarantee and not financial advice.
"""

from __future__ import annotations

import shutil
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal

from desk import account, config, ops
from desk.ledger import Ledger, data_dir
from desk.risk import LivePrice
from desk.schemas import parse
from desk.sources import FixtureSource, SourceError

DEMO_OWNER = "demo-owner"
# DEMO limits, the same test values the desk's unit tests use. Not suggestions.
DEMO_SETTINGS = {
    "ASSET_CLASS": "crypto (demo)", "VENUE": "demo venue", "INSTRUMENT_UNIVERSE": "demo instruments",
    "TIMEFRAME": "hours to days (demo)", "ALLOWED_DIRECTIONS": "LONG_ONLY", "TRADING_DAY": "00:00 UTC",
    "SOCIAL_SOURCES": "demo", "TRACKED_TRADER_SOURCES": "NONE", "MAX_SIGNAL_AGE": "15 minutes",
    "MIN_LIQUIDITY": "100000 USD 24h volume", "MIN_REWARD_RISK": 1.2, "FEE_MODEL": "0.1% per side, minimum 0",
    "ACCOUNT_EQUITY": "paper ledger", "MAX_POSITION_PCT": 10, "MAX_RISK_PER_TRADE_PCT": 1, "MAX_TOTAL_EXPOSURE_PCT": 30,
    "MAX_OPEN_POSITIONS": 3, "MAX_LEVERAGE": 1, "MAX_CHASE_PCT": 2.5, "MAX_COST_PCT": 1, "MAX_DAILY_LOSS_PCT": 3,
    "MAX_DRAWDOWN_PCT": 10, "MAX_TRADES_PER_DAY": 2, "COOLDOWN_AFTER_LOSS": "2 hours", "REENTRY_COOLDOWN": "1 day",
    "LIMIT_CHANGE_COOLDOWN": "24 hours", "APPROVAL_MODE": "MANUAL", "RISK_EXIT_MODE": "ASK_OWNER",
    "TICKET_EXPIRY": "30 minutes", "MAX_SLIPPAGE_PCT": 0.5, "OWNER_CHANNEL": "demo", "SUMMARY_CADENCE": "demo",
    "EXPECTED_SLIPPAGE_PCT": 0.1,
}


def _iso(t: datetime) -> str:
    return t.isoformat().replace("+00:00", "Z")


def _r(x: Decimal, step: Decimal) -> Decimal:
    return (x / step).to_integral_value(rounding=ROUND_DOWN) * step


class _SteadySource:
    """Serves one price as if just observed: the entry price, then each simulated step."""

    def __init__(self, base: LivePrice, name: str) -> None:
        self.base, self.name = base, name

    def at(self, now: datetime, price: Decimal | None = None) -> LivePrice:
        return replace(self.base, as_of=now, price=price if price is not None else self.base.price)


def _entry_price(now: datetime, offline: bool = False) -> tuple[LivePrice, str]:
    if offline:
        return FixtureSource(now=now).snapshot("TESTCOIN").price, "recorded TEST data for TESTCOIN (offline run)"
    try:
        from desk import live

        snap = live.LiveSource(live.LiveFetcher(), now).snapshot("SOL-USD")
        return snap.price, "LIVE market data for SOL-USD via desk/live.py"
    except (SourceError, Exception):  # offline or blocked: fall back to recorded test data
        snap = FixtureSource(now=now).snapshot("TESTCOIN")
        return snap.price, "recorded TEST data for TESTCOIN (live market data was unreachable)"


def run(say=print, offline: bool = False) -> int:
    home = data_dir() / "demo"
    shutil.rmtree(home, ignore_errors=True)
    led = Ledger(home / "ledger.jsonl")
    now = datetime.now(timezone.utc).replace(microsecond=0)

    say("=" * 78)
    say("DEMO TRADE SIMULATION  (paper only; every figure simulated; not financial advice)")
    say("=" * 78)
    say("Demo limits (test values, not your settings): L1 position 10%, L2 risk 1%, L6 chase 2.5%,")
    say("L7 signal age 15 min, L8 reward-to-risk 1.2, L9 cost 1%, L11 day loss 3%, L12 drawdown 10%,")
    say("fees 0.1% per side, expected slippage 0.1%, ticket expiry 30 min, long only.\n")

    # The account and settings exist from earlier, so the settings are past their cooldown.
    account.observe_config(led, config.load_data(DEMO_SETTINGS), now - timedelta(days=30))
    account.open_account(led, now - timedelta(days=21))
    account.apply_due_deposits(led, now - timedelta(minutes=20))
    view = account.replay(led.records(), now)
    say(f"1. Paper account: ${view.cash:.2f} simulated cash from {len(led.find('DEPOSIT'))} weekly $100 deposits.")

    live_price, origin = _entry_price(now, offline)
    inst, p = live_price.instrument, live_price.price
    say(f"2. Market data: {inst} at {p} ({origin}), 24h traded value ${live_price.liquidity:,.0f}.")

    step = Decimal("0.0001") if p < 10 else Decimal("0.01")
    ref = _r(p * Decimal("0.995"), step)
    low, high = ref, _r(p * Decimal("1.005"), step) + step
    stop = _r(ref * Decimal("0.96"), step)
    t1, t2 = _r(p * Decimal("1.08"), step), _r(p * Decimal("1.12"), step)
    src = _SteadySource(live_price, origin)

    def desk_at(t: datetime, price: Decimal | None = None) -> ops.Desk:
        lp = src.at(t, price)

        class One:
            name = origin

            def snapshot(self, i):
                return type("S", (), {"price": lp})()

            def instruments(self):
                return [inst]

        return ops.Desk(led, t, One(), DEMO_OWNER)

    d = desk_at(now)
    signal = f"""MESSAGE_TYPE: SIGNAL_REPORT
LABEL: ANALYSIS
PRIORITY: NORMAL
CANDIDATE_ID: DEMO-C1
INSTRUMENT: {inst}
SIGNAL_TYPES: ATTENTION_SPIKE, BREAKOUT
WHAT_HAPPENED: DEMO: attention rising from a low base in two sources while price holds above {ref}.
ATTENTION: DEMO news posts per hour, baseline 4, now 15, 2 sources
PRICE_ACTION: DEMO: holding above {ref}, {p} when observed
CROWD_STAGE: BUILDING
STAGE_EVIDENCE: DEMO: two sources, volume expanding
AUTHENTICITY: ORGANIC
AUTHENTICITY_EVIDENCE: DEMO: varied sources
CATALYST: NONE_FOUND
TRACKED_TRADER: NONE
FIRST_SEEN: {_iso(now - timedelta(hours=2))}
DATA_AS_OF: {_iso(now - timedelta(minutes=5))}
CONFIDENCE: MEDIUM, demo
GAPS: NONE
NOTE: Analysis only. Not a recommendation, a guarantee or financial advice."""
    d.record(signal)
    d.triage("DEMO-C1", "FORWARD", "BUILDING, organic, fresh")
    say("3. Signal Scout reports DEMO-C1 (BUILDING, ORGANIC). Desk Lead forwards it; the code checks it is fresh and not a pump.")

    assessment = f"""MESSAGE_TYPE: SETUP_ASSESSMENT
LABEL: ANALYSIS
CANDIDATE_ID: DEMO-C1
INSTRUMENT: {inst}
VERDICT: VALID_SETUP
DIRECTION: LONG
REFERENCE_LEVEL: {ref}, demo breakout level
CURRENT_PRICE: {p}
EXTENSION_PCT: {((p - ref) / ref * 100):.2f}
ENTRY_ZONE: {low} to {high}
STOP: {stop}, demo: back below the base
RISK_PER_UNIT_PCT: {((high - stop) / high * 100):.2f}
TARGETS: {t1}, demo target 1; {t2}, demo target 2
REWARD_RISK_AFTER_COSTS: {((t1 - high) / (high - stop)):.2f}, demo fees
TIME_STOP: 2 days
LIQUIDITY: {live_price.liquidity:.0f} USD 24h volume
EVENT_RISK: NONE
WAIT_CONDITION:
REASON:
DISAGREEMENTS: NONE
DATA_AS_OF: {_iso(now - timedelta(minutes=3))}
VALID_UNTIL: {_iso(now + timedelta(hours=4))}
CONFIDENCE: MEDIUM, demo
GAPS: NONE
NOTE: Analysis only. Not a recommendation, a guarantee or financial advice."""
    d.record(assessment)
    say(f"4. Setup Analyst: VALID_SETUP. Entry zone {low} to {high}, stop {stop}, targets {t1} and {t2}, time stop 2 days.")

    ticket = f"""MESSAGE_TYPE: TRADE_TICKET
LABEL: PROPOSED ACTION
TICKET_ID: DEMO-T1
CANDIDATE_ID: DEMO-C1
STATUS: DRAFT_FOR_RISK
INSTRUMENT: {inst}
DIRECTION: LONG
THESIS: DEMO: attention is building from a low base and price holds the reference level. A stop back below the base defines the risk.
CROWD_STAGE: BUILDING
AUTHENTICITY: ORGANIC
REFERENCE_LEVEL: {ref}, demo breakout level
ENTRY_ZONE: {low} to {high}
STOP: {stop}, demo: back below the base
TARGETS: {t1}, demo target 1; {t2}, demo target 2
TIME_STOP: 2 days
REQUESTED_SIZE: 1000
APPROVED_SIZE:
MAX_LOSS_IF_STOPPED:
ESTIMATED_COSTS: demo fees 0.1% per side, slippage 0.1%
INVALIDATION: a move back below {stop}
RISK_NOTES:
EXPIRES_AT: {_iso(now + timedelta(minutes=25))}
DATA_AS_OF: {_iso(now - timedelta(minutes=1))}
APPROVAL_SCOPE: Approving authorises the entry inside the entry zone before expiry, and the exit plan above. Nothing else.
NOTE: Proposed action for the Owner's decision. Not a guarantee and not financial advice."""
    d.record(ticket)
    say("5. Desk Lead records ticket DEMO-T1, asking for 1000 units. The code checks every level was copied exactly.")

    decision = parse(d.risk_evaluate("DEMO-T1"))
    checks = decision["RULE_CHECKS"]
    say(f"6. Risk engine: {decision['DECISION']} {decision.raw['APPROVED_SIZE']}. Max loss if stopped: {decision.raw['MAX_LOSS_IF_STOPPED']}.")
    say("   Rule checks: " + ", ".join(f"{n} {s}" for n, (s, _) in checks.items()))
    say(f"   Size reason: {checks[1][1]}")

    held = d.broker_place("DEMO-T1")
    say("7. Execution tries to place it before the Owner approves: " + held.split("REASON: ")[-1].split("\n")[0])

    led.append("APPROVAL", {"ticket_id": "DEMO-T1", "approver": DEMO_OWNER, "via": "github-label", "evidence": "DEMO: simulated owner approval, not a real label"}, now)
    say("8. Owner approval: SIMULATED for the demo (a real one is the owner's GitHub label).")

    filled = parse(d.broker_place("DEMO-T1"))
    say(f"9. Paper broker re-checks A to D and the risk engine, then fills: {filled.raw['FILLS']}. Checks: {filled.raw['CHECKS']}.")

    say("\n   SIMULATED price path from here (not market data):")
    path = [(timedelta(hours=3), p * Decimal("1.03"), "drifts up 3%"),
            (timedelta(hours=9), t1 + step, "reaches target 1"),
            (timedelta(hours=20), t2 + step, "reaches target 2")]
    for dt, price, what in path:
        dd = desk_at(now + dt, _r(price, step))
        out = dd.broker_manage()
        v = dd.view()
        result = "; ".join(o.split("REALISED_RESULT: ")[-1].split("\n")[0] if "REALISED_RESULT" in o else o for o in out) or "nothing to do, stop and targets intact"
        say(f"   +{int(dt.total_seconds() // 3600)}h {inst} {_r(price, step)} ({what}): {result}. Equity ${v.equity:.2f}.")

    # A second ticket the rules stop: chasing a price already past the zone.
    later = now + timedelta(hours=21)
    d2 = desk_at(later, _r(t2 * Decimal("1.04"), step))
    say("\n10. Same instrument again, right after the exit: the risk rules decide.")
    d2.record(signal.replace("DEMO-C1", "DEMO-C2").replace(_iso(now - timedelta(minutes=5)), _iso(later - timedelta(minutes=5))))
    try:
        d2.triage("DEMO-C2", "FORWARD", "still running")
        d2.record(assessment.replace("DEMO-C1", "DEMO-C2").replace(_iso(now - timedelta(minutes=3)), _iso(later - timedelta(minutes=3))).replace(_iso(now + timedelta(hours=4)), _iso(later + timedelta(hours=4))))
        d2.record(ticket.replace("DEMO-C1", "DEMO-C2").replace("DEMO-T1", "DEMO-T2").replace(_iso(now + timedelta(minutes=25)), _iso(later + timedelta(minutes=25))).replace(_iso(now - timedelta(minutes=1)), _iso(later - timedelta(minutes=1))))
        r2 = parse(d2.risk_evaluate("DEMO-T2"))
        say(f"    Risk engine: {r2['DECISION']}. " + " | ".join(r2.raw["VETO_REASONS"].split(" | ")[:3]))
    except ops.Refused as exc:
        say(f"    Refused by the code: {exc}")

    # A coordinated pump is never forwarded.
    d3 = desk_at(later)
    d3.record(signal.replace("DEMO-C1", "DEMO-C3").replace("AUTHENTICITY: ORGANIC", "AUTHENTICITY: COORDINATED_PUMP")
              .replace(_iso(now - timedelta(minutes=5)), _iso(later - timedelta(minutes=4))))
    try:
        d3.triage("DEMO-C3", "FORWARD", "looks strong")
    except ops.Refused as exc:
        say(f"11. A COORDINATED_PUMP signal: forward refused by the code: {exc}")

    say("\n12. DESK_SUMMARY from the demo ledger:\n")
    say(desk_at(later).summary())
    v = account.replay(led.records(), later)
    say(f"\nDemo result: {len(v.closed)} closed trade, realised {sum((c.realised for c in v.closed), Decimal(0)):+.2f} after fees "
        f"(SIMULATED on a simulated price path). Demo ledger: {led.path} ({len(led.records())} hash-chained records).")
    return 0
