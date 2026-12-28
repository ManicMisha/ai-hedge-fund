"""Fixes for the full review of stages 1 to 6. Each test failed before its fix.
All money is simulated test money; all prices are test data."""

from datetime import timedelta

import pytest

from desk import account, broker, config, ops, risk
from desk.schemas import MessageError, parse
from desk.sources import FixtureSource, SourceError
from desk.tests.test_paper import NOW, OWNER, approve, cfg, ledger, live, ready, setup_desk, text  # noqa: F401


# --- an approval is re-checked against the account and the reports at fill time -------------

def test_two_approved_tickets_cannot_both_fill_past_the_entries_limit(ledger):
    b = setup_desk(ledger, MAX_TRADES_PER_DAY=1)
    ledger.record_message(text("trade_ticket.msg", TICKET_ID="T-TEST-002"), NOW - timedelta(minutes=14))
    for tid in ("T-TEST-001", "T-TEST-002"):
        assert broker.evaluate_ticket(ledger, tid, live(), NOW).approved
        approve(ledger, tid)
    assert b.place_entry("T-TEST-001", live(), NOW).status == "FILLED"
    second = b.place_entry("T-TEST-002", live(), NOW)
    assert second.status == "HOLD" and "rule 12" in second.reason.lower()


def test_a_ticket_cannot_fill_once_its_signal_is_older_than_L7(ledger):
    b, _ = ready(ledger)
    later = NOW + timedelta(minutes=20)  # the signal is 30 minutes old; L7 is 15 minutes
    res = b.place_entry("T-TEST-001", live(at=later), later)
    assert res.status == "HOLD" and "rule 8" in res.reason.lower()


def test_a_drawdown_after_approval_stops_the_fill(ledger):
    b, _ = ready(ledger)
    # an earlier position stopped out hard after the approval
    ledger.append("FILL", {"ticket_id": "T-OLD", "instrument": "OLDCOIN", "direction": "LONG", "units": "40", "price": "1", "fee": "0",
                           "stop": "0.5", "targets": ["2"], "time_stop_at": (NOW + timedelta(days=1)).isoformat()}, NOW)
    ledger.append("EXIT", {"ticket_id": "T-OLD", "units": "40", "price": "0", "fee": "0", "reason": "STOP"}, NOW)
    res = b.place_entry("T-TEST-001", live(), NOW)
    assert res.status == "HOLD" and "rule 15" in res.reason.lower()


# --- stops are watched from the price's own time, not the record's ------------------------------

def test_a_stop_is_checked_on_a_price_observed_after_the_fill_but_recorded_later(ledger):
    b, _ = ready(ledger)
    b.place_entry("T-TEST-001", live(at=NOW - timedelta(minutes=5)), NOW)
    out = b.on_price(live("1.10", NOW - timedelta(minutes=2)), NOW + timedelta(minutes=1))
    assert [x.status for x in out] == ["EXITED"]


def test_a_time_stop_fires_even_when_no_newer_price_arrives(ledger):
    b, _ = ready(ledger)
    b.place_entry("T-TEST-001", live(), NOW)
    late = NOW + timedelta(days=3, minutes=5)
    out = b.on_price(live("1.22", NOW), late)  # the same old price, long after the time stop
    assert [x.status for x in out] == ["EXITED"]
    assert account.replay(ledger.records(), late).closed[0].exit_reason == "TIME_STOP"


# --- closes need authority -----------------------------------------------------------------------

def test_a_risk_order_close_needs_a_recorded_risk_order(ledger):
    b, _ = ready(ledger, RISK_EXIT_MODE="PRE_AUTHORISED")
    b.place_entry("T-TEST-001", live(), NOW)
    with pytest.raises(broker.Refused, match="no RISK_ORDER"):
        b.close("T-TEST-001", "RISK_ORDER", live(at=NOW + timedelta(minutes=1)), NOW + timedelta(minutes=1))


def test_a_risk_order_closes_at_once_when_pre_authorised(ledger):
    b, _ = ready(ledger, RISK_EXIT_MODE="PRE_AUTHORISED")
    b.place_entry("T-TEST-001", live(), NOW)
    ledger.record_message(text("risk_order.msg", ORDER="CLOSE", POSITIONS="T-TEST-001", CARRIED_OUT_UNDER="PRE_AUTHORISED"), NOW)
    at = NOW + timedelta(minutes=1)
    assert b.close("T-TEST-001", "RISK_ORDER", live(at=at), at).status == "EXITED"


def test_a_risk_order_waits_for_the_owner_under_ask_owner(ledger):
    b, _ = ready(ledger)  # the test limits use ASK_OWNER
    b.place_entry("T-TEST-001", live(), NOW)
    ledger.record_message(text("risk_order.msg", ORDER="CLOSE", POSITIONS="T-TEST-001"), NOW)
    at = NOW + timedelta(minutes=1)
    with pytest.raises(broker.Refused, match="ASK_OWNER"):
        b.close("T-TEST-001", "RISK_ORDER", live(at=at), at)
    ledger.append("OWNER_ORDER", {"ticket_id": "T-TEST-001", "action": "CLOSE", "approver": OWNER, "via": broker.APPROVAL_VIA}, at)
    assert b.close("T-TEST-001", "RISK_ORDER", live(at=at), at).status == "EXITED"


