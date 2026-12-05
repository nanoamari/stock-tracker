"""Plan A market breadth via 11 SPDR Sector ETFs + Equal-Weight S&P 500 (RSP).

Pure database reader pinned to a single run's frozen input revisions.
Avoids scraping/downloading 518 individual index stocks while providing
sector rotation leaders/laggards and equal-weight vs cap-weight divergence.
"""
import json
from typing import Any, Dict, List, Optional

from lib.config import get_breadth_etfs
from lib.indicators import sma
from lib.prices import dataframe, read_prices

MIN_COVERAGE_PCT = 75.0


def aggregate_sector_etfs(conn, run_id: str, target_date: str, spy_frame=None, etf_defs: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Compute Plan A ETF-based market breadth (version=3, scope='sector_etf_v1')."""
    defs = etf_defs if etf_defs is not None else get_breadth_etfs()
    sector_defs = [d for d in defs if d.get('role', 'sector') == 'sector']
    eq_def = next((d for d in defs if d.get('role') == 'equal_weight'), None)

    assets = {
        r['symbol']: dict(r)
        for r in conn.execute('SELECT * FROM run_assets WHERE run_id=?', (run_id,))
    }
    stage2_rows = {}
    for r in conn.execute("SELECT symbol, status, is_signal FROM daily_results WHERE run_id=? AND strategy_id='stage2_us'", (run_id,)):
        stage2_rows[r['symbol']] = dict(r)

    def _analyze_etf(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        sym = item['symbol']
        asset = assets.get(sym)
        if not asset or asset['status'] != 'ok':
            return None
        rows = read_prices(conn, sym, target_date, asset['input_revision'])
        valid = [r for r in rows if r['quality'] == 'valid']
        frame = dataframe(valid)
        if frame is None or len(frame) < 50:
            return None
        close = frame['Close']
        price = float(close.iloc[-1])
        sma50_v = float(sma(close, 50).iloc[-1]) if len(close) >= 50 else None
        sma200_v = float(sma(close, 200).iloc[-1]) if len(close) >= 200 else None
        chg_1d = round((price / float(close.iloc[-2]) - 1) * 100, 2) if len(close) >= 2 else None
        chg_5d = round((price / float(close.iloc[-6]) - 1) * 100, 2) if len(close) >= 6 else None
        chg_20d = round((price / float(close.iloc[-21]) - 1) * 100, 2) if len(close) >= 21 else None
        above_50 = bool(sma50_v is not None and price > sma50_v) if sma50_v is not None else None
        above_200 = bool(sma200_v is not None and price > sma200_v) if sma200_v is not None else None
        bullish = bool(above_50 and above_200 and sma50_v > sma200_v) if (sma50_v is not None and sma200_v is not None) else None
        s2 = stage2_rows.get(sym)
        is_s2 = bool(s2 and s2['status'] == 'ok' and s2['is_signal'])
        return {
            'symbol': sym,
            'name': item.get('name', sym),
            'sector': item.get('sector', sym),
            'sector_en': item.get('sector', sym),
            'sector_zh': item.get('sector_zh', item.get('sector', sym)),
            'price': round(price, 2),
            'chg_1d': chg_1d,
            'chg_5d': chg_5d,
            'chg_20d': chg_20d,
            'above_sma50': above_50,
            'above_sma200': above_200,
            'bullish_trend': bullish,
            'is_stage2': is_s2,
        }

    sector_items = []
    for item in sector_defs:
        analyzed = _analyze_etf(item)
        if analyzed:
            sector_items.append(analyzed)

    rsp_info = _analyze_etf(eq_def) if eq_def else None
    spy_chg_20d = None
    if spy_frame is not None and len(spy_frame) >= 21:
        spy_c = spy_frame['Close']
        spy_chg_20d = round((float(spy_c.iloc[-1]) / float(spy_c.iloc[-21]) - 1) * 100, 2)

    rsp_vs_spy_20d = None
    divergence = 'unknown'
    if rsp_info and rsp_info.get('chg_20d') is not None and spy_chg_20d is not None:
        rsp_vs_spy_20d = round(rsp_info['chg_20d'] - spy_chg_20d, 2)
        if spy_chg_20d > 1.0 and rsp_vs_spy_20d <= -2.0:
            divergence = 'narrow_leadership'
        elif rsp_vs_spy_20d >= -0.5:
            divergence = 'broad_participation'
        else:
            divergence = 'mild_divergence'

    total_expected = len(sector_defs) + (1 if eq_def else 0)
    analyzed_total = len(sector_items) + (1 if rsp_info else 0)
    missing_total = max(0, total_expected - analyzed_total)
    coverage = round(analyzed_total / total_expected * 100, 1) if total_expected else None

    denominators = {}
    def _pct(field: str):
        vals = [s[field] for s in sector_items if s.get(field) is not None]
        denominators[field] = len(vals)
        return round(sum(1 for v in vals if v) / len(vals) * 100, 1) if vals else None

    above_sma50_pct = _pct('above_sma50')
    above_sma200_pct = _pct('above_sma200')
    bullish_pct = _pct('bullish_trend')
    up_5d_vals = [s['chg_5d'] for s in sector_items if s.get('chg_5d') is not None]
    denominators['up_5d_pct'] = len(up_5d_vals)
    up_5d_pct = round(sum(1 for v in up_5d_vals if v > 0) / len(up_5d_vals) * 100, 1) if up_5d_vals else None

    stage2_count = sum(1 for s in sector_items if s.get('is_stage2'))
    denominators['stage2_pct'] = len(sector_items)
    stage2_pct = round(stage2_count / len(sector_items) * 100, 1) if sector_items else None
    denominators['above_sma50_pct'] = denominators.pop('above_sma50')
    denominators['above_sma200_pct'] = denominators.pop('above_sma200')

    sector_score = None
    if all(v is not None for v in (above_sma50_pct, above_sma200_pct, bullish_pct, up_5d_pct)):
        sector_score = (
            above_sma50_pct * 0.35
            + above_sma200_pct * 0.25
            + bullish_pct * 0.25
            + up_5d_pct * 0.15
        )

    breadth_score = None
    if sector_score is not None:
        if rsp_info and rsp_vs_spy_20d is not None:
            # Equal-weight health (0-100): 50 baseline + 10 pts per +1% RSP outperformance, clamped [0, 100]
            eq_score = max(0.0, min(100.0, 50.0 + rsp_vs_spy_20d * 10.0 + (15.0 if rsp_info.get('above_sma50') else -15.0)))
            breadth_score = round(sector_score * 0.80 + eq_score * 0.20)
        else:
            breadth_score = round(sector_score)

    sector_ranking = sorted(
        sector_items,
        key=lambda s: (s.get('chg_5d') is None, -(s.get('chg_5d') or 0.0), s['symbol']),
    )

    return {
        'version': 3,
        'scope': 'sector_etf_v1',
        'membership_status': 'sector_etf',
        'total': total_expected,
        'analyzed': analyzed_total,
        'missing': missing_total,
        'coverage': coverage,
        'sector_total': len(sector_defs),
        'sector_analyzed': len(sector_items),
        'above_sma50_pct': above_sma50_pct,
        'above_sma200_pct': above_sma200_pct,
        'bullish_sectors_count': sum(1 for s in sector_items if s.get('bullish_trend')),
        'bullish_sectors_pct': bullish_pct,
        'stage2_count': stage2_count,
        'stage2_pct': stage2_pct,
        'up_5d_pct': up_5d_pct,
        'denominators': denominators,
        'rsp': rsp_info,
        'spy_chg_20d': spy_chg_20d,
        'rsp_vs_spy_20d': rsp_vs_spy_20d,
        'divergence': divergence,
        'sector_ranking': sector_ranking,
        'leaders': sector_ranking[:3],
        'laggards': list(reversed(sector_ranking[-3:])) if len(sector_ranking) >= 3 else [],
        'breadth_score': breadth_score,
    }


def is_breadth_sufficient(breadth: Optional[Dict[str, Any]], min_coverage: float = MIN_COVERAGE_PCT) -> bool:
    if not breadth:
        return False
    return bool(
        breadth.get('total', 0) > 0
        and (breadth.get('coverage') or 0) >= min_coverage
        and breadth.get('breadth_score') is not None
    )
