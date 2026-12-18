"""FastAPI application for the MCX crude-oil options paper-trading tool.

PAPER RUPEES ONLY. This process never contacts a broker order endpoint. The
Dhan credentials it uses are for market data only: the WebSocket feed, the
option chain endpoint and the instrument master CSV. See
tests/test_no_real_orders.py, which fails the build if an order-placement path
ever appears in this codebase.
"""
import json
import os
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

# Bootstrap FIRST, before importing anything that builds a logger at module
# scope (src.database.connection does). configure_logging() is one-shot: if a
# logger is created before the config is loaded, logging is set up with its
# defaults and `logging.log_dir` is silently ignored.
from src.app_utils import ensure_data_directories, load_config_properties  # noqa: E402

load_config_properties()
ensure_data_directories()

from src import config_utils  # noqa: E402
from src.core.singleton_utils import clear_singletons  # noqa: E402
from src.database.connection import close_database_connection  # noqa: E402
from src.logging_config import get_access_logger, get_logger  # noqa: E402

logger = get_logger("main")
access_logger = get_access_logger()


async def _seed_default_administrator() -> None:
    """Make sure the default administrator exists before anyone tries to log in.

    Idempotent, and run here as well as in the migration so a database built by
    `create_tables()` (which the tests use) reaches the same state as one built
    by `alembic upgrade head`. An existing seed user is never overwritten --
    its password is not reset from the environment on every boot, or changing
    it in the UI would be undone by the next restart.
    """
    from src.database.session import session_scope
    from src.users.database.db_operations.user_repository import UserRepository
    from src.users.services.user_service import UserService

    try:
        async with session_scope() as session:
            service = UserService(UserRepository(session))
            await service.ensure_seed_user(
                config_utils.get_property_value("auth.admin_password", "")
            )
            await session.commit()
    except Exception:
        logger.exception(
            "Could not seed the default administrator. If the users table is "
            "empty, nobody will be able to log in."
        )


async def _apply_strategy_state() -> None:
    from src.database.session import session_scope
    from src.strategies.services.strategy_state_service import StrategyStateService

    try:
        async with session_scope() as session:
            state = await StrategyStateService(session).apply_stored_state()
        logger.info("Strategy state from the database: %s", state)
    except Exception:
        logger.exception(
            "Could not read stored strategy state; running with the defaults "
            "from conf/strategies/*.yaml"
        )


async def _ensure_default_portfolio() -> None:
    """Create the configured default portfolio if there is none at all.

    Idempotent and never destructive: it only ever acts when the table is
    empty, so an operator who renamed or archived every portfolio does not get
    a new one materialising behind them on the next boot.
    """
    from decimal import Decimal

    from src.database.session import session_scope
    from src.portfolios.database.db_operations.portfolio_repository import (
        PortfolioRepository,
    )
    from src.portfolios.services.portfolio_service import PortfolioService
    from src.strategies.services.strategy_registry import get_strategy_registry

    try:
        async with session_scope() as session:
            existing = await PortfolioRepository(session).list_portfolios(
                include_archived=True
            )
            if existing:
                return

            name = config_utils.get_property_value("portfolios.default_name", "Main")
            opening = Decimal(
                str(
                    config_utils.get_property_value(
                        "portfolios.default_opening_balance", "0"
                    )
                )
            )
            await PortfolioService(session).create(
                name=name,
                description="Created on first start.",
                strategy_keys=[
                    definition.key for definition in get_strategy_registry().all()
                ],
                opening_balance=opening,
            )
            await session.commit()
            logger.info(
                "Created the default portfolio %r with an opening balance of %s",
                name, opening,
            )
    except Exception:
        logger.exception(
            "Could not create the default portfolio; the API is still available "
            "but trading will refuse until a portfolio exists"
        )


def _load_strategy_modules() -> None:
    from src.strategies.services.strategy_registry import get_strategy_registry

    registry = get_strategy_registry()
    logger.info(
        "Strategy modules: %s",
        {
            definition.key: (
                "enabled" if registry.is_enabled(definition.key) else "disabled"
            )
            for definition in registry.all()
        },
    )


