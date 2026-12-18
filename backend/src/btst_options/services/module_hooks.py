"""BTST Options' rule and clock hooks, as `src/strategies/` dispatches to them.

It has NO policies and NO settings, on purpose. Decision D1 of
BTST_OPTIONS_PLAN.md is "Sanket's rules only": there is no gate to relax and
no time to move. The 09:20 mark and the 09:25 exit are R2 and R5, which are
parameters in the YAML and editable from no page (root CLAUDE.md section 3a).

`tick_strategy` and `detect_missed` are deliberately ABSENT in Phase 1. The
scheduler duck-types them (`hasattr`), so an enabled strategy without them is
visible and does nothing -- which is exactly what the skeleton must do. They
arrive with the jobs they would run (Phases 3 and 4).
"""
from typing import Any, Dict, List

from src.strategies.services.strategy_definition import StrategyDefinition
from src.strategies.services.strategy_modules import ModuleRuleRefused

__all__ = [
    "describe_policies",
    "policy_warnings",
    "validate_policy_change",
    "describe_settings",
    "validate_setting",
    "setting_warnings",
]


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
