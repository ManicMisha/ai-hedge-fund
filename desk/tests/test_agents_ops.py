"""Stage 5: generated subagents, the desk operations the agents call, and an
offline dry run of one full cycle on recorded fixture data. All money is
simulated test money; all prices are fixture data."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from desk import account, agents, config, ops
from desk.ledger import Ledger
from desk.params import AGENTS
from desk.schemas import parse
from desk.sources import FixtureSource
from desk.tests.test_risk import TEST_LIMITS

NOW = datetime(2026, 11, 23, 13, 10, tzinfo=timezone.utc)
OWNER = "test-owner"


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


def make_desk(tmp_path, **changes) -> ops.Desk:
    led = Ledger(tmp_path / "ledger.jsonl")
    account.observe_config(led, config.load_data(dict(TEST_LIMITS, **changes)), NOW - timedelta(days=30))
    account.open_account(led, NOW - timedelta(days=21))
    account.apply_due_deposits(led, NOW - timedelta(minutes=30))
    return ops.Desk(led, NOW, FixtureSource(now=NOW), OWNER)


SIGNAL = """MESSAGE_TYPE: SIGNAL_REPORT
LABEL: ANALYSIS
PRIORITY: NORMAL
CANDIDATE_ID: {cid}
INSTRUMENT: {inst}
SIGNAL_TYPES: ATTENTION_SPIKE, BREAKOUT
WHAT_HAPPENED: Mentions rose from 42 to 290 per hour over 6 hours; price up 8.9% over 12 hours on 2x volume.
ATTENTION: mentions per hour, baseline 40, now 290, +625% in 6h, 2 sources
PRICE_ACTION: +8.9% in 12h, volume 2x average, 1.1976 when observed
CROWD_STAGE: {stage}
STAGE_EVIDENCE: attention in 2 sources, volume expanding
AUTHENTICITY: {auth}
AUTHENTICITY_EVIDENCE: 180 distinct accounts, varied wording
CATALYST: CONFIRMED, fixture listing notice
TRACKED_TRADER: NONE
FIRST_SEEN: {seen}
DATA_AS_OF: {asof}
CONFIDENCE: MEDIUM, two sources agree
GAPS: NONE
NOTE: Analysis only. Not a recommendation, a guarantee or financial advice."""

ASSESS = """MESSAGE_TYPE: SETUP_ASSESSMENT
LABEL: ANALYSIS
CANDIDATE_ID: {cid}
INSTRUMENT: TESTCOIN
VERDICT: {verdict}
DIRECTION: {direction}
REFERENCE_LEVEL: 1.19, top of the base
CURRENT_PRICE: 1.1976
EXTENSION_PCT: 0.6
ENTRY_ZONE: 1.19 to 1.21
STOP: 1.12, back inside the base
RISK_PER_UNIT_PCT: 7.4
TARGETS: 1.40, prior high; 1.55, measured move
REWARD_RISK_AFTER_COSTS: 2.0, fixture fees
TIME_STOP: 3 days
LIQUIDITY: 2500000 24h volume against 100000
EVENT_RISK: NONE
WAIT_CONDITION:
REASON:
DISAGREEMENTS: NONE
DATA_AS_OF: {asof}
VALID_UNTIL: {until}
CONFIDENCE: MEDIUM, clear base
GAPS: NONE
NOTE: Analysis only. Not a recommendation, a guarantee or financial advice."""

TICKET = """MESSAGE_TYPE: TRADE_TICKET
LABEL: PROPOSED ACTION
TICKET_ID: {tid}
CANDIDATE_ID: {cid}
STATUS: DRAFT_FOR_RISK
INSTRUMENT: TESTCOIN
DIRECTION: {direction}
THESIS: Attention is broadening from a low base across two sources and price is holding the top of its base. A stop back inside the base defines the risk.
CROWD_STAGE: BUILDING
AUTHENTICITY: ORGANIC
REFERENCE_LEVEL: 1.19, top of the base
ENTRY_ZONE: {zone}
STOP: 1.12, back inside the base
TARGETS: 1.40, prior high; 1.55, measured move
TIME_STOP: 3 days
REQUESTED_SIZE: 30
APPROVED_SIZE:
MAX_LOSS_IF_STOPPED:
ESTIMATED_COSTS: fixture fees and slippage
INVALIDATION: a close back below 1.12
RISK_NOTES:
EXPIRES_AT: {expires}
DATA_AS_OF: {asof}
APPROVAL_SCOPE: Approving authorises the entry inside the entry zone before expiry, and the exit plan above. Nothing else.
NOTE: Proposed action for the Owner's decision. Not a guarantee and not financial advice."""