async def _apply_stored_settings() -> None:
    """Overlay settings saved in the UI onto the in-memory config.

    **This must run before the feed starts.** `SettingsService.apply_to_config()`
    mutates the config dict every `config_utils` caller reads, which is what
    makes the database beat `.env`. It was previously called only from
    `SettingsService.save()`, so a process that restarted after a save ran on
    its `.env` values: a Dhan token configured on the Settings page was
    silently not the one the feed used, while the Settings page went on showing
    the stored one. The system health page is what caught it.

    Not fatal. If the settings cannot be read the application still starts --
    on `.env`, saying so -- because refusing to boot over a settings row would
    be a worse failure than running with the fallback.

    Reading the settings also registers the decrypted token with
    `log_redaction` (see `SettingsService.load_stored`), so a token that only
    ever existed in the database is scrubbed from the log from the first line.
    """
    from src.database.session import session_scope
    from src.settings.database.db_operations.app_setting_repository import (
        AppSettingRepository,
    )
    from src.settings.services.settings_service import SettingsService

    try:
        async with session_scope() as session:
            applied = await SettingsService(AppSettingRepository(session)).apply_to_config()
        if not applied:
            logger.info(
                "No settings are stored in the database; the .env values stand"
            )
    except Exception:
        logger.exception(
            "Could not apply stored settings. This process will run on its .env "
            "values, which may not be what the Settings page shows. Re-save on "
            "the Settings page once the cause is fixed."
        )


