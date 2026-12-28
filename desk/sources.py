"""Data sources, behind interfaces. Read-only: nothing here posts, replies, likes,
follows or promotes anything, and no source has a method that could.

Modes (DESK_DATA_MODE): "fixture" (the default) is made-up test data in
desk/fixtures/market.json for offline dry runs; "recorded" replays saved API
responses through the live adapters; "live" reads the owner's chosen sources
(desk/live.py). Only live mode writes to the paper account's ledger; the other
two keep their own (desk-data/fixture/), so test trades never mix with it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from desk import REPO_ROOT
from desk.risk import LivePrice

FIXTURE_FILE = REPO_ROOT / "desk" / "fixtures" / "market.json"


class SourceError(Exception):
    """A source is unavailable, rate-limited or has nothing for this instrument. Report it under GAPS."""


@dataclass(frozen=True)
class Candle:
    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class MarketSnapshot:
    instrument: str
    price: LivePrice
    candles: tuple[Candle, ...]
    source: str


@dataclass(frozen=True)
class SocialSnapshot:
    instrument: str
    as_of: datetime
    mentions_per_hour: tuple[int, ...]  # oldest first
    distinct_accounts: int
    sources: tuple[str, ...]
    notes: str
    source: str


class MarketSource(Protocol):
    def instruments(self) -> list[str]: ...
    def snapshot(self, instrument: str) -> MarketSnapshot: ...


class SocialSource(Protocol):
    def snapshot(self, instrument: str) -> SocialSnapshot: ...


def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class FixtureSource:
    """Recorded test data. Every figure is labelled FIXTURE; none is a real price."""

    name = "FIXTURE (recorded test data, not market data)"

    def __init__(self, path: Path = FIXTURE_FILE, now: datetime | None = None) -> None:
        self.data = json.loads(path.read_text(encoding="utf-8"))
        self.now = now

    def instruments(self) -> list[str]:
        return sorted(self.data["instruments"])

    def _item(self, instrument: str) -> dict:
        try:
            return self.data["instruments"][instrument]
        except KeyError as exc:
            raise SourceError(f"{self.name} has no data for {instrument}") from exc

    def _shift(self, t: datetime) -> datetime:
        """Recorded times are moved so the recording ends now: a dry run sees fresh data."""
        if self.now is None:
            return t
        return t + (self.now - _dt(self.data["recorded_at"]))

    def snapshot(self, instrument: str) -> MarketSnapshot:
        m = self._item(instrument)["market"]
        price = LivePrice(
            instrument=instrument,
            price=Decimal(m["price"]),
            as_of=self._shift(_dt(m["as_of"])),
            liquidity=Decimal(m["liquidity"]),
            lot_size=Decimal(m["lot_size"]),
        )
        candles = tuple(
            Candle(self._shift(_dt(c[0])), *(Decimal(x) for x in c[1:])) for c in m["candles"]
        )
        return MarketSnapshot(instrument, price, candles, self.name)

    def social(self, instrument: str) -> SocialSnapshot:
        s = self._item(instrument)["social"]
        return SocialSnapshot(instrument, self._shift(_dt(s["as_of"])), tuple(s["mentions_per_hour"]), s["distinct_accounts"],
                              tuple(s["sources"]), s["notes"], self.name)


MODES = ("fixture", "recorded", "live")


def data_mode() -> str:
    """fixture: made-up test data for dry runs. recorded: saved API responses, for adapter
    tests. live: the owner's chosen sources (Coinbase, CoinGecko, CryptoPanic)."""
    mode = os.environ.get("DESK_DATA_MODE", "fixture")
    if mode not in MODES:
        raise SourceError(f"DESK_DATA_MODE must be one of {', '.join(MODES)}, not {mode!r}")
    return mode


def market_source(now: datetime | None = None):
    now = now or datetime.now(timezone.utc)
    mode = data_mode()
    if mode == "fixture":
        return FixtureSource(now=now)
    from desk import live

    if mode == "recorded":
        return live.LiveSource(live.RecordedFetcher(), now, env={"COINGECKO_API_KEY": "recorded", "CRYPTOPANIC_API_KEY": "recorded"})
    live.load_env()
    return live.LiveSource(live.LiveFetcher(), now)


def ledger_dir() -> Path:
    """Fixture runs keep a separate ledger so recorded test data never touches the paper account."""
    from desk.ledger import data_dir

    return data_dir() if data_mode() == "live" else data_dir() / "fixture"
