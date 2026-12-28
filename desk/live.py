"""The owner's chosen data sources (stage 6), read-only:

- Coinbase Exchange public market data: products, ticker, 24-hour stats and
  hourly candles. Prices, liquidity and the lot size come from here, so the
  tradable instruments are Coinbase USD products ("SOL-USD").
- CoinGecko (free Demo plan, key COINGECKO_API_KEY): trending coins, the
  desk's attention scan.
- CryptoPanic (free API, key CRYPTOPANIC_API_KEY): recent news posts per coin,
  for attention counts and catalysts.
- Tracked traders: NONE.

Every adapter only reads. The HTTP layer refuses any method but GET, so no
code path here can post, reply, vote or promote anything. Keys are read from
the environment or the git-ignored .env file and never printed.

Each adapter runs on a Fetcher: LiveFetcher makes real requests; RecordedFetcher
answers from recorded responses in desk/fixtures/recorded/, so tests and dry runs
work offline. Liquidity is the 24-hour traded value in USD (base volume times last
price), so MIN_LIQUIDITY should read like "250000 USD 24h volume".
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from desk import REPO_ROOT
from desk.risk import LivePrice
from desk.sources import Candle, MarketSnapshot, SocialSnapshot, SourceError

COINBASE = "https://api.exchange.coinbase.com"
COINGECKO = "https://api.coingecko.com/api/v3"
CRYPTOPANIC = "https://cryptopanic.com/api/developer/v2"
RECORDED_DIR = REPO_ROOT / "desk" / "fixtures" / "recorded"
USER_AGENT = "fomo-paper-desk/1.0 (read-only)"
MIN_GAP = {"api.exchange.coinbase.com": 0.35, "api.coingecko.com": 0.7, "cryptopanic.com": 0.25}  # seconds between calls, under each published limit
CANDLES = 24  # hourly candles shown to the Analyst
SOCIAL_HOURS = 12


def load_env(path: Path = REPO_ROOT / ".env") -> None:
    """Read KEY=value lines from the git-ignored .env without overriding the real environment."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


# --- fetching ---------------------------------------------------------------------

class Fetcher(Protocol):
    def get(self, url: str, params: dict | None = None, headers: dict | None = None) -> Any: ...


def _strip_secrets(params: dict | None) -> dict:
    return {k: v for k, v in (params or {}).items() if k not in ("auth_token", "x_cg_demo_api_key")}


