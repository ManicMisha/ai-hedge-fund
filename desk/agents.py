"""Generate the five Claude Code subagents in .claude/agents/ from prompts/.

Each file is:
- frontmatter: name, description, and a tool allowlist that gives the agent
  only what its prompt allows (desk/guard.py then limits which desk commands
  each may run, since a tool list cannot narrow Bash);
- the agent's prompt from the design document, word for word, with its
  placeholders filled from the settings IN FORCE (past their cooldown), never
  from a value still waiting;
- a short "Desk runtime notes" section, clearly marked as not part of the
  design document: the field formats the code expects and the exact commands
  this agent may run.

Nothing is written while any setting in force is empty or invalid. The files
are generated, git-ignored, and regenerated whenever the settings in force change.
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from desk import REPO_ROOT, account, config
from desk.ledger import Ledger
from desk.params import AGENTS

AGENTS_DIR = REPO_ROOT / ".claude" / "agents"

TOOLS = {
    "desk-lead": ["Bash", "Read", "Agent"],
    "signal-scout": ["Bash", "Read"],
    "setup-analyst": ["Bash", "Read"],
    "risk-officer": ["Bash", "Read"],
    "execution-manager": ["Bash", "Read"],
}
DISALLOWED = ["Edit", "Write", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Glob", "Grep"]
COLORS = {"desk-lead": "yellow", "signal-scout": "cyan", "setup-analyst": "blue", "risk-officer": "red", "execution-manager": "green"}

FORMATS = """Field formats the desk's code checks (a message in any other shape is rejected):
- Every message starts with MESSAGE_TYPE and LABEL lines and uses the field names of your output format, one per line, every field present (blank where your format says it is conditional).
- Times are ISO 8601 with a timezone, e.g. 2026-11-23T14:05:00Z. DATA_AS_OF is required on every message.
- A price or figure starts with the number, then any words: "1.25, top of the base".
- ENTRY_ZONE is "low to high": "1.20 to 1.26". TARGETS are prices separated by ";": "1.40, prior high; 1.55, measured move".
- TIME_STOP is a duration: "3 days", "36 hours".
- The NOTE line is copied exactly from your format."""

ROLE_NOTES = {
    "desk-lead": """Commands you may run (one at a time, nothing else):