def test_an_owner_instruction_close_needs_the_owner_s_recorded_order(ledger):
    b, _ = ready(ledger)
    b.place_entry("T-TEST-001", live(), NOW)
    at = NOW + timedelta(minutes=1)
    with pytest.raises(broker.Refused, match="owner"):
        b.close("T-TEST-001", "OWNER_INSTRUCTION", live(at=at), at)
    ledger.append("OWNER_ORDER", {"ticket_id": "T-TEST-001", "action": "CLOSE", "approver": "someone-else", "via": broker.APPROVAL_VIA}, at)
    with pytest.raises(broker.Refused, match="owner"):
        b.close("T-TEST-001", "OWNER_INSTRUCTION", live(at=at), at)
    ledger.append("OWNER_ORDER", {"ticket_id": "T-TEST-001", "action": "CLOSE", "approver": OWNER, "via": broker.APPROVAL_VIA}, at)
    assert b.close("T-TEST-001", "OWNER_INSTRUCTION", live(at=at), at).status == "EXITED"


# --- only the latest risk decision counts -----------------------------------------------------------

def test_a_later_veto_replaces_an_earlier_approval(ledger):
    b = setup_desk(ledger)
    assert broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW).approved
    assert broker.evaluate_ticket(ledger, "T-TEST-001", live("1.30"), NOW + timedelta(minutes=1)).decision == "VETO"
    desk = ops.Desk(ledger, NOW + timedelta(minutes=2), FixtureSource(now=NOW), OWNER)
    assert desk.awaiting_owner() == []
    assert b.expire(NOW + timedelta(hours=2)) == []


def test_awaiting_owner_lists_a_ticket_once(ledger):
    setup_desk(ledger)
    broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW)
    broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW + timedelta(minutes=1))
    assert ops.Desk(ledger, NOW + timedelta(minutes=2), FixtureSource(now=NOW), OWNER).awaiting_owner() == ["T-TEST-001"]


# --- targets must make sense ------------------------------------------------------------------------

@pytest.mark.parametrize("targets", ["1.50; 1.00", "1.22, inside the zone", "1.40; 1.35"])
def test_long_targets_must_rise_above_the_entry_zone(targets):
    with pytest.raises(MessageError, match="TARGETS|target"):
        parse(text("setup_assessment.msg", TARGETS=targets))
    with pytest.raises(MessageError, match="TARGETS|target"):
        parse(text("trade_ticket.msg", TARGETS=targets))


def test_the_engine_rejects_out_of_order_targets_too(ledger):
    from desk.tests.test_risk import run
    t, a = parse(text("trade_ticket.msg")), parse(text("setup_assessment.msg"))
    from decimal import Decimal as D
    t.values["TARGETS"] = a.values["TARGETS"] = [D("1.50"), D("1.00")]  # past the schema on purpose
    lim = risk.limits_from_config(cfg())
    r = run(lim, ticket=t, assessment=a)
    assert r.decision == "VETO" and r.checks[13].status == "FAIL" and "target" in r.checks[13].figure


# --- the limit-change cooldown in force when a change is saved decides when it applies ----------------

def test_a_change_saved_under_a_long_cooldown_waits_the_full_cooldown(ledger):
    t0 = NOW - timedelta(days=30)
    account.observe_config(ledger, cfg(LIMIT_CHANGE_COOLDOWN="7 days"), t0)
    t1 = NOW
    account.observe_config(ledger, cfg(LIMIT_CHANGE_COOLDOWN="1 hour"), t1)
    t2 = t1 + timedelta(days=6)
    account.observe_config(ledger, cfg(LIMIT_CHANGE_COOLDOWN="1 hour", MAX_POSITION_PCT=50), t2)
    st = account.effective_config(ledger, t1 + timedelta(days=7, hours=1))
    assert st.effective.states["MAX_POSITION_PCT"].value == 10  # saved under the 7-day cooldown
    assert st.pending_from == t2 + timedelta(days=7)
    assert account.effective_config(ledger, t2 + timedelta(days=7)).effective.states["MAX_POSITION_PCT"].value == 50


# --- a scan outage does not stop position management --------------------------------------------------

class _NoScan(FixtureSource):
    def instruments(self):
        raise SourceError("api.coingecko.com answered HTTP 429 (rate-limited)")


def test_cycle_start_reports_a_scan_outage_as_a_gap(ledger):
    b, _ = ready(ledger)
    b.place_entry("T-TEST-001", live(), NOW)
    desk = ops.Desk(ledger, NOW + timedelta(minutes=1), _NoScan(now=NOW), OWNER)
    st = desk.cycle_start(None)
    assert st["instruments"] == [] and any("429" in n for n in st["gaps"])
    assert st["held"] == ["TESTCOIN"]