async def _announce_startup() -> None:
    """Say that this process started.

    Low volume, high signal: a restart you did not perform is worth a message,
    and it is the one alert whose absence is itself informative. Raised here
    rather than from the watcher because "started" is an event, not a condition
    a poll could notice.
    """
    from src.connections.database.db_models.alert_model import SEVERITY_INFO
    from src.connections.services.alert_catalogue import EVENT_APP_STARTED
    from src.connections.services.alert_service import AlertService
    from src.core.time_utils import ist_now
    from src.database.session import session_scope

    try:
        async with session_scope() as session:
            # Through `record_health` so it carries a dedupe key like every
            # other health event: a process that is CRASH-LOOPING would
            # otherwise send one message per restart, which is the flood this
            # design exists to prevent, arriving from the one component whose
            # job is to report trouble.
            await AlertService(session).record_health(
                event=EVENT_APP_STARTED,
                title="Dhan Paper Trading started",
                body=(
                    f"The application started at "
                    f"{ist_now().strftime('%H:%M IST, %d %b %Y')}.\n"
                    f"If you did not restart it, something else did."
                ),
                severity=SEVERITY_INFO,
            )
            await session.commit()
    except Exception:
        logger.exception("Could not record the startup alert; startup continues")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Nothing recorded when this process started, so the health page had no
    # uptime to report. This is that one line.
    from src.health.services.process_stats import mark_started

    mark_started()

    logger.info(
        "Crude paper-trading backend starting up (config=%s, logs=%s)",
        config_utils.get_config_path(),
        os.path.abspath(
            config_utils.get_property_value("logging.log_dir", "./logs")
        ),
    )

    await _seed_default_administrator()
    # A fresh database has no portfolio and therefore nothing to trade into.
    # The migration creates one for an existing database; this is the same
    # thing for an installation that starts from create_tables().
    await _ensure_default_portfolio()

    # BEFORE anything reads a strategy: the registry parses conf/strategies/*.yaml
    # and a malformed one is fatal here rather than at the first request. What
    # each strategy IS comes from those files; whether it is RUNNING comes from
    # the database, applied next.
    _load_strategy_modules()
    # Which of them are RUNNING comes from the database, and it must be applied
    # BEFORE the feed starts: the feed reads the enabled set when it builds its
    # first subscription, so applying this afterwards would start it on the
    # wrong instruments and only correct itself at the next toggle.
    await _apply_strategy_state()

    # BEFORE the feed starts: settings saved in the UI beat .env, and the feed
    # reads its credentials and its synthetic flag out of the config this
    # overlays. Starting the feed first would connect with the .env values and
    # only pick up the stored ones at the next save.
    await _apply_stored_settings()

    # One upstream Dhan connection per process, started here and fanned out to
    # every browser tab. See src/market/services/feed_manager.py.
    from src.market.services.feed_manager import get_feed_manager, shutdown_feed_manager
    from src.orders.services.order_matcher import (
        get_order_matcher,
        shutdown_order_matcher,
    )
    # Chart stop-loss / take-profit levels are watched server-side: a stop that
    # lives in the browser dies with the tab.
    from src.chart_trading.services.bracket_monitor import (
        get_bracket_monitor,
        shutdown_bracket_monitor,
    )
    # The rotation's chandelier stops and the clock it runs on. Both are
    # server-side for the same reason the bracket monitor is: a stop that lives
    # in a browser dies with the tab, and a schedule that lives in a browser
    # does not exist at 18:15.
    from src.swing.services.scheduler import (
        get_swing_scheduler,
        shutdown_swing_scheduler,
    )
    from src.swing.services.stop_monitor import (
        get_swing_stop_monitor,
        shutdown_swing_stop_monitor,
    )
    # A Dhan access token lasts 24 hours. When it lapses the feed, the chart
    # and the overnight bar refresh all stop quietly, which for a strategy that
    # trades unattended at 09:16 is the difference between working and not.
    from src.settings.services.token_refresh_service import (
        get_token_refresh_monitor,
        shutdown_token_refresh_monitor,
    )
    # Alerts OUT and commands IN. The dispatcher is the only thing in this
    # process that sends a message; the watcher decides what is worth sending;
    # the poller reads commands and authorises each one by resolving its
    # Telegram sender to an application user.
    from src.connections.services.alert_dispatcher import (
        get_alert_dispatcher,
        shutdown_alert_dispatcher,
    )
    from src.connections.services.alert_watcher import (
        get_alert_watcher,
        shutdown_alert_watcher,
    )
    from src.connections.services.telegram_command_service import (
        get_telegram_poller,
        shutdown_telegram_poller,
    )
    # The IPO dashboard's own clock -- the SECOND clock in this application,
    # and deliberately not the swing one. That clock drives live strategy
    # decisions and did not ask to be touched to ship a page that places no
    # orders; see `src/ipo/services/scheduler.py` for the full argument.
    from src.ipo.services.scheduler import (
        get_ipo_scheduler,
        shutdown_ipo_scheduler,
    )

    try:
        await get_feed_manager().start()
    except Exception:
        logger.exception("Market feed failed to start; the API is still available")

    try:
        await get_order_matcher().start()
    except Exception:
        logger.exception("Order matcher failed to start; resting limits will not fill")

    try:
        await get_bracket_monitor().start()
    except Exception:
        logger.exception(
            "Bracket monitor failed to start; chart stop-loss and take-profit "
            "levels will NOT be watched"
        )

    try:
        await get_swing_stop_monitor().start()
    except Exception:
        logger.exception(
            "Swing stop monitor failed to start; chandelier trailing stops will "
            "NOT fire and open rotation positions are unprotected"
        )

    try:
        from src.btst_options.services.leg_watcher import get_btst_options_leg_watcher

        await get_btst_options_leg_watcher().start()
    except Exception:
        logger.exception(
            "BTST Options leg watcher failed to start; its triggers will NOT buy "
            "and its stops will NOT sell"
        )

    try:
        await get_swing_scheduler().start()
    except Exception:
        logger.exception(
            "Swing scheduler failed to start; the nightly decision and the "
            "rebalance will NOT run on their own"
        )

    try:
        await get_token_refresh_monitor().start()
    except Exception:
        logger.exception(
            "Dhan token refresh failed to start; the access token will NOT be "
            "renewed automatically and the feed will stop when it expires"
        )

    try:
        await get_alert_dispatcher().start()
    except Exception:
        logger.exception(
            "Alert dispatcher failed to start; alerts will be RECORDED in the "
            "outbox but nothing will deliver them"
        )

    try:
        await get_alert_watcher().start()
    except Exception:
        logger.exception(
            "Alert health watcher failed to start; a background task that dies "
            "will NOT be reported"
        )

    try:
        await get_ipo_scheduler().start()
        # NSE SPAN for the options engine's margin. Started unconditionally:
        # with refreshing switched off it still loads what is on disk, and a
        # strategy enabled later finds the file already in force.
        from src.options.services.span_store import get_span_store

        await get_span_store().start()
        from src.options.services.risk_desk import get_risk_desk

        await get_risk_desk().start()
        # The Zen mirror's stream. Started unconditionally; it connects to
        # Dhan only while nse-dhan-mirror is enabled.
        from src.mirror.services.mirror_stream import get_mirror_stream

        await get_mirror_stream().start()
    except Exception:
        logger.exception(
            "IPO scheduler failed to start; the daily GMP refresh and the "
            "closing-day reminders will NOT run on their own"
        )

    try:
        if config_utils.get_property_value_boolean(
            "connections.telegram_commands_task_enabled", True
        ):
            await get_telegram_poller().start()
    except Exception:
        logger.exception(
            "Telegram command poller failed to start; commands will not be read"
        )

    await _announce_startup()

    logger.info("Startup complete; the API is accepting requests")

    yield

    logger.info("Crude paper-trading backend shutting down")
    try:
        await shutdown_telegram_poller()
        await shutdown_ipo_scheduler()
        from src.options.services.span_store import get_span_store

        await get_span_store().stop()
        from src.options.services.risk_desk import shutdown_risk_desk

        await shutdown_risk_desk()
        from src.mirror.services.mirror_stream import shutdown_mirror_stream

        await shutdown_mirror_stream()
        await shutdown_alert_watcher()
        await shutdown_alert_dispatcher()
        await shutdown_token_refresh_monitor()
        await shutdown_swing_scheduler()
        await shutdown_swing_stop_monitor()
        from src.btst_options.services.leg_watcher import shutdown_btst_options_leg_watcher

        await shutdown_btst_options_leg_watcher()
        await shutdown_bracket_monitor()
        await shutdown_order_matcher()
        await shutdown_feed_manager()
        clear_singletons()
        await close_database_connection()
        logger.info("Shutdown complete")
    except Exception:  # pragma: no cover - shutdown best effort
        logger.exception("Error during shutdown")


