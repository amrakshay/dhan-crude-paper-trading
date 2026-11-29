"""Orchestration for the mirror endpoints: service results and errors into HTTP."""
from typing import Any, Dict, Optional

from fastapi import HTTPException

from src.mirror.services.mirror_service import MirrorService, MirrorServiceError


class MirrorController:
    def __init__(self, session):
        self.session = session

    async def overview(self, portfolio_id: Optional[int]) -> Dict[str, Any]:
        try:
            return await MirrorService(self.session).overview(portfolio_id)
        except MirrorServiceError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