def signal(cid="C-1", inst="TESTCOIN", stage="BUILDING", auth="ORGANIC", age=5):
    return SIGNAL.format(cid=cid, inst=inst, stage=stage, auth=auth, seen=iso(NOW - timedelta(hours=6)), asof=iso(NOW - timedelta(minutes=age)))


def assessment(cid="C-1", verdict="VALID_SETUP", direction="LONG"):
    return ASSESS.format(cid=cid, verdict=verdict, direction=direction, asof=iso(NOW - timedelta(minutes=3)), until=iso(NOW + timedelta(hours=4)))


def ticket(tid="T-1", cid="C-1", direction="LONG", zone="1.19 to 1.21", expires_in=20):
    return TICKET.format(tid=tid, cid=cid, direction=direction, zone=zone, expires=iso(NOW + timedelta(minutes=expires_in)), asof=iso(NOW - timedelta(minutes=1)))


def through_ticket(desk, **kw):
    desk.record(signal())
    desk.triage("C-1", "FORWARD", "early attention, fresh")
    desk.record(assessment())
    desk.record(ticket(**kw))


# --- generated subagents ------------------------------------------------------------------

def frontmatter(text):
    _, fm, body = text.split("---\n", 2)
    return yaml.safe_load(fm), body


def test_render_writes_all_five_with_their_tool_allowlists(tmp_path):
    desk = make_desk(tmp_path)
    out = tmp_path / "agents"
    paths = agents.write_all(desk.ledger, NOW, out)
    assert sorted(p.name for p in paths) == sorted(f"{a.key}.md" for a in AGENTS)
    for a in AGENTS:
        fm, body = frontmatter((out / f"{a.key}.md").read_text())
        assert fm["name"] == a.key
        tools = [t.strip() for t in fm["tools"].split(",")]
        assert tools == agents.TOOLS[a.key]
        assert "Edit" in fm["disallowedTools"] and "WebFetch" in fm["disallowedTools"]
        assert ("Agent" in tools) == (a.key == "desk-lead")
        assert "Not financial advice" in fm["description"] or "not financial advice" in fm["description"]


def test_each_agent_body_is_its_prompt_word_for_word_then_marked_runtime_notes(tmp_path):
    desk = make_desk(tmp_path)
    out = tmp_path / "agents"
    agents.write_all(desk.ledger, NOW, out)
    cfg = account.effective_config(desk.ledger, NOW).effective
    for a in AGENTS:
        _, body = frontmatter((out / f"{a.key}.md").read_text())
        rendered = config.render(a.key, cfg)
        assert body.startswith(rendered.rstrip("\n") + "\n")
        assert "not part of the design document" in body
        assert config.placeholders(body) == []


def test_only_the_execution_agent_is_told_about_the_broker(tmp_path):
    desk = make_desk(tmp_path)
    out = tmp_path / "agents"
    agents.write_all(desk.ledger, NOW, out)
    for a in AGENTS:
        notes = (out / f"{a.key}.md").read_text().split("Desk runtime notes", 1)[1]
        assert ("desk broker place" in notes) == (a.key == "execution-manager")


def test_render_refuses_when_no_settings_are_in_force(tmp_path):
    led = Ledger(tmp_path / "ledger.jsonl")
    account.observe_config(led, config.load_data(TEST_LIMITS), NOW)  # cooldown not passed
    with pytest.raises(agents.NotInForce):
        agents.write_all(led, NOW, tmp_path / "agents")
    assert not (tmp_path / "agents").exists()


def test_render_refuses_and_writes_nothing_when_a_setting_in_force_is_empty(tmp_path):
    desk = make_desk(tmp_path, VENUE=None)
    with pytest.raises(config.MissingConfig, match="VENUE"):
        agents.write_all(desk.ledger, NOW, tmp_path / "agents")
    assert not (tmp_path / "agents").exists()


