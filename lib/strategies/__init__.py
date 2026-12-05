"""Pluggable strategy package. Importing this module registers all built-in plugins."""
from lib.strategies.base import ConditionSpec, StrategyContext, StrategyPlugin, clean_value, param_fingerprint
from lib.strategies.config import load_strategy_config
from lib.strategies.registry import (
    all_plugins,
    all_strategy_ids,
    get_plugin,
    plugin_metadata,
    register,
    topological_plugins,
)

# Register all built-in strategy plugins in deterministic display order.
from lib.strategies import stage2 as _stage2  # noqa: F401
from lib.strategies import contraction as _contraction  # noqa: F401
from lib.strategies import bottom_fisher as _bottom_fisher  # noqa: F401
from lib.strategies import checklist as _checklist  # noqa: F401
from lib.strategies import buy as _buy  # noqa: F401

__all__ = [
    'ConditionSpec',
    'StrategyContext',
    'StrategyPlugin',
    'clean_value',
    'param_fingerprint',
    'load_strategy_config',
    'all_plugins',
    'all_strategy_ids',
    'get_plugin',
    'plugin_metadata',
    'register',
    'topological_plugins',
]
