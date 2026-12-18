"""BTST Options (Sanket): NIFTY weekly options bought on a +50% jump and held
overnight. See BTST_OPTIONS_PLAN.md at the repository root and README.md here.
"""
from src.btst_options.routes.btst_options_router import btst_options_router

btst_options_main_router = btst_options_router

__all__ = ["btst_options_main_router", "btst_options_router"]
