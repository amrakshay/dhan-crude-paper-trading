"""BTST Options' rule and clock hooks, as `src/strategies/` dispatches to them.

It has NO policies and NO settings, on purpose. Decision D1 of
BTST_OPTIONS_PLAN.md is "Sanket's rules only": there is no gate to relax and
no time to move. The 09:20 mark and the 09:25 exit are R2 and R5, which are
parameters in the YAML and editable from no page (root CLAUDE.md section 3a).

**The clock, as of Phase 3** plus Phase 4's exit and close-out; the
triggers and stops are `leg_watcher`, its own task:

  08:45 - 09:20   PRE-FLIGHT, once: the contracts, the credential, the feed.
                  Repairs the instrument master if it has to; reports the rest.
  09:10 - 15:31   PINS, every tick: the live legs' contracts on the feed,
                  derived from the table so a restart re-pins them.
  09:20 - 09:25   THE MARK, once per portfolio. BOUNDED AT BOTH ENDS: R2 is a
                  measurement of 09:20, and a mark taken at 11:00 would arm a
                  trigger against a different price under the same rule. A
                  restart that misses the window loses the day, and the
                  missed-run check reports it.
  09:25 onwards   THE EXIT (R5), retried while the market is open until
                  nothing due is held. Bounded only at the bottom.
  15:30           CLOSE-OUT: untriggered legs become NOT_TRIGGERED.
  15:45 onwards   NIFTY's own daily bar, once: this strategy's trading
                  calendar, refreshed here so missed-run detection does not
                  depend on the swing or VCP nightlies being switched on.
"""
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List

from src.btst_options.database.db_models.btst_options_models import RUN_CLOSE, RUN_EXIT, RUN_MARK
from src.btst_options.services.btst_options_parameters import BtstOptionsParameters
from src.database.session import session_scope
from src.logging_config import get_logger
from src.strategies.services import market_clock
from src.strategies.services.scheduling import JobRun, MissedRun
from src.strategies.services.strategy_definition import StrategyDefinition
from src.strategies.services.strategy_modules import ModuleRuleRefused

logger = get_logger("btst_options.scheduler")

__all__ = [
    "describe_policies",
    "policy_warnings",
    "validate_policy_change",
    "describe_settings",
    "validate_setting",
    "setting_warnings",
    "tick_strategy",
    "detect_missed",
]

PREFLIGHT_FROM = time(8, 45)
PINS_FROM = time(9, 10)
MARK_WINDOW = timedelta(minutes=5)
BARS_FROM = time(15, 45)

# In-memory job kinds for the scheduler's attempt clock only. Never stored:
# the journal's run kinds are MARK / EXIT / CLOSE.
JOB_PREFLIGHT = "PREFLIGHT"
JOB_BARS = "BARS"


# --- rules: none to switch ---------------------------------------------------


def describe_policies(definition: StrategyDefinition) -> Dict[str, Any]:
    return {"policies": [], "contradiction": None}


def policy_warnings(definition: StrategyDefinition, policy: str, enforced: bool) -> List[str]:
    return []


def validate_policy_change(definition: StrategyDefinition, policy: str, enforced: bool) -> None:
    raise ModuleRuleRefused(
        f"{definition.label} has no switchable rules: it follows Sanket's rules as written."
    )


def describe_settings(definition: StrategyDefinition) -> Dict[str, Any]:
    return {"settings": []}


def validate_setting(definition: StrategyDefinition, setting: str, value: str) -> str:
    raise ModuleRuleRefused(
        f"{definition.label} has no runtime settings: its times are part of the rules."
    )


def setting_warnings(definition: StrategyDefinition, setting: str, value: str) -> List[str]:
    return []


# --- the clock -------------------------------------------------------------------


def _plus(at: time, delta: timedelta) -> time:
    return (datetime.combine(date(2000, 1, 1), at) + delta).time()


