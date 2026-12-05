"""Strategy plugin registry with dependency-safe topological ordering."""
from typing import Any, Dict, List, Optional, Tuple, Type

from lib.strategies.base import StrategyPlugin

_REGISTRY: Dict[str, StrategyPlugin] = {}
_ORDER: List[str] = []


def register(cls: Type[StrategyPlugin]) -> Type[StrategyPlugin]:
    instance = cls()
    if not instance.strategy_id:
        raise ValueError(f'{cls.__name__} missing strategy_id')
    if instance.strategy_id not in _REGISTRY:
        _ORDER.append(instance.strategy_id)
    _REGISTRY[instance.strategy_id] = instance
    return cls


def get_plugin(strategy_id: str) -> Optional[StrategyPlugin]:
    return _REGISTRY.get(strategy_id)


def all_plugins() -> List[StrategyPlugin]:
    return [_REGISTRY[sid] for sid in _ORDER]


def all_strategy_ids() -> Tuple[str, ...]:
    return tuple(_ORDER)


def topological_plugins(strategy_ids: Optional[List[str]] = None) -> List[StrategyPlugin]:
    """Return plugins ordered so upstream dependencies always run first."""
    wanted = list(strategy_ids) if strategy_ids is not None else list(_ORDER)
    visited = set()
    ordered: List[StrategyPlugin] = []

    def visit(sid: str):
        if sid in visited:
            return
        plugin = _REGISTRY.get(sid)
        if plugin is None:
            return
        for dep in plugin.depends_on:
            if dep in wanted:
                visit(dep)
        visited.add(sid)
        ordered.append(plugin)

    for sid in wanted:
        visit(sid)
    return ordered


def plugin_metadata(resolved_config: Optional[Dict[str, Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Serialize active plugin metadata (names, condition specs, presets, params) for Web/UI."""
    from lib.strategies.config import load_strategy_config
    cfg = resolved_config if resolved_config is not None else load_strategy_config()
    items = []
    for sid in _ORDER:
        plugin = _REGISTRY[sid]
        entry = cfg.get(sid)
        if not entry or not entry.get('enabled', True):
            continue
        params = entry['params']
        specs = plugin.condition_specs(params)
        items.append({
            'id': sid,
            'name_en': plugin.name_en,
            'name_zh': plugin.name_zh,
            'short_label': plugin.short_label or plugin.name_en,
            'score_key': plugin.score_key,
            'rule_version': plugin.rule_version,
            'preset': entry['preset'],
            'parameter_id': entry['parameter_id'],
            'min_sessions': plugin.min_sessions,
            'weekly_mode': plugin.weekly_mode,
            'parameters': params,
            'conditions': [
                {'key': s.key, 'en': s.label_en, 'zh': s.label_zh, 'weight': s.weight}
                for s in specs
            ],
        })
    return items
