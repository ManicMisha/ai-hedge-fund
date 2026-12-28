"""Command line for the desk.

    python -m desk check            what is filled in, what is still missing
    python -m desk render           write the five subagents to .claude/agents/ from the settings in force
                                    (refuses while anything in force is empty)
    python -m desk web [--port N]   the desk page at http://localhost:8787 (this computer only)
    python -m desk paper open       open the paper account (records the first $100 deposit)
    python -m desk paper sync       record setting changes and any weekly deposits that are due
    python -m desk paper status     the paper account, all figures simulated
    python -m desk status           the desk: account, positions, tickets awaiting the Owner
    python -m desk summary          the DESK_SUMMARY built from the ledger
    python -m desk data scan|market|social [INSTRUMENT]   read-only data (fixture mode for now)

  Reserved to the desk's agents inside /desk-cycle (desk/guard.py enforces it):
    cycle start | record | triage | risk evaluate | broker place|manage|close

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
    from desk import agents, ops

    try:
        desk = ops.Desk.open()
        paths = agents.write_all(desk.ledger, desk.now)
    except agents.NotInForce as exc:
        print(f"REFUSED: {exc} Run python -m desk paper sync after editing config/desk.yaml, then wait for LIMIT_CHANGE_COOLDOWN.", file=sys.stderr)
        return 1
    except config.MissingConfig as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except config.ConfigError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    for p in paths:
        print(f"wrote {p.relative_to(p.parent.parent.parent)}")
    print("Restart Claude Code so it loads the new agent files.")
    return 0


def _desk():
    from desk import ops

    return ops.Desk.open()


def _run(fn) -> int:
    """Run a desk operation: a refusal is printed plainly and exits 1."""
    from desk import ops, sources
    from desk.broker import BrokerError
    from desk.ledger import LedgerError

    try:
        out = fn()
    except ops.Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 1
    except (LedgerError, sources.SourceError, BrokerError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if isinstance(out, list):
        out = "\n\n".join(out) or "Nothing to do."
    if out:
        print(out)
    return 0


def cmd_cycle(args: argparse.Namespace) -> int:
    def go():
        desk = _desk()
        try:
            cfg = config.load()
        except config.ConfigError as exc:
            print(f"Settings file unreadable: {exc}", file=sys.stderr)
            cfg = None
        st = desk.cycle_start(cfg)
        lines = [f"Data: {st['source']}"]
        lines += [f"- {n}" for n in st["notes"]]
        lines += [f"- GAP: {g}" for g in st["gaps"]]
        if st["blockers"]:
            lines.append("BLOCKED. No cycle can run until these are fixed:")
            lines += [f"- {b}" for b in st["blockers"]]
        else:
            lines.append("Ready. No blockers.")
        lines.append(f"Held instruments: {', '.join(st['held']) or 'none'}")
        lines.append(f"Tickets awaiting the Owner: {', '.join(st['awaiting_owner']) or 'none'}")
        lines.append(f"Instruments the source covers: {', '.join(st['instruments'])}")
        return "\n".join(lines)
    return _run(go)


def cmd_record(args: argparse.Namespace) -> int:
    return _run(lambda: _desk().record(sys.stdin.read()))


def cmd_triage(args: argparse.Namespace) -> int:
    return _run(lambda: _desk().triage(args.candidate, args.decision, " ".join(args.reason)))


def cmd_risk(args: argparse.Namespace) -> int:
    return _run(lambda: _desk().risk_evaluate(args.ticket))


def cmd_broker(args: argparse.Namespace) -> int:
    if args.action == "place":
        return _run(lambda: _desk().broker_place(args.ticket))
    if args.action == "close":
        return _run(lambda: _desk().broker_close(args.ticket, args.reason))
    return _run(lambda: _desk().broker_manage())


def cmd_data(args: argparse.Namespace) -> int:
    def go():
        desk = _desk()
        src = desk.source
        if args.what == "scan":
            from desk.sources import SourceError

            out = [f"Source: {src.name}"]
            try:
                instruments = src.instruments()
            except SourceError as exc:
                return "\n".join(out + [f"Scan GAP: {exc}"])
            for inst in instruments:
                # A source that fails is reported as a gap, never filled in.
                try:
                    m = src.snapshot(inst)
                    first, last = m.candles[0], m.candles[-1]
                    move = (last.close - first.open) / first.open * 100
                    market = f"price {m.price.price} at {m.price.as_of.isoformat()}, {move:+.1f}% over {len(m.candles)} hourly candles"
                except SourceError as exc:
                    market = f"market data GAP ({exc})"
                try:
                    soc = src.social(inst)
                    social = f"posts/h {soc.mentions_per_hour[0]} -> {soc.mentions_per_hour[-1]}"
                except SourceError as exc:
                    social = f"social GAP ({exc})"
                out.append(f"{inst}: {market}; {social}")
            return "\n".join(out)
        if not args.instrument:
            raise ValueError("name an instrument")
        if args.what == "market":
            m = src.snapshot(args.instrument)
            rows = [f"Source: {m.source}", f"{m.instrument} price {m.price.price} at {m.price.as_of.isoformat()}, liquidity {m.price.liquidity}, lot {m.price.lot_size}",
                    "start, open, high, low, close, volume"]
            rows += [f"{c.start.isoformat()}, {c.open}, {c.high}, {c.low}, {c.close}, {c.volume}" for c in m.candles]
            return "\n".join(rows)
        s = src.social(args.instrument)
        return "\n".join([f"Source: {s.source}", f"{s.instrument} as of {s.as_of.isoformat()}", f"mentions per hour (oldest first): {', '.join(map(str, s.mentions_per_hour))}",
                           f"distinct accounts or sources: {s.distinct_accounts}", f"sources: {', '.join(s.sources)}", f"notes: {s.notes}"])
    return _run(go)


def cmd_demo(args: argparse.Namespace) -> int:
    from desk import demo

    return demo.run()


def cmd_status(args: argparse.Namespace) -> int:
    def go():
        desk = _desk()
        v = desk.view()
        lines = [f"Data: {desk.source.name}", "Paper account (SIMULATED)" if v.opened else "Paper account not open (python -m desk paper open)"]
        if v.opened:
            lines.append(f"  equity {v.equity:.2f}, cash {v.cash:.2f}, deposits {v.deposits:.2f}, fees {v.fees:.2f}{', HALTED: ' + v.halt_reason if v.halted else ''}")
            for p in v.positions.values():
                lines.append(f"  {p.ticket_id} {p.instrument} {p.units.normalize():f} units, entry {p.entry_price:.4f}, last {p.last_price:.4f}, stop {p.stop:.4f}")
        lines.append(f"Tickets awaiting the Owner: {', '.join(desk.awaiting_owner()) or 'none'}")
        return "\n".join(lines)
    return _run(go)


def cmd_summary(args: argparse.Namespace) -> int:
    def go():
        desk = _desk()
        text = desk.summary()
        if args.record:
            desk.ledger.record_message(text, desk.now)
        return text
    return _run(go)


def cmd_paper(args: argparse.Namespace) -> int:
    from datetime import datetime, timezone

    from desk import account, sources
    from desk.ledger import Ledger, LedgerError

    now = datetime.now(timezone.utc)
    ledger = Ledger(sources.ledger_dir() / "ledger.jsonl")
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
    sub.add_parser("status", help="the desk's state (simulated)").set_defaults(func=cmd_status)
    sub.add_parser("demo", help="a demo trade simulation on its own ledger with demo limits").set_defaults(func=cmd_demo)
    sm = sub.add_parser("summary", help="the DESK_SUMMARY from the ledger")
    sm.add_argument("--record", action="store_true", help="also store it in the ledger")
    sm.set_defaults(func=cmd_summary)
    data = sub.add_parser("data", help="read-only market and social data")
    data.add_argument("what", choices=["scan", "market", "social"])
    data.add_argument("instrument", nargs="?")
    data.set_defaults(func=cmd_data)
    cyc = sub.add_parser("cycle", help="(Desk Lead) housekeeping and desk state at the start of a cycle")
    cyc.add_argument("action", choices=["start"])
    cyc.set_defaults(func=cmd_cycle)
    sub.add_parser("record", help="(Desk Lead) store one message read from stdin").set_defaults(func=cmd_record)
    tri = sub.add_parser("triage", help="(Desk Lead) record a triage decision")
    tri.add_argument("candidate")
    tri.add_argument("decision", choices=["FORWARD", "DROP", "WATCH"])
    tri.add_argument("reason", nargs="+")
    tri.set_defaults(func=cmd_triage)
    rk = sub.add_parser("risk", help="(Risk Officer) run the risk engine on a ticket")
    rk.add_argument("action", choices=["evaluate"])
    rk.add_argument("ticket")
    rk.set_defaults(func=cmd_risk)
    bk = sub.add_parser("broker", help="(Execution) the paper broker")
    bk.add_argument("action", choices=["place", "manage", "close"])
    bk.add_argument("ticket", nargs="?")
    bk.add_argument("reason", nargs="?", choices=["RISK_ORDER", "OWNER_INSTRUCTION"])
    bk.set_defaults(func=cmd_broker)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
