"""Ledger, paper account and paper broker. All money here is simulated test money."""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest
import yaml

from desk import account, broker, config
from desk.ledger import Ledger, LedgerError
from desk.risk import LivePrice
from desk.schemas import MessageError
from desk.tests.test_risk import TEST_LIMITS

FIX = Path(__file__).parent / "fixtures" / "messages"
NOW = datetime(2026, 11, 23, 13, 10, tzinfo=timezone.utc)  # a Monday
OPENED = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)  # also a Monday
OWNER = "test-owner"


def text(name, **swaps):
    t = (FIX / name).read_text(encoding="utf-8")
    for field, value in swaps.items():
        lines = t.splitlines()
        i = next(i for i, ln in enumerate(lines) if ln.startswith(field + ":"))
        lines[i] = f"{field}: {value}".rstrip()
        t = "\n".join(lines)
    return t


def cfg(**changes):
    return config.load_data(dict(TEST_LIMITS, **changes))


def live(price="1.22", at=NOW, instrument="TESTCOIN"):
    return LivePrice(instrument=instrument, price=D(price), as_of=at, liquidity=D(2_500_000), lot_size=D("0.01"))


@pytest.fixture()
def ledger(tmp_path):
    return Ledger(tmp_path / "ledger.jsonl")


def setup_desk(ledger, *, config_at=OPENED - timedelta(days=1), **changes):
    if config_at <= OPENED:
        account.observe_config(ledger, cfg(**changes), config_at)
    account.open_account(ledger, OPENED)
    account.apply_due_deposits(ledger, NOW - timedelta(minutes=20))
    if config_at > OPENED:
        account.observe_config(ledger, cfg(**changes), config_at)
    at = NOW - timedelta(minutes=15)
    ledger.record_message(text("signal_report.msg"), at)
    ledger.record_message(text("setup_assessment.msg"), at)
    ledger.record_message(text("trade_ticket.msg"), at)
    return broker.PaperBroker(ledger, OWNER)


def approve(ledger, ticket_id="T-TEST-001", at=NOW, approver=OWNER, via=broker.APPROVAL_VIA):
    ledger.append("APPROVAL", {"ticket_id": ticket_id, "approver": approver, "via": via, "evidence": "test"}, at)


def ready(ledger, **changes):
    b = setup_desk(ledger, **changes)
    r = broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW)
    assert r.approved, r.checks
    approve(ledger)
    return b, r


# --- ledger ---------------------------------------------------------------------------

def test_ledger_chain_verifies_and_survives_reopening(ledger):
    setup_desk(ledger)
    again = Ledger(ledger.path)
    assert [r.hash for r in again.records()] == [r.hash for r in ledger.records()]


@pytest.mark.parametrize("tamper", ["edit", "delete", "swap", "append_raw"])
def test_a_changed_ledger_is_refused(ledger, tamper):
    setup_desk(ledger)
    lines = ledger.path.read_text(encoding="utf-8").splitlines()
    if tamper == "edit":
        lines[2] = lines[2].replace('"100"', '"1000"')
    elif tamper == "delete":
        del lines[1]
    elif tamper == "swap":
        lines[1], lines[2] = lines[2], lines[1]
    else:
        rec = json.loads(lines[-1])
        rec["seq"] += 1
        lines.append(json.dumps(rec))
    ledger.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(LedgerError):
        Ledger(ledger.path).records()


def test_ledger_refuses_malformed_messages_unknown_kinds_and_naive_times(ledger):
    with pytest.raises(MessageError):
        ledger.record_message(text("signal_report.msg", LABEL=""), NOW)
    with pytest.raises(LedgerError):
        ledger.append("SECRET_TRADE", {}, NOW)
    with pytest.raises(LedgerError):
        ledger.append("OPEN", {}, NOW.replace(tzinfo=None))
    with pytest.raises(MessageError):
        ledger.append("TRADE_TICKET", {"text": "MESSAGE_TYPE: TRADE_TICKET"}, NOW)


def test_ledger_refuses_records_out_of_time_order(ledger):
    ledger.append("OPEN", {}, NOW)
    with pytest.raises(LedgerError):
        ledger.append("DEPOSIT", {"amount": "100", "for": "x"}, NOW - timedelta(seconds=1))


# --- the paper account ---------------------------------------------------------------------

def test_account_starts_empty(ledger):
    v = account.replay(ledger.records(), NOW)
    assert not v.opened and v.equity == 0


