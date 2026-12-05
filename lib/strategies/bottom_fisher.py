"""Bottom Fisher / Countertrend Watch strategy plugin (v2)."""
import math
from typing import Any, Dict, List

import pandas as pd

from lib.indicators import atr, detect_hammer, detect_macd_divergence, detect_rsi_divergence, macd, rsi, sma
from lib.strategies.base import ConditionSpec, StrategyContext, StrategyPlugin
from lib.strategies.registry import register


@register
class BottomFisherPlugin(StrategyPlugin):
    strategy_id = 'bottom_fisher_us'
    rule_version = 'bf-v2'
    name_en = 'Countertrend watch'
    name_zh = '逆势观察'
    short_label = 'BF'
    score_key = 'bf_score'
    min_sessions = 252
    depends_on = ('stage2_us',)

    default_params = {
        'price_to_sma200_min_pct': -15.0,
        'price_to_sma200_max_pct': 10.0,
        'quality_lookback_sessions': 120,
        'min_drawdown_52w_pct': -15.0,
        'min_drawdown_20d_pct': -8.0,
        'support_proximity_pct': 3.0,
        'rsi_period': 14,
        'rsi_oversold': 35.0,
        'rsi_divergence_window': 20,
        'vol_ratio_max': 0.65,
        'macd_fast': 12,
        'macd_slow': 26,
        'macd_signal': 9,
        'macd_div_min_atr_ratio': 0.05,
        'require_min_bottom_signals': 1,
        'min_pass': 5,
        'near_min_pass': 3,
        'confirm_vol_ratio': 1.5,
        'confirm_require_up_day': True,
    }

    presets = {
        'strict': {
            'rsi_oversold': 30.0,
            'vol_ratio_max': 0.55,
            'require_min_bottom_signals': 2,
            'min_pass': 6,
            'near_min_pass': 4,
            'confirm_require_up_day': True,
        },
        'balanced': {},
        'relaxed': {
            'price_to_sma200_min_pct': -20.0,
            'price_to_sma200_max_pct': 12.0,
            'min_drawdown_52w_pct': -12.0,
            'min_drawdown_20d_pct': -6.0,
            'rsi_oversold': 40.0,
            'vol_ratio_max': 0.75,
            'require_min_bottom_signals': 1,
            'min_pass': 4,
            'near_min_pass': 3,
            'confirm_require_up_day': False,
        },
    }

    def condition_specs(self, params: Dict[str, Any]) -> List[ConditionSpec]:
        lo, hi = params['price_to_sma200_min_pct'], params['price_to_sma200_max_pct']
        return [
            ConditionSpec('C1', f'Within {lo:+.0f}% / {hi:+.0f}% of SMA200', f'距 SMA200 在 {lo:+.0f}% 至 {hi:+.0f}%', 10),
            ConditionSpec('C2', f'Prior uptrend quality ({params["quality_lookback_sessions"]}d window)', f'近{params["quality_lookback_sessions"]}日具中期上升质地', 10),
            ConditionSpec('C3', f'52-week drawdown ≤ {params["min_drawdown_52w_pct"]:.0f}%', f'52周回撤至少{abs(params["min_drawdown_52w_pct"]):.0f}%', 10),
            ConditionSpec('C4', f'20-session drawdown ≤ {params["min_drawdown_20d_pct"]:.0f}%', f'20日回撤至少{abs(params["min_drawdown_20d_pct"]):.0f}%', 10),
            ConditionSpec('C5', f'Within {params["support_proximity_pct"]:.1f}% of MA50/150/200 support', f'距 MA50/150/200 支撑不超过{params["support_proximity_pct"]:.1f}%', 15),
            ConditionSpec('C6', f'RSI ≤ {params["rsi_oversold"]:.0f} or bullish divergence', f'RSI ≤ {params["rsi_oversold"]:.0f} 或底背离', 18),
            ConditionSpec('C7', f'10/50 volume ratio < {params["vol_ratio_max"]:.2f}', f'10/50日量比低于{params["vol_ratio_max"]:.2f}（卖压枯竭）', 12),
            ConditionSpec('C8', 'MACD bullish divergence or flip positive', 'MACD 底背离或柱状图翻正', 15),
        ]

    def validate_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        p = dict(params)
        for k in ('quality_lookback_sessions', 'rsi_period', 'rsi_divergence_window', 'macd_fast', 'macd_slow', 'macd_signal', 'require_min_bottom_signals', 'min_pass', 'near_min_pass'):
            if type(p[k]) is not int or p[k] < 0:
                raise ValueError(f'bottom_fisher_us: {k} must be non-negative integer')
        if not (1 <= p['near_min_pass'] <= p['min_pass'] <= 8):
            raise ValueError('bottom_fisher_us: require 1 <= near_min_pass <= min_pass <= 8')
        if not (0 <= p['require_min_bottom_signals'] <= 3):
            raise ValueError('bottom_fisher_us: require_min_bottom_signals must be in 0..3')
        if p['price_to_sma200_min_pct'] >= p['price_to_sma200_max_pct']:
            raise ValueError('bottom_fisher_us: price_to_sma200_min_pct must be < max_pct')
        if type(p['confirm_require_up_day']) is not bool:
            raise ValueError('bottom_fisher_us: confirm_require_up_day must be boolean')
        for k in ('price_to_sma200_min_pct', 'price_to_sma200_max_pct', 'min_drawdown_52w_pct', 'min_drawdown_20d_pct', 'support_proximity_pct', 'rsi_oversold', 'vol_ratio_max', 'macd_div_min_atr_ratio', 'confirm_vol_ratio'):
            if type(p[k]) not in (int, float) or not math.isfinite(p[k]):
                raise ValueError(f'bottom_fisher_us: {k} must be finite number')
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
        bonuses: Dict[str, bool] = {}

        sma50_s = sma(close, 50)
        sma150_s = sma(close, 150)
        sma200_s = sma(close, 200)
        sma50_v = float(sma50_s.iloc[-1])
        sma150_v = float(sma150_s.iloc[-1])
        sma200_v = float(sma200_s.iloc[-1])

        # C1: Price near SMA200
        pct_from_sma200 = (latest_price / sma200_v - 1) * 100
        lo, hi = params['price_to_sma200_min_pct'], params['price_to_sma200_max_pct']
        c1 = bool(lo <= pct_from_sma200 <= hi)
        conditions['C1'] = c1
        nested['sma200'] = round(sma200_v, 2)
        nested['pct_from_sma200'] = round(pct_from_sma200, 1)
        if not c1:
            details['C1'] = f'价格{"远低于" if pct_from_sma200 < lo else "远高于"} MA200 ({pct_from_sma200:+.1f}%)'

        # C2: Deterministic rolling trend quality (no permanent sticky entry_date!)
        s2 = ctx.upstream.get('stage2_us')
        lookback = min(params['quality_lookback_sessions'], len(data))
        recent_mask = (close.tail(lookback) > sma200_s.tail(lookback)) & (sma50_s.tail(lookback) > sma200_s.tail(lookback))
        quality_days = int(recent_mask.sum())
        c2 = bool((s2 and s2.get('status') == 'ok' and s2.get('is_signal')) or quality_days >= 10)
        conditions['C2'] = c2
        nested['quality_days_in_lookback'] = quality_days
        if not c2:
            details['C2'] = f'近{lookback}日中期多头天数不足 ({quality_days}天，需≥10天)'

        # C3: 52w drawdown sufficient
        week52_high = float(close.tail(252).max())
        week52_low = float(close.tail(252).min())
        pct_from_52w = (latest_price / week52_high - 1) * 100
        c3 = bool(pct_from_52w <= params['min_drawdown_52w_pct'])
        conditions['C3'] = c3
        nested['pct_from_52w_high'] = round(pct_from_52w, 1)
        if not c3:
            details['C3'] = f'回撤不充分 ({pct_from_52w:+.1f}%)'

        # C4: 20d drawdown sufficient
        high_20d = float(close.tail(20).max())
        pct_from_20d = (latest_price / high_20d - 1) * 100
        c4 = bool(pct_from_20d <= params['min_drawdown_20d_pct'])
        conditions['C4'] = c4
        nested['pct_from_20d_high'] = round(pct_from_20d, 1)
        if not c4:
            details['C4'] = f'近期跌幅不够 ({pct_from_20d:+.1f}%)'

        # C5: Near key moving average support
        support_levels = {'MA50': round(sma50_v, 2), 'MA150': round(sma150_v, 2), 'MA200': round(sma200_v, 2)}
        nearest_support = None
        nearest_dist = 999.0
        for name, level in support_levels.items():
            dist = abs(latest_price / level - 1) * 100
            if dist <= params['support_proximity_pct'] and dist < nearest_dist:
                nearest_dist = dist
                nearest_support = name
        c5 = nearest_support is not None
        conditions['C5'] = c5
        nested['nearest_support'] = nearest_support
        if not c5:
            dists = ', '.join(f'{n} {(latest_price/v-1)*100:+.1f}%' for n, v in support_levels.items())
            details['C5'] = f'未靠近关键支撑 ({dists})'

        # C6: RSI oversold or bullish divergence
        rsi_series = rsi(close, params['rsi_period'])
        current_rsi = float(rsi_series.iloc[-1]) if not pd.isna(rsi_series.iloc[-1]) else None
        rsi_oversold = bool(current_rsi is not None and current_rsi <= params['rsi_oversold'])
        rsi_div, _ = detect_rsi_divergence(close, rsi_series, params['rsi_divergence_window']) if current_rsi is not None else (False, '')
        c6 = bool(rsi_oversold or rsi_div) if current_rsi is not None else None
        conditions['C6'] = c6
        nested['rsi'] = round(current_rsi, 1) if current_rsi is not None else None
        nested['rsi_oversold'] = rsi_oversold
        nested['rsi_divergence'] = rsi_div
        if c6 is False:
            details['C6'] = f'RSI 未超卖且无背离 (RSI={current_rsi:.1f})'

        # C7: Volume dry-up
        if volume is not None and len(data) >= 50:
            vol_10d = float(volume.tail(10).mean())
            vol_50d = float(volume.tail(50).mean())
            vol_ratio = vol_10d / vol_50d if vol_50d > 0 else 1.0
            c7 = bool(vol_ratio < params['vol_ratio_max'])
            conditions['C7'] = c7
            nested['vol_ratio'] = round(vol_ratio, 2)
            if not c7:
                details['C7'] = f'卖压尚未枯竭 (量比 {vol_ratio:.2f})'
        else:
            conditions['C7'] = None
            nested['vol_ratio'] = None

        # C8: MACD bullish divergence (ATR-normalized delta!)
        macd_line, sig_line, hist = macd(close, params['macd_fast'], params['macd_slow'], params['macd_signal'])
        current_macd = float(macd_line.iloc[-1]) if not pd.isna(macd_line.iloc[-1]) else None
        current_sig = float(sig_line.iloc[-1]) if not pd.isna(sig_line.iloc[-1]) else None
        current_hist = float(hist.iloc[-1]) if not pd.isna(hist.iloc[-1]) else None
        atr_series = atr(data)
        atr_val = float(atr_series.iloc[-1]) if not pd.isna(atr_series.iloc[-1]) else None
        min_delta = (atr_val * params['macd_div_min_atr_ratio']) if (atr_val and atr_val > 0) else None
        macd_div, _ = detect_macd_divergence(close, hist, params['rsi_divergence_window'], min_delta=min_delta)
        conditions['C8'] = bool(macd_div)
        nested['macd'] = round(current_macd, 3) if current_macd is not None else None
        nested['macd_signal'] = round(current_sig, 3) if current_sig is not None else None
        nested['macd_histogram'] = round(current_hist, 3) if current_hist is not None else None
        nested['macd_divergence'] = bool(macd_div)
        if not macd_div:
            details['C8'] = 'MACD 无底背离且柱状图未翻正'

        # L4 Bonuses: Hammer + Upward volume confirmation (BUGFIX: requires up day!)
        is_hammer, pattern_name, hammer_detail = detect_hammer(data)
        bonuses['B1'] = bool(is_hammer)
        nested['candle_pattern'] = pattern_name if is_hammer else ''

        vol_confirmed = False
        if volume is not None and len(data) >= 2:
            v_now, v_prev = float(volume.iloc[-1]), float(volume.iloc[-2])
            up_day = bool(float(data['Close'].iloc[-1]) > float(data['Open'].iloc[-1]) and float(close.iloc[-1]) > float(close.iloc[-2]))
            if v_prev > 0 and (v_now / v_prev) >= params['confirm_vol_ratio']:
                if not params['confirm_require_up_day'] or up_day:
                    vol_confirmed = True
                    nested['vol_confirm_detail'] = f'放量{"收阳" if up_day else ""} {v_now/v_prev:.1f}x 前日'
        bonuses['B2'] = vol_confirmed

        valid = {k: v for k, v in conditions.items() if v is not None}
        passed = sum(1 for v in valid.values() if v)
        l3_passed = sum(1 for k in ('C6', 'C7', 'C8') if conditions.get(k) is True)

        # Hard L3 bottom-signal guard prevents triggering on falling knives!
        is_signal = (len(valid) == 8) and (passed >= params['min_pass']) and (l3_passed >= params['require_min_bottom_signals'])
        is_near = (len(valid) == 8) and (not is_signal) and (passed >= params['near_min_pass'])

        # Weights sum cleanly to 100 (bonuses capped at 100)
        weights = {'C1': 10, 'C2': 10, 'C3': 10, 'C4': 10, 'C5': 15, 'C6': 18, 'C7': 12, 'C8': 15}
        bf_score = sum(w for k, w in weights.items() if conditions.get(k) is True)
        if bonuses['B1']:
            bf_score = min(bf_score + 8, 100)
        if bonuses['B2']:
            bf_score = min(bf_score + 5, 100)
        if rsi_div and macd_div:
            bf_score = min(bf_score + 7, 100)

        sma10_v = float(sma(close, 10).iloc[-1])
        chg_5d = round((latest_price / float(close.iloc[-6]) - 1) * 100, 1) if len(data) >= 6 else None
        chg_20d = round((latest_price / float(close.iloc[-21]) - 1) * 100, 1) if len(data) >= 21 else None

        metrics = {
            'ticker': ctx.symbol,
            'name': ctx.name,
            'sector': ctx.sector,
            'price': round(latest_price, 2),
            'bf_score': int(min(bf_score, 100)),
            'is_bottom_signal': is_signal,
            'bonuses': bonuses,
            'week52_high': round(week52_high, 2),
            'week52_low': round(week52_low, 2),
            'sma50': round(sma50_v, 2),
            'sma200': round(sma200_v, 2),
            'sma10': round(sma10_v, 2),
            'chg_5d': chg_5d,
            'chg_20d': chg_20d,
            'l3_bottom_signals': l3_passed,
            'metrics': nested,
        }
        return self.make_output(
            status='ok' if len(valid) == 8 else 'insufficient_data',
            params=params,
            preset=preset,
            is_signal=is_signal,
            is_near=is_near,
            score=int(min(bf_score, 100)),
            conditions=conditions,
            condition_details=details,
            metrics=metrics,
        )
