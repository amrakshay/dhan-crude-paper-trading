"""Zen Credit Spread (Dhan mirror): each real fill beside its paper copy.

Read-only and open to any signed-in user, like the other strategies' journals:
a journal is history. Nothing here connects, copies or places an order; the
Strategies page's enable/arm switches are the only controls.
"""
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import SessionPrincipal, require_session
from src.core.singleton_utils import SingletonDepends
from src.database.session import get_async_session
from src.mirror.controllers.mirror_controller import MirrorController

mirror_router = APIRouter(prefix="/mirror", tags=["Zen mirror"])


async def get_mirror_controller(
    session: AsyncSession = Depends(get_async_session),
) -> MirrorController:
    return SingletonDepends(MirrorController, called_inside_fastapi_depends=True)(session)


@mirror_router.get("/overview")
async def overview(
    portfolio_id: Optional[int] = Query(default=None, alias="portfolioId"),
    controller: MirrorController = Depends(get_mirror_controller),
    _: SessionPrincipal = Depends(require_session),
) -> Dict[str, Any]:
    """Stream status, totals, his and paper's open positions, and the fill journal."""
    return await controller.overview(portfolio_id)