def test_weekly_deposits_every_monday_and_only_once(ledger):
    account.open_account(ledger, OPENED)
    account.apply_due_deposits(ledger, NOW)
    account.apply_due_deposits(ledger, NOW)
    deps = ledger.find("DEPOSIT")
    assert [r.data["for"] for r in deps] == ["2026-11-02", "2026-11-09", "2026-11-16", "2026-11-23"]
    assert account.replay(ledger.records(), NOW).cash == D(400)
    assert account.next_deposit(ledger, NOW) == datetime(2026, 11, 30, tzinfo=timezone.utc)


def test_account_opens_once(ledger):
    account.open_account(ledger, OPENED)
    with pytest.raises(ValueError):
        account.open_account(ledger, NOW)


def test_a_deposit_does_not_hide_a_drawdown(ledger):
    b, _ = ready(ledger)
    b.place_entry("T-TEST-001", live(), NOW)
    b.on_price(live("1.10", NOW + timedelta(minutes=1)), NOW + timedelta(minutes=1))  # stopped out: a loss
    after_loss = account.replay(ledger.records(), NOW + timedelta(minutes=2))
    dd_before = after_loss.peak - after_loss.equity
    assert dd_before > 0
    ledger.append("DEPOSIT", {"amount": "100", "for": "test"}, NOW + timedelta(minutes=3))
    after_deposit = account.replay(ledger.records(), NOW + timedelta(minutes=4))
    assert after_deposit.peak - after_deposit.equity == dd_before


def test_day_result_excludes_deposits(ledger):
    account.open_account(ledger, OPENED)
    td = config.load_data(TEST_LIMITS)
    from desk.formats import parse_trading_day
    v = account.replay(ledger.records(), OPENED + timedelta(hours=1), parse_trading_day(td.states["TRADING_DAY"].value))
    assert v.day_start_equity == v.equity == D(100)  # opened today: the deposit is not a gain


# --- the limit-change cooldown -----------------------------------------------------------------

def test_new_configuration_waits_for_the_cooldown(ledger):
    account.observe_config(ledger, cfg(), NOW)
    assert account.effective_config(ledger, NOW + timedelta(hours=23)).effective is None
    assert account.effective_config(ledger, NOW + timedelta(hours=24)).effective is not None


def test_a_changed_limit_applies_only_after_the_cooldown(ledger):
    account.observe_config(ledger, cfg(), NOW - timedelta(days=3))
    account.observe_config(ledger, cfg(MAX_POSITION_PCT=50), NOW)
    st = account.effective_config(ledger, NOW + timedelta(hours=1))
    assert st.effective.states["MAX_POSITION_PCT"].value == 10
    assert st.pending_from == NOW + timedelta(hours=24)
    assert account.effective_config(ledger, NOW + timedelta(hours=25)).effective.states["MAX_POSITION_PCT"].value == 50


def test_shortening_the_cooldown_does_not_take_effect_early(ledger):
    account.observe_config(ledger, cfg(), NOW - timedelta(days=3))  # cooldown 24 hours
    account.observe_config(ledger, cfg(LIMIT_CHANGE_COOLDOWN="1 minute", MAX_POSITION_PCT=90), NOW)
    st = account.effective_config(ledger, NOW + timedelta(minutes=5))
    assert st.effective.states["MAX_POSITION_PCT"].value == 10


def test_unchanged_configuration_is_not_recorded_twice(ledger):
    assert account.observe_config(ledger, cfg(), NOW) is not None
    assert account.observe_config(ledger, cfg(), NOW) is None


# --- the paper broker: a full trade ---------------------------------------------------------

def test_full_paper_trade_fills_then_exits_at_targets(ledger):
    b, r = ready(ledger)
    res = b.place_entry("T-TEST-001", live(), NOW)
    assert res.status == "FILLED" and res.units == r.approved_units
    assert all(v == "PASS" for v in res.checks.values())
    v = account.replay(ledger.records(), NOW)
    assert v.cash == D(400) - res.units * res.price - res.fee
    later = NOW + timedelta(hours=1)
    first = b.on_price(live("1.41", later), later)
    assert [x.status for x in first] == ["PARTIAL_EXIT"]
    last = b.on_price(live("1.56", later + timedelta(minutes=1)), later + timedelta(minutes=1))
    assert [x.status for x in last] == ["EXITED"]
    v = account.replay(ledger.records(), later + timedelta(minutes=2))
    assert not v.positions and len(v.closed) == 1 and v.closed[0].realised > 0
    assert v.closed[0].exit_reason == "TARGET"


