# AI Hedge Fund

This is a proof of concept for an AI-powered hedge fund. The goal of this project is to explore the use of AI to make trading decisions. This project is for **educational** purposes only and is not intended for real trading or investment.

<img width="2400" height="1460" alt="image" src="https://github.com/user-attachments/assets/e3985623-c226-4c1a-a587-e03fb4eca31e" />


Note: the system does not actually make any trades.

[![Twitter Follow](https://img.shields.io/twitter/follow/virattt?style=social)](https://twitter.com/virattt)

## Disclaimer

This project is for **educational and research purposes only**.

- Not intended for real trading or investment
- No investment advice or guarantees provided
- Creator assumes no liability for financial losses
- Consult a financial advisor for investment decisions
- Past performance does not indicate future results

By using this software, you agree to use it solely for learning purposes.

## FOMO desk (paper trading, in progress)

A five-agent desk that trades crowd-driven momentum on paper while protecting itself from late entries and oversized positions. The specification is [docs/team-design.md](docs/team-design.md). It cannot place a real order, and every figure it shows is simulated. Nothing it produces is financial advice.

```bash
poetry install
poetry run python -m desk check   # which settings are still empty
poetry run python -m desk web     # the desk page at http://localhost:8787
poetry run python -m desk paper open     # open the paper account: first simulated $100 deposit
poetry run python -m desk paper sync     # record settings changes and weekly deposits that are due
poetry run python -m desk paper status   # the paper account (simulated)
poetry run python -m desk demo           # a demo trade simulation on its own ledger, with demo limits
```

Once the settings are in force (past the cooldown), `python -m desk render` writes the five agents to `.claude/agents/`; restart Claude Code, then run **`/desk-cycle`** for one full cycle from scan to reports and **`/desk-summary`** for the desk summary. Data comes from read-only sources you chose: Coinbase Exchange public market data (prices, hourly candles, 24h volume; no key), CoinGecko's free Demo plan (the trending scan) and CryptoPanic's free API (news per coin). Put `COINGECKO_API_KEY` and `CRYPTOPANIC_API_KEY` in `.env` (see `.env.example`) and set `DESK_DATA_MODE=live`. The default, `fixture`, runs on made-up test data in its own ledger, so a cycle is a dry run; `recorded` replays saved API responses. Write MIN_LIQUIDITY as a 24h USD value, e.g. `250000 USD 24h volume`. A guard hook (`desk/guard.py`) lets only the Execution agent reach the paper broker and keeps the other agents to read-only commands, including when you ask the main session directly.

The paper account starts empty, gets a simulated $100 every Monday at 00:00 UTC, and keeps every signal, ticket, decision, approval, fill and exit in a hash-chained ledger at `desk-data/ledger.jsonl` (not in git). A changed setting, including the first ones, takes effect only after `LIMIT_CHANGE_COOLDOWN`. The paper broker refuses any order without the risk engine's approval and your recorded approval.

All 33 settings in `config/desk.yaml` (the design document's 32 plus expected slippage) start empty, and the desk refuses to run until each one is filled in. Fill them in by editing that file; the page updates when you save. More of the desk (risk engine, paper account, agents, approvals, results) arrives stage by stage.

## How to Install

```bash
pipx install aihf
```

(or `uv tool install aihf`, or `pip install aihf` into an environment of your choice)

Then run it from anywhere:

```bash
aihf
```

### API keys

The app asks for keys the first time it needs them and saves them to `~/.hedge-fund/.env` — nothing to configure up front. It needs:

- A [Financial Datasets](https://financialdatasets.ai) API key, for prices, fundamentals, and earnings.
- One model API key for the investor agents. Supported providers: Anthropic, OpenAI, DeepSeek, Google, xAI, Kimi, TypeSafe (Jev).

Keys exported in your shell always win over the saved file.

## How to Run

### Interactive app

```bash
aihf
```

With no arguments, this launches the interactive terminal app. It has two modes:

- **Paper trading** — your funds, each with a ledger of real market days and fake money. Highlight a fund to see what its next run will do; press enter to run it through the next completed session (an approval step shows the exact decision about to execute before anything trades), `s` for its full session history, `h`/`r` for the kill switch. Build a new fund from the same list: strategies, capital, cadence, tickers, and it is live. Every session is appended to a hash-chained ledger in `~/.hedge-fund/paper/<name>/`, so NAV is a track record, not a reset.
- **Backtesting** — replay a fund over history and watch its equity curve draw against its benchmark. Results are saved to `~/.hedge-fund/research/`. Fund definitions live in `~/.hedge-fund/mandates/` and carry no tickers; you pick the universe per backtest.



## Development

```bash
git clone https://github.com/virattt/ai-hedge-fund.git
cd ai-hedge-fund
poetry install
poetry run aihf
poetry run pytest hedge_fund
```

## How to Contribute

1. Fork the repository
2. Create a feature branch
3. Commit your changes
4. Push to the branch
5. Create a Pull Request

**Important**: Please keep your pull requests small and focused. This will make it easier to review and merge.

## Feature Requests

If you have a feature request, please open an [issue](https://github.com/virattt/ai-hedge-fund/issues) and make sure it is tagged with `enhancement`.

## License

This project is licensed under the MIT License - see the LICENSE file for details.
