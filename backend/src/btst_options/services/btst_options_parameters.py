"""Sanket's rules, R1-R6, read from `conf/strategies/nse-btst-options.yaml`.

Every field is REQUIRED, for the reason `SwingParameters`, `BtstParameters` and
`VcpParameters` give: a default is a silently different strategy, and the YAML
is meant to be checked line by line against BTST_OPTIONS_PLAN.md section 2. A
missing key names the file and the key.

Money and prices are `Decimal` (root CLAUDE.md: money is never float). The
lot cap is an integer.

Nothing here is editable from a page. If a rule ever needs to change, it is
re-measured in experiments/sanket-btst-momentum first, then changed here.
"""
from dataclasses import dataclass
from datetime import time
from decimal import Decimal, InvalidOperation
from typing import Any, Dict

from src.strategies.services.strategy_definition import StrategyDefinition

SECTION = "btst_options"

# The only expiry-day rule implemented. "skip" was offered to the operator on
# 2026-12-18 and declined; it would be a second code path nobody runs.
EXPIRY_DAY_NEXT_WEEKLY = "next_weekly"
EXPIRY_DAY_RULES = (EXPIRY_DAY_NEXT_WEEKLY,)


class BtstOptionsConfigError(Exception):
    """The strategy module's configuration cannot be used, and says why."""


def _require(section: Dict[str, Any], key: str, where: str) -> Any:
    if key not in section or section[key] is None:
        raise BtstOptionsConfigError(f"{where}: missing required key '{key}'")
    return section[key]


def _decimal(section: Dict[str, Any], key: str, where: str) -> Decimal:
    value = _require(section, key, where)
    if isinstance(value, float):
        # YAML turns 62.5 into a float; the file quotes its numbers so this
        # never happens, and refusing it keeps a binary fraction out of money.
        raise BtstOptionsConfigError(
            f"{where}: '{key}' must be quoted in the YAML (got the float {value!r})"
        )
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise BtstOptionsConfigError(f"{where}: '{key}' must be a number, got {value!r}") from exc
    if not number.is_finite() or number <= 0:
        raise BtstOptionsConfigError(f"{where}: '{key}' must be positive, got {value!r}")
    return number


def _integer(section: Dict[str, Any], key: str, where: str) -> int:
    value = _require(section, key, where)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise BtstOptionsConfigError(f"{where}: '{key}' must be a positive integer, got {value!r}")
    return value


def _clock(section: Dict[str, Any], key: str, where: str) -> time:
    value = str(_require(section, key, where))
    parts = value.split(":")
    try:
        if len(parts) not in (2, 3):
            raise ValueError
        numbers = [int(part) for part in parts]
        return time(*numbers)
    except (TypeError, ValueError) as exc:
        raise BtstOptionsConfigError(
            f"{where}: '{key}' must be HH:MM or HH:MM:SS, got {value!r}"
        ) from exc


@dataclass(frozen=True)
class BtstOptionsParameters:
    underlying: str
    mark_at: time               # R2
    premium_min: Decimal        # R2
    premium_max: Decimal        # R2
    premium_target: Decimal     # R2
    trigger_multiple: Decimal   # R3
    trigger_until: time         # R3
    stop_fraction: Decimal      # R4
    exit_at: time               # R5
    expiry_day: str             # Addendum A
    capital_per_lot: Decimal    # D5
    max_lots: int               # D5

    @classmethod
    def from_definition(cls, definition: StrategyDefinition) -> "BtstOptionsParameters":
        where = f"conf/strategies/{definition.key}.yaml: {SECTION}"
        section = definition.module_section(SECTION)
        if not section:
            raise BtstOptionsConfigError(f"conf/strategies/{definition.key}.yaml: missing the '{SECTION}' block")

        underlying = str(_require(section, "underlying", where)).strip().upper()
        if not underlying:
            raise BtstOptionsConfigError(f"{where}: 'underlying' is empty")

        parameters = cls(
            underlying=underlying,
            mark_at=_clock(section, "mark_at", where),
            premium_min=_decimal(section, "premium_min", where),
            premium_max=_decimal(section, "premium_max", where),
            premium_target=_decimal(section, "premium_target", where),
            trigger_multiple=_decimal(section, "trigger_multiple", where),
            trigger_until=_clock(section, "trigger_until", where),
            stop_fraction=_decimal(section, "stop_fraction", where),
            exit_at=_clock(section, "exit_at", where),
            expiry_day=str(_require(section, "expiry_day", where)),
            capital_per_lot=_decimal(section, "capital_per_lot", where),
            max_lots=_integer(section, "max_lots", where),
        )
        parameters._check(where, definition)
        return parameters

    def _check(self, where: str, definition: StrategyDefinition) -> None:
        if not self.premium_min <= self.premium_target <= self.premium_max:
            raise BtstOptionsConfigError(
                f"{where}: premium_target must lie within premium_min..premium_max"
            )
        if self.trigger_multiple <= 1:
            raise BtstOptionsConfigError(
                f"{where}: trigger_multiple must be above 1 (a buy-stop ABOVE the mark)"
            )
        if self.stop_fraction >= 1:
            raise BtstOptionsConfigError(
                f"{where}: stop_fraction must be below 1 (a stop BELOW the fill)"
            )
        if self.expiry_day not in EXPIRY_DAY_RULES:
            raise BtstOptionsConfigError(
                f"{where}: expiry_day must be one of {', '.join(EXPIRY_DAY_RULES)}, "
                f"got {self.expiry_day!r}"
            )
        opens, closes = definition.market_hours.open, definition.market_hours.close
        if not opens < self.mark_at < self.trigger_until < closes:
            raise BtstOptionsConfigError(
                f"{where}: need open < mark_at < trigger_until < close "
                f"({opens:%H:%M} < {self.mark_at} < {self.trigger_until} < {closes:%H:%M})"
            )
        if not opens < self.exit_at < closes:
            raise BtstOptionsConfigError(f"{where}: exit_at must be inside the session")
        cap = definition.automation.max_lots_per_order
        if cap is not None and self.max_lots > cap:
            raise BtstOptionsConfigError(
                f"{where}: max_lots ({self.max_lots}) is above "
                f"automation.max_lots_per_order ({cap}); every order would be refused"
            )

