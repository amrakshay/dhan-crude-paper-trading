"""What the /btst-options page reads. Read-only: nothing here trades.

Three payloads:

* `overview` -- today's two legs with their live price and distance to the
  trigger or stop, the legs held overnight, the money (four figures, never
  one), the journal of recent days, and the performance of closed legs beside
  the backtest's own numbers. Open to any signed-in user: a journal is history.
* `candidates` -- every strike priced at one mark, so "why this strike" is
  answerable later.
* `health` -- ADMIN-ONLY (machinery state and the clock's run list): the
  watcher, the pre-flight, the pins, the scheduled runs, missed sessions.

Honesty rules (frontend CLAUDE.md section 3): an unmeasured figure is `None`,
never 0; a withheld equity says why; timestamps leave as IST with their
offset.
"""
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from src.btst_options.database.db_models.btst_options_models import (
    RUN_CLOSE,
    RUN_EXIT,
    RUN_MARK,
)
from src.btst_options.database.db_operations.btst_options_repository import (
    BtstOptionsCandidateRepository,
    BtstOptionsEventRepository,
    BtstOptionsLegRepository,
    BtstOptionsSessionRepository,
)
from src.btst_options.services import leg_states as S
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.core.time_utils import ist_now, to_ist

STRATEGY_KEY = "nse-btst-options"

# The research result, quoted so the page can put live beside it. Source:
# experiments/sanket-btst-momentum/README.md (1 lot, Rs 0.5/unit slippage a
# side, pessimistic fills). Not a forecast.
BACKTEST = {
    "dev": {"period": "2022-2024", "net": "172000", "t": "2.25", "verdict": "passed"},
    "holdout": {"period": "2025 - Nov 2026", "net": "80000", "t": "0.80", "verdict": "FAILED"},
    "note": (
        "The holdout FAILED its pre-registered bar (t 0.80 against 2.0 needed). "
        "This paper book is the measurement of whether the rules still work; "
        "the backtest is not a forecast of it. Backtest fills are at the "
        "trigger or the stop; live fills pay the book's far side, so live is "
        "expected to be worse by the fill gap shown here."
    ),
}

STATE_HELP = {
    S.ARMED: "Marked at 09:20; buys if the option trades at the trigger today.",
    S.FILLING: "The trigger traded and the BUY is being placed.",
    S.FILLED: "Held. Sold at the stop, or at 09:25 the next trading day.",
    S.FAILED: "An exit did not sell; it is retried and an alert is raised.",
    S.NOT_TRIGGERED: "The trigger never traded before the close.",
    S.NOT_ENTERED: "The trigger traded but nothing was bought (see reason).",
    S.STOPPED: "Sold at the 50% stop (R4).",
    S.EXITED: "Sold at 09:25 the next trading day (R5).",
    S.EXITED_LATE: "Sold after 09:25: later than the rule, by the minutes shown.",
    S.NOT_HELD: "Nothing was held when the exit came, so nothing was sold.",
    S.NO_STRIKE: "Nothing on this side was priced in the range at 09:20.",
    S.NO_CAPITAL: "The portfolio's equity was below one lot's capital.",
    S.NO_SESSION: "The market did not trade (a holiday).",
    S.MARK_FAILED: "The option chain could not be read at 09:20.",
}


def _s(value) -> Optional[str]:
    return None if value is None else str(value)


def _ist(value) -> Optional[str]:
    return None if value is None else to_ist(value).isoformat()


class BtstOptionsServiceError(Exception):
    pass


