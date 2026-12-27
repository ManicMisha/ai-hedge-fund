#!/usr/bin/env python3
"""The desk's tool guard: a Claude Code PreToolUse hook (.claude/settings.json).

Claude Code tells the hook which subagent is calling (`agent_type`). The guard
allows each desk agent only what its prompt allows, and blocks everything else
by exiting 2 (the call does not run; the reason goes back to the agent):

- Signal Scout, Setup Analyst: read-only desk commands (data, status) and Read.
- Risk and Discipline Officer: the same, plus `desk risk`, which runs the code
  risk engine. It cannot write a decision of its own.
- Execution and Position Manager: the same, plus `desk broker`, the paper broker.
  It is the only agent that can reach the broker.
- Desk Lead: cycle, record, triage, status, data, summary and check, plus
  calling the other agents. No broker, no risk engine.
- Any other session or agent, including the main conversation: everything
  except the desk commands reserved to the agents above (broker, risk, record,
  triage, cycle). So "just place it" from a hurried owner is refused too.

No desk agent may run anything but a single plain `python -m desk ...` command
(no chaining, pipes or redirection), read `.env` files, or edit anything. No
session may edit the ledger through Claude's edit tools.

This guard is one layer. It stops agents from going around their role; it is
not a security boundary against code run outside Claude Code. The paper broker
still refuses any order without the risk engine's approval and the owner's.
Standard library only. Any error blocks the call (fail closed).
"""

from __future__ import annotations

import json
import re
import sys

DESK_ROLES: dict[str, dict] = {
    "desk-lead": {"commands": {"cycle", "record", "triage", "status", "data", "summary", "check"}, "tools": {"Bash", "Read", "Agent", "Task"}},
    "signal-scout": {"commands": {"data", "status"}, "tools": {"Bash", "Read"}},
    "setup-analyst": {"commands": {"data", "status"}, "tools": {"Bash", "Read"}},
    "risk-officer": {"commands": {"risk", "status", "data"}, "tools": {"Bash", "Read"}},
    "execution-manager": {"commands": {"broker", "status", "data"}, "tools": {"Bash", "Read"}},
}
RESERVED = {"broker", "risk", "record", "triage", "cycle"}  # never from outside the desk agents
OWNER = {"broker": "execution-manager", "risk": "risk-officer", "record": "desk-lead", "triage": "desk-lead", "cycle": "desk-lead"}

_PY = r"(?:poetry run )?python3?"
SIMPLE = re.compile(rf"^\s*{_PY} -m desk ([a-z][a-z-]*)((?: [A-Za-z0-9_.:@=+/,%-]+)*)\s*$")
HEREDOC = re.compile(rf"^\s*{_PY} -m desk (record) <<'([A-Z_]+)'\n(.*)\n\2\s*$", re.S)
ANY_DESK = re.compile(rf"{_PY}\s+-m\s+desk\s+([a-z][a-z-]*)")
SECRET_PATH = re.compile(r"(^|/)\.env(\.(?!example$)[^/]*)?$|(^|/)\.ssh/|(^|/)\.git-credentials$|(^|/)\.netrc$")
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def decide(event: dict) -> str | None:
    """Return a reason to block, or None to let the normal permission flow continue."""
    tool = event.get("tool_name", "")
    tin = event.get("tool_input") or {}
    role = event.get("agent_type") or None
    path = str(tin.get("file_path") or tin.get("notebook_path") or tin.get("path") or "")

    if tool in EDIT_TOOLS and re.search(r"(^|/)desk-data/", path):
        return "The ledger is append-only and changes only through the desk's own code, never by editing the file."

    if role not in DESK_ROLES:
        if tool == "Bash":
            for sub in ANY_DESK.findall(str(tin.get("command", ""))):
                if sub in RESERVED:
                    return (f"`desk {sub}` belongs to the {OWNER[sub]} agent inside /desk-cycle. "
                            "No other session can run it, including at the owner's request: limits and approvals cannot be skipped.")
        return None

    allowed = DESK_ROLES[role]
    if tool not in allowed["tools"]:
        return f"The {role} agent may use only {', '.join(sorted(allowed['tools']))}; {tool} is outside its role."
    if tool == "Read":
        if SECRET_PATH.search(path):
            return f"The {role} agent may not read secrets files ({path})."
        return None
    if tool in ("Agent", "Task"):
        return None
    if tool == "Bash":
        cmd = str(tin.get("command", ""))
        m = HEREDOC.match(cmd) or SIMPLE.match(cmd)
        if not m:
            return (f"The {role} agent may run only one plain `python -m desk <command>` at a time: "
                    "no other programs, chaining, pipes or redirection.")
        sub = m.group(1)
        if sub not in allowed["commands"]:
            return f"`desk {sub}` is outside the {role} agent's role. Allowed: {', '.join(sorted(allowed['commands']))}."
        return None
    return f"{tool} is not allowed for the {role} agent."


def main() -> int:
    try:
        event = json.loads(sys.stdin.read() or "{}")
        reason = decide(event)
    except Exception as exc:  # fail closed
        print(f"desk guard could not check this call ({exc}); blocked.", file=sys.stderr)
        return 2
    if reason:
        print(reason, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
