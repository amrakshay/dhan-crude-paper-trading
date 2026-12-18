"""One-off: create the "BTST Options (Sanket)" portfolio, Rs 3,00,000.

Decision D2 of BTST_OPTIONS_PLAN.md: the strategy gets its own book, attached
to `nse-btst-options` and nothing else, so its P&L never mixes with another
strategy's. Run once at go-live (Phase 7), BEFORE arming -- arming warns when
no portfolio runs the strategy, and an armed strategy with no portfolio trades
nowhere.

Safe to re-run: a portfolio of that name already existing is reported and
left alone. It never changes an existing portfolio's balance or strategies.

    cd backend
    CONFIG_PATH=conf .venv/bin/python scripts/create_btst_options_portfolio.py [--dry-run]
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Above the other src.* imports, so logging is configured from the YAML
# (backend CLAUDE.md section 8).
from src.app_utils import load_config_properties  # noqa: E402

load_config_properties()

STRATEGY = "nse-btst-options"
NAME = "BTST Options (Sanket)"
OPENING_BALANCE = Decimal("300000")
DESCRIPTION = (
    "Sanket Thakar's BTST BUY NFY 50 prem, automated: NIFTY weekly options "
    "bought on a 50% jump from 09:20, held overnight. See BTST_OPTIONS_PLAN.md."
)


async def main(dry_run: bool) -> int:
    import src.database.models  # noqa: F401 - register every table, as the app does
    from src.database.session import session_scope
    from src.portfolios.services.portfolio_service import PortfolioService

    async with session_scope() as session:
        service = PortfolioService(session)
        existing = await service.repository.get_by_name(NAME)
        if existing is not None:
            keys = await service.repository.strategies_for(existing.id)
            print(f"Portfolio {NAME!r} already exists (id={existing.id}, strategies={keys}); "
                  "left unchanged.")
            return 0
        if dry_run:
            print(f"Would create {NAME!r} with Rs {OPENING_BALANCE:,} running {STRATEGY}.")
            return 0
        portfolio = await service.create(
            name=NAME,
            description=DESCRIPTION,
            strategy_keys=[STRATEGY],
            opening_balance=OPENING_BALANCE,
        )
        print(f"Created {NAME!r} (id={portfolio.id}) with Rs {OPENING_BALANCE:,} running {STRATEGY}.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="report, change nothing")
    sys.exit(asyncio.run(main(parser.parse_args().dry_run)))
