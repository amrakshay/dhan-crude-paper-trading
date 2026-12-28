"""What the 09:20 mark reads from Dhan, and nothing it could send.

Two reads, both through clients that already exist and URLs already on the
allowlist (root CLAUDE.md section 1). This module adds no Dhan URL:

  the option chain   `/optionchain`, through the SAME client instance the
                     Options Trader page uses (`chain_view_service`), so the
                     3-second rate limit is honoured across the whole process.
  the session check  `/charts/intraday`, NIFTY's own 1-minute bars for today.
                     `market_clock` has no holiday list, and the chain answers
                     on a holiday with the last session's prices -- which
                     would mark, arm and never trigger, harmlessly but falsely.
                     A day NSE traded has a 09:15 bar; a holiday has none.

Both are injected into the marker as plain callables, so tests and the parity
replay (Phase 5) can hand it a recorded day instead.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import List, Optional

from src.core.time_utils import IST
from src.logging_config import get_logger
from src.strategies.services.strategy_definition import StrategyDefinition

logger = get_logger("btst_options.market_data")

INDEX_SEGMENT = "IDX_I"


def last_traded_on(row, day: date) -> bool:
    """Did this contract trade on `day`, by the EXCHANGE's last-trade time?

    `row["ts"]` is when WE received a packet, which proves nothing: a
    reconnect on a holiday delivers the last session's quote stamped now. On
    2026-12-25 the exit sold a leg into exactly that. `ltt` is 0 until the
    first trade of the day (checked against the live feed before the open on
    2026-12-28), so zero or missing is a no.
    """
    try:
        ltt = int((row or {}).get("ltt") or 0)
        return ltt > 0 and datetime.fromtimestamp(ltt, IST).date() == day
    except (TypeError, ValueError, OverflowError, OSError):
        return False


@dataclass(frozen=True)
class ChainQuote:
    """One option leg from the chain at the mark. Money as Decimal."""

    security_id: str
    option_type: str          # CE / PE
    strike: Decimal
    last_price: Optional[Decimal]


@dataclass(frozen=True)
class ChainRead:
    quotes: List[ChainQuote]
    spot: Optional[Decimal]
    at: datetime              # naive UTC, when it was read


def _decimal(value) -> Optional[Decimal]:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except Exception:  # noqa: BLE001 - a malformed number is simply absent
        return None
    return number if number.is_finite() else None


def index_scrip(definition: StrategyDefinition, underlying: str) -> int:
    """The IDX_I id `/optionchain` wants for this index (NIFTY is 13, not 26000)."""
    table = definition.module_section("options").get("index_underlyings") or {}
    for symbol, scrip in table.items():
        if str(symbol).upper() == underlying.upper():
            return int(scrip)
    raise LookupError(
        f"{definition.key}: options.index_underlyings has no id for {underlying}"
    )


async def fetch_chain(definition: StrategyDefinition, underlying: str, expiry: date) -> ChainRead:
    """One snapshot of one expiry's chain. Raises on any failure; the marker
    decides what a failure means."""
    from src.core.time_utils import utc_now
    from src.options.services.chain_view_service import _chain_client

    client = _chain_client()
    if not client.has_credentials():
        raise RuntimeError("No Dhan credentials: the option chain cannot be read")
    snapshot = await client.fetch_option_chain(
        index_scrip(definition, underlying), INDEX_SEGMENT, expiry.isoformat()
    )
    quotes = []
    for strike, option_type, leg in snapshot.legs():
        if not leg.security_id:
            continue
        quotes.append(ChainQuote(
            security_id=str(leg.security_id),
            option_type=str(option_type).upper(),
            strike=_decimal(strike),
            last_price=_decimal(leg.last_price),
        ))
    return ChainRead(quotes=quotes, spot=_decimal(snapshot.underlying_last_price), at=utc_now())


async def session_traded(definition: StrategyDefinition, underlying: str,
                         day: date, now: datetime) -> Optional[bool]:
    """Did the index trade today? True, False, or None when it could not be asked.

    None is NOT a no: a check that failed must not cancel a trading day. The
    marker proceeds on None, and the worst case of proceeding on a holiday is
    two legs that never trigger.
    """
    from src.market.services.dhan_charts_client import DhanChartsClient

    reference = definition.reference_instrument("regime_index")
    if reference is None:
        return None
    client = DhanChartsClient()
    if not client.has_credentials():
        return None
    start = datetime(day.year, day.month, day.day, 9, 15)
    try:
        candles = await client.fetch_intraday(
            reference.security_id, reference.exchange_segment, reference.instrument,
            1, start, start + timedelta(days=1),
        )
    except Exception as error:  # noqa: BLE001 - reported, and None means "proceed"
        logger.warning(
            "Could not ask whether %s traded on %s (%s); marking anyway.",
            underlying, day, type(error).__name__,
        )
        return None
    return any(datetime.fromtimestamp(one.time, IST).date() == day for one in candles)
