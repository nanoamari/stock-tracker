"""Volatility Contraction Pattern (VCP / Contraction Candidates) plugin (v2)."""
from datetime import datetime
import math
from typing import Any, Dict, List

from lib.indicators import bollinger_bandwidth
from lib.strategies.base import ConditionSpec, StrategyContext, StrategyPlugin
from lib.strategies.registry import register


@register
class ContractionPlugin(StrategyPlugin):
    strategy_id = 'contraction_us'
    rule_version = 'vcp-v2'
    name_en = 'Contraction candidates'
    name_zh = '收缩候选'
    short_label = 'VCP'
    score_key = 'vcp_score'
    min_sessions = 252
    depends_on = ('stage2_us',)

    default_params = {
        'require_stage2': True,
        'max_drawdown_52w_pct': -20.0,
        'max_drawdown_20d_pct': -10.0,
        'bbw_period': 20,
        'bbw_lookback': 120,
        'bbw_percentile_max': 25.0,
        'vol_ratio_max': 0.75,
        'vol_dry_days': 5,
        'vol_dry_min_count': 4,
        'sma50_slope_min': 0.0,
        'price_to_sma10_max_dev': 3.0,
        'require_any_of': ['C3', 'C4'],
        'require_all_of': [],
        'min_pass': 4,
        'near_min_pass': 3,
    }

    presets = {
        'strict': {
            'require_stage2': True,
            'max_drawdown_52w_pct': -15.0,
            'max_drawdown_20d_pct': -8.0,
            'bbw_percentile_max': 20.0,
            'vol_ratio_max': 0.70,
            'require_any_of': [],
            'require_all_of': ['C3', 'C4'],
            'min_pass': 5,
            'near_min_pass': 4,
        },
        'balanced': {},
        'relaxed': {
            'require_stage2': False,
            'max_drawdown_52w_pct': -25.0,
            'max_drawdown_20d_pct': -12.0,
            'bbw_percentile_max': 35.0,
            'vol_ratio_max': 0.85,
            'vol_dry_min_count': 3,
            'price_to_sma10_max_dev': 4.5,
            'require_any_of': ['C3', 'C4'],
            'require_all_of': [],
            'min_pass': 4,
            'near_min_pass': 3,
        },
    }

    def condition_specs(self, params: Dict[str, Any]) -> List[ConditionSpec]:
        return [
            ConditionSpec('C1', f'52-week drawdown ≥ {params["max_drawdown_52w_pct"]:.0f}%', f'52周高点回撤不超过{abs(params["max_drawdown_52w_pct"]):.0f}%', 15),
            ConditionSpec('C2', f'20-session drawdown ≥ {params["max_drawdown_20d_pct"]:.0f}%', f'20日高点回撤不超过{abs(params["max_drawdown_20d_pct"]):.0f}%', 20),
            ConditionSpec('C3', f'Bandwidth percentile ≤ {params["bbw_percentile_max"]:.0f}', f'布林带宽分位不超过{params["bbw_percentile_max"]:.0f}%', 25),
            ConditionSpec('C4', f'Volume ratio < {params["vol_ratio_max"]:.2f}; ≥{params["vol_dry_min_count"]}/{params["vol_dry_days"]} dry days', f'10/50量比低于{params["vol_ratio_max"]:.2f}且{params["vol_dry_days"]}天至少{params["vol_dry_min_count"]}天缩量', 20),
            ConditionSpec('C5', 'SMA50 rising over 20 sessions', 'SMA50 较20个交易日前上升', 10),
            ConditionSpec('C6', f'Within {params["price_to_sma10_max_dev"]:.1f}% of SMA10', f'距 SMA10 不超过{params["price_to_sma10_max_dev"]:.1f}%', 10),
        ]

    def validate_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        p = dict(params)
        if type(p['require_stage2']) is not bool:
            raise ValueError('contraction_us: require_stage2 must be boolean')
        for k in ('bbw_period', 'bbw_lookback', 'vol_dry_days', 'vol_dry_min_count', 'min_pass', 'near_min_pass'):
            if type(p[k]) is not int or p[k] < 1:
                raise ValueError(f'contraction_us: {k} must be a positive integer')
        if p['vol_dry_min_count'] > p['vol_dry_days']:
            raise ValueError('contraction_us: vol_dry_min_count cannot exceed vol_dry_days')
        if not (1 <= p['near_min_pass'] <= p['min_pass'] <= 6):
            raise ValueError('contraction_us: require 1 <= near_min_pass <= min_pass <= 6')
        for k in ('max_drawdown_52w_pct', 'max_drawdown_20d_pct', 'bbw_percentile_max', 'vol_ratio_max', 'sma50_slope_min', 'price_to_sma10_max_dev'):
            if type(p[k]) not in (int, float) or not math.isfinite(p[k]):
                raise ValueError(f'contraction_us: {k} must be finite number')
        valid_keys = {f'C{i}' for i in range(1, 7)}
        for list_key in ('require_any_of', 'require_all_of'):
            if not isinstance(p[list_key], list) or any(c not in valid_keys for c in p[list_key]):
                raise ValueError(f'contraction_us: {list_key} must be list of C1..C6')
        return p

    def evaluate(self, ctx: StrategyContext, params: Dict[str, Any], preset: str = 'balanced') -> Dict[str, Any]:
        data = ctx.frame
        if data is None or len(data) < self.min_sessions:
            return self.make_output(
                status='insufficient_data',
                params=params,
                preset=preset,
                reason=f'history_below_{self.min_sessions}_sessions',
            )

        s2 = ctx.upstream.get('stage2_us')
        if params['require_stage2']:
            if s2 is None or s2.get('status') != 'ok':
                return self.make_output(
                    status=s2['status'] if s2 else 'insufficient_data',
                    params=params,
                    preset=preset,
                    reason='stage2_unavailable',
                )
            if not s2.get('is_signal'):
                return self.make_output(
                    status='ok',
                    params=params,
                    preset=preset,
                    is_signal=False,
                    is_near=False,
                    score=None,
                    reason='outside_stage2_pool',
                    conditions={},
                )

        close = data['Close']
        volume = data['Volume'] if 'Volume' in data.columns else None
        latest_price = float(close.iloc[-1])

        conditions: Dict[str, Any] = {}
        details: Dict[str, str] = {}
        nested: Dict[str, Any] = {}

        # C1: 52w drawdown
        week52_high = float(close.tail(252).max())
        week52_low = float(close.tail(252).min())
        pct_from_52w = (latest_price / week52_high - 1) * 100
        c1 = bool(pct_from_52w >= params['max_drawdown_52w_pct'])
        conditions['C1'] = c1
        nested['pct_from_52w_high'] = round(pct_from_52w, 1)
        if not c1:
            details['C1'] = f'距52周高点回撤过大 ({pct_from_52w:+.1f}%)'

        # C2: 20d drawdown
        high_20d = float(close.tail(20).max())
        pct_from_20d = (latest_price / high_20d - 1) * 100
        c2 = bool(pct_from_20d >= params['max_drawdown_20d_pct'])
        conditions['C2'] = c2
        nested['pct_from_20d_high'] = round(pct_from_20d, 1)
        if not c2:
            details['C2'] = f'近期回撤过大 ({pct_from_20d:+.1f}%)'

        # C3: Bollinger bandwidth contraction
        bbw = bollinger_bandwidth(close, params['bbw_period'], 2.0)
        current_bbw = float(bbw.iloc[-1])
        lookback = min(params['bbw_lookback'], len(bbw.dropna()))
        if lookback >= 20:
            bbw_history = bbw.tail(lookback).dropna()
            bbw_pctile = float((bbw_history < current_bbw).sum() / len(bbw_history) * 100) if len(bbw_history) > 0 else 50.0
        else:
            bbw_pctile = 50.0
        c3 = bool(bbw_pctile <= params['bbw_percentile_max'])
        conditions['C3'] = c3
        nested['bbw'] = round(current_bbw, 2)
        nested['bbw_percentile'] = round(bbw_pctile, 0)
        if not c3:
            details['C3'] = f'波动率未收缩 (BBW {current_bbw:.1f}, P{bbw_pctile:.0f}%)'

        # C4: Volume dry-up
        if volume is not None and len(data) >= 50:
            vol_10d = float(volume.tail(10).mean())
            vol_50d = float(volume.tail(50).mean())
            vol_ratio = vol_10d / vol_50d if vol_50d > 0 else 1.0
            c4_ratio = bool(vol_ratio < params['vol_ratio_max'])
            recent_vol = volume.tail(params['vol_dry_days'])
            days_below = int((recent_vol < vol_50d).sum())
            c4_sustained = bool(days_below >= params['vol_dry_min_count'])
            c4 = c4_ratio and c4_sustained
            conditions['C4'] = c4
            nested['vol_ratio'] = round(vol_ratio, 2)
            nested['vol_dry_days'] = days_below
            if not c4:
                parts = []
                if not c4_ratio:
                    parts.append(f'量比 {vol_ratio:.2f}')
                if not c4_sustained:
                    parts.append(f'仅 {days_below}/{params["vol_dry_days"]} 天缩量')
                details['C4'] = '成交量未枯竭: ' + '; '.join(parts)
        else:
            conditions['C4'] = None
            nested['vol_ratio'] = None

        # C5: SMA50 slope positive
        sma50_series = close.rolling(50).mean()
        sma50_now = float(sma50_series.iloc[-1])
        sma50_prev = float(sma50_series.iloc[-21])
        sma50_slope = (sma50_now / sma50_prev - 1) * 100 if sma50_prev > 0 else 0.0
        c5 = bool(sma50_slope > params['sma50_slope_min'])
        conditions['C5'] = c5
        nested['sma50_slope'] = round(sma50_slope, 2)
        if not c5:
            details['C5'] = f'50日均线走平/下行 ({sma50_slope:+.2f}%/20d)'

        # C6: Price tight near SMA10
        sma10 = float(close.rolling(10).mean().iloc[-1])
        pct_from_sma10 = (latest_price / sma10 - 1) * 100
        c6 = bool(abs(pct_from_sma10) <= params['price_to_sma10_max_dev'])
        conditions['C6'] = c6
        nested['pct_from_sma10'] = round(pct_from_sma10, 1)
        nested['sma10'] = round(sma10, 2)
        if not c6:
            details['C6'] = f'偏离SMA10过远 ({pct_from_sma10:+.1f}%)'

        valid = {k: v for k, v in conditions.items() if v is not None}
        passed = sum(1 for v in valid.values() if v)

        # Hard contraction prerequisites prevent non-contracting stocks from triggering VCP!
        req_any_ok = (not params['require_any_of']) or any(conditions.get(k) is True for k in params['require_any_of'])
        req_all_ok = all(conditions.get(k) is True for k in params['require_all_of'])
        is_vcp = (len(valid) == 6) and (passed >= params['min_pass']) and req_any_ok and req_all_ok
        is_near = (len(valid) == 6) and (not is_vcp) and (passed >= params['near_min_pass'])

        weights = {'C1': 15, 'C2': 20, 'C3': 25, 'C4': 20, 'C5': 10, 'C6': 10}
        vcp_score = sum(w for k, w in weights.items() if conditions.get(k) is True)
        if conditions.get('C3') is True and bbw_pctile <= 10.0:
            vcp_score = min(vcp_score + 10, 100)
        if conditions.get('C4') is True and nested.get('vol_dry_days', 0) >= params['vol_dry_days']:
            vcp_score = min(vcp_score + 5, 100)

        # Fixed days_in_stage2: only count from prior entry_date if symbol was ALREADY active yesterday!
        days_in_stage2 = 0
        entry_price = None
        prior_s2 = ctx.prior_state.get('stage2_us') or {}
        if prior_s2.get('active') and prior_s2.get('entry_date'):
            entry_price = prior_s2.get('entry_price')
            try:
                days_in_stage2 = max(0, (data.index[-1].to_pydatetime().replace(tzinfo=None) - datetime.strptime(prior_s2['entry_date'], '%Y-%m-%d')).days)
            except Exception:
                days_in_stage2 = 0

        sma150_val = float(close.rolling(150).mean().iloc[-1]) if len(data) >= 150 else None
        chg_5d = round((latest_price / float(close.iloc[-6]) - 1) * 100, 1) if len(data) >= 6 else None
        chg_20d = round((latest_price / float(close.iloc[-21]) - 1) * 100, 1) if len(data) >= 21 else None

        metrics = {
            'ticker': ctx.symbol,
            'name': ctx.name,
            'sector': ctx.sector,
            'price': round(latest_price, 2),
            'vcp_score': int(min(vcp_score, 100)),
            'is_vcp': is_vcp,
            'days_in_stage2': days_in_stage2,
            'entry_price': entry_price,
            'week52_high': round(week52_high, 2),
            'week52_low': round(week52_low, 2),
            'sma50': round(sma50_now, 2),
            'sma150': round(sma150_val, 2) if sma150_val is not None else None,
            'sma10': round(sma10, 2),
            'chg_5d': chg_5d,
            'chg_20d': chg_20d,
            'metrics': nested,
        }
        return self.make_output(
            status='ok' if len(valid) == 6 else 'insufficient_data',
            params=params,
            preset=preset,
            is_signal=is_vcp,
            is_near=is_near,
            score=int(min(vcp_score, 100)),
            conditions=conditions,
            condition_details=details,
            metrics=metrics,
        )