class BtstOptionsService:
    def __init__(self, session, book=None):
        self.session = session
        self._book = book
        self.legs = BtstOptionsLegRepository(session)
        self.sessions = BtstOptionsSessionRepository(session)

    @property
    def book(self):
        if self._book is None:
            from src.market.services.feed_manager import get_feed_manager

            self._book = get_feed_manager().book
        return self._book

    def _definition(self):
        from src.strategies.services.strategy_registry import get_strategy_registry

        definition = get_strategy_registry().get(STRATEGY_KEY)
        if definition is None:
            raise BtstOptionsServiceError(f"{STRATEGY_KEY} is not a loaded strategy module")
        return definition

    def _ltp(self, security_id) -> Optional[Decimal]:
        row = self.book.get(str(security_id)) if security_id else None
        if not row or not row.get("ltp"):
            return None
        return Decimal(str(row["ltp"]))

    # --- one leg, as the page shows it ----------------------------------------------
    def leg_dict(self, leg) -> Dict[str, Any]:
        live = leg.state in S.WATCHING or leg.state in S.OPEN
        ltp = self._ltp(leg.security_id) if live else None
        level = leg.trigger_price if leg.state in S.WATCHING else leg.stop_price
        distance = None
        if ltp is not None and level:
            distance = str(((ltp - Decimal(str(level))) / Decimal(str(level)) * 100).quantize(Decimal("0.1")))
        unrealised = None
        if leg.state in S.OPEN and ltp is not None and leg.entry_price is not None and leg.quantity:
            unrealised = str(((ltp - Decimal(str(leg.entry_price))) * int(leg.quantity)).quantize(Decimal("0.01")))
        slip = None
        if leg.entry_price is not None and leg.trigger_price is not None:
            slip = str(Decimal(str(leg.entry_price)) - Decimal(str(leg.trigger_price)))
        return {
            "id": leg.id, "portfolioId": leg.portfolio_id, "markSessionId": leg.mark_session_id,
            "sessionDate": leg.session_date.isoformat(), "side": leg.option_type,
            "state": leg.state, "stateHelp": STATE_HELP.get(leg.state), "reason": leg.state_reason,
            "securityId": leg.security_id, "contract": leg.display_name, "strike": _s(leg.strike),
            "expiry": leg.expiry_date.isoformat() if leg.expiry_date else None,
            "lots": leg.lots, "lotSize": leg.lot_size, "quantity": leg.quantity,
            "mark": _s(leg.mark_price), "trigger": _s(leg.trigger_price),
            "triggeredAt": _ist(leg.triggered_at), "triggerLtp": _s(leg.trigger_ltp),
            "entry": _s(leg.entry_price), "enteredAt": _ist(leg.entered_at),
            "fillVsTrigger": slip, "stop": _s(leg.stop_price),
            "exitDue": leg.exit_due_date.isoformat() if leg.exit_due_date else None,
            "exitKind": leg.exit_kind, "exit": _s(leg.exit_price), "exitedAt": _ist(leg.exited_at),
            "exitDelayMinutes": leg.exit_delay_minutes,
            "grossPnl": _s(leg.gross_pnl), "charges": _s(leg.charges), "netPnl": _s(leg.net_pnl),
            "ltp": _s(ltp), "distancePercent": distance,
            "distanceTo": ("trigger" if leg.state in S.WATCHING else "stop") if distance else None,
            "unrealisedPnl": unrealised,
        }

    # --- overview ------------------------------------------------------------------
    async def overview(self, portfolio_id: Optional[int]) -> Dict[str, Any]:
        from src.portfolios.database.db_operations.portfolio_repository import PortfolioRepository
        from src.strategies.services.strategy_registry import get_strategy_registry

        definition = self._definition()
        registry = get_strategy_registry()
        p = BtstOptionsParameters.from_definition(definition)
        portfolios = await PortfolioRepository(self.session).portfolios_running(STRATEGY_KEY)
        ids = [one.id for one in portfolios]
        if portfolio_id not in ids:
            portfolio_id = ids[0] if ids else None

        today = ist_now().date()
        legs = await self.legs.list_recent(STRATEGY_KEY, limit=400)
        mine = [leg for leg in legs if portfolio_id is None or leg.portfolio_id == portfolio_id]
        todays = [self.leg_dict(leg) for leg in mine if leg.session_date == today]
        held = [self.leg_dict(leg) for leg in mine if leg.state in S.OPEN]
        recent_sessions = [one for one in await self.sessions.list_recent(STRATEGY_KEY, limit=120)
                           if portfolio_id is None or one.portfolio_id == portfolio_id]

        return {
            "label": definition.label,
            "strategyKey": STRATEGY_KEY,
            "enabled": registry.is_enabled(STRATEGY_KEY),
            "armed": registry.is_armed(STRATEGY_KEY),
            "portfolios": [{"id": one.id, "name": one.name} for one in portfolios],
            "portfolioId": portfolio_id,
            "money": await self._money(portfolio_id),
            "today": today.isoformat(),
            "todayLegs": todays,
            "heldLegs": held,
            "journal": self._journal(mine, recent_sessions),
            "performance": self._performance(mine),
            "backtest": BACKTEST,
            "rules": self._rules(p),
        }

    async def _money(self, portfolio_id: Optional[int]) -> Optional[Dict[str, Any]]:
        if portfolio_id is None:
            return None
        from src.portfolios.services.balance_service import BalanceService

        balance = await BalanceService(self.session, self.book).balance_for(portfolio_id)
        return {
            "cash": _s(balance.cash), "blockedMargin": _s(balance.blocked_margin),
            "available": _s(balance.available), "equity": _s(balance.equity),
            "equityWithheldBecause": (
                f"{balance.unmarked_positions} open position(s) have no mark"
                if balance.equity is None else None),
        }

    def _journal(self, legs, sessions) -> List[Dict[str, Any]]:
        by_day: Dict[date, Dict[str, Any]] = {}
        for record in sessions:
            day = by_day.setdefault(record.session_date, {"date": record.session_date.isoformat(),
                                                           "runs": [], "legs": []})
            day["runs"].append({
                "id": record.id, "kind": record.run_kind, "status": record.status,
                "portfolioId": record.portfolio_id,
                "at": _ist(record.completed_at or record.started_at),
                "expiry": record.expiry_date.isoformat() if record.expiry_date else None,
                "isExpiryDay": record.is_expiry_day, "spot": _s(record.spot),
                "equity": _s(record.equity), "lots": record.lots, "message": record.message,
            })
        for leg in legs:
            day = by_day.setdefault(leg.session_date, {"date": leg.session_date.isoformat(),
                                                       "runs": [], "legs": []})
            day["legs"].append(self.leg_dict(leg))
        return [by_day[key] for key in sorted(by_day, reverse=True)][:60]

    @staticmethod
    def _performance(legs) -> Dict[str, Any]:
        closed = [leg for leg in legs if leg.state in (S.STOPPED, S.EXITED, S.EXITED_LATE)
                  and leg.gross_pnl is not None]
        if not closed:
            return {"trades": 0, "note": "No leg has closed yet, so there is nothing to measure."}
        gross = sum((Decimal(str(leg.gross_pnl)) for leg in closed), Decimal("0"))
        known = [leg for leg in closed if leg.net_pnl is not None]
        net = sum((Decimal(str(leg.net_pnl)) for leg in known), Decimal("0")) if known else None
        wins = sum(1 for leg in closed if Decimal(str(leg.net_pnl if leg.net_pnl is not None else leg.gross_pnl)) > 0)
        slips = [Decimal(str(leg.entry_price)) - Decimal(str(leg.trigger_price))
                 for leg in closed if leg.entry_price is not None and leg.trigger_price]
        months: Dict[str, Dict[str, Any]] = defaultdict(lambda: {"trades": 0, "net": Decimal("0")})
        curve, running = [], Decimal("0")
        for leg in sorted(closed, key=lambda one: (one.exited_at or datetime.min)):
            value = Decimal(str(leg.net_pnl if leg.net_pnl is not None else leg.gross_pnl))
            month = months[leg.session_date.strftime("%Y-%m")]
            month["trades"] += 1
            month["net"] += value
            running += value
            curve.append({"at": _ist(leg.exited_at), "cumulative": str(running)})
        return {
            "trades": len(closed),
            "wins": wins,
            "winRate": str((Decimal(wins) / len(closed) * 100).quantize(Decimal("0.1"))),
            "gross": str(gross),
            "net": None if net is None else str(net),
            "netIsPartial": len(known) != len(closed),
            "stops": sum(1 for leg in closed if leg.state == S.STOPPED),
            "late": sum(1 for leg in closed if leg.state == S.EXITED_LATE),
            "averageFillVsTrigger": (str((sum(slips) / len(slips)).quantize(Decimal("0.01")))
                                     if slips else None),
            "byMonth": [{"month": key, "trades": value["trades"], "net": str(value["net"])}
                        for key, value in sorted(months.items())],
            "curve": curve,
        }

    @staticmethod
    def _rules(p: BtstOptionsParameters) -> Dict[str, Any]:
        return {
            "underlying": p.underlying, "markAt": p.mark_at.strftime("%H:%M"),
            "premiumMin": str(p.premium_min), "premiumMax": str(p.premium_max),
            "premiumTarget": str(p.premium_target), "triggerMultiple": str(p.trigger_multiple),
            "triggerUntil": p.trigger_until.strftime("%H:%M:%S"),
            "stopFraction": str(p.stop_fraction), "exitAt": p.exit_at.strftime("%H:%M"),
            "expiryDay": p.expiry_day, "capitalPerLot": str(p.capital_per_lot),
            "maxLots": p.max_lots,
        }

    # --- candidates -------------------------------------------------------------------
    async def candidates(self, session_id: int) -> Dict[str, Any]:
        record = await self.sessions.get_by_id(int(session_id))
        if record is None or record.strategy_key != STRATEGY_KEY or record.run_kind != RUN_MARK:
            raise BtstOptionsServiceError(f"No BTST Options mark {session_id}")
        rows = await BtstOptionsCandidateRepository(self.session).for_session(record.id)
        return {
            "sessionId": record.id, "date": record.session_date.isoformat(),
            "spot": _s(record.spot),
            "candidates": [{"side": row.option_type, "securityId": row.security_id,
                            "strike": _s(row.strike), "price": _s(row.price),
                            "inRange": row.in_range, "chosen": row.chosen} for row in rows],
        }

    async def leg_events(self, leg_id: int) -> List[Dict[str, Any]]:
        leg = await self.legs.get(leg_id)
        if leg is None or leg.strategy_key != STRATEGY_KEY:
            raise BtstOptionsServiceError(f"No BTST Options leg {leg_id}")
        return [{"from": one.from_state, "to": one.to_state, "at": _ist(one.at),
                 "ltp": _s(one.ltp), "orderId": one.order_id, "reason": one.reason}
                for one in await BtstOptionsEventRepository(self.session).for_leg(leg.id)]

    # --- health (admin) ---------------------------------------------------------------
    async def health(self) -> Dict[str, Any]:
        from src.btst_options.services import preflight
        from src.btst_options.services.leg_watcher import get_btst_options_leg_watcher
        from src.market.services.feed_manager import get_feed_manager
        from src.strategies.services.strategy_registry import get_strategy_registry
        from src.swing.services.scheduler import get_swing_scheduler

        registry = get_strategy_registry()
        scheduler = get_swing_scheduler()
        last = {}
        for kind in (RUN_MARK, RUN_EXIT, RUN_CLOSE):
            record = await self.sessions.latest(STRATEGY_KEY, kind)
            last[kind.lower()] = None if record is None else {
                "date": record.session_date.isoformat(), "status": record.status,
                "at": _ist(record.completed_at or record.started_at), "message": record.message,
            }
        pre = preflight.LAST.get(STRATEGY_KEY)
        held = await self.legs.open_legs(STRATEGY_KEY)
        return {
            "enabled": registry.is_enabled(STRATEGY_KEY),
            "armed": registry.is_armed(STRATEGY_KEY),
            "watcher": get_btst_options_leg_watcher().status(),
            "preflight": pre.as_dict() if pre is not None else None,
            "lastRuns": last,
            "pins": sorted(get_feed_manager().pinned_instruments(STRATEGY_KEY)),
            "heldLegs": [self.leg_dict(leg) for leg in held],
            "schedulerRuns": [run.as_dict() for run in reversed(scheduler.history)
                              if run.strategy_key == STRATEGY_KEY],
            "missed": [one.as_dict() for one in scheduler.missed if one.strategy_key == STRATEGY_KEY],
            "notes": [
                "The run list is this process's memory and starts empty after a "
                "restart; the journal on the other tabs does not.",
                "The watcher's counters are kept since the process started.",
            ],
        }
