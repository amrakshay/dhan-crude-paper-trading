"""The Zen mirror page's numbers: each real fill beside its paper copy.

Read-only. Every money figure is `Decimal`. His P&L is GROSS and computed from
his own fills with weighted-average cost, the same rule the paper book uses;
his real charges are not known here (his contract note has them), so the
comparison is gross against gross, with paper's charges shown separately.
"""
from decimal import Decimal
from typing import Any, Dict, List, Optional

from src.core.time_utils import to_ist
from src.mirror.database.db_models.mirror_models import (
    LEG_ENTRY,
    LEG_EXIT,
    OUTCOMES,
    MirrorFill,
)
from src.mirror.database.db_operations.mirror_repository import MirrorRepository
from src.mirror.services.mirror_engine import STRATEGY_KEY

ZERO = Decimal("0")


class MirrorServiceError(Exception):
    pass


def _iso(value) -> Optional[str]:
    return to_ist(value).isoformat() if value is not None else None


def _money(value) -> Optional[str]:
    return None if value is None else str(Decimal(value).quantize(Decimal("0.01")))


def slippage(fill: MirrorFill) -> Optional[Dict[str, str]]:
    """Paper against his price, signed so that POSITIVE is worse for paper.

    A buy that paid more, or a sell that received less, is adverse.
    """
    if fill.his_price is None or fill.paper_price is None or not fill.paper_quantity:
        return None
    his, paper = Decimal(fill.his_price), Decimal(fill.paper_price)
    per_unit = (paper - his) if fill.side == "BUY" else (his - paper)
    rupees = per_unit * int(fill.paper_quantity)
    percent = (per_unit / his * 100) if his else None
    return {
        "perUnit": str(per_unit.quantize(Decimal("0.01"))),
        "rupees": str(rupees.quantize(Decimal("0.01"))),
        "percent": None if percent is None else str(percent.quantize(Decimal("0.01"))),
    }


def delay_seconds(fill: MirrorFill) -> Optional[float]:
    if fill.his_time is None or fill.paper_filled_at is None:
        return None
    return round((fill.paper_filled_at - fill.his_time).total_seconds(), 1)


def fill_row(fill: MirrorFill) -> Dict[str, Any]:
    return {
        "id": fill.id,
        "portfolioId": fill.portfolio_id,
        "dhanOrderNo": fill.dhan_order_no,
        "securityId": fill.security_id,
        "tradingSymbol": fill.trading_symbol,
        "side": fill.side,
        "leg": fill.leg,
        "quantity": fill.quantity,
        "lots": fill.lots,
        "product": fill.product,
        "source": fill.source,
        "hisPrice": _money(fill.his_price),
        "hisTime": _iso(fill.his_time),
        "receivedAt": _iso(fill.received_at),
        "hisPositionAfter": fill.his_position_after,
        "hisRealizedPnl": _money(fill.his_realized_pnl),
        "outcome": fill.outcome,
        "reason": fill.reason,
        "orderId": fill.order_id,
        "paperQuantity": fill.paper_quantity,
        "paperPrice": _money(fill.paper_price),
        "paperFilledAt": _iso(fill.paper_filled_at),
        "slippage": slippage(fill),
        "delaySeconds": delay_seconds(fill),
        "algoId": fill.algo_id,
    }


def summarise(fills: List[MirrorFill]) -> Dict[str, Any]:
    """Totals over the journal, oldest first or not -- order does not matter."""
    counts = {outcome: 0 for outcome in OUTCOMES}
    his_realized = ZERO
    his_exits = 0
    slip_total = ZERO
    slip_count = 0
    delays: List[float] = []
    for fill in fills:
        counts[fill.outcome] = counts.get(fill.outcome, 0) + 1
        if fill.leg == LEG_EXIT and fill.his_realized_pnl is not None and fill.source != "SAFETY":
            his_realized += Decimal(fill.his_realized_pnl)
            his_exits += 1
        s = slippage(fill)
        if s is not None:
            slip_total += Decimal(s["rupees"])
            slip_count += 1
        d = delay_seconds(fill)
        if d is not None:
            delays.append(d)
    # A safety close and an expiry settlement are not fills he made.
    real = [f for f in fills if f.source not in ("SAFETY", "EXPIRY")]
    copied = counts.get("COPIED", 0) + counts.get("PARTIAL", 0)
    return {
        "realFills": len(real),
        "entries": sum(1 for f in real if f.leg == LEG_ENTRY),
        "exits": sum(1 for f in real if f.leg == LEG_EXIT),
        "outcomes": counts,
        "copyRate": None if not real else round(copied / len(real) * 100, 1),
        # Undefined is not zero: with no exit yet there is nothing realised to show.
        "hisRealizedGross": _money(his_realized) if his_exits else None,
        "slippageRupees": _money(slip_total) if slip_count else None,
        "slippageFills": slip_count,
        "averageDelaySeconds": round(sum(delays) / len(delays), 1) if delays else None,
        "maxDelaySeconds": max(delays) if delays else None,
    }


