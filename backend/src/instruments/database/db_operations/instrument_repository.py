"""Instrument master data access."""
from datetime import date
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.base_repository import BaseRepository
from src.instruments.database.db_models.instrument_model import Instrument
from src.logging_config import get_logger

logger = get_logger("instruments.repository")


class InstrumentRepository(BaseRepository[Instrument]):
    def __init__(self, session: AsyncSession):
        super().__init__(session, Instrument)

    async def get_by_security_id(self, security_id: str) -> Optional[Instrument]:
        result = await self.session.execute(
            select(Instrument).where(Instrument.security_id == security_id)
        )
        return result.scalar_one_or_none()

    async def get_many_by_security_ids(
        self, security_ids: Sequence[str]
    ) -> List[Instrument]:
        """Batched, because the Options Trader ingests ~69,000 NSE option rows
        and SQLite refuses a statement with more than 32,766 bound parameters.
        Before 2026-11-24 the largest refresh was ~1,700 rows and one IN clause
        was fine."""
        ids = list(dict.fromkeys(security_ids))
        if not ids:
            return []
        found: List[Instrument] = []
        for start in range(0, len(ids), self.IN_CLAUSE_BATCH):
            result = await self.session.execute(
                select(Instrument).where(
                    Instrument.security_id.in_(ids[start:start + self.IN_CLAUSE_BATCH])
                )
            )
            found.extend(result.scalars().all())
        return found

    IN_CLAUSE_BATCH = 5000

    async def list_by_symbols(
        self, underlying_symbols: Sequence[str], exchange_segment: Optional[str] = None
    ) -> List[Instrument]:
        """Every row for these underlyings, in one query.

        The rotation resolves 500 symbols to security ids before a bar refresh;
        a query per symbol would be 500 round trips.
        """
        symbols = list(dict.fromkeys(underlying_symbols))
        if not symbols:
            return []
        query = select(Instrument).where(Instrument.underlying_symbol.in_(symbols))
        if exchange_segment is not None:
            query = query.where(Instrument.exchange_segment == exchange_segment)
        result = await self.session.execute(
            query.order_by(Instrument.underlying_symbol.asc())
        )
        return list(result.scalars().all())

    async def has_active_options(self, underlying_symbol: str, today: date, within_days: int) -> bool:
        """Is any active index option on this underlying expiring in the window?"""
        from datetime import timedelta

        result = await self.session.execute(
            select(Instrument.id).where(
                Instrument.underlying_symbol == underlying_symbol,
                Instrument.instrument_type == "OPTIDX",
                Instrument.is_active.is_(True),
                Instrument.expiry_date >= today,
                Instrument.expiry_date <= today + timedelta(days=within_days),
            ).limit(1)
        )
        return result.first() is not None

    async def list_expiries(
        self, underlying_symbol: str, instrument_type: str, on_or_after: Optional[date] = None
    ) -> List[date]:
        """Distinct expiry dates, ascending."""
        query = (
            select(Instrument.expiry_date)
            .where(
                Instrument.underlying_symbol == underlying_symbol,
                Instrument.instrument_type == instrument_type,
                Instrument.expiry_date.is_not(None),
            )
            .distinct()
            .order_by(Instrument.expiry_date.asc())
        )
        if on_or_after is not None:
            query = query.where(Instrument.expiry_date >= on_or_after)
        result = await self.session.execute(query)
        return [row for row in result.scalars().all() if row is not None]

    async def list_chain(
        self, underlying_symbol: str, expiry_date: date
    ) -> List[Instrument]:
        """Every option contract for one expiry, ordered by strike then type."""
        result = await self.session.execute(
            select(Instrument)
            .where(
                Instrument.underlying_symbol == underlying_symbol,
                Instrument.expiry_date == expiry_date,
                Instrument.option_type.is_not(None),
            )
            .order_by(Instrument.strike_price.asc(), Instrument.option_type.asc())
        )
        return list(result.scalars().all())

    async def option_underlyings(
        self, underlying_symbols: Sequence[str], exchange_segment: str
    ) -> Dict[str, int]:
        """{underlying: lot size} for every name with an ACTIVE option row.

        One grouped query for the Options Trader's picker. A name whose
        options were all deactivated (it left F&O, or the strategy is off and
        a refresh dropped them) is simply absent rather than offered empty.
        """
        symbols = list(dict.fromkeys(underlying_symbols))
        if not symbols:
            return {}
        result = await self.session.execute(
            select(Instrument.underlying_symbol, func.max(Instrument.lot_size))
            .where(
                Instrument.underlying_symbol.in_(symbols),
                Instrument.exchange_segment == exchange_segment,
                Instrument.option_type.is_not(None),
                Instrument.is_active.is_(True),
            )
            .group_by(Instrument.underlying_symbol)
        )
        return {str(symbol): int(lot or 0) for symbol, lot in result.all()}

    async def find_cash_row(
        self, underlying_symbol: str, exchange_segment: str
    ) -> Optional[Instrument]:
        """The underlying's own cash row (its spot price), if ingested."""
        result = await self.session.execute(
            select(Instrument)
            .where(
                Instrument.underlying_symbol == underlying_symbol,
                Instrument.exchange_segment == exchange_segment,
                Instrument.option_type.is_(None),
                Instrument.expiry_date.is_(None),
                Instrument.is_active.is_(True),
            )
            .limit(1)
        )
        return result.scalars().first()

    async def list_futures(
        self, underlying_symbol: str, futures_instrument_type: str, on_or_after: Optional[date] = None
    ) -> List[Instrument]:
        query = (
            select(Instrument)
            .where(
                Instrument.underlying_symbol == underlying_symbol,
                Instrument.instrument_type == futures_instrument_type,
            )
            .order_by(Instrument.expiry_date.asc())
        )
        if on_or_after is not None:
            query = query.where(Instrument.expiry_date >= on_or_after)
        result = await self.session.execute(query)
        return list(result.scalars().all())

    async def list_strikes(self, underlying_symbol: str, expiry_date: date) -> List[Decimal]:
        result = await self.session.execute(
            select(Instrument.strike_price)
            .where(
                Instrument.underlying_symbol == underlying_symbol,
                Instrument.expiry_date == expiry_date,
                Instrument.option_type.is_not(None),
            )
            .distinct()
            .order_by(Instrument.strike_price.asc())
        )
        return [value for value in result.scalars().all() if value is not None]

    async def count_all(self) -> int:
        result = await self.session.execute(select(func.count(Instrument.id)))
        return result.scalar_one()

    async def last_refreshed_at(self):
        result = await self.session.execute(select(func.max(Instrument.refreshed_at)))
        return result.scalar_one_or_none()

    async def count_active(self, exchange_segment: Optional[str] = None) -> int:
        """Active rows, optionally in one segment.

        Separate from `count_all` on purpose: `count_all` is every row this
        master has ever carried, including the contracts
        `deactivate_missing` retired. An operator asking "how much of the
        universe can this strategy resolve" means the live ones.
        """
        query = select(func.count(Instrument.id)).where(Instrument.is_active.is_(True))
        if exchange_segment:
            query = query.where(Instrument.exchange_segment == exchange_segment)
        result = await self.session.execute(query)
        return int(result.scalar_one() or 0)

    async def count_fno_eligible(
        self, exchange_segment: str, symbols: Sequence[str]
    ) -> int:
        """How many of those symbols carry an active F&O-eligible row.

        The F&O set is DERIVED from the master's own FUTSTK rows and is never
        configured (root `CLAUDE.md`), which is what makes this figure worth
        reporting: it is the population the Closing Auction Session rule
        applies to, and it moves when Dhan's master moves.
        """
        if not symbols:
            return 0
        result = await self.session.execute(
            select(func.count(func.distinct(Instrument.underlying_symbol))).where(
                and_(
                    Instrument.exchange_segment == exchange_segment,
                    Instrument.is_active.is_(True),
                    Instrument.fno_eligible.is_(True),
                    Instrument.underlying_symbol.in_(sorted(set(symbols))),
                )
            )
        )
        return int(result.scalar_one() or 0)

    async def upsert_many(self, rows: Iterable[Dict[str, Any]]) -> Dict[str, int]:
        """Insert new contracts and update changed ones.

        Written as select-then-write rather than a dialect-specific upsert
        (ON CONFLICT / ON DUPLICATE KEY) so the same code runs on SQLite and
        MySQL. Row counts here are in the low thousands, so the extra round trip
        is not worth optimising away.
        """
        rows = list(rows)
        if not rows:
            return {"inserted": 0, "updated": 0, "unchanged": 0}

        incoming_ids = [row["security_id"] for row in rows]
        existing = {
            instrument.security_id: instrument
            for instrument in await self.get_many_by_security_ids(incoming_ids)
        }

        inserted = updated = unchanged = 0
        mutable_fields = (
            "exchange_id", "exchange_segment", "segment_code", "instrument_type",
            "underlying_symbol", "underlying_scrip", "trading_symbol", "display_name",
            "expiry_date", "strike_price", "option_type", "lot_size", "tick_size",
            "fno_eligible", "is_active", "refreshed_at",
        )

        for row in rows:
            current = existing.get(row["security_id"])
            if current is None:
                self.session.add(Instrument(**row))
                inserted += 1
                continue

            changed = False
            for field in mutable_fields:
                if field not in row:
                    continue
                if field == "refreshed_at":
                    continue
                if getattr(current, field) != row[field]:
                    setattr(current, field, row[field])
                    changed = True
            current.refreshed_at = row.get("refreshed_at")
            if changed:
                updated += 1
            else:
                unchanged += 1

        await self.session.flush()
        return {"inserted": inserted, "updated": updated, "unchanged": unchanged}

    async def deactivate_missing_for_symbols(
        self, underlying_symbols: Sequence[str], present_security_ids: Sequence[str]
    ) -> int:
        """Deactivate dropped contracts across MANY underlyings, in one query.

        The single-symbol form below is a call per underlying, which is fine
        for a strategy owning one and 500 round trips for a strategy owning a
        universe.
        """
        symbols = list(dict.fromkeys(underlying_symbols))
        if not symbols:
            return 0
        present = set(present_security_ids)
        result = await self.session.execute(
            select(Instrument).where(
                and_(
                    Instrument.underlying_symbol.in_(symbols),
                    Instrument.is_active.is_(True),
                )
            )
        )
        deactivated = 0
        for instrument in result.scalars().all():
            if instrument.security_id not in present:
                instrument.is_active = False
                deactivated += 1
        if deactivated:
            await self.session.flush()
        return deactivated

    async def deactivate_missing(
        self, underlying_symbol: str, present_security_ids: Sequence[str]
    ) -> int:
        """Mark contracts that have dropped out of the master as inactive.

        Expired option series vanish from the master. Their rows are kept (order
        history references them) but flagged inactive so they never get
        subscribed or offered for trading again.
        """
        present = set(present_security_ids)
        result = await self.session.execute(
            select(Instrument).where(
                and_(
                    Instrument.underlying_symbol == underlying_symbol,
                    Instrument.is_active.is_(True),
                )
            )
        )
        deactivated = 0
        for instrument in result.scalars().all():
            if instrument.security_id not in present:
                instrument.is_active = False
                deactivated += 1
        if deactivated:
            await self.session.flush()
        return deactivated
