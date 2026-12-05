"""Stage 2 Trend Template strategy plugin (Minervini / Weinstein v2)."""
import math
from typing import Any, Dict, List

from lib.indicators import sma
from lib.strategies.base import ConditionSpec, StrategyContext, StrategyPlugin
from lib.strategies.registry import register


@register
class Stage2Plugin(StrategyPlugin):
    strategy_id = 'stage2_us'
    rule_version = 'stage2-v2'
    name_en = 'Stage 2'
    name_zh = 'Stage 2 趋势'
    short_label = 'S2'
    score_key = 'trend_power'
    min_sessions = 252
    depends_on = ()

    default_params = {
        'sma_short': 50,
        'sma_mid': 150,
        'sma_long': 200,
        'sma200_slope_sessions': 20,
        'min_above_52w_low_pct': 25.0,
        'max_below_52w_high_pct': -25.0,
        'rs_sessions': 126,
        'min_rs_diff_pct': 0.0,
        'require_all': True,
        'min_pass': 8,
        'near_min_pass': 6,
        'overextended_sma50_pct': 20.0,
    }

    presets = {
        'strict': {
            'min_above_52w_low_pct': 30.0,
            'max_below_52w_high_pct': -15.0,
            'min_rs_diff_pct': 5.0,
            'require_all': True,
            'min_pass': 8,
            'near_min_pass': 7,
            'overextended_sma50_pct': 15.0,
        },
        'balanced': {},
        'relaxed': {
            'min_above_52w_low_pct': 20.0,
            'max_below_52w_high_pct': -30.0,
            'min_rs_diff_pct': -5.0,
            'require_all': False,
            'min_pass': 7,
            'near_min_pass': 5,
            'overextended_sma50_pct': 25.0,
        },
    }

    def condition_specs(self, params: Dict[str, Any]) -> List[ConditionSpec]:
        s, m, l = params['sma_short'], params['sma_mid'], params['sma_long']
        lo = params['min_above_52w_low_pct']
        hi = abs(params['max_below_52w_high_pct'])
        rs = params['rs_sessions']
        slope = params['sma200_slope_sessions']
        return [
            ConditionSpec('C1', f'Price > SMA{m} and SMA{l}', f'价格高于 SMA{m} 和 SMA{l}', 12.5),
            ConditionSpec('C2', f'SMA{m} > SMA{l}', f'SMA{m} 高于 SMA{l}', 12.5),
            ConditionSpec('C3', f'SMA{l} rising over {slope} sessions', f'SMA{l} 较{slope}个交易日前上升', 12.5),
            ConditionSpec('C4', f'SMA{s} > SMA{m} and SMA{l}', f'SMA{s} 高于 SMA{m} 和 SMA{l}', 12.5),
            ConditionSpec('C5', f'Price > SMA{s}', f'价格高于 SMA{s}', 12.5),
            ConditionSpec('C6', f'Price ≥ {lo:.0f}% above 52-week low', f'距52周低点上涨至少{lo:.0f}%', 12.5),
            ConditionSpec('C7', f'Within {hi:.0f}% of 52-week high', f'距52周高点回撤不超过{hi:.0f}%', 12.5),
            ConditionSpec('C8', f'{rs}-session return outperforms SPY', f'{rs}交易日相对强度跑赢 SPY', 12.5),
        ]

    def validate_params(self, params: Dict[str, Any]) -> Dict[str, Any]:
        p = dict(params)
        for k in ('sma_short', 'sma_mid', 'sma_long', 'sma200_slope_sessions', 'rs_sessions', 'min_pass', 'near_min_pass'):
            if type(p[k]) is not int or p[k] < 1:
                raise ValueError(f'stage2_us: {k} must be a positive integer')
        if not (p['sma_short'] < p['sma_mid'] < p['sma_long']):
            raise ValueError('stage2_us: require sma_short < sma_mid < sma_long')
        if not (1 <= p['near_min_pass'] <= p['min_pass'] <= 8):
            raise ValueError('stage2_us: require 1 <= near_min_pass <= min_pass <= 8')
        if type(p['require_all']) is not bool:
            raise ValueError('stage2_us: require_all must be boolean')
        for k in ('min_above_52w_low_pct', 'max_below_52w_high_pct', 'min_rs_diff_pct', 'overextended_sma50_pct'):
            if type(p[k]) not in (int, float) or not math.isfinite(p[k]):
                raise ValueError(f'stage2_us: {k} must be finite number')
        if p['max_below_52w_high_pct'] >= 0 or p['max_below_52w_high_pct'] <= -100:
            raise ValueError('stage2_us: max_below_52w_high_pct must be in (-100, 0)')
        if p['overextended_sma50_pct'] <= 0:
            raise ValueError('stage2_us: overextended_sma50_pct must be positive')
        return p

    def evaluate(self, ctx: StrategyContext, params: Dict[str, Any], preset: str = 'balanced') -> Dict[str, Any]:
        data = ctx.frame
        need = max(252, params['sma_long'] + params['sma200_slope_sessions'] + 1, params['rs_sessions'] + 1)
        if data is None or len(data) < need:
            return self.make_output(
                status='insufficient_data',
                params=params,
                preset=preset,
                reason=f'history_below_{need}_sessions',
                metrics={'available_sessions': 0 if data is None else len(data), 'required_sessions': need},
            )

        close = data['Close']
        s_len, m_len, l_len = params['sma_short'], params['sma_mid'], params['sma_long']
        slope_n = params['sma200_slope_sessions']
        rs_n = params['rs_sessions']

        sma_s = sma(close, s_len)
        sma_m = sma(close, m_len)
        sma_l = sma(close, l_len)

        price = float(close.iloc[-1])
        sma50_val = float(sma_s.iloc[-1])
        sma150_val = float(sma_m.iloc[-1])
        sma200_val = float(sma_l.iloc[-1])
        sma200_prev = float(sma_l.iloc[-(slope_n + 1)])

        week52_high = float(close.tail(252).max())
        week52_low = float(close.tail(252).min())

        conditions: Dict[str, Any] = {}
        details: Dict[str, str] = {}

        # C1: Price > SMA150 and SMA200
        c1 = bool(price > sma150_val and price > sma200_val)
        conditions['C1'] = c1
        if not c1:
            worst = min((price / sma150_val - 1) * 100, (price / sma200_val - 1) * 100)
            details['C1'] = f'价格低于长期均线 ({worst:+.1f}%)'

        # C2: SMA150 > SMA200
        c2 = bool(sma150_val > sma200_val)
        conditions['C2'] = c2
        if not c2:
            gap = (sma150_val / sma200_val - 1) * 100
            details['C2'] = f'{m_len}日均线仍低于{l_len}日 ({gap:+.1f}%)'

        # C3: SMA200 rising over slope_n sessions
        c3 = bool(sma200_val > sma200_prev)
        conditions['C3'] = c3
        if not c3:
            gap = (sma200_val / sma200_prev - 1) * 100
            details['C3'] = f'{l_len}日均线走平/下行 ({gap:+.1f}%/{slope_n}d)'

        # C4: SMA50 > SMA150 and SMA200
        c4 = bool(sma50_val > sma150_val and sma50_val > sma200_val)
        conditions['C4'] = c4
        if not c4:
            worst = min((sma50_val / sma150_val - 1) * 100, (sma50_val / sma200_val - 1) * 100)
            details['C4'] = f'短期均线尚未多头排列 ({worst:+.1f}%)'

        # C5: Price > SMA50
        c5 = bool(price > sma50_val)
        conditions['C5'] = c5
        if not c5:
            gap = (price / sma50_val - 1) * 100
            details['C5'] = f'价格低于{s_len}日均线 ({gap:+.1f}%，需涨 ${sma50_val - price:.2f})'

        # C6: Price >= 52w low * (1 + min_above_52w_low_pct/100)
        low_mult = 1.0 + params['min_above_52w_low_pct'] / 100.0
        c6_threshold = week52_low * low_mult
        c6 = bool(price > c6_threshold)
        conditions['C6'] = c6
        if not c6:
            gap = (price / c6_threshold - 1) * 100
            details['C6'] = f'距52周低点涨幅不足{params["min_above_52w_low_pct"]:.0f}% ({gap:+.1f}%)'

        # C7: Price > 52w high * (1 + max_below_52w_high_pct/100)
        high_mult = 1.0 + params['max_below_52w_high_pct'] / 100.0
        c7_threshold = week52_high * high_mult
        c7 = bool(price > c7_threshold)
        conditions['C7'] = c7
        if not c7:
            gap = (price / c7_threshold - 1) * 100
            details['C7'] = f'距52周高点回撤过大 ({gap:+.1f}%)'

        # C8: Relative strength vs SPY on aligned sessions
        spy_data = ctx.benchmarks.get('SPY')
        stock_return_6m = None
        spy_return_6m = None
        if spy_data is not None and len(spy_data) >= rs_n + 1 and len(data) >= rs_n + 1:
            dates = data.index[-(rs_n + 1):]
            if dates.isin(spy_data.index).all():
                aligned = spy_data['Close'].reindex(dates)
                stock_return_6m = (price / float(close.iloc[-(rs_n + 1)]) - 1) * 100
                spy_return_6m = (float(aligned.iloc[-1]) / float(aligned.iloc[0]) - 1) * 100
                rs_diff = stock_return_6m - spy_return_6m
                c8 = bool(rs_diff > params['min_rs_diff_pct'])
                conditions['C8'] = c8
                if not c8:
                    details['C8'] = f'跑输基准 (个股 {stock_return_6m:+.1f}% vs SPY {spy_return_6m:+.1f}%)'
            else:
                conditions['C8'] = None
                details['C8'] = '基准 SPY 日期未对齐'
        else:
            conditions['C8'] = None
            details['C8'] = '基准 SPY 数据不足'

        valid_conditions = {k: v for k, v in conditions.items() if v is not None}
        passed = sum(1 for v in valid_conditions.values() if v)
        if len(valid_conditions) < 8:
            status = 'insufficient_data'
            is_signal = None
            is_near = False
        else:
            status = 'ok'
            min_req = 8 if params['require_all'] else params['min_pass']
            is_signal = passed >= min_req
            is_near = (not is_signal) and (passed >= params['near_min_pass'])

        pct_from_high = (price / week52_high - 1) * 100
        pct_from_low = (price / week52_low - 1) * 100
        pct_above_sma200 = (price / sma200_val - 1) * 100
        pct_above_sma50 = (price / sma50_val - 1) * 100

        # Monotonic Trend Power Score (0-100):
        # 1) MA alignment (0-25): strict monotonicity full > partial > price>200
        tp_score = 0.0
        if sma50_val > sma150_val > sma200_val:
            spread = (sma50_val / sma200_val - 1) * 100
            tp_score += 12.0 + min(max(spread, 0.0) * 1.3, 13.0)
        elif sma50_val > sma200_val:
            tp_score += 8.0
        elif price > sma200_val:
            tp_score += 4.0

        # 2) Price vs SMA50 position (0-25) with overextension guard (avoid rewarding chasing)
        ext_limit = float(params['overextended_sma50_pct'])
        is_overextended = bool(pct_above_sma50 > ext_limit)
        if pct_above_sma50 > 0:
            if pct_above_sma50 <= 10.0:
                tp_score += min(pct_above_sma50 * 2.5, 25.0)
            elif pct_above_sma50 <= ext_limit:
                tp_score += 25.0
            else:
                # Gently penalize extreme extension above MA50 (down to floor of 12/25)
                excess = pct_above_sma50 - ext_limit
                tp_score += max(12.0, 25.0 - excess * 0.6)

        # 3) 52-week range position (0-25)
        range_52w = week52_high - week52_low
        if range_52w > 0:
            tp_score += max(0.0, min(100.0, (price - week52_low) / range_52w * 100.0)) * 0.25

        # 4) Relative strength vs SPY (0-25)
        if stock_return_6m is not None and spy_return_6m is not None:
            rs_diff = stock_return_6m - spy_return_6m
            tp_score += max(min(rs_diff * 1.25 + 12.5, 25.0), 0.0)

        tp_score_int = int(round(max(0.0, min(tp_score, 100.0))))

        # Fixed volume signal label (bugfix: vol_20 > vol_50 * 1.3 + rising price is 放量上涨, NOT 缩量上涨!)
        vol_signal = ''
        if 'Volume' in data.columns and len(data) >= 50:
            vol_20 = float(data['Volume'].tail(20).mean())
            vol_50 = float(data['Volume'].tail(50).mean())
            vol_today = float(data['Volume'].iloc[-1])
            if vol_50 > 0:
                if vol_today > vol_50 * 2.0:
                    vol_signal = '放量'
                elif vol_20 > vol_50 * 1.3:
                    vol_signal = '放量上涨' if price > float(close.iloc[-5]) else '放量回调'
                elif vol_20 < vol_50 * 0.7:
                    vol_signal = '缩量'

        chg_5d = round((price / float(close.iloc[-6]) - 1) * 100, 1) if len(data) >= 6 else None
        chg_20d = round((price / float(close.iloc[-21]) - 1) * 100, 1) if len(data) >= 21 else None
        sma50_slope = None
        if len(data) >= s_len + 21:
            sma50_20d_ago = float(sma_s.iloc[-21])
            if sma50_20d_ago > 0:
                sma50_slope = round((sma50_val / sma50_20d_ago - 1) * 100, 2)

        metrics = {
            'ticker': ctx.symbol,
            'name': ctx.name,
            'sector': ctx.sector,
            'price': round(price, 2),
            'sma50': round(sma50_val, 2),
            'sma150': round(sma150_val, 2),
            'sma200': round(sma200_val, 2),
            'week52_high': round(week52_high, 2),
            'week52_low': round(week52_low, 2),
            'pct_from_high': round(pct_from_high, 1),
            'pct_from_low': round(pct_from_low, 1),
            'pct_above_sma200': round(pct_above_sma200, 1),
            'pct_above_sma50': round(pct_above_sma50, 1),
            'is_overextended': is_overextended,
            'stock_return_6m': round(stock_return_6m, 1) if stock_return_6m is not None else None,
            'spy_return_6m': round(spy_return_6m, 1) if spy_return_6m is not None else None,
            'trend_power': tp_score_int,
            'vol_signal': vol_signal,
            'chg_5d': chg_5d,
            'chg_20d': chg_20d,
            'sma50_slope': sma50_slope,
            'support_sma50': round(sma50_val, 2),
            'support_sma150': round(sma150_val, 2),
            'support_sma200': round(sma200_val, 2),
            'is_stage2': bool(is_signal),
        }

        return self.make_output(
            status=status,
            params=params,
            preset=preset,
            is_signal=is_signal,
            is_near=is_near,
            score=tp_score_int if status == 'ok' else None,
            reason=None if status == 'ok' else 'missing_benchmark_alignment',
            conditions=conditions,
            condition_details=details,
            metrics=metrics,
        )