- python3 -m desk cycle start        housekeeping and the desk's state; stop and report if it lists blockers
- python3 -m desk status             account, positions, tickets awaiting the Owner
- python3 -m desk data scan          instruments the data source covers
- python3 -m desk triage <CANDIDATE_ID> FORWARD|DROP|WATCH <one-line reason>
- python3 -m desk record <<'MSG'     then the message, then a line MSG: stores a SIGNAL_REPORT, SETUP_ASSESSMENT, TRADE_TICKET, DESK_SUMMARY or ESCALATION
- python3 -m desk summary [--record] the DESK_SUMMARY built from the ledger
Call the other agents by name: signal-scout, setup-analyst, risk-officer, execution-manager.
The code refuses a ticket that does not copy a VALID_SETUP assessment exactly, reuses a TICKET_ID, or expires past TICKET_EXPIRY. A refusal is final; do not work around it.
Owner approvals arrive through GitHub issues (the desk's approvals stage). Until then a risk-approved ticket waits as "awaiting the Owner".""",
    "signal-scout": """Commands you may run (one at a time, nothing else):
- python3 -m desk data scan
- python3 -m desk data market <INSTRUMENT>
- python3 -m desk data social <INSTRUMENT>
- python3 -m desk status
You have no web, posting or messaging tools. Return your SIGNAL_REPORT messages as text to the Desk Lead; the Desk Lead records them.""",
    "setup-analyst": """Commands you may run (one at a time, nothing else):
- python3 -m desk data market <INSTRUMENT>   fresh market data for every assessment
- python3 -m desk status
Return your SETUP_ASSESSMENT as text to the Desk Lead; the Desk Lead records it.""",
    "risk-officer": """Commands you may run (one at a time, nothing else):
- python3 -m desk risk evaluate <TICKET_ID>   runs the code risk engine with the limits in force, the live price and the account from the ledger, records the result, and prints the RISK_DECISION
- python3 -m desk status
Your RISK_DECISION is the engine's output. Return it to the Desk Lead exactly as printed. Never write, edit or soften a decision yourself, and never approve what the engine vetoed. Add DISCIPLINE_FLAGS observations in a separate ANALYSIS note if you have any.""",
    "execution-manager": """Commands you may run (one at a time, nothing else):
- python3 -m desk broker place <TICKET_ID>      the paper broker checks A to D itself and fills or HOLDs
- python3 -m desk broker manage                 runs every open position's exit plan at the current price and marks expired tickets
- python3 -m desk broker close <TICKET_ID> RISK_ORDER|OWNER_INSTRUCTION
- python3 -m desk status
The broker is a paper broker: every fill is simulated. It refuses any order without the risk engine's approval and the Owner's recorded approval. Return its EXECUTION_REPORT text to the Desk Lead exactly as printed.""",
}


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_agent(key: str, cfg: config.DeskConfig, settings_hash: str) -> str:
    a = next(x for x in AGENTS if x.key == key)
    body = config.render(key, cfg)
    front = [
        "---",
        f"# Generated by `python -m desk render` from prompts/{key}.md and the settings in force. Do not edit.",
        f"# settings-hash: {settings_hash}",
        f"name: {key}",
        f"description: {_quote(f'{a.name} of the FOMO paper-trading desk: {a.core_job}. Used inside /desk-cycle only. Paper trading; not financial advice.')}",
        f"tools: {', '.join(TOOLS[key])}",
        f"disallowedTools: {', '.join(DISALLOWED)}",
        f"color: {COLORS[key]}",
        "---",
        "",
    ]
    notes = [
        "",
        "---",
        "Desk runtime notes (generated by the desk's code; not part of the design document)",
        "",
        "This desk trades on paper only. Every figure is simulated.",
        "",
        FORMATS,
        "",
        ROLE_NOTES[key],
        "",
    ]
    return "\n".join(front) + body.rstrip("\n") + "\n" + "\n".join(notes)


class NotInForce(Exception):
    """No settings have passed the limit-change cooldown yet."""


def settings_in_force(ledger: Ledger, now: datetime) -> tuple[config.DeskConfig, str]:
    status = account.effective_config(ledger, now)
    if status.effective is None:
        when = f" A change saved {status.pending_since:%d %b %H:%M} UTC takes effect {status.pending_from:%d %b %H:%M} UTC." if status.pending_from else ""
        raise NotInForce(f"No settings are in force yet: {status.problem}.{when}")
    snap = [r for r in ledger.find("CONFIG") if status.effective_since and r.at == status.effective_since]
    return status.effective, (snap[-1].data["hash"] if snap else "")


def write_all(ledger: Ledger, now: datetime, out_dir: Path = AGENTS_DIR) -> list[Path]:
    """Write all five files, or none: one empty setting in force stops the whole render."""
    cfg, h = settings_in_force(ledger, now)
    config.render_all(cfg)  # raises MissingConfig naming every gap before anything is written
    texts = {a.key: render_agent(a.key, cfg, h) for a in AGENTS}
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for key, text in texts.items():
        p = out_dir / f"{key}.md"
        p.write_text(text, encoding="utf-8")
        paths.append(p)
    return paths


_HASH = re.compile(r"^# settings-hash: (\S*)$", re.M)


def stale_agents(ledger: Ledger, now: datetime, out_dir: Path = AGENTS_DIR) -> list[str]:
    """Agents whose file is missing or was rendered from other settings than those in force."""
    try:
        _, h = settings_in_force(ledger, now)
    except NotInForce:
        return []  # nothing in force: the cycle reports that blocker instead
    out = []
    for a in AGENTS:
        p = out_dir / f"{a.key}.md"
        m = _HASH.search(p.read_text(encoding="utf-8")) if p.exists() else None
        if not m or m.group(1) != h:
            out.append(a.key)
    return out
