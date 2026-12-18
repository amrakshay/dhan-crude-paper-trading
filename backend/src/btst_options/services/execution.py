"""Every order BTST Options places, and the leg moves around it.

Three callers -- the trigger watcher (R3 buys, R4 stops), the 09:25 exit (R5)
and nothing else -- share this one module, so there is exactly one place that
reaches `submit_paper_order` for this strategy. Each order:

* is preceded by `registry.is_armed` AND `market_clock.can_execute_continuously`
  for the strategy's own hours. An UNARMED trigger is journalled as what it
  would have done and buys nothing (root CLAUDE.md 3a: arming is a safeguard,
  not a mode);
* is a MARKET order through the ordinary paper engine, so it pays the far
  side of the book and can partially fill (backend CLAUDE.md section 4). There
  is no stop order type; the trigger and the stop are held here, and the gap
  between the trigger and the fill is recorded on every leg, because it is
  the measurement that separates this from the backtest;
* names `strategy_key` -- NIFTY has three claimants -- and
  `product=CARRYFORWARD`, or the options risk desk squares it off at 15:25
  and the overnight hold that IS the strategy never happens;
* has its leg moved to FILLING and COMMITTED before the order is sent, so a
  crash between the two leaves a leg that says an order may exist, which the
  watcher reconciles against the position book, rather than an ARMED leg that
  would buy a second time.

A SELL sells what the POSITION BOOK says is held, never what the leg recorded
at entry: the same guard `btst` and the swing stop monitor make, for the same
reason -- selling shares that are gone opens a short in a strategy that only
ever buys.
"""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Optional

from src.btst_options.services import leg_states as S
from src.btst_options.services import rules
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.btst_options.database.db_models.btst_options_models import EXIT_KIND_STOP, EXIT_KIND_TIME
from src.btst_options.database.db_operations.btst_options_repository import BtstOptionsLegRepository
from src.core.time_utils import utc_now
from src.logging_config import get_logger
from src.strategies.services import market_clock
from src.strategies.services.strategy_definition import StrategyDefinition

logger = get_logger("btst_options.execution")

PRODUCT = "CARRYFORWARD"
Q2 = Decimal("0.01")


@dataclass
class SellResult:
    state: str
    sold: int = 0
    reason: str = ""


def next_trading_day(definition: StrategyDefinition, day: date) -> date:
    """The next weekday the strategy trades. Not holiday-aware: a holiday makes
    the exit one day LATE, which errs towards reporting what is fine (the
    same trade `btst` makes, backend CLAUDE.md 10h)."""
    days = {int(one) for one in definition.market_hours.trading_days}
    one = day + timedelta(days=1)
    while one.weekday() not in days:
        one += timedelta(days=1)
    return one


