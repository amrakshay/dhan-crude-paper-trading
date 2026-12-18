"""BTST Options (Sanket): the journal, today's legs and, for admins, health.

Read-only. Reading the journal is open to any signed-in user (a journal is
history); `/health` serves machinery state and is admin-only. Nothing here
marks, buys or sells: the Strategies page's enable/arm switches are the only
controls, and the clock and the leg watcher are the only actors.
"""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import SessionPrincipal, require_admin, require_session
from src.btst_options.controllers.btst_options_controller import BtstOptionsController
from src.core.singleton_utils import SingletonDepends
from src.database.session import get_async_session

btst_options_router = APIRouter(prefix="/btst-options", tags=["BTST Options"])


async def get_btst_options_controller(
    session: AsyncSession = Depends(get_async_session),
) -> BtstOptionsController:
    return SingletonDepends(BtstOptionsController, called_inside_fastapi_depends=True)(session)


@btst_options_router.get("/overview")
async def overview(
    portfolio_id: Optional[int] = Query(default=None, alias="portfolioId"),
    controller: BtstOptionsController = Depends(get_btst_options_controller),
    _: SessionPrincipal = Depends(require_session),
) -> Dict[str, Any]:
    """Today's legs, legs held overnight, money, the journal, performance and the rules."""
    return await controller.overview(portfolio_id)


@btst_options_router.get("/marks/{session_id}/candidates")
async def candidates(
    session_id: int,
    controller: BtstOptionsController = Depends(get_btst_options_controller),
    _: SessionPrincipal = Depends(require_session),
) -> Dict[str, Any]:
    """Every strike priced at one 09:20 mark, and which one was chosen."""
    return await controller.candidates(session_id)


@btst_options_router.get("/legs/{leg_id}/events")
async def leg_events(
    leg_id: int,
    controller: BtstOptionsController = Depends(get_btst_options_controller),
    _: SessionPrincipal = Depends(require_session),
) -> List[Dict[str, Any]]:
    """Every state change of one leg, with the price seen and the order."""
    return await controller.leg_events(leg_id)


@btst_options_router.get("/health")
async def health(
    controller: BtstOptionsController = Depends(get_btst_options_controller),
    _: SessionPrincipal = Depends(require_admin),
) -> Dict[str, Any]:
    """ADMIN-ONLY: the watcher, the pre-flight, pins, scheduled runs, missed sessions."""
    return await controller.health()
