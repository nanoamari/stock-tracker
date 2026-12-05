"""BUY v1 pluggable strategy adapter (consolidation + quiet volume + volume breakout + upward close)."""
import math
from typing import Any, Dict, List

from lib.buy import RULE_VERSION, analyze as analyze_buy_v1
from lib.strategies.base import ConditionSpec, StrategyContext, StrategyPlugin
from lib.strategies.registry import register


@register
class BuyPlugin(StrategyPlugin):
    strategy_id = 'buy_us'
    rule_version = RULE_VERSION
    name_en = 'BUY'
    name_zh = 'BUY'
    short_label = 'BUY'
    score_key = 'buy_score'
    min_sessions = 41
    depends_on = ()

    default_params = {
        'sideways_sessions': 30,
        'max_range_pct': 12.0,
        'quiet_sessions': 20,
        'quiet_reference_sessions': 20,
        'max_quiet_ratio': 0.85,
        'volume_sessions': 20,
        'min_volume_multiple': 2.5,
    }

    presets = {
        'strict': {
            'sideways_sessions': 30,
            'max_range_pct': 10.0,
            'quiet_sessions': 20,
            'quiet_reference_sessions': 20,
            'max_quiet_ratio': 0.8,
            'volume_sessions': 20,
            'min_volume_multiple': 3.0,
        },
        'balanced': {},
        'relaxed': {
            'sideways_sessions': 20,
            'max_range_pct': 16.0,
            'quiet_sessions': 15,
            'quiet_reference_sessions': 15,
            'max_quiet_ratio': 0.90,
            'volume_sessions': 20,
            'min_volume_multiple': 2.0,
        },
    }

    def condition_specs(self, params: Dict[str, Any]) -> List[ConditionSpec]:
        return [
            ConditionSpec(
                'C1',
                f'Prior {params["sideways_sessions"]}d range ≤ {params["max_range_pct"]:.1f}% & quiet volume ≤ {params["max_quiet_ratio"]:.2f}×',
                f'此前{params["sideways_sessions"]}日振幅≤{params["max_range_pct"]:.1f}% 且低量比≤{params["max_quiet_ratio"]:.2f}×',
                33.33,
            ),
            ConditionSpec(
                'C2',
                f'Signal volume ≥ {params["min_volume_multiple"]:.1f}× prior {params["volume_sessions"]}d mean',
                f'信号日量达到前{params["volume_sessions"]}日均量的{params["min_volume_multiple"]:.1f}倍',
                33.33,
            ),
            ConditionSpec(
                'C3',
                'Close > open and previous close',
                '收盘价高于开盘价且高于前日收盘价',
                33.34,
            ),
        ]

    def validate_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        p = dict(params)
        for key in ('sideways_sessions', 'quiet_sessions', 'quiet_reference_sessions', 'volume_sessions'):
            if type(p[key]) is not int or not 2 <= p[key] <= 252:
                raise ValueError('buy_us: invalid session count ' + key)
        for key in ('max_range_pct', 'max_quiet_ratio', 'min_volume_multiple'):
            if type(p[key]) not in (int, float) or not math.isfinite(p[key]) or p[key] <= 0:
                raise ValueError('buy_us: invalid threshold ' + key)
        if not (p['max_range_pct'] < 100 and p['max_quiet_ratio'] < 1 and p['min_volume_multiple'] > 1):
            raise ValueError('buy_us: inconsistent thresholds')
        return p

    def evaluate(self, ctx: StrategyContext, params: Dict[str, Any], preset: str = 'balanced') -> Dict[str, Any]:
        buy_params = {'version': 1, **params}
        raw = analyze_buy_v1(ctx.frame, ctx.target_date, buy_params)
        details: Dict[str, str] = {}
        if raw['status'] == 'ok':
            if not raw['conditions']['C1']:
                details['C1'] = f'振幅 {raw["range_pct"]:.1f}%（上限 {params["max_range_pct"]:.1f}%），低量比 {raw["quiet_volume_ratio"]:.2f}x（上限 {params["max_quiet_ratio"]:.2f}x）'
            if not raw['conditions']['C2']:
                details['C2'] = f'当日放量 {raw["buy_volume_multiple"]:.2f}x（需≥{params["min_volume_multiple"]:.1f}x）'
            if not raw['conditions']['C3']:
                details['C3'] = f'开盘 ${raw["signal_open"]:.2f} → 收盘 ${raw["signal_close"]:.2f}（前收 ${raw["previous_close"]:.2f}）'
        is_near = bool(raw['status'] == 'ok' and raw.get('in_buy_pool') and not raw.get('is_buy'))
        return self.make_output(
            status=raw['status'],
            params=buy_params,
            preset=preset,
            is_signal=raw['is_buy'],
            is_near=is_near,
            score=raw.get('buy_score'),
            reason=raw.get('reason'),
            conditions=raw['conditions'],
            condition_details=details,
            metrics=raw,
        )
