"""Multi-factor Buying Checklist strategy plugin (v2)."""
import math
from typing import Any, Dict, List

import pandas as pd

from lib.indicators import elder_impulse_weekly, ema, macd, rsi, sma
from lib.strategies.base import ConditionSpec, StrategyContext, StrategyPlugin
from lib.strategies.registry import register


@register
class ChecklistPlugin(StrategyPlugin):
    strategy_id = 'checklist_us'
    rule_version = 'checklist-v2'
    name_en = 'Checklist'
    name_zh = '条件清单'
    short_label = 'BC'
    score_key = 'bc_score'
    min_sessions = 252
    depends_on = ('stage2_us',)
    weekly_mode = 'provisional'

    default_params = {
        'weekly_impulse_required': 'green',
        'ema_fast': 10,
        'ema_slow': 21,
        'rsi_period': 14,
        'rsi_low': 40.0,
        'rsi_high': 70.0,
        'require_above_sma200': True,
        'max_drawdown_52w_pct': -25.0,
        'min_above_52w_low_pct': 10.0,
        'vol_ratio_min': 1.0,
        'vol_expansion_days': 3,
        'vol_expansion_mult': 1.5,
        'vol_expansion_require_up_day': True,
        'min_pass': 7,
        'near_min_pass': 5,
    }

    presets = {
        'strict': {
            'rsi_low': 45.0,
            'rsi_high': 68.0,
            'require_above_sma200': True,
            'max_drawdown_52w_pct': -20.0,
            'vol_expansion_mult': 1.8,
            'vol_expansion_require_up_day': True,
            'min_pass': 9,
            'near_min_pass': 7,
        },
        'balanced': {},
        'relaxed': {
            'rsi_low': 35.0,
            'rsi_high': 75.0,
            'require_above_sma200': False,
            'max_drawdown_52w_pct': -30.0,
            'vol_ratio_min': 0.9,
            'vol_expansion_mult': 1.3,
            'vol_expansion_require_up_day': False,
            'min_pass': 6,
            'near_min_pass': 4,
        },
    }

    def condition_specs(self, params: Dict[str, Any]) -> List[ConditionSpec]:
        c6_en = 'Price above SMA50 and SMA200' if params['require_above_sma200'] else 'Price above SMA50'
        c6_zh = '价格高于 SMA50 和 SMA200' if params['require_above_sma200'] else '价格高于 SMA50'
        c10_en = f'Up-day volume > {params["vol_expansion_mult"]:.1f}× in last {params["vol_expansion_days"]}d' if params['vol_expansion_require_up_day'] else f'Volume > {params["vol_expansion_mult"]:.1f}× in last {params["vol_expansion_days"]}d'
        c10_zh = f'近{params["vol_expansion_days"]}日有上涨放量(>{params["vol_expansion_mult"]:.1f}×)' if params['vol_expansion_require_up_day'] else f'近{params["vol_expansion_days"]}日有放量(>{params["vol_expansion_mult"]:.1f}×)'
        return [
            ConditionSpec('C1', f'Weekly Elder Impulse {params["weekly_impulse_required"]} (provisional week)', f'周线冲量为{params["weekly_impulse_required"]}（含本周暂态）', 12),
            ConditionSpec('C2', f'EMA{params["ema_fast"]} > EMA{params["ema_slow"]}', f'EMA{params["ema_fast"]} 高于 EMA{params["ema_slow"]}', 8),
            ConditionSpec('C3', 'SMA50 > SMA200', 'SMA50 高于 SMA200（多头排列）', 10),
            ConditionSpec('C4', f'RSI between {params["rsi_low"]:.0f} and {params["rsi_high"]:.0f}', f'RSI 处于 {params["rsi_low"]:.0f}–{params["rsi_high"]:.0f} 健康区间', 9),
            ConditionSpec('C5', 'MACD histogram rising', 'MACD 柱状图上升（动量增强）', 8),
            ConditionSpec('C6', c6_en, c6_zh, 10),
            ConditionSpec('C7', f'52-week drawdown ≥ {params["max_drawdown_52w_pct"]:.0f}%', f'52周回撤不超过{abs(params["max_drawdown_52w_pct"]):.0f}%', 8),
            ConditionSpec('C8', f'At least {params["min_above_52w_low_pct"]:.0f}% above 52-week low', f'距52周低点至少上涨{params["min_above_52w_low_pct"]:.0f}%', 7),
            ConditionSpec('C9', f'10/50-day volume ratio ≥ {params["vol_ratio_min"]:.2f}', f'10/50日量比至少 {params["vol_ratio_min"]:.2f}', 9),
            ConditionSpec('C10', c10_en, c10_zh, 9),
            ConditionSpec('C11', 'Stage 2 confirmed in this batch', '同批次 Stage 2 已确认', 10),
        ]

    def validate_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        p = dict(params)
        if p['weekly_impulse_required'] not in ('green', 'blue'):
            raise ValueError('checklist_us: weekly_impulse_required must be green or blue')
        for k in ('ema_fast', 'ema_slow', 'rsi_period', 'vol_expansion_days', 'min_pass', 'near_min_pass'):
            if type(p[k]) is not int or p[k] < 1:
                raise ValueError(f'checklist_us: {k} must be a positive integer')
        if p['ema_fast'] >= p['ema_slow']:
            raise ValueError('checklist_us: ema_fast must be < ema_slow')
        if not (1 <= p['near_min_pass'] <= p['min_pass'] <= 11):
            raise ValueError('checklist_us: require 1 <= near_min_pass <= min_pass <= 11')
        for k in ('require_above_sma200', 'vol_expansion_require_up_day'):
            if type(p[k]) is not bool:
                raise ValueError(f'checklist_us: {k} must be boolean')
        for k in ('rsi_low', 'rsi_high', 'max_drawdown_52w_pct', 'min_above_52w_low_pct', 'vol_ratio_min', 'vol_expansion_mult'):
            if type(p[k]) not in (int, float) or not math.isfinite(p[k]):
                raise ValueError(f'checklist_us: {k} must be finite number')
        if p['rsi_low'] >= p['rsi_high']:
            raise ValueError('checklist_us: rsi_low must be < rsi_high')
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

        close = data['Close']
        volume = data['Volume'] if 'Volume' in data.columns else None
        latest_price = float(close.iloc[-1])

        conditions: Dict[str, Any] = {}
        details: Dict[str, str] = {}
        nested: Dict[str, Any] = {}

        # C1: Weekly Elder Impulse
        elder = elder_impulse_weekly(data)
        weekly_impulse = elder['weekly_impulse']
        c1 = (weekly_impulse == params['weekly_impulse_required']) if elder['weekly_ema13'] is not None else None
        conditions['C1'] = c1
        nested.update({
            'weekly_impulse': weekly_impulse,
            'weekly_ema13': elder['weekly_ema13'],
            'weekly_macd_hist': elder['weekly_macd_hist'],
            'weekly_trend': elder['weekly_trend'],
            'impulse_streak': elder['impulse_streak'],
        })
        if c1 is False:
            details['C1'] = f'周线 Impulse 为 {weekly_impulse}（需要 {params["weekly_impulse_required"]}）'

        # C2: Daily EMA fast > slow
        ema_f = float(ema(close, params['ema_fast']).iloc[-1])
        ema_s = float(ema(close, params['ema_slow']).iloc[-1])
        c2 = bool(ema_f > ema_s)
        conditions['C2'] = c2
        nested['ema10'] = round(ema_f, 2)
        nested['ema21'] = round(ema_s, 2)
        if not c2:
            details['C2'] = f'EMA{params["ema_fast"]} ({ema_f:.2f}) ≤ EMA{params["ema_slow"]} ({ema_s:.2f})'

        # C3: SMA50 > SMA200
        sma50_v = float(sma(close, 50).iloc[-1])
        sma200_v = float(sma(close, 200).iloc[-1])
        c3 = bool(sma50_v > sma200_v)
        conditions['C3'] = c3
        nested['sma50'] = round(sma50_v, 2)
        nested['sma200'] = round(sma200_v, 2)
        if not c3:
            details['C3'] = f'SMA50 ({sma50_v:.2f}) ≤ SMA200 ({sma200_v:.2f})，死叉状态'

        # C4: RSI healthy range
        rsi_series = rsi(close, params['rsi_period'])
        current_rsi = float(rsi_series.iloc[-1]) if not pd.isna(rsi_series.iloc[-1]) else None
        if current_rsi is not None:
            c4 = bool(params['rsi_low'] <= current_rsi <= params['rsi_high'])
            conditions['C4'] = c4
            nested['rsi'] = round(current_rsi, 1)
            if not c4:
                details['C4'] = f'RSI {current_rsi:.1f} 超出健康区间 ({params["rsi_low"]:.0f}-{params["rsi_high"]:.0f})'
        else:
            conditions['C4'] = None
            nested['rsi'] = None

        # C5: MACD histogram rising
        _, _, histogram = macd(close)
        cur_h = float(histogram.iloc[-1]) if not pd.isna(histogram.iloc[-1]) else None
        prev_h = float(histogram.iloc[-2]) if len(histogram) >= 2 and not pd.isna(histogram.iloc[-2]) else None
        if cur_h is not None and prev_h is not None:
            c5 = bool(cur_h > prev_h)
            conditions['C5'] = c5
            nested['macd_histogram'] = round(cur_h, 3)
            nested['macd_hist_prev'] = round(prev_h, 3)
            if not c5:
                details['C5'] = f'MACD 柱状图下降 {prev_h:.3f}→{cur_h:.3f}'
        else:
            conditions['C5'] = None

        # C6: Price above SMA50 (and SMA200 when configured — BUGFIX matching UI description!)
        above_50 = latest_price > sma50_v
        above_200 = latest_price > sma200_v
        c6 = bool(above_50 and (above_200 if params['require_above_sma200'] else True))
        conditions['C6'] = c6
        if not c6:
            if not above_50:
                details['C6'] = f'价格 ${latest_price:.2f} 低于 SMA50 ${sma50_v:.2f} ({(latest_price/sma50_v-1)*100:+.1f}%)'
            else:
                details['C6'] = f'价格 ${latest_price:.2f} 低于 SMA200 ${sma200_v:.2f} ({(latest_price/sma200_v-1)*100:+.1f}%)'

        # C7: 52w drawdown
        week52_high = float(close.tail(252).max())
        week52_low = float(close.tail(252).min())
        pct_from_high = (latest_price / week52_high - 1) * 100
        c7 = bool(pct_from_high >= params['max_drawdown_52w_pct'])
        conditions['C7'] = c7
        nested['pct_from_52w_high'] = round(pct_from_high, 1)
        if not c7:
            details['C7'] = f'距52周高点回撤 {pct_from_high:.1f}%，超过阈值'

        # C8: Above 52w low
        pct_from_low = (latest_price / week52_low - 1) * 100
        c8 = bool(pct_from_low >= params['min_above_52w_low_pct'])
        conditions['C8'] = c8
        nested['pct_from_52w_low'] = round(pct_from_low, 1)
        if not c8:
            details['C8'] = f'距52周低点仅涨 {pct_from_low:.1f}%，未充分脱离底部'

        # C9: 10/50 volume ratio
        if volume is not None and len(data) >= 50:
            vol_10d = float(volume.tail(10).mean())
            vol_50d = float(volume.tail(50).mean())
            vol_ratio = vol_10d / vol_50d if vol_50d > 0 else 0.0
            c9 = bool(vol_ratio >= params['vol_ratio_min'])
            conditions['C9'] = c9
            nested['vol_ratio'] = round(vol_ratio, 2)
            nested['vol_10d'] = int(vol_10d)
            nested['vol_50d'] = int(vol_50d)
            if not c9:
                details['C9'] = f'量比 {vol_ratio:.2f} 低于阈值 {params["vol_ratio_min"]:.2f}'
        else:
            conditions['C9'] = None
            nested['vol_ratio'] = None

        # C10: Recent upward volume expansion (BUGFIX: no longer counts panic selloffs!)
        if volume is not None and len(data) >= 50:
            vol_50d_v = float(volume.tail(50).mean())
            days_n = params['vol_expansion_days']
            recent_vols = volume.tail(days_n)
            vol_hit = (recent_vols > vol_50d_v * params['vol_expansion_mult']) if vol_50d_v > 0 else pd.Series(False, index=recent_vols.index)
            if params['vol_expansion_require_up_day']:
                up_mask = (close.diff().tail(days_n) > 0) & (close.tail(days_n) >= data['Open'].tail(days_n))
                c10 = bool((vol_hit & up_mask).any())
            else:
                c10 = bool(vol_hit.any())
            conditions['C10'] = c10
            if not c10:
                details['C10'] = f'近 {days_n} 天无{"上涨" if params["vol_expansion_require_up_day"] else ""}放量突破 (需 > {vol_50d_v*params["vol_expansion_mult"]:.0f})'
        else:
            conditions['C10'] = None

        # C11: Stage 2 confirmation
        s2 = ctx.upstream.get('stage2_us')
        if s2 is None or s2.get('status') != 'ok':
            conditions['C11'] = None
            details['C11'] = '同批次 Stage 2 不可用'
        else:
            c11 = bool(s2.get('is_signal'))
            conditions['C11'] = c11
            nested['stage2_active'] = c11
            if not c11:
                details['C11'] = '未处于 Stage 2 趋势中'

        valid = {k: v for k, v in conditions.items() if v is not None}
        passed = sum(1 for v in valid.values() if v)
        is_signal = (len(valid) == 11) and (passed >= params['min_pass'])
        is_near = (len(valid) == 11) and (not is_signal) and (passed >= params['near_min_pass'])

        # Normalized 100-point weights
        weights = {
            'C1': 12, 'C2': 8, 'C3': 10,
            'C4': 9, 'C5': 8,
            'C6': 10, 'C7': 8, 'C8': 7,
            'C9': 9, 'C10': 9,
            'C11': 10,
        }
        bc_score = sum(w for k, w in weights.items() if conditions.get(k) is True)
        if elder['impulse_streak'] >= 2:
            bc_score = min(bc_score + 5, 100)

        sma10_v = round(float(sma(close, 10).iloc[-1]), 2)
        chg_5d = round((latest_price / float(close.iloc[-6]) - 1) * 100, 1) if len(data) >= 6 else None
        chg_20d = round((latest_price / float(close.iloc[-21]) - 1) * 100, 1) if len(data) >= 21 else None

        metrics = {
            'ticker': ctx.symbol,
            'name': ctx.name,
            'sector': ctx.sector,
            'price': round(latest_price, 2),
            'bc_score': int(min(bc_score, 100)),
            'is_bc_signal': is_signal,
            'weekly_impulse': weekly_impulse,
            'weekly_trend': elder['weekly_trend'],
            'impulse_streak': elder['impulse_streak'],
            'week52_high': round(week52_high, 2),
            'week52_low': round(week52_low, 2),
            'sma50': round(sma50_v, 2),
            'sma200': round(sma200_v, 2),
            'sma10': sma10_v,
            'chg_5d': chg_5d,
            'chg_20d': chg_20d,
            'metrics': nested,
        }
        return self.make_output(
            status='ok' if len(valid) == 11 else 'insufficient_data',
            params=params,
            preset=preset,
            is_signal=is_signal,
            is_near=is_near,
            score=int(min(bc_score, 100)),
            conditions=conditions,
            condition_details=details,
            metrics=metrics,
        )