async def tick_strategy(scheduler, definition: StrategyDefinition, now: datetime) -> List[JobRun]:
    ran: List[JobRun] = []
    if not market_clock.is_trading_day(definition, now):
        return ran

    parameters = BtstOptionsParameters.from_definition(definition)
    today, clock = now.date(), now.time()
    key = definition.key

    if PREFLIGHT_FROM <= clock < parameters.mark_at and scheduler._may_attempt(  # noqa: SLF001
        key, JOB_PREFLIGHT, today, now
    ):
        ran.append(await _run_preflight(scheduler, definition, parameters, now))

    if PINS_FROM <= clock <= _plus(definition.market_hours.close, timedelta(minutes=1)):
        await _sync_pins(definition)

    if parameters.mark_at <= clock <= _plus(parameters.mark_at, MARK_WINDOW) and scheduler._may_attempt(  # noqa: SLF001
        key, RUN_MARK, today, now
    ):
        ran.append(await _run_mark(scheduler, definition, parameters, now))

    if (clock >= parameters.exit_at and market_clock.is_market_open(definition, now)
            and scheduler._may_attempt(key, RUN_EXIT, today, now)):  # noqa: SLF001
        ran.append(await _run_exit(scheduler, definition, parameters, now))

    if clock >= definition.market_hours.close and scheduler._may_attempt(  # noqa: SLF001
        key, RUN_CLOSE, today, now
    ):
        ran.append(await _run_close(scheduler, definition, parameters, now))

    if clock >= BARS_FROM and scheduler._may_attempt(key, JOB_BARS, today, now):  # noqa: SLF001
        ran.append(await _run_bars(scheduler, definition, now))

    return ran


async def _run_preflight(scheduler, definition, parameters, now: datetime) -> JobRun:
    from src.btst_options.services.preflight import run_preflight

    run = JobRun(strategy_key=definition.key, kind=JOB_PREFLIGHT, at=now)
    scheduler._mark_attempted(definition.key, JOB_PREFLIGHT, now)  # noqa: SLF001
    scheduler._begin(f"pre-flight for {definition.label}")  # noqa: SLF001
    try:
        result = await run_preflight(definition, parameters, now.date(), now)
        run.ok = result.ok
        run.detail = (
            f"OK: trading the {result.expiry} expiry."
            if result.ok else "; ".join(result.problems)
        )
        if not result.ok:
            from src.connections.services.alert_catalogue import EVENT_BTST_OPTIONS_PREFLIGHT

            await _raise(definition, EVENT_BTST_OPTIONS_PREFLIGHT,
                         f"{definition.label}: pre-flight found a problem before the "
                         f"{parameters.mark_at:%H:%M} mark", run.detail)
        # Once a day either way: a problem found at 08:45 is still a problem at
        # 09:00, and the mark reports it on its own legs if it is.
        scheduler._mark_succeeded(definition.key, JOB_PREFLIGHT, now)  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001 - one job must not kill the task
        run.ok = False
        run.detail = f"{type(exc).__name__}: {exc}"
        logger.exception("BTST Options pre-flight failed")
    finally:
        scheduler._idle()  # noqa: SLF001
    return scheduler._record(run)  # noqa: SLF001


async def _raise(definition, event: str, title: str, body: str, severity: str = "WARNING") -> None:
    """A condition alert, written as a row; delivery is the dispatcher's."""
    try:
        from src.connections.services.alert_service import AlertService

        async with session_scope() as session:
            await AlertService(session).record_health(
                event=event, title=title, body=body, severity=severity,
                strategy_key=definition.key,
            )
            await session.commit()
    except Exception:  # noqa: BLE001 - an alert must never lose the job
        logger.exception("BTST Options could not record the %s alert", event)


async def _sync_pins(definition: StrategyDefinition) -> None:
    from src.btst_options.services.pins import sync_pins

    try:
        await sync_pins(definition)
    except Exception:  # noqa: BLE001 - retried on the next tick
        logger.warning("BTST Options could not sync its feed pins", exc_info=True)


