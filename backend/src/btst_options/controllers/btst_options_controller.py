"""Orchestration for the BTST Options endpoints: service results and errors into HTTP."""
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from src.btst_options.services.btst_options_service import (
    BtstOptionsService,
    BtstOptionsServiceError,
)


class BtstOptionsController:
    def __init__(self, session):
        self.session = session

    async def _call(self, method, *args):
        try:
            return await method(*args)
        except BtstOptionsServiceError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    async def overview(self, portfolio_id: Optional[int]) -> Dict[str, Any]:
        return await self._call(BtstOptionsService(self.session).overview, portfolio_id)

    async def candidates(self, session_id: int) -> Dict[str, Any]:
        return await self._call(BtstOptionsService(self.session).candidates, session_id)

    async def leg_events(self, leg_id: int) -> List[Dict[str, Any]]:
        return await self._call(BtstOptionsService(self.session).leg_events, leg_id)

    async def health(self) -> Dict[str, Any]:
        return await self._call(BtstOptionsService(self.session).health)