class LegExecutor:
    def __init__(self, session, definition: StrategyDefinition,
                 parameters: BtstOptionsParameters, book=None):
        self.session = session
        self.definition = definition
        self.p = parameters
        self.book = book
        self.legs = BtstOptionsLegRepository(session)

    # --- seams ----------------------------------------------------------------
    def _order_service(self):
        from src.instruments.database.db_operations.instrument_repository import InstrumentRepository
        from src.orders.database.db_operations.order_repository import OrderRepository
        from src.orders.services.order_service import OrderService
        from src.positions.database.db_operations.position_repository import PositionRepository

        return OrderService(OrderRepository(self.session), InstrumentRepository(self.session),
                            PositionRepository(self.session), book=self.book)

    def is_armed(self) -> bool:
        from src.strategies.services.strategy_registry import get_strategy_registry

        return bool(get_strategy_registry().is_armed(self.definition.key))

    def may_execute(self, now: datetime) -> bool:
        # Index options: not cash, so no closing auction applies.
        return market_clock.can_execute_continuously(self.definition, False, now=now)

    async def held_quantity(self, leg) -> int:
        from src.positions.database.db_operations.position_repository import PositionRepository

        position = await PositionRepository(self.session).get_open_for_security(
            int(leg.portfolio_id), str(leg.security_id)
        )
        return max(int(position.net_quantity or 0), 0) if position is not None else 0

    async def _tick(self, security_id: str) -> Decimal:
        from src.instruments.database.db_operations.instrument_repository import InstrumentRepository

        instrument = await InstrumentRepository(self.session).get_by_security_id(str(security_id))
        tick = getattr(instrument, "tick_size", None)
        return Decimal(str(tick)) if tick else rules.DEFAULT_TICK

    async def _charges(self, *order_ids) -> Optional[Decimal]:
        from src.orders.database.db_operations.order_repository import OrderRepository

        ids = [int(one) for one in order_ids if one]
        if not ids:
            return None
        found = await OrderRepository(self.session).list_charges_for_orders(ids)
        return sum((Decimal(str(row.total_charges or 0)) for row in found.values()), Decimal("0"))

    # --- R3: the buy ------------------------------------------------------------
    async def enter(self, leg, ltp: Decimal, now: datetime) -> str:
        """The trigger traded. Buy, or record exactly why not. Returns the new state."""
        at = utc_now()
        price = f"Rs {ltp} >= trigger Rs {leg.trigger_price}"
        if not self.is_armed():
            await self.legs.move(
                leg, S.NOT_ENTERED, at=at, ltp=ltp, triggered_at=at, trigger_ltp=ltp,
                reason=f"NOT ARMED: {price} at {now:%H:%M:%S}; would have bought "
                       f"{leg.lots} lot(s). Journalled only, nothing placed.",
            )
            await self.session.commit()
            return S.NOT_ENTERED
        if not self.may_execute(now):
            await self.legs.move(
                leg, S.NOT_ENTERED, at=at, ltp=ltp, triggered_at=at, trigger_ltp=ltp,
                reason=f"{price} at {now:%H:%M:%S}, outside continuous trading; not placed.",
            )
            await self.session.commit()
            return S.NOT_ENTERED

        await self.legs.move(leg, S.FILLING, at=at, ltp=ltp, triggered_at=at, trigger_ltp=ltp,
                             reason=f"Triggered: {price} at {now:%H:%M:%S}. Buying.")
        await self.session.commit()

        from src.orders.services.order_service import OrderValidationError

        try:
            order = await self._order_service().submit_paper_order(
                security_id=str(leg.security_id), side="BUY", order_type="MARKET",
                lots=int(leg.lots), portfolio_id=int(leg.portfolio_id),
                strategy_key=self.definition.key, product=PRODUCT,
                reason=(f"BTST Options R3: {leg.option_type} {leg.strike} marked Rs "
                        f"{leg.mark_price} at 09:20 traded {price}."),
            )
        except OrderValidationError as error:
            await self.legs.move(leg, S.NOT_ENTERED, at=utc_now(), ltp=ltp,
                                 reason=f"Triggered, and the BUY was refused: {error}")
            await self.session.commit()
            return S.NOT_ENTERED
        return await self.record_entry(leg, order, ltp)

    async def record_entry(self, leg, order, ltp) -> str:
        filled = int(order.filled_quantity or 0)
        if filled <= 0 or order.average_fill_price is None:
            await self.legs.move(
                leg, S.NOT_ENTERED, at=utc_now(), ltp=ltp, order_id=order.id,
                entry_order_id=order.id,
                reason=f"Triggered; the MARKET BUY filled nothing ({order.status}): no depth.",
            )
            await self.session.commit()
            return S.NOT_ENTERED
        fill = Decimal(str(order.average_fill_price))
        stop = rules.stop_price(fill, self.p, await self._tick(leg.security_id))
        slip = fill - Decimal(str(leg.trigger_price))
        await self.legs.move(
            leg, S.FILLED, at=utc_now(), ltp=ltp, order_id=order.id,
            entry_order_id=order.id, entry_price=fill, entered_at=utc_now(),
            quantity=filled, stop_price=stop,
            exit_due_date=next_trading_day(self.definition, leg.session_date),
            reason=(f"Bought {filled} @ Rs {fill} (Rs {slip:+} vs the trigger); "
                    f"stop Rs {stop}." + ("" if filled == int(leg.lots) * int(leg.lot_size or 0)
                                         else " PARTIAL fill.")),
        )
        await self.session.commit()
        return S.FILLED

    # --- R4 and R5: the sell ----------------------------------------------------
    async def sell(self, leg, *, kind: str, now: datetime, ltp=None,
                   late_minutes: Optional[int] = None) -> SellResult:
        """Sell what is HELD. `kind` is EXIT_KIND_STOP or EXIT_KIND_TIME."""
        held = await self.held_quantity(leg)
        at = utc_now()
        if held <= 0:
            await self.legs.move(
                leg, S.NOT_HELD, at=at, ltp=ltp, exit_kind=kind,
                reason="Nothing is held in the position book for this contract, so "
                       "nothing was sold (closed elsewhere, or never filled).",
            )
            await self.session.commit()
            return SellResult(S.NOT_HELD, 0, "not held")
        sellable = min(held, int(leg.quantity or held))

        from src.orders.services.order_service import OrderValidationError

        why = (f"BTST Options R4 stop: LTP Rs {ltp} <= stop Rs {leg.stop_price}"
               if kind == EXIT_KIND_STOP else
               f"BTST Options R5: the {self.p.exit_at:%H:%M} exit for the "
               f"{leg.session_date} {leg.option_type}")
        lot_size = max(int(leg.lot_size or 1), 1)
        try:
            order = await self._order_service().submit_paper_order(
                security_id=str(leg.security_id), side="SELL", order_type="MARKET",
                lots=max(sellable // lot_size, 1), quantity_override=sellable,
                is_close_order=True, portfolio_id=int(leg.portfolio_id),
                strategy_key=self.definition.key, product=PRODUCT, reason=why,
            )
        except OrderValidationError as error:
            return await self._failed(leg, at, ltp, kind, f"The SELL was refused: {error}")

        sold = int(order.filled_quantity or 0)
        if sold <= 0 or order.average_fill_price is None:
            return await self._failed(leg, at, ltp, kind,
                                      f"The MARKET SELL filled nothing ({order.status}).",
                                      order_id=order.id)
        price = Decimal(str(order.average_fill_price))
        entry = Decimal(str(leg.entry_price))
        gross = ((price - entry) * sold).quantize(Q2)
        charges = await self._charges(leg.entry_order_id, order.id)
        fields = dict(
            exit_kind=kind, exit_order_id=order.id, exit_price=price, exited_at=utc_now(),
            gross_pnl=gross, charges=charges,
            net_pnl=(gross - charges).quantize(Q2) if charges is not None else None,
        )
        if sold < sellable:
            return await self._failed(
                leg, at, ltp, kind,
                f"PARTIAL: sold {sold} of {sellable} @ Rs {price}; the rest is still held.",
                order_id=order.id, **fields)
        if kind == EXIT_KIND_STOP:
            state = S.STOPPED
        else:
            state = S.EXITED_LATE if late_minutes else S.EXITED
            fields["exit_delay_minutes"] = int(late_minutes or 0)
        await self.legs.move(
            leg, state, at=at, ltp=ltp, order_id=order.id,
            reason=f"Sold {sold} @ Rs {price}: gross Rs {gross}"
                   + (f", {late_minutes} min late" if late_minutes else "") + ".",
            **fields,
        )
        await self.session.commit()
        return SellResult(state, sold, "sold")

    async def _failed(self, leg, at, ltp, kind, reason, order_id=None, **fields) -> SellResult:
        await self.legs.move(leg, S.FAILED, at=at, ltp=ltp, order_id=order_id,
                             exit_kind=kind, reason=reason, **fields)
        await self.session.commit()
        logger.warning("BTST Options %s %s exit failed: %s", leg.session_date, leg.option_type, reason)
        return SellResult(S.FAILED, 0, reason)

    # --- recovery ------------------------------------------------------------------
    async def reconcile_filling(self, leg, ltp=None) -> str:
        """A FILLING leg left by a crash: the position book says whether it bought."""
        from src.orders.database.db_operations.order_repository import OrderRepository  # noqa: F401
        from src.positions.database.db_operations.position_repository import PositionRepository

        position = await PositionRepository(self.session).get_open_for_security(
            int(leg.portfolio_id), str(leg.security_id))
        held = max(int(position.net_quantity or 0), 0) if position is not None else 0
        if held <= 0:
            await self.legs.move(leg, S.NOT_ENTERED, at=utc_now(), ltp=ltp,
                                 reason="Recovered after a restart: the BUY left no position.")
            await self.session.commit()
            return S.NOT_ENTERED
        fill = Decimal(str(position.average_price))
        stop = rules.stop_price(fill, self.p, await self._tick(leg.security_id))
        await self.legs.move(
            leg, S.FILLED, at=utc_now(), ltp=ltp, entry_price=fill, entered_at=utc_now(),
            quantity=held, stop_price=stop,
            exit_due_date=next_trading_day(self.definition, leg.session_date),
            reason=f"Recovered after a restart from the position book: {held} @ Rs {fill}; stop Rs {stop}.",
        )
        await self.session.commit()
        return S.FILLED
