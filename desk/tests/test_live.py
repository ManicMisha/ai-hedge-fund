"""The live data adapters, run on recorded responses (no network). Recorded values are test data."""

import ast
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

from desk import live, sources
from desk.sources import SourceError

T = datetime(2026, 11, 23, 13, 0, tzinfo=timezone.utc)
KEYS = {"COINGECKO_API_KEY": "k1", "CRYPTOPANIC_API_KEY": "k2"}


def src(env=KEYS, now=T):
    return live.LiveSource(live.RecordedFetcher(), now, env=dict(env))


def test_instruments_are_trending_coins_listed_on_coinbase_in_usd():
    # NOPE is not on Coinbase; TEST-EUR and the delisted OLD-USD are filtered out
    assert src().instruments() == ["TEST-USD", "QUIET-USD"]


def test_market_snapshot_from_coinbase():
    m = src().snapshot("TEST-USD")
    assert m.price.price == D("1.2010") and m.price.as_of == T
    assert m.price.lot_size == D("0.01")
    assert m.price.liquidity == D("2100000") * D("1.2010")  # 24h traded value in USD
    assert len(m.candles) == live.CANDLES
    assert [c.start for c in m.candles] == sorted(c.start for c in m.candles)  # oldest first
    c = m.candles[-1]
    assert c.low <= min(c.open, c.close) <= max(c.open, c.close) <= c.high


def test_unknown_or_offline_product_is_a_source_error():
    with pytest.raises(SourceError, match="not an online Coinbase USD product"):
        src().snapshot("OLD-USD")
    with pytest.raises(SourceError, match="not an online Coinbase USD product"):
        src().snapshot("NOPE-USD")


def test_rate_limit_is_a_source_error_not_a_crash():
    with pytest.raises(SourceError, match="429"):
        src().snapshot("QUIET-USD")


def test_social_counts_news_posts_in_the_last_12_hours():
    s = src().social("TEST-USD")
    assert len(s.mentions_per_hour) == live.SOCIAL_HOURS
    assert sum(s.mentions_per_hour) == 10  # the two-day-old post is outside the window
    assert s.distinct_accounts == 3 and "source0.example" in s.sources
    assert "trending rank: 1" in s.notes
    assert "news posts, not social-media mentions" in s.source


@pytest.mark.parametrize("missing", ["COINGECKO_API_KEY", "CRYPTOPANIC_API_KEY"])
def test_a_missing_key_is_named_and_never_guessed(missing):
    env = {k: v for k, v in KEYS.items() if k != missing}
    s = src(env)
    with pytest.raises(SourceError, match=missing):
        s.instruments() if missing == "COINGECKO_API_KEY" else s.social("TEST-USD")


def test_placeholder_key_from_env_example_counts_as_missing():
    with pytest.raises(SourceError, match="COINGECKO_API_KEY"):
        src({**KEYS, "COINGECKO_API_KEY": "your-coingecko-api-key"}).instruments()


def test_keys_never_appear_in_recorded_file_names():
    name = live.recorded_name(f"{live.CRYPTOPANIC}/posts/", {"auth_token": "SECRET", "currencies": "TEST"})
    assert "SECRET" not in name


def test_no_recording_behaves_like_an_outage():
    with pytest.raises(SourceError, match="no recorded response"):
        src().snapshot("TEST-USD").__class__ and live.RecordedFetcher().get("https://api.exchange.coinbase.com/products/X-USD/ticker")


def test_adapters_only_ever_read():
    """No POST, PUT, PATCH or DELETE anywhere in the data code, and every request is a GET."""
    for mod in (live, sources):
        tree = ast.parse(Path(mod.__file__).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value.upper() not in ("POST", "PUT", "PATCH", "DELETE"), mod.__name__
            if isinstance(node, ast.keyword) and node.arg == "method":
                assert isinstance(node.value, ast.Constant) and node.value.value == "GET"
    assert not any(n.startswith(("post", "send", "reply", "vote", "like", "follow")) for n in dir(live.LiveSource))


def test_live_fetcher_turns_http_errors_into_source_errors(monkeypatch):
    import urllib.error
    import urllib.request

    def boom(req, timeout):
        assert req.get_method() == "GET"
        raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    with pytest.raises(SourceError, match="429.*rate-limited"):
        live.LiveFetcher().get("https://api.exchange.coinbase.com/products")


def test_load_env_reads_dotenv_without_overriding(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text("# comment\nCOINGECKO_API_KEY=from-file\nCRYPTOPANIC_API_KEY='quoted'\n", encoding="utf-8")
    monkeypatch.setenv("COINGECKO_API_KEY", "from-shell")
    monkeypatch.delenv("CRYPTOPANIC_API_KEY", raising=False)
    live.load_env(f)
    import os
    assert os.environ["COINGECKO_API_KEY"] == "from-shell" and os.environ["CRYPTOPANIC_API_KEY"] == "quoted"


# --- modes ------------------------------------------------------------------------------

def test_modes_and_their_ledgers(monkeypatch, tmp_path):
    monkeypatch.setenv("DESK_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DESK_DATA_MODE", "fixture")
    assert isinstance(sources.market_source(T), sources.FixtureSource) and sources.ledger_dir() == tmp_path / "fixture"
    monkeypatch.setenv("DESK_DATA_MODE", "recorded")
    assert isinstance(sources.market_source(T), live.LiveSource) and sources.ledger_dir() == tmp_path / "fixture"
    monkeypatch.setenv("DESK_DATA_MODE", "live")
    assert sources.ledger_dir() == tmp_path  # only live mode touches the paper account's ledger
    monkeypatch.setenv("DESK_DATA_MODE", "anything")
    with pytest.raises(SourceError):
        sources.data_mode()


def test_a_live_snapshot_feeds_the_risk_engine_shape():
    from desk.risk import LivePrice

    p = src().snapshot("TEST-USD").price
    assert isinstance(p, LivePrice) and p.liquidity is not None and p.lot_size > 0


def test_real_coinbase_responses_recorded_in_stage_6_parse():
    """Responses recorded from the live Coinbase API on 2026-12-27 (real format, real values)."""
    d = live.RECORDED_DIR / "coinbase-live-sample"
    s = live.LiveSource(live.RecordedFetcher(d), datetime(2026, 12, 27, 21, 15, tzinfo=timezone.utc), env=dict(KEYS))
    assert set(s.products()) == {"SOL-USD", "BTC-USD"}  # the non-USD product is filtered out
    m = s.snapshot("SOL-USD")
    assert m.price.price > 0 and m.price.liquidity > 0 and m.price.lot_size > 0
    assert len(m.candles) == live.CANDLES and m.candles[0].start < m.candles[-1].start


def test_real_coingecko_trending_response_parses():
    """CoinGecko /search/trending recorded live on 2026-12-28 (real format)."""
    s = live.LiveSource(live.RecordedFetcher(live.RECORDED_DIR / "coinbase-live-sample"), T, env=dict(KEYS))
    items = s.trending()
    assert items and all("symbol" in i for i in items)
    assert set(s.instruments()) <= {"SOL-USD", "BTC-USD"}
