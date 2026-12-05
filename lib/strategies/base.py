"""Pluggable strategy abstractions, parameter fingerprinting, and normalized outputs."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import hashlib
import json
import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd


def clean_value(value: Any) -> Any:
    """Recursively convert numpy types and non-finite floats into strict JSON-safe Python values."""
    if isinstance(value, dict):
        return {k: clean_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_value(v) for v in value]
    if isinstance(value, np.generic):
        return clean_value(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def param_fingerprint(params: Dict[str, Any]) -> str:
    payload = json.dumps(clean_value(params), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:12]


@dataclass(frozen=True)
class ConditionSpec:
    key: str
    label_en: str
    label_zh: str
    weight: float = 0.0


@dataclass(frozen=True)
class StrategyContext:
    symbol: str
    name: str
    sector: str
    target_date: str
    frame: Optional[pd.DataFrame]
    valid_session_count: int = 0
    benchmarks: Dict[str, Optional[pd.DataFrame]] = field(default_factory=dict)
    upstream: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    prior_state: Dict[str, Dict[str, Any]] = field(default_factory=dict)


class StrategyPlugin(ABC):
    """Base contract for every pluggable stock evaluation strategy."""

    strategy_id: str = ''
    rule_version: str = 'v2'
    name_en: str = ''
    name_zh: str = ''
    short_label: str = ''
    score_key: str = 'score'
    min_sessions: int = 252
    depends_on: Tuple[str, ...] = ()
    weekly_mode: Optional[str] = None
    default_params: Dict[str, Any] = {}
    presets: Dict[str, Dict[str, Any]] = {}

    @abstractmethod
    def condition_specs(self, params: Dict[str, Any]) -> List[ConditionSpec]:
        """Return ordered condition specs matching the evaluated C1..Cn keys."""

    @abstractmethod
    def validate_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Validate and return normalized parameters; raise ValueError on bad input."""

    @abstractmethod
    def evaluate(self, ctx: StrategyContext, params: Dict[str, Any], preset: str = 'balanced') -> Dict[str, Any]:
        """Evaluate one symbol using immutable context and validated parameters."""

    def resolve_params(self, preset: str = 'balanced', overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if preset not in ('strict', 'balanced', 'relaxed'):
            raise ValueError(f'{self.strategy_id}: preset must be strict, balanced, or relaxed')
        merged = dict(self.default_params)
        merged.update(self.presets.get(preset, {}))
        if overrides:
            unknown = set(overrides) - set(self.default_params)
            if unknown:
                raise ValueError(f'{self.strategy_id}: unknown parameters {sorted(unknown)}')
            merged.update(overrides)
        return self.validate_params(merged)

    def make_output(
        self,
        *,
        status: str,
        params: Dict[str, Any],
        preset: str = 'balanced',
        is_signal: Optional[bool] = None,
        is_near: bool = False,
        score: Optional[float] = None,
        reason: Optional[str] = None,
        conditions: Optional[Dict[str, Optional[bool]]] = None,
        condition_details: Optional[Dict[str, str]] = None,
        metrics: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        specs = self.condition_specs(params)
        total = len(specs)
        conds = dict(conditions) if conditions is not None else {s.key: None for s in specs}
        if status == 'ok' and conds and any(v is None for v in conds.values()):
            status, reason, is_signal, is_near = 'insufficient_data', 'missing_condition', None, False
        passed = sum(v is True for v in conds.values())
        pid = param_fingerprint(params)
        clean_metrics = clean_value(metrics or {})
        clean_metrics.setdefault('rule_version', self.rule_version)
        clean_metrics.setdefault('preset', preset)
        clean_metrics.setdefault('parameter_id', pid)
        clean_metrics.setdefault('parameters', clean_value(params))
        if condition_details:
            clean_metrics['condition_details'] = clean_value(condition_details)
        if score is not None:
            clean_metrics[self.score_key] = clean_value(score)
        return clean_value({
            'status': status,
            'is_signal': bool(is_signal) if status == 'ok' else None,
            'near': bool(is_near) if status == 'ok' and not is_signal else False,
            'score': score if status == 'ok' else None,
            'reason': reason,
            'conditions': conds,
            'condition_details': clean_value(condition_details or {}),
            'total': total,
            'passed': passed,
            'rule_version': self.rule_version,
            'preset': preset,
            'parameter_id': pid,
            'parameters': clean_value(params),
            'metrics': clean_metrics,
            'weekly_mode': self.weekly_mode,
        })
