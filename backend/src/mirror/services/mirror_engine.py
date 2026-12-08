"""From one real fill to its paper copy (DHAN_MIRROR_PLAN.md section 6).

Called once per `OrderFillState`, strictly one at a time (the stream task owns
a queue), each call in its own session. What it does:

  1. Keeps only NIFTY index options, decided by `SecurityId` against OUR
     instrument master -- never by Dhan's undocumented segment letter.
  2. Copies the INCREASE in the order's traded quantity over what was last
     seen for that Dhan order number, so the stream's repeats and the trade
     book's re-reports are free.
  3. Moves his tracked position for the contract, and splits the fill into an
     EXIT leg, an ENTRY leg, or both when it goes through zero.
  4. For each leg and each portfolio running the strategy: journals it, and if
     ARMED sends the paper MARKET order. An entry found late (the trade book,
     after downtime) is journalled MISSED and not copied (decision 6). An exit
     never sells more than paper holds.
  5. Squares paper to him: anything paper holds that he no longer does is
     closed (decision 5). Paper is never INCREASED to catch him up.

Paper earns its own price -- our book, our spread, our slippage. His price is
recorded beside it; the difference is the measurement.
"""
import asyncio
from dataclasses import dataclass
from datetime import timezone
from decimal import Decimal
from typing import List, Optional, Tuple

from src.core.time_utils import utc_now
from src.logging_config import get_logger
from src.mirror.database.db_models.mirror_models import (
    LEG_ENTRY,
    LEG_EXIT,
    OUTCOME_COPIED,
    OUTCOME_EXPIRED,
    OUTCOME_IGNORED,
    OUTCOME_MISSED,
    OUTCOME_NO_PORTFOLIO,
    OUTCOME_NOT_ARMED,
    OUTCOME_NOTHING_HELD,
    OUTCOME_PARTIAL,
    OUTCOME_REFUSED,
    OUTCOME_SAFETY_CLOSE,
    SOURCE_EXPIRY,
    SOURCE_TRADE_BOOK,
    SOURCE_TRADE_POLL,
    MirrorDhanOrder,
    MirrorFill,
    MirrorPosition,
)
from src.mirror.database.db_operations.mirror_repository import MirrorRepository
from src.mirror.services.order_update_parser import OrderFillState, delta_price

logger = get_logger("mirror.engine")

STRATEGY_KEY = "nse-dhan-mirror"
SAFETY_ORDER_NO = "SAFETY"
ZERO = Decimal("0")


@dataclass
class Leg:
    leg: str                       # ENTRY / EXIT
    quantity: int                  # units, positive
    realized: Optional[Decimal]    # his gross P&L on an EXIT leg


def split_legs(before: int, signed: int) -> List[Tuple[str, int]]:
    """An entry, an exit, or an exit then an entry when the fill goes through zero."""
    if signed == 0:
        return []
    if before == 0 or (before > 0) == (signed > 0):
        return [(LEG_ENTRY, abs(signed))]
    if abs(signed) <= abs(before):
        return [(LEG_EXIT, abs(signed))]
    return [(LEG_EXIT, abs(before)), (LEG_ENTRY, abs(signed) - abs(before))]


def apply_to_position(position: MirrorPosition, side: str, quantity: int,
                      price: Optional[Decimal]) -> List[Leg]:
    """Move his tracked position by one fill; return the legs with his P&L."""
    signed = quantity if side == "BUY" else -quantity
    legs: List[Leg] = []
    for leg, units in split_legs(int(position.net_quantity or 0), signed):
        before = int(position.net_quantity or 0)
        if leg == LEG_EXIT:
            realized = None
            if price is not None and position.average_price is not None:
                per_unit = (price - Decimal(position.average_price)) if before > 0 else (Decimal(position.average_price) - price)
                realized = (per_unit * units).quantize(Decimal("0.01"))
                position.realized_pnl = Decimal(position.realized_pnl or ZERO) + realized
            after = before - units if before > 0 else before + units
            position.net_quantity = after
            if after == 0:
                position.average_price = None
            legs.append(Leg(LEG_EXIT, units, realized))
        else:
            direction = 1 if signed > 0 else -1
            held = abs(before)
            if price is not None:
                if held and position.average_price is not None:
                    position.average_price = (
                        (Decimal(position.average_price) * held + price * units) / (held + units)
                    ).quantize(Decimal("0.0001"))
                elif not held:
                    position.average_price = price
            position.net_quantity = before + direction * units
            legs.append(Leg(LEG_ENTRY, units, None))
    return legs


