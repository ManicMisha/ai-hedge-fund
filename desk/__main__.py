"""Command line for the desk.

    python -m desk check            what is filled in, what is still missing
    python -m desk render           fill the agents' prompts (refuses while anything is missing)
    python -m desk web [--port N]   the desk page at http://localhost:8787 (this computer only)
    python -m desk paper open       open the paper account (records the first $100 deposit)
    python -m desk paper sync       record setting changes and any weekly deposits that are due
    python -m desk paper status     the paper account, all figures simulated

Paper trading only. Every figure is simulated. Not financial advice.
"""

from __future__ import annotations

import argparse
import sys

from desk import config
from desk.params import AGENTS, GROUPS, PARAMS


def cmd_check(args: argparse.Namespace) -> int:
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    total = len(PARAMS)
    print(f"Desk configuration: {cfg.filled_count} of {total} values filled in ({cfg.path})")
    for g in GROUPS:
        print(f"\n{g}")
        for p in PARAMS:
            if p.group != g:
                continue
            s = cfg.states[p.name]
            mark = {"filled": "ok   ", "empty": "EMPTY", "invalid": "FIX  "}[s.status]
            extra = f"  <- {s.problem}" if s.problem else ""
            print(f"  [{mark}] {p.name}{extra}")
    print()
    for a in AGENTS:
        names = config.placeholders(config.template(a.key))
        gaps = [n for n in names if cfg.states[n].status != "filled"]
        state = "ready" if not gaps else f"waiting on {len(gaps)} value(s)"
        print(f"  {a.name}: {state}")
    if cfg.complete:
        print(f"\nAll {total} values are filled in.")
        return 0
    print("\nThe desk will not run until every value above is filled in and valid.")
    return 1


def cmd_render(args: argparse.Namespace) -> int:
    try:
        cfg = config.load()
        prompts = config.render_all(cfg)
    except config.MissingConfig as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except config.ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    for key, text in prompts.items():
        print(f"{key}: {len(text)} characters, every placeholder filled")
    print("Rendered in memory only. Writing the agent files comes with the agents stage.")
    return 0


def cmd_paper(args: argparse.Namespace) -> int:
    from datetime import datetime, timezone

    from desk import account
    from desk.ledger import Ledger, LedgerError

    now = datetime.now(timezone.utc)
    ledger = Ledger()
    try:
        if args.action == "open":
            account.open_account(ledger, now)
            print(f"Paper account opened with a simulated ${account.DEPOSIT_AMOUNT} deposit. Ledger: {ledger.path}")
        if args.action in ("open", "sync"):
            try:
                cfg = config.load()
                if account.observe_config(ledger, cfg, now):
                    print("Recorded a settings change. It takes effect after LIMIT_CHANGE_COOLDOWN.")
            except config.ConfigError as exc:
                print(f"Settings not recorded: {exc}", file=sys.stderr)
            for d in account.apply_due_deposits(ledger, now):
                print(f"Recorded the weekly deposit for {d.data['for']} (simulated ${d.data['amount']}).")
        status = account.effective_config(ledger, now)
        view = account.replay(ledger.records(), now)
    except (LedgerError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if not view.opened:
        print("The paper account is not open yet. Run: python -m desk paper open")
        return 1
    print("\nPaper account (SIMULATED, not real money)")
    print(f"  Equity      ${view.equity:.2f}   Cash ${view.cash:.2f}   Deposits ${view.deposits:.2f}   Fees ${view.fees:.2f}")
    print(f"  Positions   {len(view.positions)} open, {len(view.closed)} closed{'   HALTED: ' + view.halt_reason if view.halted else ''}")
    nd = account.next_deposit(ledger, now)
    print(f"  Next deposit {nd:%a %d %b %Y %H:%M} UTC")
    if status.effective is None:
        print(f"  Settings    none in force yet ({status.problem})")
    else:
        print(f"  Settings    in force since {status.effective_since:%d %b %Y %H:%M} UTC")
    if status.pending_since:
        when = f"from {status.pending_from:%d %b %Y %H:%M} UTC" if status.pending_from else "never, until LIMIT_CHANGE_COOLDOWN is set"
        print(f"  Pending     a change saved {status.pending_since:%d %b %H:%M} UTC takes effect {when}")
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    from desk.web.server import serve

    serve(port=args.port, open_browser=not args.no_browser)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m desk", description="The FOMO desk (paper trading only).")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="show which settings are filled in").set_defaults(func=cmd_check)
    sub.add_parser("render", help="fill the agents' prompts; refuses while anything is missing").set_defaults(func=cmd_render)
    web = sub.add_parser("web", help="open the desk page on this computer")
    web.add_argument("--port", type=int, default=8787)
    web.add_argument("--no-browser", action="store_true")
    web.set_defaults(func=cmd_web)
    paper = sub.add_parser("paper", help="the paper account (simulated money only)")
    paper.add_argument("action", choices=["open", "sync", "status"])
    paper.set_defaults(func=cmd_paper)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