async def _run_mark(scheduler, definition, parameters, now: datetime,
                    fetch_chain=None, check_session=None) -> JobRun:
    from src.btst_options.database.db_operations.btst_options_repository import (
        BtstOptionsLegRepository,
    )
    from src.btst_options.services import market_data
    from src.btst_options.services.marker import MarkService, read_market
    from src.market.services.feed_manager import get_feed_manager

    run = JobRun(strategy_key=definition.key, kind=RUN_MARK, at=now)
    scheduler._mark_attempted(definition.key, RUN_MARK, now)  # noqa: SLF001
    scheduler._begin(f"marking the 09:20 options for {definition.label}")  # noqa: SLF001
    try:
        portfolios = await scheduler._portfolios(definition.key)  # noqa: SLF001
        if not portfolios:
            run.detail = "No active portfolio runs this strategy, so nothing was marked."
            logger.warning("%s: %s", definition.key, run.detail)
            scheduler._mark_succeeded(definition.key, RUN_MARK, now)  # noqa: SLF001
            return scheduler._record(run)  # noqa: SLF001

        # ALREADY MARKED? Keyed on the TRADING DAY's legs, not on when a job
        # ran: every mark writes two legs whatever it finds, and a second pair
        # for the same day is exactly what the unique constraint refuses.
        today = now.date()
        async with session_scope() as session:
            legs = BtstOptionsLegRepository(session)
            due = [pid for pid in portfolios
                   if not await legs.for_day(definition.key, today, pid)]
        if not due:
            run.detail = "Already marked today; a second mark would arm a second pair of legs."
            scheduler._mark_succeeded(definition.key, RUN_MARK, now)  # noqa: SLF001
            return scheduler._record(run)  # noqa: SLF001

        fetch_chain = fetch_chain or (
            lambda expiry: market_data.fetch_chain(definition, parameters.underlying, expiry)
        )
        check_session = check_session or (
            lambda day: market_data.session_traded(definition, parameters.underlying, day, now)
        )
        async with session_scope() as session:
            read = await read_market(session, parameters, today, fetch_chain, check_session)

        book = get_feed_manager().book
        outcomes = []
        for portfolio_id in due:
            async with session_scope() as session:
                outcome = await MarkService(session, definition, parameters, book=book).mark_portfolio(
                    portfolio_id, read
                )
                await session.commit()
            outcomes.append(outcome)

        run.portfolios = len(outcomes)
        run.detail = "; ".join(f"portfolio {o.portfolio_id}: {o.status}, {o.detail}" for o in outcomes)
        run.ok = all(o.status != "FAILED" for o in outcomes)
        if not run.ok:
            from src.connections.services.alert_catalogue import EVENT_BTST_OPTIONS_MARK_FAILED

            await _raise(definition, EVENT_BTST_OPTIONS_MARK_FAILED,
                         f"{definition.label}: the {parameters.mark_at:%H:%M} mark failed; "
                         f"no option is armed today", run.detail)
        # Done for the day whatever it found: a failed mark is recorded on its
        # legs, and the window is too short for a retry to measure 09:20.
        scheduler._mark_succeeded(definition.key, RUN_MARK, now)  # noqa: SLF001
        await _sync_pins(definition)
    except Exception as exc:  # noqa: BLE001 - one job must not kill the task
        run.ok = False
        run.detail = f"{type(exc).__name__}: {exc}"
        scheduler.last_error = run.detail
        logger.exception("BTST Options mark failed")
    finally:
        scheduler._idle()  # noqa: SLF001
    return scheduler._record(run)  # noqa: SLF001


async def _run_exit(scheduler, definition, parameters, now: datetime) -> JobRun:
    """R5, the defended exit: retried until nothing due is still held."""
    from src.btst_options.services.exit_service import ExitService
    from src.market.services.feed_manager import get_feed_manager

    run = JobRun(strategy_key=definition.key, kind=RUN_EXIT, at=now)
    scheduler._mark_attempted(definition.key, RUN_EXIT, now)  # noqa: SLF001
    scheduler._begin(f"the {parameters.exit_at:%H:%M} exit for {definition.label}")  # noqa: SLF001
    try:
        portfolios = await scheduler._portfolios(definition.key)  # noqa: SLF001
        outcomes = []
        for portfolio_id in portfolios:
            async with session_scope() as session:
                outcomes.append(await ExitService(
                    session, definition, parameters, book=get_feed_manager().book,
                ).run_exit(portfolio_id, now))
        run.portfolios = len(outcomes)
        run.detail = "; ".join(
            f"portfolio {o.portfolio_id}: {o.skipped or f'{o.due} due, {o.sold} sold, {o.still_open} still open'}"
            for o in outcomes) or "No active portfolio runs this strategy."
        run.ok = all(o.still_open == 0 or o.no_session for o in outcomes)
        if any(o.waiting for o in outcomes):
            # The feed is not live yet. The 15-minute retry is for a job that
            # FAILED; here every minute held past 09:25 is a different trade.
            scheduler._attempted.pop((definition.key, RUN_EXIT, now.date()), None)  # noqa: SLF001
        if all(o.final for o in outcomes):
            scheduler._mark_succeeded(definition.key, RUN_EXIT, now)  # noqa: SLF001
        await _sync_pins(definition)
    except Exception as exc:  # noqa: BLE001 - one job must not kill the task
        run.ok = False
        run.detail = f"{type(exc).__name__}: {exc}"
        scheduler.last_error = run.detail
        logger.exception("BTST Options exit failed")
    finally:
        scheduler._idle()  # noqa: SLF001
    return scheduler._record(run)  # noqa: SLF001


