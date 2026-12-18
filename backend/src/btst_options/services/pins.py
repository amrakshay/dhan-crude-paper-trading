"""Which contracts this strategy keeps on the feed: exactly the live legs'.

A leg whose trigger is live (ARMED, FILLING) or which is still held (FILLED,
FAILED) needs a price on every tick; nothing else does. The set is DERIVED
from `btst_options_legs` every time, never remembered, because
`FeedManager._pinned` lives in memory and a restart empties it -- and a
restart at 11:00 with an armed leg and no price would mean a trigger that can
never fire and a stop that can never be seen.

`pin_instruments` REPLACES this strategy's pin set, so the release of a leg
that ended is the same call as the addition of one that started. `resync()` is
called only when the set actually changed: a resync on every 30-second tick
would diff the whole target set for nothing.
"""
from typing import Optional, Set

from src.btst_options.database.db_operations.btst_options_repository import (
    BtstOptionsLegRepository,
)
from src.logging_config import get_logger
from src.strategies.services.strategy_definition import StrategyDefinition

logger = get_logger("btst_options.pins")


async def live_security_ids(session, strategy_key: str) -> Set[str]:
    legs = BtstOptionsLegRepository(session)
    live = await legs.watching(strategy_key) + await legs.open_legs(strategy_key)
    return {str(leg.security_id) for leg in live if leg.security_id}


async def sync_pins(definition: StrategyDefinition, feed_manager=None) -> Optional[Set[str]]:
    """Pin the live legs' contracts. Returns the new set if it changed, else None."""
    from src.database.session import session_scope

    if feed_manager is None:
        from src.market.services.feed_manager import get_feed_manager

        feed_manager = get_feed_manager()
    async with session_scope() as session:
        wanted = await live_security_ids(session, definition.key)
    if wanted == feed_manager.pinned_instruments(definition.key):
        return None
    feed_manager.pin_instruments(definition.key, wanted)
    await feed_manager.resync()
    logger.info(
        "BTST Options pins now %s contract(s): %s",
        len(wanted), ", ".join(sorted(wanted)) or "none",
    )
    return wanted
