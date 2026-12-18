"""BTST Options (Sanket), Phase 1: the skeleton.

What must be true before any job exists: the module loads with Sanket's rules
exactly as written, ships off and unarmed, shares NIFTY with the two other
option modules without disturbing them, and does NOTHING while it is enabled
-- no feed instruments, no scheduled work, no orders.

See BTST_OPTIONS_PLAN.md at the repository root.
"""
from dataclasses import replace
from datetime import datetime, timedelta, time
from decimal import Decimal

import pytest

from src.core.time_utils import IST, utc_now
from src.market.services.feed_manager import FeedManager
from src.market.services.synthetic_feed import SyntheticFeed
from src.strategies.services.strategy_modules import ModuleRuleRefused, hooks_for
from src.strategies.services.strategy_registry import get_strategy_registry
from src.btst_options.services.btst_options_parameters import (
    BtstOptionsConfigError,
    BtstOptionsParameters,
)

KEY = "nse-btst-options"
OTHER_NIFTY_CLAIMANTS = ("nse-options-trader", "nse-dhan-mirror")


def _definition():
    return get_strategy_registry().require(KEY)


def _with_section(**changes):
    """The real definition with its `btst_options` block edited."""
    definition = _definition()
    section = dict(definition.module_section("btst_options"))
    for key, value in changes.items():
        if value is None:
            section.pop(key, None)
        else:
            section[key] = value
    config = dict(definition.module_config)
    config["btst_options"] = section
    return replace(definition, module_config=config)


# --- 1. the definition ------------------------------------------------------


def test_it_ships_off_and_unarmed_and_is_automated():
    definition = _definition()
    assert definition.label == "BTST Options (Sanket)"
    assert definition.enabled_by_default is False
    assert definition.automation.automated is True
    assert definition.automation.armed_by_default is False
    # 1 lot per Rs 50,000 on Rs 3,00,000.
    assert definition.automation.max_lots_per_order == 6


def test_it_is_charged_and_margined_as_an_nse_index_option():
    definition = _definition()
    assert definition.charges_rate_card == "nse-equity-options"
    assert definition.margin.model == "nse_span"
    assert definition.subscription.kind == "positions"
    # Nothing it cannot use: no chart trading, no option-chain page, no greeks.
    assert set(definition.capabilities) == {"trade-notes", "pnl-reports"}


def test_its_calendar_is_niftys_own_daily_bars():
    """Missed-run detection reads `regime.index_role`; there is no gate."""
    from src.swing.services.scheduler import SwingScheduler

    reference = SwingScheduler._regime_reference(_definition())  # noqa: SLF001
    assert reference is not None
    assert (reference.symbol, reference.exchange_segment) == ("NIFTY", "IDX_I")


# --- 2. Sanket's rules, R1-R6 -------------------------------------------------


def test_the_rules_are_read_exactly_as_written():
    p = BtstOptionsParameters.from_definition(_definition())
    assert p.underlying == "NIFTY"
    assert p.mark_at == time(9, 20)
    assert (p.premium_min, p.premium_target, p.premium_max) == (
        Decimal("50"), Decimal("62.5"), Decimal("75"),
    )
    assert p.trigger_multiple == Decimal("1.5")
    assert p.trigger_until == time(15, 29, 59)
    assert p.stop_fraction == Decimal("0.5")
    assert p.exit_at == time(9, 25)
    assert p.expiry_day == "next_weekly"
    assert p.capital_per_lot == Decimal("50000")
    assert p.max_lots == 6


def test_money_is_Decimal_never_float():
    p = BtstOptionsParameters.from_definition(_definition())
    for name in ("premium_min", "premium_max", "premium_target",
                 "trigger_multiple", "stop_fraction", "capital_per_lot"):
        assert isinstance(getattr(p, name), Decimal), name


def test_a_missing_rule_names_the_file_and_the_key_rather_than_defaulting():
    with pytest.raises(BtstOptionsConfigError) as info:
        BtstOptionsParameters.from_definition(_with_section(trigger_multiple=None))
    assert "nse-btst-options.yaml" in str(info.value)
    assert "trigger_multiple" in str(info.value)


def test_an_unquoted_float_is_refused_so_a_binary_fraction_never_becomes_money():
    with pytest.raises(BtstOptionsConfigError, match="quoted"):
        BtstOptionsParameters.from_definition(_with_section(premium_target=62.5))


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"premium_target": "80"}, "premium_target"),
        ({"trigger_multiple": "1"}, "ABOVE the mark"),
        ({"stop_fraction": "1"}, "BELOW the fill"),
        ({"expiry_day": "skip"}, "expiry_day"),
        ({"mark_at": "09:10"}, "open < mark_at"),
        ({"trigger_until": "15:31"}, "open < mark_at"),
        ({"exit_at": "16:00"}, "exit_at"),
        ({"max_lots": 7}, "max_lots_per_order"),
        ({"max_lots": 0}, "positive integer"),
    ],
)
def test_a_rule_that_cannot_run_is_refused_at_load(changes, message):
    with pytest.raises(BtstOptionsConfigError, match=message):
        BtstOptionsParameters.from_definition(_with_section(**changes))


# --- 3. sharing NIFTY ------------------------------------------------------------


