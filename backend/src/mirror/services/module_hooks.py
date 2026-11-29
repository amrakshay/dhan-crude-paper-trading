"""The Dhan mirror's rule hooks, as `src/strategies/` dispatches to them.

It has no policies and no settings: it follows the real account, so there is
no rule to relax and no clock to move. It has no `tick_strategy` either -- its
work is driven by Dhan's stream (`mirror_stream.py`), not by the scheduler.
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
        f"{definition.label} has no switchable rules: it copies the real account's fills."
    )


def describe_settings(definition: StrategyDefinition) -> Dict[str, Any]:
    return {"settings": []}


def validate_setting(definition: StrategyDefinition, setting: str, value: str) -> str:
    raise ModuleRuleRefused(
        f"{definition.label} has no runtime settings: it acts when the real account trades."
    )


def setting_warnings(definition: StrategyDefinition, setting: str, value: str) -> List[str]:
    return []
