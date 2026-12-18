"""The 09:20 mark: R1 and R2, and the sizing of D5. Places NO order.

Two halves, kept apart on purpose:

  `read_market`   ONE read of the market for the whole strategy -- the
                  expiry, the session check and one chain snapshot. Shared by
                  every portfolio, because two portfolios marking two chain
                  snapshots a few seconds apart would arm two different
                  triggers for the same rule.
  `MarkService`   per portfolio: journal the session and every candidate,
                  size the lots from THIS portfolio's equity, and write two
                  legs -- ARMED, or the reason they will not trade today.

Every leg gets a row, including the ones that will never trade, so "why did
nothing happen on Thursday" is a query, not an investigation.
"""
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Awaitable, Callable, Dict, List, Optional

from src.btst_options.database.db_models.btst_options_models import (
    RUN_MARK,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_SKIPPED,
)
from src.btst_options.database.db_operations.btst_options_repository import (
    BtstOptionsCandidateRepository,
    BtstOptionsLegRepository,
    BtstOptionsSessionRepository,
)
from src.btst_options.services import leg_states as S
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.btst_options.services.market_data import ChainRead
from src.btst_options.services.rules import (
    SIDES,
    Candidate,
    RuleError,
    choose_expiry,
    choose_strike,
    is_expiry_day,
    lots_for,
    trigger_price,
)
from src.core.time_utils import utc_now
from src.logging_config import get_logger
from src.strategies.services.strategy_definition import StrategyDefinition

logger = get_logger("btst_options.marker")

ChainFetcher = Callable[[date], Awaitable[ChainRead]]
SessionCheck = Callable[[date], Awaitable[Optional[bool]]]


@dataclass
class MarketRead:
    """Everything the mark knew, read once for every portfolio."""

    today: date
    started_at: datetime                   # naive UTC
    expiry: Optional[date] = None
    is_expiry_day: Optional[bool] = None
    session_open: Optional[bool] = None    # None: could not be asked
    chain: Optional[ChainRead] = None
    failure: Optional[str] = None          # set => MARK_FAILED
    contracts: Dict[str, object] = field(default_factory=dict)  # security id -> Instrument


@dataclass
class MarkOutcome:
    portfolio_id: int
    status: str
    armed: int = 0
    lots: int = 0
    detail: str = ""


async def read_market(
    session,
    parameters: BtstOptionsParameters,
    today: date,
    fetch_chain: ChainFetcher,
    check_session: SessionCheck,
    attempts: int = 3,
) -> MarketRead:
    """Expiry from the master, then the session check, then one chain read.

    A chain read is retried a few times before the mark is called failed: a
    single transient error at 09:20 would otherwise cost the whole day, and
    the mark's window is too short for the scheduler's 15-minute retry.
    """
    from src.instruments.database.db_operations.instrument_repository import InstrumentRepository

    read = MarketRead(today=today, started_at=utc_now())
    instruments = InstrumentRepository(session)
    expiries = await instruments.list_expiries(parameters.underlying, "OPTIDX", on_or_after=today)
    try:
        read.expiry = choose_expiry(expiries, today, parameters)
    except RuleError as error:
        read.failure = f"{error}. Refresh the instrument master."
        return read
    read.is_expiry_day = is_expiry_day(expiries, today)

    read.session_open = await check_session(today)
    if read.session_open is False:
        return read

    last_error = None
    for _ in range(max(1, attempts)):
        try:
            read.chain = await fetch_chain(read.expiry)
            break
        except Exception as error:  # noqa: BLE001 - classified below
            last_error = error
            logger.warning("BTST Options chain read failed (%s); retrying", type(error).__name__)
    if read.chain is None:
        read.failure = (
            f"The {parameters.underlying} {read.expiry} option chain could not be read "
            f"({type(last_error).__name__ if last_error else 'no answer'})"
        )
        return read

    contracts = await instruments.list_chain(parameters.underlying, read.expiry)
    read.contracts = {one.security_id: one for one in contracts if one.is_active}
    return read