class LiveFetcher:
    """Real HTTP GET requests. Nothing else: there is no post, put or delete here."""

    def __init__(self, timeout: float = 15.0) -> None:
        self.timeout = timeout
        self._last: dict[str, float] = {}

    def get(self, url: str, params: dict | None = None, headers: dict | None = None) -> Any:
        host = urllib.parse.urlparse(url).hostname or ""
        gap = MIN_GAP.get(host, 0.5) - (time.monotonic() - self._last.get(host, 0.0))
        if gap > 0:
            time.sleep(gap)
        full = url + ("?" + urllib.parse.urlencode(params) if params else "")
        req = urllib.request.Request(full, method="GET", headers={"User-Agent": USER_AGENT, "Accept": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            hint = " (rate-limited)" if exc.code == 429 else " (key missing or refused)" if exc.code in (401, 403) else ""
            raise SourceError(f"{host} answered HTTP {exc.code}{hint} for {urllib.parse.urlparse(url).path}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SourceError(f"{host} is unreachable: {getattr(exc, 'reason', exc)}") from exc
        finally:
            self._last[host] = time.monotonic()
        try:
            return json.loads(body)
        except ValueError as exc:
            raise SourceError(f"{host} returned something that is not JSON for {urllib.parse.urlparse(url).path}") from exc


def recorded_name(url: str, params: dict | None) -> str:
    """The file a recorded response is kept in: host, path and the non-secret parameters."""
    u = urllib.parse.urlparse(url)
    p = _strip_secrets(params)
    tail = ("__" + "_".join(f"{k}-{v}" for k, v in sorted(p.items()))) if p else ""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{u.hostname}{u.path}{tail}").strip("_") + ".json"


class RecordedFetcher:
    """Answers from recorded responses. A request with no recording is a SourceError, as an outage would be."""

    def __init__(self, directory: Path = RECORDED_DIR) -> None:
        self.directory = directory
        self.calls: list[str] = []

    def get(self, url: str, params: dict | None = None, headers: dict | None = None) -> Any:
        name = recorded_name(url, params)
        self.calls.append(name)
        path = self.directory / name
        if not path.exists():
            raise SourceError(f"no recorded response {name}")
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "__http_error__" in data:
            raise SourceError(f"recorded HTTP {data['__http_error__']} for {name}")
        return data


# --- helpers ------------------------------------------------------------------------

def _dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _dec(x: Any) -> Decimal:
    return Decimal(str(x))


def base_of(instrument: str) -> str:
    return instrument.split("-", 1)[0].upper()


# --- the source -----------------------------------------------------------------------

class LiveSource:
    """Coinbase for prices, CoinGecko for the attention scan, CryptoPanic for news. Read-only."""

    name = "LIVE: Coinbase Exchange prices, CoinGecko trending, CryptoPanic news"

    def __init__(self, fetcher: Fetcher, now: datetime | None = None, env: dict | None = None) -> None:
        self.f = fetcher
        self.now = now or datetime.now(timezone.utc)
        self.env = env if env is not None else os.environ
        self._products: dict[str, dict] | None = None

    def _key(self, name: str) -> str:
        key = self.env.get(name, "").strip()
        if not key or key.startswith("your-"):
            raise SourceError(f"{name} is not set. Add it to .env (see .env.example); the desk never asks for it in chat.")
        return key

    # Coinbase ---------------------------------------------------------------------------
    def products(self) -> dict[str, dict]:
        if self._products is None:
            rows = self.f.get(f"{COINBASE}/products")
            if not isinstance(rows, list):
                raise SourceError("Coinbase products list was not a list")
            self._products = {
                r["id"]: r for r in rows
                if r.get("quote_currency") == "USD" and r.get("status") == "online" and not r.get("trading_disabled")
                and not r.get("cancel_only") and not r.get("limit_only") and not r.get("post_only")
            }
        return self._products

    def snapshot(self, instrument: str) -> MarketSnapshot:
        prod = self.products().get(instrument)
        if prod is None:
            raise SourceError(f"{instrument} is not an online Coinbase USD product")
        ticker = self.f.get(f"{COINBASE}/products/{instrument}/ticker")
        stats = self.f.get(f"{COINBASE}/products/{instrument}/stats")
        raw = self.f.get(f"{COINBASE}/products/{instrument}/candles", {"granularity": 3600})
        try:
            price = _dec(ticker["price"])
            as_of = _dt(ticker["time"])
            liquidity = _dec(stats["volume"]) * _dec(stats["last"])  # 24h traded value, USD
            candles = sorted(
                (Candle(datetime.fromtimestamp(int(c[0]), tz=timezone.utc), _dec(c[3]), _dec(c[2]), _dec(c[1]), _dec(c[4]), _dec(c[5])) for c in raw),
                key=lambda c: c.start,
            )[-CANDLES:]
        except (KeyError, TypeError, ValueError, IndexError, ArithmeticError) as exc:
            raise SourceError(f"Coinbase data for {instrument} is not in the expected shape ({exc})") from exc
        live = LivePrice(instrument=instrument, price=price, as_of=as_of, liquidity=liquidity, lot_size=_dec(prod["base_increment"]))
        return MarketSnapshot(instrument, live, tuple(candles), "Coinbase Exchange (live)")

    # CoinGecko ----------------------------------------------------------------------------
    def trending(self) -> list[dict]:
        data = self.f.get(f"{COINGECKO}/search/trending", headers={"x-cg-demo-api-key": self._key("COINGECKO_API_KEY")})
        try:
            return [c["item"] for c in data["coins"]]
        except (KeyError, TypeError) as exc:
            raise SourceError("CoinGecko trending list is not in the expected shape") from exc

    def instruments(self) -> list[str]:
        """Trending coins that are online Coinbase USD products: the scan's candidates."""
        prods = self.products()
        out = []
        for item in self.trending():
            inst = f"{str(item.get('symbol', '')).upper()}-USD"
            if inst in prods and inst not in out:
                out.append(inst)
        return out

    def trending_rank(self, instrument: str) -> int | None:
        for i, item in enumerate(self.trending(), 1):
            if f"{str(item.get('symbol', '')).upper()}-USD" == instrument:
                return i
        return None

    # CryptoPanic ------------------------------------------------------------------------------
    def social(self, instrument: str) -> SocialSnapshot:
        base = base_of(instrument)
        data = self.f.get(f"{CRYPTOPANIC}/posts/", {"auth_token": self._key("CRYPTOPANIC_API_KEY"), "currencies": base, "public": "true"})
        try:
            posts = data["results"]
        except (KeyError, TypeError) as exc:
            raise SourceError("CryptoPanic posts are not in the expected shape") from exc
        start = self.now - timedelta(hours=SOCIAL_HOURS)
        buckets = [0] * SOCIAL_HOURS
        domains: Counter[str] = Counter()
        headlines = []
        for p in posts:
            try:
                at = _dt(p["published_at"])
            except (KeyError, TypeError, ValueError):
                continue
            if not (start <= at <= self.now):
                continue
            buckets[min(SOCIAL_HOURS - 1, int((at - start).total_seconds() // 3600))] += 1
            src = p.get("source") or {}
            domains[src.get("domain") or src.get("title") or "unknown"] += 1
            v = p.get("votes") or {}
            headlines.append(f"{at:%H:%MZ} {str(p.get('title', ''))[:90]} (+{v.get('positive', 0)}/-{v.get('negative', 0)}, important {v.get('important', 0)})")
        rank = self.trending_rank(instrument)
        notes = f"CoinGecko trending rank: {rank or 'not trending'}. Recent headlines: " + (" | ".join(headlines[:5]) or "none in the window")
        return SocialSnapshot(instrument, self.now, tuple(buckets), len(domains), tuple(sorted(domains)), notes,
                              "CryptoPanic news posts per hour (live); counts are news posts, not social-media mentions")
