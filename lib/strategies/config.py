"""Unified config/strategies.json loader, preset merger, and strict validator."""
import json
from pathlib import Path
from typing import Any, Dict, Optional

from lib.settings import settings
from lib.strategies.base import param_fingerprint
from lib.strategies.registry import all_plugins, get_plugin


def load_strategy_config(path: Optional[Path] = None, raw: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
    """Load and validate unified strategy configuration.

    Returns mapping:
        strategy_id -> {
            'enabled': bool,
            'preset': str,
            'params': dict (validated),
            'parameter_id': str,
            'rule_version': str,
        }
    """
    if raw is None:
        cfg_path = Path(path) if path is not None else settings().strategies_config
        if cfg_path.is_file():
            raw = json.loads(cfg_path.read_text(encoding='utf-8'))
        else:
            raw = {'version': 1, 'strategies': {}}

    if not isinstance(raw, dict) or type(raw.get('version')) is not int or raw['version'] != 1:
        raise ValueError('strategies.json must have integer version=1')
    entries = raw.get('strategies')
    if not isinstance(entries, dict):
        raise ValueError('strategies.json must contain a "strategies" object')

    unknown_ids = [sid for sid in entries if get_plugin(sid) is None]
    if unknown_ids:
        raise ValueError(f'Unknown strategy IDs in strategies.json: {", ".join(unknown_ids)}')

    resolved: Dict[str, Dict[str, Any]] = {}
    for plugin in all_plugins():
        sid = plugin.strategy_id
        user_entry = entries.get(sid)
        if user_entry is None:
            enabled = True
            preset = 'balanced'
            overrides = None
        else:
            if not isinstance(user_entry, dict):
                raise ValueError(f'{sid}: configuration entry must be an object')
            allowed_keys = {'enabled', 'preset', 'params'}
            extra = set(user_entry) - allowed_keys
            if extra:
                raise ValueError(f'{sid}: unexpected fields {sorted(extra)}')
            enabled = user_entry.get('enabled', True)
            if type(enabled) is not bool:
                raise ValueError(f'{sid}: enabled must be boolean')
            preset = user_entry.get('preset', 'balanced')
            overrides = user_entry.get('params')
            if overrides is not None and not isinstance(overrides, dict):
                raise ValueError(f'{sid}: params must be an object')

        params = plugin.resolve_params(preset=preset, overrides=overrides)
        resolved[sid] = {
            'enabled': enabled,
            'preset': preset,
            'params': params,
            'parameter_id': param_fingerprint(params),
            'rule_version': plugin.rule_version,
        }
    return resolved