def _naive_utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value is not None else None


class MirrorEngine:
    def __init__(self, session, book=None, strategy_key: str = STRATEGY_KEY):
        self.session = session
        self.key = strategy_key
        self.repo = MirrorRepository(session)
        if book is None:
            from src.market.services.feed_manager import get_feed_manager

            book = get_feed_manager().book
        self.book = book

    # --- configuration ------------------------------------------------------
    def _definition(self):
        from src.strategies.services.strategy_registry import get_strategy_registry

        return get_strategy_registry().get(self.key)

    def _underlyings(self) -> List[str]:
        definition = self._definition()
        configured = (definition.module_section("mirror").get("underlyings") if definition else None) or ["NIFTY"]
        return [str(one).upper() for one in configured]

    def _book_wait_seconds(self) -> float:
        definition = self._definition()
        value = (definition.module_section("mirror").get("book_wait_seconds") if definition else None)
        return float(value if value is not None else 4)

    def _copy_window_seconds(self) -> float:
        definition = self._definition()
        value = (definition.module_section("mirror").get("copy_window_seconds") if definition else None)
        return float(value if value is not None else 60)

    def _armed(self) -> bool:
        from src.strategies.services.strategy_registry import get_strategy_registry

        return get_strategy_registry().is_armed(self.key)

    # --- collaborators --------------------------------------------------------
    def _instruments(self):
        from src.instruments.database.db_operations.instrument_repository import InstrumentRepository

        return InstrumentRepository(self.session)

    def _positions(self):
        from src.positions.database.db_operations.position_repository import PositionRepository

        return PositionRepository(self.session)

    def _order_service(self):
        from src.orders.database.db_operations.order_repository import OrderRepository
        from src.orders.services.order_service import OrderService

        return OrderService(OrderRepository(self.session), self._instruments(),
                            self._positions(), book=self.book)

    async def _portfolios(self):
        from src.portfolios.database.db_operations.portfolio_repository import PortfolioRepository

        portfolios = await PortfolioRepository(self.session).portfolios_running(self.key)
        return [p for p in portfolios if str(getattr(p, "status", "ACTIVE")).upper() == "ACTIVE"]

    async def instrument_for(self, security_id: str):
        """Ours only if it is an active index option on a mirrored underlying."""
        instrument = await self._instruments().get_by_security_id(str(security_id))
        if instrument is None or not instrument.option_type:
            return None
        if str(instrument.underlying_symbol or "").upper() not in self._underlyings():
            return None
        if str(instrument.instrument_type or "").upper() != "OPTIDX":
            return None
        return instrument

    # --- the one entry point ---------------------------------------------------
    def _looks_mirrored(self, state: OrderFillState) -> bool:
        """Does Dhan's OWN name say this is an option on a mirrored underlying?

        Used only when OUR instrument master does not know the security id, to
        tell "not ours" (ignore silently) from "ours, but the master is stale"
        (journal it and alert). Dhan writes e.g. "NIFTY 08 DEC 25250 PUT";
        "BANKNIFTY ..." must not match "NIFTY".
        """
        name = str(state.symbol or "").upper().split()
        return (len(name) >= 2 and name[0] in self._underlyings()
                and name[-1] in ("CALL", "PUT", "CE", "PE"))

    async def _unknown_contract(self, state: OrderFillState, source: str) -> List[MirrorFill]:
        """A fill on a mirrored underlying that our master does not hold.

        It cannot be copied -- there is no instrument row to trade -- but it
        must not vanish either: a week of Zen fills was dropped silently this
        way before 2026-12-07. Journalled IGNORED once per order, with the
        reason, and alerted.
        """
        seen = await self.repo.get_dhan_order(self.key, state.order_no)
        if seen is not None and state.traded_quantity <= int(seen.traded_quantity):
            return []
        now = utc_now()
        previous = int(seen.traded_quantity) if seen else 0
        if seen is None:
            seen = MirrorDhanOrder(strategy_key=self.key, order_no=state.order_no,
                                   security_id=state.security_id, side=state.side,
                                   traded_quantity=0, last_seen_at=now)
            self.repo.add(seen)
        seen.traded_quantity = state.traded_quantity
        seen.average_price = state.average_price
        seen.last_seen_at = now
        fill = MirrorFill(
            strategy_key=self.key, portfolio_id=None, dhan_order_no=state.order_no,
            dhan_exchange_order_no=state.exchange_order_no, security_id=state.security_id,
            trading_symbol=state.symbol, side=state.side, leg=LEG_ENTRY,
            quantity=state.traded_quantity - previous,
            product=state.product or (state.product_raw or None),
            his_price=state.average_price if previous == 0 else None,
            his_time=_naive_utc(state.his_time_ist), received_at=now, source=source,
            algo_id=state.algo_id, outcome=OUTCOME_IGNORED,
            reason=("Not in this application's instrument master (expired, or the "
                    "master is stale): it cannot be traded or tracked."),
        )
        self.repo.add(fill)
        await self.session.commit()
        await self._alert([fill], force=True)
        return [fill]

    async def apply(self, state: OrderFillState, source: str) -> List[MirrorFill]:
        instrument = await self.instrument_for(state.security_id)
        if instrument is None:
            # Only when OUR master does not know the id at all is Dhan's own name
            # consulted; a contract the master knows to be something else is
            # simply not ours.
            known = await self._instruments().get_by_security_id(str(state.security_id))
            if known is None and self._looks_mirrored(state):
                return await self._unknown_contract(state, source)
            return []

        seen = await self.repo.get_dhan_order(self.key, state.order_no)
        previous_quantity = int(seen.traded_quantity) if seen else 0
        previous_average = Decimal(seen.average_price) if seen and seen.average_price is not None else None
        if state.traded_quantity <= previous_quantity:
            return []                      # a repeat, or the trade book re-reporting
        added = state.traded_quantity - previous_quantity
        his_price = delta_price(previous_quantity, previous_average, state)
        now = utc_now()
        if seen is None:
            seen = MirrorDhanOrder(strategy_key=self.key, order_no=state.order_no,
                                   security_id=state.security_id, side=state.side,
                                   traded_quantity=0, last_seen_at=now)
            self.repo.add(seen)
        seen.traded_quantity = state.traded_quantity
        seen.average_price = state.average_price
        seen.last_seen_at = now

        position = await self.repo.get_position(self.key, state.security_id)
        if position is None:
            position = MirrorPosition(strategy_key=self.key, security_id=state.security_id,
                                      trading_symbol=instrument.trading_symbol,
                                      net_quantity=0, realized_pnl=ZERO)
            self.repo.add(position)
        legs = apply_to_position(position, state.side, added, his_price)

        portfolios = await self._portfolios()
        armed = self._armed()
        fills: List[MirrorFill] = []
        for leg in legs:
            for portfolio in (portfolios or [None]):
                fill = MirrorFill(
                    strategy_key=self.key,
                    portfolio_id=portfolio.id if portfolio is not None else None,
                    dhan_order_no=state.order_no,
                    dhan_exchange_order_no=state.exchange_order_no,
                    security_id=state.security_id,
                    trading_symbol=instrument.trading_symbol,
                    side=state.side, leg=leg.leg, quantity=leg.quantity,
                    product=state.product or (state.product_raw or None),
                    his_price=his_price, his_time=_naive_utc(state.his_time_ist),
                    received_at=now, source=source, algo_id=state.algo_id,
                    his_position_after=int(position.net_quantity),
                    his_realized_pnl=leg.realized,
                    outcome=OUTCOME_NOT_ARMED, reason="",
                )
                self._decide(fill, instrument, armed, portfolio, source)
                self.repo.add(fill)
                fills.append(fill)
        await self.session.commit()

        for fill in fills:
            if fill.outcome == "PENDING":
                await self._copy(fill, instrument)
        if armed:
            fills.extend(await self.square_to_him(portfolios))
        await self.session.commit()
        await self._alert(fills)
        return fills

    def _decide(self, fill: MirrorFill, instrument, armed: bool, portfolio, source: str) -> None:
        lot = int(instrument.lot_size or 0)
        if fill.product not in ("INTRADAY", "CARRYFORWARD"):
            fill.outcome, fill.reason = OUTCOME_IGNORED, f"Product {fill.product or 'unknown'} is not copied."
            return
        if lot <= 0 or fill.quantity % lot:
            fill.outcome, fill.reason = OUTCOME_IGNORED, (
                f"{fill.quantity} units is not a whole number of {lot}-unit lots.")
            return
        fill.lots = fill.quantity // lot
        if not armed:
            fill.outcome, fill.reason = OUTCOME_NOT_ARMED, "Journalled only: the strategy is not armed."
            return
        if portfolio is None:
            fill.outcome, fill.reason = OUTCOME_NO_PORTFOLIO, "No active portfolio runs this strategy."
            return
        if fill.leg == LEG_ENTRY and source in (SOURCE_TRADE_BOOK, SOURCE_TRADE_POLL):
            # Found in the trade book rather than on the stream. FRESH is what
            # decides, not where it was read: an entry found within the copy
            # window is still his trade at nearly his price; one found after a
            # restart or an outage is a price that has moved (decision 6).
            window = self._copy_window_seconds()
            age = None
            if fill.his_time is not None:
                age = (fill.received_at - fill.his_time).total_seconds()
            if age is None or age > window:
                found = f"{age:.0f}s" if age is not None else "an unknown time"
                fill.outcome, fill.reason = OUTCOME_MISSED, (
                    f"Found in the trade book {found} after his fill (copy window "
                    f"{window:.0f}s); a late entry is not copied at a price that has moved.")
                return
        fill.outcome, fill.reason = "PENDING", ""

    # --- placing the copy ----------------------------------------------------
    async def _paper_lines(self, portfolio_id: int, security_id: str):
        lines = await self._positions().list_open_lines(int(portfolio_id), str(security_id))
        return [line for line in lines if line.strategy_key == self.key and int(line.net_quantity or 0)]

    async def _ensure_book(self, security_id: str, side: str) -> None:
        from src.market.services.feed_manager import get_feed_manager
        from src.orders.services.fill_simulator import extract_side_levels

        def ready() -> bool:
            row = self.book.get(security_id) or {}
            return bool(extract_side_levels(row.get("depth"), side))

        if ready():
            return
        manager = get_feed_manager()
        pinned = set(manager.pinned_instruments(self.key) or set())
        manager.pin_instruments(self.key, pinned | {security_id})
        await manager.resync()
        loop = asyncio.get_running_loop()
        started = loop.time()
        wait = self._book_wait_seconds()
        while not ready() and loop.time() - started < wait:
            await asyncio.sleep(0.2)

    async def _release_book(self, security_id: str) -> None:
        from src.market.services.feed_manager import get_feed_manager

        manager = get_feed_manager()
        pinned = set(manager.pinned_instruments(self.key) or set())
        if security_id in pinned:
            manager.pin_instruments(self.key, pinned - {security_id})
            await manager.resync()

    async def _copy(self, fill: MirrorFill, instrument) -> None:
        lot = int(instrument.lot_size)
        lots = int(fill.lots or 0)
        is_close = fill.leg == LEG_EXIT
        if is_close:
            held_units = 0
            for line in await self._paper_lines(fill.portfolio_id, fill.security_id):
                if (line.product or None) in (fill.product, None):
                    # An exit SELL closes a long; an exit BUY closes a short.
                    if (fill.side == "SELL") == (int(line.net_quantity) > 0):
                        held_units += abs(int(line.net_quantity))
            lots = min(lots, held_units // lot)
            if lots <= 0:
                fill.outcome, fill.reason = OUTCOME_NOTHING_HELD, "An exit, and paper held nothing to sell."
                return
        reason = (f"Copy of Dhan order {fill.dhan_order_no}: {fill.side} {fill.quantity} "
                  f"{fill.trading_symbol} at {fill.his_price}")
        await self._place(fill, lots, is_close, reason)

    async def _place(self, fill: MirrorFill, lots: int, is_close: bool, reason: str) -> None:
        from src.orders.services.order_service import OrderValidationError

        await self._ensure_book(fill.security_id, fill.side)
        try:
            order = await self._order_service().submit_paper_order(
                security_id=str(fill.security_id), side=fill.side, order_type="MARKET",
                lots=int(lots), is_close_order=is_close, portfolio_id=int(fill.portfolio_id),
                reason=reason[:255], strategy_key=self.key, product=fill.product,
            )
        except OrderValidationError as error:
            # No rollback: validation refuses before anything is written, and a
            # rollback would expire `fill` (backend CLAUDE.md section 2).
            fill.outcome, fill.reason = OUTCOME_REFUSED, f"Paper order refused: {error}"[:500]
            await self.session.commit()
            return
        finally:
            if not is_close:
                await self._release_book(str(fill.security_id))
        fill.order_id = order.id
        filled = int(order.filled_quantity or 0)
        fill.paper_quantity = filled
        fill.paper_price = order.average_fill_price
        fill.paper_filled_at = order.completed_at or order.last_event_at
        if filled <= 0:
            fill.outcome = OUTCOME_REFUSED
            fill.reason = f"Paper order filled nothing: {order.rejection_reason or order.status}"[:500]
        elif filled < int(fill.quantity):
            fill.outcome = OUTCOME_PARTIAL
            fill.reason = f"Paper filled {filled} of his {fill.quantity}."
        else:
            fill.outcome, fill.reason = OUTCOME_COPIED, "Copied."
        await self.session.commit()

    # --- his contracts that expired with no trade --------------------------------
    async def expire_tracked(self, now, price_provider=None) -> List[MirrorFill]:
        """Close his tracked positions whose contracts have expired.

        An option held to expiry is settled by the exchange, not traded, so no
        fill ever arrives to take it off his book -- without this the page
        would show a dead contract as open for ever. Valued exactly as the
        options risk desk settles PAPER (`expiry_service`): intrinsic value
        against the underlying's OFFICIAL close, due after the margin card's
        `settle_after` on expiry day. When that close is not published yet it
        WAITS and tries on the next pass, never guesses.
        """
        from datetime import datetime, time as dtime

        from src.core.time_utils import IST
        from src.options.services.expiry_service import dhan_closing_price, intrinsic
        from src.options.services.option_margin_service import card_for

        provider = price_provider or dhan_closing_price
        settle_after = card_for(self.key).settle_after
        definition = self._definition()
        scrips = (definition.module_section("options").get("index_underlyings") if definition else None) or {}
        settled: List[MirrorFill] = []
        for position in await self.repo.list_positions(self.key, open_only=True):
            instrument = await self._instruments().get_by_security_id(position.security_id)
            expiry = instrument.expiry_date if instrument is not None else None
            if expiry is None or not instrument.option_type:
                continue
            if not (expiry < now.date() or (expiry == now.date() and now.time() >= settle_after)):
                continue
            close = await provider(instrument.underlying_symbol, "OPTIDX", expiry,
                                   scrips.get(instrument.underlying_symbol))
            if close is None:
                continue
            value = Decimal(str(intrinsic(instrument.option_type, float(instrument.strike_price), float(close))))
            value = value.quantize(Decimal("0.05"))
            net = int(position.net_quantity)
            side = "SELL" if net > 0 else "BUY"
            [leg] = apply_to_position(position, side, abs(net), value)
            fill = MirrorFill(
                strategy_key=self.key, portfolio_id=None, dhan_order_no="EXPIRY",
                security_id=position.security_id, trading_symbol=position.trading_symbol,
                side=side, leg=LEG_EXIT, quantity=abs(net), his_price=value,
                his_time=_naive_utc(datetime.combine(expiry, dtime(15, 30), tzinfo=IST)),
                received_at=utc_now(), source=SOURCE_EXPIRY, his_position_after=0,
                his_realized_pnl=leg.realized, outcome=OUTCOME_EXPIRED,
                reason=(f"Expired {expiry.isoformat()}; settled at intrinsic {value} against "
                        f"{instrument.underlying_symbol}'s official close {close}."),
            )
            self.repo.add(fill)
            settled.append(fill)
        if settled:
            await self.session.commit()
        return settled

    # --- decision 5: paper never holds what he does not --------------------------
    async def square_to_him(self, portfolios) -> List[MirrorFill]:
        made: List[MirrorFill] = []
        for portfolio in portfolios:
            from sqlalchemy import select

            from src.positions.database.db_models.position_model import Position

            result = await self.session.execute(
                select(Position).where(
                    Position.portfolio_id == int(portfolio.id),
                    Position.strategy_key == self.key,
                    Position.is_open.is_(True),
                )
            )
            by_security = {}
            for line in result.scalars().all():
                if int(line.net_quantity or 0):
                    by_security.setdefault(str(line.security_id), []).append(line)
            for security_id, lines in by_security.items():
                his = await self.repo.get_position(self.key, security_id)
                his_net = int(his.net_quantity) if his else 0
                for line in lines:
                    paper = int(line.net_quantity)
                    lot = int(line.lot_size or 1)
                    if his_net == 0 or (his_net > 0) != (paper > 0):
                        excess = abs(paper)
                    else:
                        excess = max(0, abs(paper) - abs(his_net))
                    lots = excess // lot
                    if lots <= 0:
                        continue
                    side = "SELL" if paper > 0 else "BUY"
                    fill = MirrorFill(
                        strategy_key=self.key, portfolio_id=portfolio.id,
                        dhan_order_no=SAFETY_ORDER_NO, security_id=security_id,
                        trading_symbol=line.trading_symbol, side=side, leg=LEG_EXIT,
                        quantity=lots * lot, lots=lots, product=line.product,
                        received_at=utc_now(), source="SAFETY",
                        his_position_after=his_net, outcome=OUTCOME_SAFETY_CLOSE,
                        reason=f"Paper held {paper} units, he holds {his_net}: closed the difference.",
                    )
                    self.repo.add(fill)
                    await self.session.commit()
                    await self._place(fill, lots, True, f"Mirror safety close: {fill.reason}")
                    if fill.outcome in (OUTCOME_COPIED, OUTCOME_PARTIAL):
                        fill.outcome = OUTCOME_SAFETY_CLOSE
                    made.append(fill)
        return made

    # --- alerts ----------------------------------------------------------------
    async def _alert(self, fills: List[MirrorFill], force: bool = False) -> None:
        from src.connections.services.alert_service import AlertService

        worth = fills if force else [
            f for f in fills if f.outcome in (OUTCOME_REFUSED, OUTCOME_MISSED, OUTCOME_SAFETY_CLOSE)]
        if not worth:
            return
        try:
            service = AlertService(self.session)
            for fill in worth:
                await service.raise_alert(
                    kind="HEALTH", severity="WARNING",
                    title=f"Zen mirror: {fill.outcome.replace('_', ' ').lower()}",
                    body=f"{fill.leg} {fill.side} {fill.quantity} {fill.trading_symbol}: {fill.reason}",
                    dedupe_key=f"health|mirror-copy|{fill.id}",
                    strategy_key=self.key,
                )
            await self.session.commit()
        except Exception:  # noqa: BLE001 - an alert must never undo a copy
            logger.exception("Mirror alert could not be raised")