def test_stop_exit_is_a_losing_exit_and_starts_the_cooldown(ledger):
    b, _ = ready(ledger)
    b.place_entry("T-TEST-001", live(), NOW)
    out = b.on_price(live("1.10", NOW + timedelta(minutes=1)), NOW + timedelta(minutes=1))
    assert out[0].status == "EXITED"
    v = account.replay(ledger.records(), NOW + timedelta(minutes=2))
    assert v.closed[0].realised < 0 and v.closed[0].exit_reason == "STOP"
    assert v.events[-1].event == "EXITED" and v.events[-1].losing


def test_time_stop_exit(ledger):
    b, _ = ready(ledger)
    b.place_entry("T-TEST-001", live(), NOW)
    at = NOW + timedelta(days=3, minutes=1)
    out = b.on_price(live("1.25", at), at)
    assert out[0].status == "EXITED"
    assert account.replay(ledger.records(), at).closed[0].exit_reason == "TIME_STOP"


def test_close_on_a_risk_order(ledger):
    b, _ = ready(ledger, RISK_EXIT_MODE="PRE_AUTHORISED")
    b.place_entry("T-TEST-001", live(), NOW)
    ledger.record_message(text("risk_order.msg", ORDER="CLOSE", POSITIONS="T-TEST-001", CARRIED_OUT_UNDER="PRE_AUTHORISED"), NOW)
    out = b.close("T-TEST-001", "RISK_ORDER", live("1.20", NOW + timedelta(minutes=1)), NOW + timedelta(minutes=1))
    assert out.status == "EXITED"
    with pytest.raises(ValueError):
        b.close("T-TEST-001", "BECAUSE", live(), NOW + timedelta(minutes=2))


def test_a_repeated_request_never_becomes_a_second_order(ledger):
    b, _ = ready(ledger)
    assert b.place_entry("T-TEST-001", live(), NOW).status == "FILLED"
    assert b.place_entry("T-TEST-001", live(), NOW).status == "ALREADY_DONE"
    assert len(ledger.find("FILL")) == 1


# --- the paper broker: every refusal --------------------------------------------------------------

def held(result, check, needle):
    assert result.status == "HOLD", result
    assert result.checks[check] == "FAIL"
    assert needle in result.reason, result.reason


def test_A_no_risk_result_no_order(ledger):
    b = setup_desk(ledger)
    approve(ledger)
    held(b.place_entry("T-TEST-001", live(), NOW), "A", "risk-engine approval")


def test_A_a_vetoed_ticket_cannot_be_filled_even_with_approval(ledger):
    b = setup_desk(ledger)
    r = broker.evaluate_ticket(ledger, "T-TEST-001", live("1.30"), NOW)  # outside the zone: veto
    assert r.decision == "VETO"
    approve(ledger)
    held(b.place_entry("T-TEST-001", live(), NOW), "A", "risk-engine approval")


def test_A_an_agent_written_risk_decision_is_not_enough(ledger):
    b = setup_desk(ledger)
    fake = text("risk_decision_veto.msg")  # a RISK_DECISION message alone, no engine result
    ledger.record_message(fake, NOW)
    approve(ledger)
    held(b.place_entry("T-TEST-001", live(), NOW), "A", "risk-engine approval")


def test_B_no_approval_no_order(ledger):
    b = setup_desk(ledger)
    broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW)
    held(b.place_entry("T-TEST-001", live(), NOW), "B", "no owner approval")


@pytest.mark.parametrize("approver,via", [("someone-else", broker.APPROVAL_VIA), (OWNER, "chat"), (OWNER, "agent")])
def test_B_approval_must_be_the_owner_through_github(ledger, approver, via):
    b = setup_desk(ledger)
    broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW)
    approve(ledger, approver=approver, via=via)
    held(b.place_entry("T-TEST-001", live(), NOW), "B", "repository owner")


def test_B_an_approval_given_before_the_risk_decision_does_not_count(ledger):
    b = setup_desk(ledger)
    approve(ledger, at=NOW - timedelta(minutes=1))
    broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW)
    held(b.place_entry("T-TEST-001", live(), NOW), "B", "after the risk decision")


def test_B_a_decline_after_approval_wins(ledger):
    b, _ = ready(ledger)
    ledger.append("DECLINE", {"ticket_id": "T-TEST-001", "instrument": "TESTCOIN"}, NOW)
    held(b.place_entry("T-TEST-001", live(), NOW), "B", "declined")


def test_C_expired_ticket(ledger):
    b, _ = ready(ledger)
    late = NOW + timedelta(hours=1)
    held(b.place_entry("T-TEST-001", live(at=late), late), "C", "expired")


def test_C_halt_in_force(ledger):
    b, _ = ready(ledger)
    ledger.append("HALT", {"reason": "test halt"}, NOW)
    held(b.place_entry("T-TEST-001", live(), NOW), "C", "HALT")