def test_it_claims_nifty_with_the_identical_ingestion_rule():
    """Otherwise the instrument refresh refuses NIFTY for all three modules."""
    registry = get_strategy_registry()
    ours = {one.ingestion_signature() for one in _definition().instrument_sets}
    for other in OTHER_NIFTY_CLAIMANTS:
        theirs = {
            one.ingestion_signature()
            for one in registry.require(other).instrument_sets
            if one.instrument_type == "OPTIDX"
        }
        assert ours <= theirs, other


def test_nifty_still_has_no_single_owner():
    """An order must name its strategy; three claimants is the same rule as two."""
    registry = get_strategy_registry()
    assert registry.for_instrument("NSE_FNO", "NIFTY") is None
    assert KEY in {one.key for one in registry.strategies_for_instrument("NSE_FNO", "NIFTY")}


# --- 4. hooks: no switches, no settings ----------------------------------------


def test_its_hooks_are_its_own_and_offer_no_switches_or_settings():
    definition = _definition()
    hooks = hooks_for(definition)
    assert hooks.__name__ == "src.btst_options.services.module_hooks"
    assert hooks.describe_policies(definition) == {"policies": [], "contradiction": None}
    assert hooks.describe_settings(definition) == {"settings": []}
    with pytest.raises(ModuleRuleRefused):
        hooks.validate_policy_change(definition, "regime.enforce", False)
    with pytest.raises(ModuleRuleRefused):
        hooks.validate_setting(definition, "schedule.scan_at", "09:30")


# --- 5. enabled, it does nothing yet ---------------------------------------------


async def test_enabled_on_its_own_it_puts_nothing_on_the_feed(db_session):
    """`positions` kind: nothing held and nothing pinned means no instruments."""
    from src.instruments.database.db_operations.instrument_repository import (
        InstrumentRepository,
    )

    expiry = datetime.now(IST).date()
    rows = []
    for index, strike in enumerate(range(25800, 26300, 100)):
        for option_type in ("CE", "PE"):
            rows.append({
                "security_id": f"N{index}{option_type}", "exchange_id": "NSE",
                "exchange_segment": "NSE_FNO", "segment_code": 2,
                "instrument_type": "OPTIDX", "underlying_symbol": "NIFTY",
                "underlying_scrip": 26000,
                "trading_symbol": f"NIFTY {strike} {option_type}",
                "display_name": f"NIFTY {strike} {option_type}",
                "expiry_date": expiry, "strike_price": Decimal(strike),
                "option_type": option_type, "lot_size": 65,
                "tick_size": Decimal("0.05"), "is_active": True,
                "refreshed_at": utc_now(),
            })
    await InstrumentRepository(db_session).upsert_many(rows)
    await db_session.commit()

    registry = get_strategy_registry()
    for definition in registry.all():
        registry.set_enabled(definition.key, definition.key == KEY)

    manager = FeedManager()
    manager.is_synthetic = True
    manager.feed = SyntheticFeed(manager.book)
    try:
        targets, _meta = await manager._resolve_targets()  # noqa: SLF001
        assert targets == []
    finally:
        await manager.stop()


async def test_at_11_00_only_the_defended_exit_runs_and_the_mark_is_not_rerun(db_session):
    """The mark is 09:20-09:25 and is not re-run late; the exit is bounded only
    at the bottom, so at 11:00 it runs (once) and finds nothing to sell."""
    from src.swing.services.scheduler import SwingScheduler

    registry = get_strategy_registry()
    for definition in registry.all():
        registry.set_enabled(definition.key, definition.key == KEY)
    registry.set_armed(KEY, True)

    scheduler = SwingScheduler()
    monday_11 = datetime(2026, 12, 21, 11, 0, tzinfo=IST)
    scheduler.checked_for_missed_at = monday_11  # not this test's subject
    ran = await scheduler.tick(monday_11)
    assert [run.kind for run in ran if run.strategy_key == KEY] == ["EXIT"]
    assert scheduler.last_error is None
    assert await scheduler.tick(monday_11 + timedelta(seconds=30)) == []


# --- 6. the portfolio (created at go-live, Phase 7) ------------------------------


async def test_the_portfolio_script_creates_three_lakh_running_only_this_strategy(db_session):
    import importlib.util
    from pathlib import Path

    from src.portfolios.database.db_operations.portfolio_repository import (
        CashLedgerRepository,
        PortfolioRepository,
    )

    path = Path(__file__).resolve().parents[1] / "scripts" / "create_btst_options_portfolio.py"
    spec = importlib.util.spec_from_file_location("create_btst_options_portfolio", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    assert await script.main(dry_run=True) == 0
    assert await PortfolioRepository(db_session).get_by_name(script.NAME) is None

    assert await script.main(dry_run=False) == 0
    portfolio = await PortfolioRepository(db_session).get_by_name(script.NAME)
    assert portfolio is not None
    assert await PortfolioRepository(db_session).strategies_for(portfolio.id) == [KEY]
    assert await CashLedgerRepository(db_session).balance(portfolio.id) == Decimal("300000")

    # Re-running is harmless: no second deposit, no second portfolio.
    assert await script.main(dry_run=False) == 0
    assert await CashLedgerRepository(db_session).balance(portfolio.id) == Decimal("300000")