class MirrorService:
    def __init__(self, session):
        self.session = session
        self.repo = MirrorRepository(session)

    async def _paper(self, portfolio_id: Optional[int]) -> Dict[str, Any]:
        """Paper's realised gross, charges and open lines, from the position book."""
        from sqlalchemy import select

        from src.positions.database.db_models.position_model import Position

        if portfolio_id is None:
            return {"realizedGross": None, "charges": None, "open": []}
        result = await self.session.execute(
            select(Position).where(Position.portfolio_id == int(portfolio_id),
                                   Position.strategy_key == STRATEGY_KEY)
        )
        realized = ZERO
        charges = ZERO
        open_lines = []
        lines = result.scalars().all()
        if not lines:
            return {"realizedGross": None, "charges": None, "open": []}
        for line in lines:
            realized += Decimal(line.realized_pnl or 0)
            charges += Decimal(line.total_charges or 0)
            if line.is_open and int(line.net_quantity or 0):
                open_lines.append({
                    "securityId": line.security_id,
                    "tradingSymbol": line.trading_symbol,
                    "netQuantity": int(line.net_quantity),
                    "averagePrice": _money(line.average_price),
                    "product": line.product,
                })
        return {"realizedGross": _money(realized), "charges": _money(charges), "open": open_lines}

    async def overview(self, portfolio_id: Optional[int]) -> Dict[str, Any]:
        from src.mirror.services.mirror_stream import get_mirror_stream
        from src.portfolios.database.db_operations.portfolio_repository import PortfolioRepository
        from src.strategies.services.strategy_registry import get_strategy_registry

        registry = get_strategy_registry()
        definition = registry.get(STRATEGY_KEY)
        if definition is None:
            raise MirrorServiceError(f"Unknown strategy {STRATEGY_KEY!r}.")
        portfolios = await PortfolioRepository(self.session).portfolios_running(STRATEGY_KEY)
        # The header's active portfolio decides only when it runs the mirror;
        # otherwise the page shows the mirror's own book rather than an empty one.
        running_ids = [p.id for p in portfolios]
        if portfolio_id not in running_ids:
            portfolio_id = running_ids[0] if running_ids else None
        fills = await self.repo.list_fills(STRATEGY_KEY, portfolio_id=portfolio_id)
        his_positions = await self.repo.list_positions(STRATEGY_KEY, open_only=True)
        return {
            "strategyKey": STRATEGY_KEY,
            "label": definition.label,
            "enabled": registry.is_enabled(STRATEGY_KEY),
            "armed": registry.is_armed(STRATEGY_KEY),
            "portfolios": [{"id": p.id, "name": p.name} for p in portfolios],
            "portfolioId": portfolio_id,
            "stream": get_mirror_stream().status(),
            "summary": summarise(fills),
            "paper": await self._paper(portfolio_id),
            "hisPositions": [{
                "securityId": p.security_id,
                "tradingSymbol": p.trading_symbol,
                "netQuantity": int(p.net_quantity),
                "averagePrice": _money(p.average_price),
                "realizedGross": _money(p.realized_pnl),
            } for p in his_positions],
            "fills": [fill_row(f) for f in fills[:300]],
            "notes": [
                "His P&L is gross, from his fills; his real charges are on his Dhan contract note.",
                "A fill made while this server was down is found in today's trade book on "
                "reconnect: exits are copied, entries are journalled MISSED.",
                "Positions he held before the mirror was switched on are not known to it.",
            ],
        }