@pytest.mark.parametrize("price", ["1.19", "1.25"])
def test_D_live_price_outside_the_zone(ledger, price):
    b, _ = ready(ledger)
    held(b.place_entry("T-TEST-001", live(price), NOW), "D", "outside the entry zone")


def test_D_stale_live_price(ledger):
    b, _ = ready(ledger)
    held(b.place_entry("T-TEST-001", live(at=NOW - timedelta(hours=1)), NOW), "D", "stale")


def test_D_slippage_would_push_the_fill_out_of_the_zone(ledger):
    b, _ = ready(ledger)
    held(b.place_entry("T-TEST-001", live("1.2395"), NOW), "D", "outside the entry zone")


def test_D_expected_slippage_above_the_maximum(ledger):
    b, _ = ready(ledger, EXPECTED_SLIPPAGE_PCT=0.1, MAX_SLIPPAGE_PCT=0.05)
    held(b.place_entry("T-TEST-001", live(), NOW), "D", "MAX_SLIPPAGE_PCT")


def test_no_configuration_in_force_means_no_order(ledger):
    b = setup_desk(ledger, config_at=NOW - timedelta(hours=1))  # 24-hour cooldown not yet passed
    r = broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW)
    assert r.decision == "VETO"
    approve(ledger)
    res = b.place_entry("T-TEST-001", live(), NOW)
    assert res.status == "HOLD" and "cooldown" in res.reason


def test_broker_needs_the_owner_login():
    with pytest.raises(ValueError):
        broker.PaperBroker(Ledger(Path("/nonexistent/ledger.jsonl")), "  ")


def test_without_the_owner_login_no_entry_is_placed(ledger):
    ready(ledger)
    res = broker.PaperBroker(ledger, None).place_entry("T-TEST-001", live(), NOW)
    assert res.status == "HOLD" and "login" in res.reason


def test_unprotectable_position_is_an_urgent_error(ledger):
    b, _ = ready(ledger)
    b.place_entry("T-TEST-001", live(), NOW)
    # a later configuration change empties the fee model; once in force, exits cannot be priced
    account.observe_config(ledger, cfg(FEE_MODEL=None), NOW + timedelta(minutes=1))
    later = NOW + timedelta(days=2)
    with pytest.raises(broker.BrokerError, match="URGENT"):
        b.on_price(live("1.30", later), later)


# --- expiry: missed versus expired ---------------------------------------------------------------

def test_an_approved_ticket_that_never_filled_is_missed(ledger):
    b, _ = ready(ledger)
    out = b.expire(NOW + timedelta(hours=1))
    assert [x.status for x in out] == ["MISSED"]
    assert b.expire(NOW + timedelta(hours=2)) == []


def test_a_ticket_the_owner_never_approved_is_expired(ledger):
    b = setup_desk(ledger)
    broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW)
    assert [x.status for x in b.expire(NOW + timedelta(hours=1))] == ["EXPIRED"]


def test_a_missed_ticket_blocks_re_entry_for_L15(ledger):
    b, _ = ready(ledger)
    b.expire(NOW + timedelta(hours=1))
    later = NOW + timedelta(hours=2)
    r = broker.evaluate_ticket(ledger, "T-TEST-001", live(at=later), later)
    assert r.decision == "VETO"


# --- the halt ----------------------------------------------------------------------------------------

def test_a_drawdown_veto_records_a_halt(ledger):
    b = setup_desk(ledger)
    v = account.replay(ledger.records(), NOW)
    # a paper loss of 10% of peak, recorded as an exit of an earlier test position
    ledger.append("FILL", {"ticket_id": "T-OLD", "instrument": "OLDCOIN", "direction": "LONG", "units": "40", "price": "1", "fee": "0",
                           "stop": "0.5", "targets": ["2"], "time_stop_at": (NOW + timedelta(days=1)).isoformat()}, NOW - timedelta(minutes=10))
    ledger.append("EXIT", {"ticket_id": "T-OLD", "units": "40", "price": "0", "fee": "0", "reason": "STOP"}, NOW - timedelta(minutes=10))
    assert account.replay(ledger.records(), NOW).equity < v.equity
    # the live price is stale by then: the halt must be raised anyway
    r = broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW + timedelta(hours=3))
    assert r.decision == "VETO" and r.halt
    assert ledger.last("HALT") is not None
    assert account.replay(ledger.records(), NOW + timedelta(hours=3)).halted


# --- no live trading anywhere -------------------------------------------------------------------------