async def _run_close(scheduler, definition, parameters, now: datetime) -> JobRun:
    """15:30: the day's untriggered legs end, once per portfolio per day."""
    from src.btst_options.database.db_operations.btst_options_repository import (
        BtstOptionsSessionRepository,
    )
    from src.btst_options.services.exit_service import ExitService

    run = JobRun(strategy_key=definition.key, kind=RUN_CLOSE, at=now)
    scheduler._mark_attempted(definition.key, RUN_CLOSE, now)  # noqa: SLF001
    try:
        closed = 0
        for portfolio_id in await scheduler._portfolios(definition.key):  # noqa: SLF001
            async with session_scope() as session:
                if await BtstOptionsSessionRepository(session).ran_on_day(
                        definition.key, RUN_CLOSE, now.date(), portfolio_id):
                    continue
                closed += await ExitService(session, definition, parameters).close_out(portfolio_id, now)
                run.portfolios += 1
        run.detail = f"{closed} untriggered leg(s) closed out."
        scheduler._mark_succeeded(definition.key, RUN_CLOSE, now)  # noqa: SLF001
        await _sync_pins(definition)
    except Exception as exc:  # noqa: BLE001 - one job must not kill the task
        run.ok = False
        run.detail = f"{type(exc).__name__}: {exc}"
        logger.exception("BTST Options close-out failed")
    return scheduler._record(run)  # noqa: SLF001


async def _run_bars(scheduler, definition: StrategyDefinition, now: datetime) -> JobRun:
    """NIFTY's own daily bar, and nothing else.

    The definition is narrowed to its reference instrument: the OPTIDX set also
    names NIFTY, and refreshing it would fetch a daily bar for one option
    contract and file it under the index's name.

    Not the rotation's `_refresh_bars`: that one logs in the nightly's words
    ("the decision below is taken on the bars already stored"), which describe
    a decision this job does not make. With no credentials it does nothing and
    says so once a retry period -- the pre-flight already reports the missing
    credential where it matters, before the mark.
    """
    from src.daily_bars.database.db_operations.daily_bar_repository import DailyBarRepository
    from src.daily_bars.services.daily_bar_service import (
        DailyBarRefreshError,
        DailyBarRefreshService,
    )
    from src.instruments.database.db_operations.instrument_repository import InstrumentRepository

    run = JobRun(strategy_key=definition.key, kind=JOB_BARS, at=now)
    scheduler._mark_attempted(definition.key, JOB_BARS, now)  # noqa: SLF001
    index_only = replace(definition, instrument_sets=())
    try:
        async with session_scope() as session:
            result = await DailyBarRefreshService(
                DailyBarRepository(session), InstrumentRepository(session)
            ).refresh_strategy(index_only)
            await session.commit()
        run.ok = not result.failed and not result.unresolved
        run.detail = (
            f"NIFTY daily bar: {len(result.refreshed)} refreshed, "
            f"{len(result.failed)} failed."
        )
        if run.ok:
            scheduler._mark_succeeded(definition.key, JOB_BARS, now)  # noqa: SLF001
    except DailyBarRefreshError as error:
        run.ok = False
        run.detail = f"NIFTY daily bar not refreshed: {error}"
        logger.warning("BTST Options: %s", run.detail)
    except Exception as exc:  # noqa: BLE001 - one job must not kill the task
        run.ok = False
        run.detail = f"{type(exc).__name__}: {exc}"
        logger.exception("BTST Options NIFTY bar refresh failed")
    return scheduler._record(run)  # noqa: SLF001


# --- missed runs -------------------------------------------------------------------


async def detect_missed(definition: StrategyDefinition, session, expected: List[date]) -> List[MissedRun]:
    """Which trading sessions have no COMPLETED mark.

    Only the MARK: every trading day has one, whether or not anything then
    triggers, so a gap is a real gap. Exits are answered by the legs
    themselves -- an open leg past its due date is a stronger check than a
    missing journal row. Bounded below by the first mark ever completed.
    """
    from src.btst_options.database.db_operations.btst_options_repository import (
        BtstOptionsSessionRepository,
    )

    sessions = BtstOptionsSessionRepository(session)
    live_from = await sessions.first_completed_session(definition.key)
    if live_from is None:
        return []
    expected = [one for one in expected if one >= live_from]
    if not expected:
        return []
    decided = set(await sessions.decided_session_dates(definition.key, RUN_MARK, expected))
    gaps = [one for one in expected if one not in decided]
    if not gaps:
        return []
    return [MissedRun(strategy_key=definition.key, kind=RUN_MARK, sessions=gaps)]