def test_render_uses_the_settings_in_force_not_a_pending_change(tmp_path):
    desk = make_desk(tmp_path)
    account.observe_config(desk.ledger, config.load_data(dict(TEST_LIMITS, MAX_CHASE_PCT=50)), NOW)
    out = tmp_path / "agents"
    agents.write_all(desk.ledger, NOW + timedelta(minutes=1), out)
    assert "Chase limit: 2.5 percent" in (out / "setup-analyst.md").read_text()


def test_stale_agents_are_reported(tmp_path):
    desk = make_desk(tmp_path)
    out = tmp_path / "agents"
    assert agents.stale_agents(desk.ledger, NOW, out) == [a.key for a in AGENTS]
    agents.write_all(desk.ledger, NOW, out)
    assert agents.stale_agents(desk.ledger, NOW, out) == []
    account.observe_config(desk.ledger, config.load_data(dict(TEST_LIMITS, MAX_CHASE_PCT=3)), NOW)
    assert agents.stale_agents(desk.ledger, NOW + timedelta(days=2), out) == [a.key for a in AGENTS]


def test_the_skills_exist_and_only_the_owner_can_trigger_them():
    root = Path(__file__).resolve().parents[2] / ".claude" / "skills"
    for name in ("desk-cycle", "desk-summary"):
        fm, _ = frontmatter((root / name / "SKILL.md").read_text())
        assert fm["name"] == name and fm["disable-model-invocation"] is True
    fm, body = frontmatter((root / "desk-cycle" / "SKILL.md").read_text())
    assert fm["context"] == "fork" and fm["agent"] == "desk-lead"
    assert "ANALYSIS or PROPOSED ACTION" in body


# --- the Desk Lead's boundaries, in code ---------------------------------------------------------

def test_record_refuses_messages_only_code_may_write(tmp_path):
    desk = make_desk(tmp_path)
    fake = (Path(__file__).parent / "fixtures" / "messages" / "risk_decision_veto.msg").read_text()
    with pytest.raises(ops.Refused, match="written only by the desk's code"):
        desk.record(fake)


def test_record_refuses_malformed_messages(tmp_path):
    with pytest.raises(ops.Refused, match="LABEL"):
        make_desk(tmp_path).record(signal().replace("LABEL: ANALYSIS\n", ""))


def test_ticket_must_copy_a_valid_setup_exactly(tmp_path):
    desk = make_desk(tmp_path)
    desk.record(signal())
    desk.record(assessment())
    with pytest.raises(ops.Refused, match="ENTRY_ZONE differs"):
        desk.record(ticket(zone="1.19 to 1.25"))


def test_ticket_needs_a_valid_setup(tmp_path):
    desk = make_desk(tmp_path)
    desk.record(signal())
    desk.record(assessment(verdict="WAIT").replace("WAIT_CONDITION:", "WAIT_CONDITION: a pullback to 1.19"))
    with pytest.raises(ops.Refused, match="Only a VALID_SETUP"):
        desk.record(ticket())


def test_a_ticket_id_cannot_be_reused(tmp_path):
    desk = make_desk(tmp_path)
    through_ticket(desk)
    with pytest.raises(ops.Refused, match="already exists"):
        desk.record(ticket())


def test_short_assessments_and_tickets_are_refused_when_long_only(tmp_path):
    desk = make_desk(tmp_path)
    desk.record(signal())
    with pytest.raises(ops.Refused, match="Short trades"):
        desk.record(assessment(direction="SHORT").replace("STOP: 1.12", "STOP: 1.30").replace("TARGETS: 1.40, prior high; 1.55, measured move", "TARGETS: 1.05; 0.95"))


def test_expiry_past_ticket_expiry_is_refused(tmp_path):
    desk = make_desk(tmp_path)
    desk.record(signal())
    desk.record(assessment())
    with pytest.raises(ops.Refused, match="TICKET_EXPIRY"):
        desk.record(ticket(expires_in=600))


def test_pump_is_never_forwarded_or_ticketed(tmp_path):
    desk = make_desk(tmp_path)
    desk.record(signal(auth="COORDINATED_PUMP"))
    with pytest.raises(ops.Refused, match="COORDINATED_PUMP"):
        desk.triage("C-1", "FORWARD", "looks strong")
    desk.triage("C-1", "DROP", "coordinated pump")


@pytest.mark.parametrize("stage", ["CROWDED", "EXHAUSTION", "UNCLEAR"])
def test_late_crowds_go_on_watch_not_forward(tmp_path, stage):
    desk = make_desk(tmp_path)
    desk.record(signal(stage=stage))
    with pytest.raises(ops.Refused, match="watch"):
        desk.triage("C-1", "FORWARD", "still running")