app = FastAPI(
    title="MCX Crude Oil Options Paper Trading",
    description=(
        "Single-user paper-trading platform for MCX CRUDEOIL options. "
        "Simulated fills against live market data. No real orders are ever placed."
    ),
    version="1.0.0",
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=config_utils.get_property_value_list(
        "server.cors_origins", ["http://localhost:5173"]
    ),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class LogRequestsMiddleware(BaseHTTPMiddleware):
    """Access log, skipping health probes and the docs.

    Every request gets a short id, echoed back as `X-Request-Id` and stamped on
    the access line, so a browser complaint can be tied to a specific server
    line. An inbound `X-Request-Id` is honoured if the caller supplies one.
    """

    # The system health page polls, and it reports on this very log -- an
    # entry per poll would be the monitor distorting what it monitors.
    IGNORED_PATHS = {
        "/",
        "/api/healthcheck/status",
        "/api/healthcheck/system",
        "/api/healthcheck/problems",
        "/api/docs",
        "/api/openapi.json",
    }

    # A request slower than this is worth knowing about: nothing here should
    # take seconds.
    SLOW_REQUEST_MS = 1000.0

    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex[:12]
        request.state.request_id = request_id

        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            elapsed_ms = (time.perf_counter() - started) * 1000
            logger.exception(
                "[%s] Unhandled error serving %s %s after %.1f ms",
                request_id, request.method, request.url.path, elapsed_ms,
            )
            raise
        response.headers["X-Request-Id"] = request_id

        if request.url.path not in self.IGNORED_PATHS:
            elapsed_ms = (time.perf_counter() - started) * 1000
            access_logger.info(
                '[%s] "%s %s" %s %.3f ms',
                request_id,
                request.method,
                request.url.path,
                response.status_code,
                elapsed_ms,
            )
            if elapsed_ms > self.SLOW_REQUEST_MS:
                logger.warning(
                    "[%s] Slow request: %s %s took %.0f ms (status %s)",
                    request_id, request.method, request.url.path,
                    elapsed_ms, response.status_code,
                )
        return response


app.add_middleware(LogRequestsMiddleware)


@app.exception_handler(404)
async def not_found_handler(request: Request, exc) -> JSONResponse:
    """JSON for every 404, preserving whatever the endpoint actually said.

    This used to flatten every 404 to "Path not found", which meant a real
    answer ("No near-month future -- refresh the instrument master") reached
    the UI as a routing error. The SPA catch-all in static_serving.py is what
    answers for a genuinely unknown path now, so this handler no longer has to
    speak for both cases.
    """
    detail = getattr(exc, "detail", None)
    message = str(detail) if detail else "Path not found"
    logger.debug("404 for %s %s: %s", request.method, request.url.path, message)
    return JSONResponse(
        status_code=404,
        content={
            "success": False,
            "message": message,
            "detail": message,
            "path": request.url.path,
        },
    )


# NOTE: no `@app.get("/")` here. In single-port mode `/` must return the SPA
# shell, and a route registered at import time would win over the catch-all
# that mount_spa() adds at the bottom of this file. When the frontend is not
# built, that same catch-all serves the JSON identity response below instead.
async def service_identity() -> JSONResponse:
    return JSONResponse({"service": "crude-paper-trading", "status": "running"})


@app.get("/api/healthcheck/status", tags=["Health"])
async def health_check() -> JSONResponse:
    return JSONResponse({"status": "ok"})


# --- routes ---------------------------------------------------------------
from src.auth import auth_main_router  # noqa: E402
from src.btst import btst_main_router  # noqa: E402
from src.vcp import vcp_main_router  # noqa: E402
from src.mirror import mirror_main_router  # noqa: E402
from src.btst_options import btst_options_main_router  # noqa: E402
from src.instruments import instruments_main_router  # noqa: E402
from src.ipo import ipo_main_router  # noqa: E402
from src.options_trader import options_trader_main_router  # noqa: E402
from src.charges import charges_main_router  # noqa: E402
from src.connections import connections_main_router  # noqa: E402
from src.health import health_main_router  # noqa: E402
from src.chart_trading import chart_trading_main_router  # noqa: E402
from src.orders import orders_main_router  # noqa: E402
from src.notes import notes_main_router  # noqa: E402
from src.portfolios import portfolios_main_router  # noqa: E402
from src.strategies import strategies_main_router  # noqa: E402
from src.positions import positions_main_router  # noqa: E402
from src.reports import reports_main_router  # noqa: E402
from src.settings import settings_main_router  # noqa: E402
from src.swing import swing_main_router  # noqa: E402
from src.users import users_main_router  # noqa: E402
from src.market import market_main_router, market_ws_router  # noqa: E402

app.include_router(auth_main_router, prefix="/api")
app.include_router(instruments_main_router, prefix="/api")
app.include_router(market_main_router, prefix="/api")
app.include_router(charges_main_router, prefix="/api")
app.include_router(connections_main_router, prefix="/api")
app.include_router(health_main_router, prefix="/api")
app.include_router(orders_main_router, prefix="/api")
app.include_router(chart_trading_main_router, prefix="/api")
app.include_router(positions_main_router, prefix="/api")
app.include_router(portfolios_main_router, prefix="/api")
app.include_router(strategies_main_router, prefix="/api")
app.include_router(reports_main_router, prefix="/api")
app.include_router(notes_main_router, prefix="/api")
app.include_router(ipo_main_router, prefix="/api")
app.include_router(options_trader_main_router, prefix="/api")
app.include_router(settings_main_router, prefix="/api")
app.include_router(swing_main_router, prefix="/api")
app.include_router(btst_main_router, prefix="/api")
app.include_router(vcp_main_router, prefix="/api")
app.include_router(mirror_main_router, prefix="/api")
app.include_router(btst_options_main_router, prefix="/api")
app.include_router(users_main_router, prefix="/api")
app.include_router(market_ws_router)   # /ws/market -- not under /api


# --- static frontend (single-port mode) -----------------------------------
# MUST come after every router above: mount_spa() registers a `/{path:path}`
# catch-all, and anything added after it would never be reached.
from src.static_serving import mount_spa  # noqa: E402

SPA_MOUNTED = mount_spa(app)

if not SPA_MOUNTED:
    # Two-port dev, or a checkout with no build. Keep the original behaviour:
    # `/` identifies the service, and unknown paths get the JSON 404.
    app.get("/", include_in_schema=False)(service_identity)
