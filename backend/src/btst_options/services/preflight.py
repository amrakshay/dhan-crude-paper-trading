"""The 08:45 pre-flight: is everything the 09:20 mark needs actually there?

Three questions, each answered from state the application already keeps:

  the contracts   Does the instrument master know a NIFTY weekly this
                  strategy can trade TODAY (next week's, on an expiry day)?
                  Nothing refreshes the master on a schedule, so if not, it is
                  refreshed here -- the Zen mirror's pattern, and the same
                  read-only download.
  the credential  Are Dhan credentials configured, and has Dhan not already
                  refused them (`dhan_auth_state`, a RECORD of the last answer,
                  never a probe)?
  the feed        Is the one upstream connection up? Synthetic counts as a
                  failure here: there is no chain in synthetic mode.

A failure is reported, not fatal: the mark is still attempted at 09:20, and a
mark that cannot run records why on its own legs. Alerts for these arrive in
Phase 6; until then the result is kept for the Health tab and logged.
"""
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Dict, List, Optional

from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.btst_options.services.rules import RuleError, choose_expiry
from src.logging_config import get_logger
from src.strategies.services.strategy_definition import StrategyDefinition

logger = get_logger("btst_options.preflight")


@dataclass
class PreflightResult:
    day: date
    at: datetime
    ok: bool
    problems: List[str] = field(default_factory=list)
    expiry: Optional[date] = None
    master_refreshed: bool = False

    def as_dict(self) -> Dict[str, object]:
        return {
            "day": self.day.isoformat(),
            "at": self.at.isoformat(),
            "ok": self.ok,
            "problems": list(self.problems),
            "expiry": self.expiry.isoformat() if self.expiry else None,
            "masterRefreshed": self.master_refreshed,
        }


# The last result, for the Health tab. Process-scoped, like the scheduler's
# own run list, and stated as such wherever it is shown.
LAST: Dict[str, PreflightResult] = {}


async def _tradeable_expiry(session, parameters: BtstOptionsParameters, today: date) -> Optional[date]:
    from src.instruments.database.db_operations.instrument_repository import InstrumentRepository

    expiries = await InstrumentRepository(session).list_expiries(
        parameters.underlying, "OPTIDX", on_or_after=today
    )
    try:
        return choose_expiry(expiries, today, parameters)
    except RuleError:
        return None


async def run_preflight(definition: StrategyDefinition, parameters: BtstOptionsParameters,
                        today: date, now: datetime, refresh_master=None, feed_manager=None) -> PreflightResult:
    """Check, repair what can be repaired (the master), report the rest."""
    from src.database.session import session_scope
    from src.market.services import dhan_auth_state
    from src.market.services.dhan_option_chain_client import configured_credentials_present

    result = PreflightResult(day=today, at=now, ok=True)

    async with session_scope() as session:
        result.expiry = await _tradeable_expiry(session, parameters, today)
    if result.expiry is None:
        try:
            await (refresh_master or _refresh_master)()
            result.master_refreshed = True
        except Exception as error:  # noqa: BLE001 - reported below
            result.problems.append(f"Instrument master refresh failed ({type(error).__name__})")
        async with session_scope() as session:
            result.expiry = await _tradeable_expiry(session, parameters, today)
        if result.expiry is None:
            result.problems.append(
                f"No {parameters.underlying} weekly this strategy can trade today is in "
                f"the instrument master, even after a refresh"
            )

    if not configured_credentials_present():
        result.problems.append("No Dhan credentials are configured")
    else:
        verdict = _auth_verdict(dhan_auth_state)
        if verdict:
            result.problems.append(verdict)

    manager = feed_manager
    if manager is None:
        from src.market.services.feed_manager import get_feed_manager

        manager = get_feed_manager()
    if getattr(manager, "is_synthetic", False):
        result.problems.append("The feed is SYNTHETIC: there is no option chain to mark from")

    result.ok = not result.problems
    LAST[definition.key] = result
    if result.ok:
        logger.info("BTST Options pre-flight OK for %s: trading the %s expiry", today, result.expiry)
    else:
        logger.warning("BTST Options pre-flight for %s: %s", today, "; ".join(result.problems))
    return result


def _auth_verdict(module) -> Optional[str]:
    """Dhan's own last answer about the CURRENT token, if it was a refusal.

    Keyed on the token, so a freshly pasted one clears the verdict at once.
    """
    from src import config_utils

    token = config_utils.get_property_value("dhan.access_token", "")
    try:
        state = module.state_for(token)
    except Exception:  # noqa: BLE001 - an unreadable record is not a refusal
        return None
    if state.refused:
        return "Dhan refused the configured access token on its last request"
    return None


async def _refresh_master() -> None:
    from src.database.session import session_scope
    from src.instruments.database.db_operations.instrument_repository import InstrumentRepository
    from src.instruments.services.instrument_master_service import InstrumentMasterService
    from src.market.services.feed_manager import get_feed_manager

    async with session_scope() as session:
        await InstrumentMasterService(InstrumentRepository(session)).refresh()
        await session.commit()
    await get_feed_manager().resync()