class MarkService:
    def __init__(self, session, definition: StrategyDefinition,
                 parameters: BtstOptionsParameters, book=None):
        self.session = session
        self.definition = definition
        self.parameters = parameters
        self.book = book
        self.sessions = BtstOptionsSessionRepository(session)
        self.candidates = BtstOptionsCandidateRepository(session)
        self.legs = BtstOptionsLegRepository(session)

    async def _equity(self, portfolio_id: int) -> Optional[Decimal]:
        from src.portfolios.services.balance_service import BalanceService

        balance = await BalanceService(self.session, book=self.book).balance_for(portfolio_id)
        return balance.equity

    async def mark_portfolio(self, portfolio_id: int, read: MarketRead) -> MarkOutcome:
        p = self.parameters
        base = dict(
            strategy_key=self.definition.key, portfolio_id=portfolio_id,
            session_date=read.today, run_kind=RUN_MARK, started_at=read.started_at,
            completed_at=utc_now(), expiry_date=read.expiry,
            is_expiry_day=read.is_expiry_day, parameters_json=_parameters_json(p),
        )

        # --- the day will not trade at all --------------------------------
        if read.session_open is False:
            return await self._no_trade(
                portfolio_id, read, base, STATUS_SKIPPED, S.NO_SESSION,
                f"{p.underlying} did not trade on {read.today} (no 09:15 bar): a holiday.",
            )
        if read.failure:
            return await self._no_trade(
                portfolio_id, read, base, STATUS_FAILED, S.MARK_FAILED, read.failure,
            )

        equity = await self._equity(portfolio_id)
        lots = lots_for(equity, p)
        chain = read.chain
        record = await self.sessions.create(
            **base, status=STATUS_COMPLETED, chain_at=chain.at, spot=chain.spot,
            equity=equity, lots=lots,
            message=f"Marked the {read.expiry} expiry"
            + (" (today is an expiry day: next week's contract)" if read.is_expiry_day else "")
            + f"; {lots} lot(s) on equity {equity}.",
        )

        # The MASTER says what a security id is -- its strike and its side. The
        # chain's own strike key is a float, and a quote whose id the master
        # does not know is not something an order could be placed for.
        candidates = []
        for quote in chain.quotes:
            contract = read.contracts.get(quote.security_id)
            if contract is None or contract.option_type not in SIDES:
                continue
            candidates.append(Candidate(
                security_id=quote.security_id, option_type=contract.option_type,
                strike=Decimal(str(contract.strike_price)), price=quote.last_price,
            ))
        armed = 0
        rows = []
        for side in SIDES:
            choice = choose_strike(candidates, side, chain.spot, p)
            chosen_id = choice.candidate.security_id if choice.candidate else None
            in_range = {one.security_id for one in choice.in_range}
            rows.extend(
                {"session_id": record.id, "option_type": side, "security_id": one.security_id,
                 "strike": one.strike, "price": one.price,
                 "in_range": one.security_id in in_range, "chosen": one.security_id == chosen_id}
                for one in candidates if one.option_type == side
            )
            armed += await self._write_leg(portfolio_id, record, read, side, choice, lots, equity)
        await self.candidates.add_many(rows)

        return MarkOutcome(portfolio_id, STATUS_COMPLETED, armed=armed, lots=lots,
                           detail=f"{armed} leg(s) armed at {lots} lot(s)")

    async def _write_leg(self, portfolio_id, record, read: MarketRead, side, choice,
                         lots: int, equity) -> int:
        common = dict(
            strategy_key=self.definition.key, portfolio_id=portfolio_id,
            mark_session_id=record.id, session_date=read.today, option_type=side,
            expiry_date=read.expiry, lots=lots, sizing_equity=equity, at=utc_now(),
        )
        if choice.candidate is None:
            await self.legs.create(state=S.NO_STRIKE, reason=choice.reason, **common)
            return 0

        chosen = choice.candidate
        contract = read.contracts[chosen.security_id]
        identity = dict(
            security_id=chosen.security_id,
            display_name=(contract.display_name or contract.trading_symbol or "")[:64],
            strike=chosen.strike, lot_size=int(contract.lot_size),
            mark_price=chosen.price,
            trigger_price=trigger_price(chosen.price, self.parameters, contract.tick_size),
        )
        if lots <= 0:
            await self.legs.create(
                state=S.NO_CAPITAL,
                reason=(
                    f"{choice.reason}; but equity {equity} is below one lot's "
                    f"Rs {self.parameters.capital_per_lot}"
                    if equity is not None else
                    f"{choice.reason}; but the portfolio's equity is withheld "
                    f"(an unmarked position), so it cannot be sized"
                ),
                **common, **identity,
            )
            return 0
        await self.legs.create(
            state=S.ARMED,
            reason=f"{choice.reason}; buy {lots} lot(s) at or above Rs {identity['trigger_price']}",
            **common, **identity,
        )
        return 1

    async def _no_trade(self, portfolio_id, read: MarketRead, base, status, leg_state, reason):
        record = await self.sessions.create(**base, status=status, message=reason[:500])
        for side in SIDES:
            await self.legs.create(
                state=leg_state, reason=reason, strategy_key=self.definition.key,
                portfolio_id=portfolio_id, mark_session_id=record.id,
                session_date=read.today, option_type=side, expiry_date=read.expiry,
                at=utc_now(),
            )
        return MarkOutcome(portfolio_id, status, detail=reason)


def _parameters_json(p: BtstOptionsParameters) -> str:
    return json.dumps({
        "underlying": p.underlying, "markAt": p.mark_at.isoformat(),
        "premiumMin": str(p.premium_min), "premiumMax": str(p.premium_max),
        "premiumTarget": str(p.premium_target), "triggerMultiple": str(p.trigger_multiple),
        "triggerUntil": p.trigger_until.isoformat(), "stopFraction": str(p.stop_fraction),
        "exitAt": p.exit_at.isoformat(), "expiryDay": p.expiry_day,
        "capitalPerLot": str(p.capital_per_lot), "maxLots": p.max_lots,
    })
