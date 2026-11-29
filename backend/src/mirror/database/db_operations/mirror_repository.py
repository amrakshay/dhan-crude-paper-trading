"""Queries for the Dhan mirror's three tables. Nothing else selects from them."""
from typing import List, Optional

from sqlalchemy import select

from src.mirror.database.db_models.mirror_models import (
    MirrorDhanOrder,
    MirrorFill,
    MirrorPosition,
)


class MirrorRepository:
    def __init__(self, session):
        self.session = session

    # --- the real orders seen ---------------------------------------------
    async def get_dhan_order(self, strategy_key: str, order_no: str) -> Optional[MirrorDhanOrder]:
        result = await self.session.execute(
            select(MirrorDhanOrder).where(
                MirrorDhanOrder.strategy_key == strategy_key,
                MirrorDhanOrder.order_no == order_no,
            )
        )
        return result.scalar_one_or_none()

    def add(self, row) -> None:
        self.session.add(row)

    # --- his tracked positions -------------------------------------------
    async def get_position(self, strategy_key: str, security_id: str) -> Optional[MirrorPosition]:
        result = await self.session.execute(
            select(MirrorPosition).where(
                MirrorPosition.strategy_key == strategy_key,
                MirrorPosition.security_id == security_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_positions(self, strategy_key: str, open_only: bool = False) -> List[MirrorPosition]:
        query = select(MirrorPosition).where(MirrorPosition.strategy_key == strategy_key)
        if open_only:
            query = query.where(MirrorPosition.net_quantity != 0)
        result = await self.session.execute(query.order_by(MirrorPosition.updated_at.desc()))
        return list(result.scalars().all())

    # --- the journal --------------------------------------------------------
    async def list_fills(
        self,
        strategy_key: str,
        portfolio_id: Optional[int] = None,
        limit: Optional[int] = None,
    ) -> List[MirrorFill]:
        query = select(MirrorFill).where(MirrorFill.strategy_key == strategy_key)
        if portfolio_id is not None:
            query = query.where(
                (MirrorFill.portfolio_id == int(portfolio_id)) | (MirrorFill.portfolio_id.is_(None))
            )
        query = query.order_by(MirrorFill.id.desc())
        if limit:
            query = query.limit(int(limit))
        result = await self.session.execute(query)
        return list(result.scalars().all())
