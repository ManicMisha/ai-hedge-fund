"""Machine-readable forms for the three settings the design document leaves as words.

The owner confirmed these forms (stage 4). The examples show the form only,
never a value:

- FEE_MODEL:     "<percent>% per side, minimum <amount>"   e.g. "0.5% per side, minimum 0"
- TRADING_DAY:   "<HH:MM> <IANA timezone>"                 e.g. "00:00 UTC"; each trading day is 24 hours from then
- MIN_LIQUIDITY: "<number> <measure>"                      e.g. "250000 USD 24h volume"; compared with the
                                                            market data's liquidity figure in the same measure
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HUNDRED = Decimal(100)

_FEE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*%\s*per\s+side\s*,\s*minimum\s+\$?\s*(\d+(?:\.\d+)?)\s*$", re.I)
_DAY = re.compile(r"^\s*(\d{1,2}):(\d{2})\s+([A-Za-z_]+(?:/[A-Za-z0-9_+-]+)*)\s*$")
_LEADING = re.compile(r"^\s*\$?\s*(\d[\d,]*(?:\.\d+)?)")


@dataclass(frozen=True)
class FeeModel:
    pct_per_side: Decimal
    minimum: Decimal

    def fee(self, notional: Decimal) -> Decimal:
        return max(notional * self.pct_per_side / HUNDRED, self.minimum)


def parse_fee_model(text: str) -> FeeModel:
    m = _FEE.match(text)
    if not m:
        raise ValueError('FEE_MODEL must read "<percent>% per side, minimum <amount>", e.g. "0.5% per side, minimum 0"')
    return FeeModel(Decimal(m.group(1)), Decimal(m.group(2)))


@dataclass(frozen=True)
class TradingDay:
    start: time
    tz: ZoneInfo

    def start_of_day(self, at: datetime) -> datetime:
        local = at.astimezone(self.tz)
        start = local.replace(hour=self.start.hour, minute=self.start.minute, second=0, microsecond=0)
        if local < start:
            start -= timedelta(days=1)
        return start


def parse_trading_day(text: str) -> TradingDay:
    m = _DAY.match(text)
    if not m:
        raise ValueError('TRADING_DAY must read "<HH:MM> <timezone>", e.g. "00:00 UTC" or "09:30 America/New_York"')
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        raise ValueError("TRADING_DAY start time is not a time of day")
    try:
        tz = ZoneInfo(m.group(3))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"TRADING_DAY timezone {m.group(3)} is not known") from exc
    return TradingDay(time(hour, minute), tz)


def parse_min_liquidity(text: str) -> Decimal:
    m = _LEADING.match(text)
    if not m:
        raise ValueError('MIN_LIQUIDITY must start with a number, e.g. "250000 USD 24h volume"')
    return Decimal(m.group(1).replace(",", ""))