def test_the_desk_has_no_live_broker_and_no_exchange_or_wallet_code():
    root = Path(__file__).resolve().parent.parent
    # Trading SDKs, wallet material and exchange authentication: banned everywhere.
    banned = ("ccxt", "web3", "solana", "binance", "alpaca", "private_key", "api_secret", "seed phrase", "mnemonic",
              "passphrase", "cb-access", "/orders", "/accounts", "/fills", "place_order", "create_order")
    for path in root.rglob("*.py"):
        if "tests" in path.parts:
            continue
        src = path.read_text(encoding="utf-8").lower()
        for word in banned:
            assert word not in src, f"{word} in {path}"
        # Coinbase is a read-only price source (stage 6). Its name may appear only in the data adapter.
        if "coinbase" in src:
            assert path.name in ("live.py", "sources.py"), f"coinbase in {path}"
    brokers = [n for n in dir(broker) if n.endswith("Broker") and n != "Broker"]
    assert brokers == ["PaperBroker"]


def test_the_coinbase_adapter_reads_only_public_market_data():
    from desk import live

    src = Path(live.__file__).read_text(encoding="utf-8")
    paths = set(__import__("re").findall(r'\{COINBASE\}(/[^"\']*)', src))
    allowed = {"/products", "/products/{instrument}/ticker", "/products/{instrument}/stats", "/products/{instrument}/candles"}
    assert paths and paths <= allowed, paths


# --- review fixes (stage 4) ----------------------------------------------------------------

def test_a_ticket_changed_after_risk_approval_is_not_filled(ledger):
    b, _ = ready(ledger)
    # same TICKET_ID, wider zone and stop, recorded after the engine approved the original
    ledger.record_message(text("trade_ticket.msg", ENTRY_ZONE="1.20 to 1.30", STOP="1.05, wider"), NOW)
    res = b.place_entry("T-TEST-001", live("1.22"), NOW)
    assert res.status == "HOLD" and res.checks["A"] == "FAIL" and "changed after" in res.reason


def test_expiry_is_capped_by_ticket_expiry_setting(ledger):
    # the ticket claims a far-off expiry; TICKET_EXPIRY (30 minutes in the test limits) still applies
    b = setup_desk(ledger)
    ledger.record_message(text("trade_ticket.msg", EXPIRES_AT="2027-01-01T00:00:00Z"), NOW - timedelta(minutes=14))
    broker.evaluate_ticket(ledger, "T-TEST-001", live(), NOW)
    approve(ledger, at=NOW + timedelta(minutes=1))
    late = NOW + timedelta(minutes=31)
    res = b.place_entry("T-TEST-001", live(at=late), late)
    assert res.status == "HOLD" and res.checks["C"] == "FAIL" and "TICKET_EXPIRY" in res.reason
    assert [x.status for x in b.expire(late)] == ["MISSED"]


def test_a_halt_written_by_another_process_is_seen(ledger):
    b, _ = ready(ledger)
    b.ledger.records()  # the broker's ledger has read the file
    Ledger(ledger.path).append("HALT", {"reason": "written elsewhere"}, NOW)
    res = b.place_entry("T-TEST-001", live(), NOW)
    assert res.status == "HOLD" and "HALT" in res.reason


def test_two_brokers_cannot_both_fill_one_ticket(ledger):
    b1, _ = ready(ledger)
    b2 = broker.PaperBroker(Ledger(ledger.path), OWNER)
    b2.ledger.records()
    assert b1.place_entry("T-TEST-001", live(), NOW).status == "FILLED"
    assert b2.place_entry("T-TEST-001", live(), NOW).status == "ALREADY_DONE"
    assert len(Ledger(ledger.path).find("FILL")) == 1


def test_a_future_dated_price_is_refused_and_an_older_price_does_not_trigger_exits(ledger):
    b, _ = ready(ledger)
    b.place_entry("T-TEST-001", live(), NOW)
    with pytest.raises(ValueError):
        b.on_price(live("1.10", NOW + timedelta(hours=1)), NOW)
    b.on_price(live("1.25", NOW + timedelta(minutes=5)), NOW + timedelta(minutes=5))
    # a late-arriving price observed before the last mark must not stop the position out
    assert b.on_price(live("1.10", NOW + timedelta(minutes=1)), NOW + timedelta(minutes=6)) == []
    assert account.replay(ledger.records(), NOW + timedelta(minutes=6)).positions


def test_replay_of_an_exit_with_no_position_is_a_ledger_error(ledger):
    from desk.ledger import LedgerError as LE
    account.open_account(ledger, OPENED)
    ledger.append("EXIT", {"ticket_id": "T-NONE", "units": "1", "price": "1", "fee": "0", "reason": "STOP"}, NOW)
    with pytest.raises(LE):
        account.replay(ledger.records(), NOW)