def test_stale_signal_cannot_be_forwarded(tmp_path):
    desk = make_desk(tmp_path)
    desk.record(signal(age=40))  # MAX_SIGNAL_AGE is 15 minutes in the test limits
    with pytest.raises(ops.Refused, match="MAX_SIGNAL_AGE"):
        desk.triage("C-1", "FORWARD", "fresh enough")


# --- an offline dry run of one cycle ---------------------------------------------------------------

def test_dry_run_one_full_cycle_on_fixture_data(tmp_path):
    desk = make_desk(tmp_path)
    start = desk.cycle_start(None)
    assert start["blockers"] == [a for a in start["blockers"] if "Agent files" in a]  # only the render reminder
    through_ticket(desk)

    decision = parse(desk.risk_evaluate("T-1"))
    assert decision["DECISION"] in ("APPROVE", "APPROVE_REDUCED"), decision.raw
    assert desk.awaiting_owner() == ["T-1"]

    # without the owner's approval nothing fills
    held = desk.broker_place("T-1")
    assert "HOLD" in held and "owner approval" in held

    desk.ledger.append("APPROVAL", {"ticket_id": "T-1", "approver": OWNER, "via": "github-label", "evidence": "test"}, NOW)
    filled = parse(desk.broker_place("T-1"))
    assert filled["STATUS"] == "FILLED"
    assert desk.awaiting_owner() == []

    summary = parse(desk.summary())
    assert "TESTCOIN" in summary["OPEN_POSITIONS"]
    assert "forwarded 1" in summary["CANDIDATES"]
    assert "simulated" in summary["OPEN_POSITIONS"]


def test_dry_run_risk_veto_stops_the_trade(tmp_path):
    desk = make_desk(tmp_path, MAX_POSITION_PCT=0)
    through_ticket(desk)
    assert parse(desk.risk_evaluate("T-1"))["DECISION"] == "VETO"
    desk.ledger.append("APPROVAL", {"ticket_id": "T-1", "approver": OWNER, "via": "github-label", "evidence": "test"}, NOW)
    assert "HOLD" in desk.broker_place("T-1")
    assert "vetoed 1" in parse(desk.summary())["CANDIDATES"]


def test_cycle_start_lists_blockers_plainly(tmp_path):
    led = Ledger(tmp_path / "ledger.jsonl")
    desk = ops.Desk(led, NOW, FixtureSource(now=NOW), OWNER)
    st = desk.cycle_start(config.load_data({}))
    text = " ".join(st["blockers"])
    assert "No settings in force" in text and "not open" in text


def test_risk_evaluate_needs_a_ticket(tmp_path):
    with pytest.raises(ops.Refused):
        make_desk(tmp_path).risk_evaluate("T-NONE")


# --- the command line, in-process ----------------------------------------------------------------

def test_cli_commands_run_and_refuse_plainly(tmp_path, monkeypatch, capsys):
    from desk.__main__ import main

    monkeypatch.setenv("DESK_DATA_DIR", str(tmp_path))
    assert main(["data", "scan"]) == 0 and "FIXTURE" in capsys.readouterr().out
    assert main(["data", "market", "TESTCOIN"]) == 0 and "open, high, low, close" in capsys.readouterr().out
    assert main(["data", "social", "PUMPCOIN"]) == 0 and "countdown" in capsys.readouterr().out
    assert main(["cycle", "start"]) == 0 and "BLOCKED" in capsys.readouterr().out
    assert main(["status"]) == 0 and "not open" in capsys.readouterr().out
    assert main(["summary"]) == 0 and "MESSAGE_TYPE: DESK_SUMMARY" in capsys.readouterr().out
    assert main(["risk", "evaluate", "T-NONE"]) == 1 and "REFUSED" in capsys.readouterr().err
    assert main(["render"]) == 1 and "No settings are in force" in capsys.readouterr().err
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("MESSAGE_TYPE: TRADE_TICKET\nLABEL: ANALYSIS"))
    assert main(["record"]) == 1 and "REFUSED" in capsys.readouterr().err
    assert main(["broker", "manage"]) == 0
    assert list(tmp_path.glob("fixture/ledger.jsonl")), "fixture mode writes only to its own ledger"
    assert not (tmp_path / "ledger.jsonl").exists()
