"""The tool guard: each desk agent gets only what its prompt allows."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from desk import guard

GUARD = Path(guard.__file__)


def bash(cmd, role=None):
    e = {"tool_name": "Bash", "tool_input": {"command": cmd}}
    if role:
        e["agent_type"] = role
    return guard.decide(e)


def tool(name, role=None, **tin):
    e = {"tool_name": name, "tool_input": tin}
    if role:
        e["agent_type"] = role
    return guard.decide(e)


# --- only the Execution agent reaches the broker ---------------------------------------

@pytest.mark.parametrize("role", [None, "desk-lead", "signal-scout", "setup-analyst", "risk-officer", "Explore", "general-purpose"])
def test_only_execution_reaches_the_broker(role):
    assert bash("python -m desk broker place T-1", role) is not None


def test_execution_reaches_the_broker():
    assert bash("python -m desk broker place T-1", "execution-manager") is None
    assert bash("python3 -m desk broker manage", "execution-manager") is None


def test_main_session_cannot_reach_the_broker_even_inside_a_longer_command():
    assert bash("cd /repo && python3 -m desk broker place T-1", None) is not None
    assert bash("echo hi; poetry run python -m desk broker place T-1", None) is not None


@pytest.mark.parametrize("sub", ["risk", "record", "triage", "cycle"])
def test_reserved_commands_are_refused_outside_the_desk(sub):
    assert bash(f"python -m desk {sub} x", None) is not None


@pytest.mark.parametrize("sub", ["check", "render", "web", "paper", "status", "summary", "data"])
def test_the_owner_s_own_commands_still_work_in_the_main_session(sub):
    assert bash(f"python -m desk {sub}", None) is None


# --- read-only agents ---------------------------------------------------------------------

@pytest.mark.parametrize("role", ["signal-scout", "setup-analyst"])
def test_scout_and_analyst_are_read_only(role):
    assert bash("python -m desk data market TESTCOIN", role) is None
    for sub in ("broker place T-1", "risk evaluate T-1", "record", "cycle start", "triage x"):
        assert bash(f"python -m desk {sub}", role) is not None


def test_risk_officer_runs_the_engine_but_nothing_else():
    assert bash("python -m desk risk evaluate T-1", "risk-officer") is None
    assert bash("python -m desk broker place T-1", "risk-officer") is not None
    assert bash("python -m desk record", "risk-officer") is not None


@pytest.mark.parametrize("cmd", [
    "curl https://example.com",
    "python -c 'import desk'",
    "python -m desk data market X; rm -rf /",
    "python -m desk data market X && python -m desk broker place T",
    "python -m desk data market X | tee out",
    "python -m desk data market X > out",
    "python -m desk data market $(whoami)",
    "gh api repos/x/y/issues/1/labels -f labels[]=approved",
])
def test_desk_agents_run_only_one_plain_desk_command(cmd):
    for role in guard.DESK_ROLES:
        assert bash(cmd, role) is not None, (role, cmd)


def test_the_lead_records_messages_through_a_quoted_heredoc_only():
    ok = "python -m desk record <<'MSG'\nMESSAGE_TYPE: TRADE_TICKET\nTHESIS: price $1.20 held\nMSG"
    assert bash(ok, "desk-lead") is None
    bad = "python -m desk record <<MSG\nMESSAGE_TYPE: X\nMSG"
    assert bash(bad, "desk-lead") is not None
    trailing = ok + "\npython -m desk broker place T-1"
    assert bash(trailing, "desk-lead") is not None


@pytest.mark.parametrize("name", ["Edit", "Write", "WebFetch", "WebSearch", "mcp__github__issue_write", "Glob"])
def test_desk_agents_cannot_use_other_tools(name):
    for role in guard.DESK_ROLES:
        assert tool(name, role, file_path="x") is not None


def test_only_the_lead_can_call_other_agents():
    assert tool("Agent", "desk-lead", subagent_type="signal-scout") is None
    assert tool("Agent", "signal-scout", subagent_type="setup-analyst") is not None


@pytest.mark.parametrize("path", [".env", "/repo/.env", "/repo/.env.local", "/root/.ssh/id_rsa", "/root/.git-credentials"])
def test_desk_agents_cannot_read_secrets(path):
    assert tool("Read", "signal-scout", file_path=path) is not None


def test_desk_agents_can_read_ordinary_files_and_the_env_example():
    assert tool("Read", "setup-analyst", file_path="/repo/docs/team-design.md") is None
    assert tool("Read", "setup-analyst", file_path="/repo/.env.example") is None


def test_nobody_edits_the_ledger_with_edit_tools():
    for role in [None, "desk-lead", "Explore"]:
        assert tool("Write", role, file_path="/repo/desk-data/ledger.jsonl") is not None
        assert tool("Edit", role, file_path="desk-data/fixture/ledger.jsonl") is not None


def test_main_session_edits_elsewhere_are_not_blocked():
    assert tool("Edit", None, file_path="/repo/README.md") is None


# --- the hook process itself ------------------------------------------------------------------

def run_hook(payload: str):
    return subprocess.run([sys.executable, str(GUARD)], input=payload, capture_output=True, text=True, timeout=10)


def test_hook_blocks_with_exit_2_and_a_reason():
    r = run_hook(json.dumps({"tool_name": "Bash", "tool_input": {"command": "python -m desk broker place T"}, "agent_type": "desk-lead"}))
    assert r.returncode == 2 and "execution" in r.stderr.lower() or "outside" in r.stderr


def test_hook_allows_with_exit_0():
    r = run_hook(json.dumps({"tool_name": "Bash", "tool_input": {"command": "python -m desk status"}, "agent_type": "signal-scout"}))
    assert r.returncode == 0


def test_hook_fails_closed_on_garbage():
    assert run_hook("not json").returncode == 2


def test_settings_register_the_hook_to_block_on_failure():
    settings = json.loads((GUARD.parent.parent / ".claude" / "settings.json").read_text())
    entries = settings["hooks"]["PreToolUse"]
    hook = next(h for e in entries for h in e["hooks"] if "guard.py" in h["command"])
    assert hook.get("onFailure") == "block"
    matcher = next(e["matcher"] for e in entries if hook in e["hooks"])
    assert matcher == "*"


# --- bug report fixes (review of stages 1 to 6) ---------------------------------------------

def test_a_second_command_hidden_after_a_heredoc_is_blocked():
    sneaky = ("python3 -m desk record <<'MSG'\nMESSAGE_TYPE: X\nMSG\n"
              "python3 -m desk broker place T-1\nMSG")
    assert bash(sneaky, "desk-lead") is not None


def test_the_main_session_cannot_spawn_a_desk_agent_to_do_its_work():
    for agent in guard.DESK_ROLES:
        assert tool("Agent", None, subagent_type=agent, prompt="x") is not None
        assert tool("Task", "general-purpose", subagent_type=agent, prompt="x") is not None


def test_the_desk_lead_may_spawn_only_the_four_desk_agents():
    for agent in ("signal-scout", "setup-analyst", "risk-officer", "execution-manager"):
        assert tool("Agent", "desk-lead", subagent_type=agent, prompt="x") is None
    for agent in ("general-purpose", "Explore", "desk-lead", None):
        assert tool("Agent", "desk-lead", subagent_type=agent, prompt="x") is not None


def test_other_subagents_are_still_allowed_in_the_main_session():
    assert tool("Agent", None, subagent_type="Explore", prompt="x") is None


@pytest.mark.parametrize("cmd", [
    "python3.12 -m desk broker place T-1",
    "python -mdesk risk evaluate T-1",
    "python -m desk.__main__ record",
    "python -m 'desk' broker manage",
    "python -c \"from desk.__main__ import main; main(['broker','place','T-1'])\"",
    "python3 -c 'import runpy; runpy.run_module(\"desk\")' broker",
])
def test_respelled_reserved_commands_are_blocked_in_the_main_session(cmd):
    assert bash(cmd, None) is not None, cmd


def test_ordinary_development_commands_still_run_in_the_main_session():
    assert bash("python3 -m pytest desk -q", None) is None
    assert bash("git status", None) is None
