"""Database-only computation via pluggable strategy engine, one context per run.

Reads pinned price_revisions, evaluates all enabled strategy plugins in
topological dependency order, computes technical + volume/price observations,
and builds Plan A (Sector ETF + RSP) or Index Union market pulse.
"""
import json
import math
from typing import Any, Dict, Optional

from lib import db, jobs
from lib.breadth_etf import aggregate_sector_etfs, is_breadth_sufficient
from lib.market_calendar import calendar
from lib.prices import dataframe, read_prices
from lib.settings import settings, stamp
from lib.strategies import (
    StrategyContext,
    all_strategy_ids,
    clean_value,
    get_plugin,
    load_strategy_config,
    topological_plugins,
)
from lib.technical_analysis import compute_technical_indicators
from lib.volume_price import analyze as analyze_volume_price, load_parameters as load_volume_parameters
from scripts import market_pulse
from scripts.vcp_scanner import analyze_vcp as _DEFAULT_ANALYZE_VCP

# Kept at module scope so existing fault-injection tests can monkeypatch it.
analyze_vcp = _DEFAULT_ANALYZE_VCP

RULE_VERSION = 'v2'
STRATEGIES = all_strategy_ids()


def clean(value: Any) -> Any:
    return clean_value(value)


def dumps(value: Any) -> str:
    return json.dumps(clean(value), ensure_ascii=False, allow_nan=False)


def _outcome_unavailable(plugin_id: str, status: str, reason: Optional[str], cfg_entry: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    plugin = get_plugin(plugin_id)
    if plugin is not None and cfg_entry is not None:
        return plugin.make_output(
            status=status,
            params=cfg_entry['params'],
            preset=cfg_entry['preset'],
            reason=reason,
        )
    return clean({
        'status': status,
        'is_signal': None,
        'near': False,
        'score': None,
        'reason': reason,
        'conditions': {},
        'condition_details': {},
        'total': 0,
        'passed': 0,
        'rule_version': RULE_VERSION,
        'metrics': {},
        'weekly_mode': 'provisional' if plugin_id == 'checklist_us' else None,
    })


def evaluate_asset(
    asset: Dict[str, Any],
    frame,
    spy,
    prior: Dict[tuple, Dict[str, Any]],
    target: str,
    volume_parameters=None,
    buy_parameters=None,
    strategy_config: Optional[Dict[str, Dict[str, Any]]] = None,
    raw_frame=None,
) -> Dict[str, Dict[str, Any]]:
    """Evaluate all enabled pluggable strategies + technical/volume_price for one asset."""
    cfg = strategy_config if strategy_config is not None else load_strategy_config()
    enabled_ids = [sid for sid, entry in cfg.items() if entry.get('enabled', True)]
    plugins = topological_plugins(enabled_ids)

    source_status = asset['status']
    if source_status != 'ok':
        mapped = source_status if source_status in ('failed', 'stale') else 'insufficient_data'
        values = {sid: _outcome_unavailable(sid, mapped, asset.get('reason'), cfg.get(sid)) for sid in enabled_ids}
        values['technical'] = _outcome_unavailable('technical', mapped, asset.get('reason'))
        return values

    symbol = asset['symbol']
    prior_for_symbol = {
        sid: prior.get((symbol, sid), {})
        for sid in enabled_ids
    }
    valid_count = 0 if frame is None else len(frame)
    upstream: Dict[str, Dict[str, Any]] = {}
    values: Dict[str, Dict[str, Any]] = {}

    for plugin in plugins:
        sid = plugin.strategy_id
        entry = cfg[sid]
        params = dict(entry['params'])
        if sid == 'buy_us' and buy_parameters is not None:
            params = {k: v for k, v in buy_parameters.items() if k != 'version'}
        ctx = StrategyContext(
            symbol=symbol,
            name=asset.get('name', symbol),
            sector=asset.get('sector', ''),
            target_date=target,
            frame=raw_frame if (sid == 'buy_us' and raw_frame is not None) else frame,
            valid_session_count=valid_count,
            benchmarks={'SPY': spy},
            upstream=upstream,
            prior_state=prior_for_symbol,
        )
        try:
            # Honor legacy test monkeypatches on strategy_service.analyze_vcp if injected.
            if sid == 'contraction_us' and analyze_vcp is not _DEFAULT_ANALYZE_VCP:
                s2 = upstream.get('stage2_us')
                if s2 is None or s2.get('status') != 'ok':
                    res = _outcome_unavailable(sid, s2['status'] if s2 else 'insufficient_data', 'stage2_unavailable', entry)
                elif not s2.get('is_signal'):
                    res = plugin.make_output(
                        status='ok', params=params, preset=entry['preset'],
                        is_signal=False, is_near=False, reason='outside_stage2_pool', conditions={},
                    )
                else:
                    old = prior_for_symbol.get('stage2_us', {})
                    raw = analyze_vcp(symbol, asset, frame, {'is_active': True, 'entry_date': old.get('entry_date'), 'entry_price': old.get('entry_price')})
                    res = plugin.make_output(
                        status='ok', params=params, preset=entry['preset'],
                        is_signal=bool(raw.get('is_vcp')), score=raw.get('vcp_score'),
                        conditions=raw.get('conditions'), metrics=raw,
                    )
            else:
                res = plugin.evaluate(ctx, params, preset=entry['preset'])
        except Exception as exc:
            res = _outcome_unavailable(sid, 'failed', f'calculation:{type(exc).__name__}', entry)
        values[sid] = res
        upstream[sid] = res

    try:
        if frame is not None and len(frame) >= 50:
            tech_raw = compute_technical_indicators(frame)
            values['technical'] = clean({
                'status': 'ok',
                'is_signal': False,
                'near': False,
                'score': None,
                'reason': None,
                'conditions': {},
                'condition_details': {},
                'total': 0,
                'passed': 0,
                'rule_version': RULE_VERSION,
                'metrics': tech_raw,
                'weekly_mode': None,
            })
        else:
            values['technical'] = _outcome_unavailable('technical', 'insufficient_data', 'history_below_50_sessions')
    except Exception as exc:
        values['technical'] = _outcome_unavailable('technical', 'failed', f'calculation:{type(exc).__name__}')

    if symbol not in ('VIX', '^VIX'):
        vp_frame = raw_frame if raw_frame is not None else frame
        values['technical'].setdefault('metrics', {})['volume_price'] = analyze_volume_price(vp_frame, target, volume_parameters)
    return values


def _previous_trading_session(target_date: Optional[str]) -> Optional[str]:
    if not target_date:
        return None
    try:
        cal = calendar(int(target_date[:4]))
        return cal.previous_session(target_date).date().isoformat()
    except Exception:
        return None


def calculate_run(job: Dict[str, Any]):
    volume_parameters = load_volume_parameters()
    strategy_config = load_strategy_config()
    with db.get_db() as conn:
        assets = [dict(r) for r in conn.execute('SELECT * FROM run_assets WHERE run_id=? ORDER BY symbol', (job['run_id'],))]
        prior = {(r['symbol'], r['strategy_id']): dict(r) for r in conn.execute('SELECT * FROM candidate_states')}
        spy_asset = next((a for a in assets if a['symbol'] == 'SPY'), None)
        if spy_asset and spy_asset['status'] == 'ok':
            spy_rows = [r for r in read_prices(conn, 'SPY', job['target_date'], spy_asset['input_revision']) if r['quality'] == 'valid']
            spy = dataframe(spy_rows)
        else:
            spy = None

    for i, asset in enumerate(assets):
        with db.get_db() as conn:
            rows = read_prices(conn, asset['symbol'], job['target_date'], asset['input_revision'] or 0)
        valid_rows = [r for r in rows if r['quality'] == 'valid']
        clean_frame = dataframe(valid_rows)
        # Preserve explicit NaN slots for invalid rows so strict calendar checks (BUY & volume_price) reject gaps.
        if any(r['quality'] != 'valid' for r in rows):
            masked_rows = [
                dict(r, open=None, high=None, low=None, close=None, volume=None) if r['quality'] != 'valid' else r
                for r in rows
            ]
            raw_frame = dataframe(masked_rows)
        else:
            raw_frame = clean_frame

        results = evaluate_asset(
            asset,
            clean_frame,
            spy,
            prior,
            job['target_date'],
            volume_parameters=volume_parameters,
            strategy_config=strategy_config,
            raw_frame=raw_frame,
        )

        with db.get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            jobs.fence(conn, job)
            price = valid_rows[-1]['close'] if valid_rows else None
            # Only calculate 1-day change against the true preceding trading session (no silent multi-day jumps).
            change = None
            if len(valid_rows) > 1 and asset['actual_date'] and valid_rows[-1]['date'] == asset['actual_date']:
                prev_day = _previous_trading_session(asset['actual_date'])
                if prev_day is None or valid_rows[-2]['date'] == prev_day:
                    prev_close = valid_rows[-2]['close']
                    if prev_close and prev_close > 0:
                        change = (valid_rows[-1]['close'] / prev_close - 1) * 100
            conn.execute('UPDATE run_assets SET price=?,change_1d=? WHERE run_id=? AND symbol=?',
                         (price, change, job['run_id'], asset['symbol']))
            for strategy_id, result in results.items():
                rule_ver = result.get('rule_version') or RULE_VERSION
                conn.execute(
                    '''INSERT OR REPLACE INTO daily_results VALUES (?,?,?,?,?,?,?,?,?,?)''',
                    (
                        job['run_id'],
                        asset['symbol'],
                        strategy_id,
                        rule_ver,
                        asset['actual_date'],
                        asset['input_revision'],
                        result['status'],
                        result['is_signal'],
                        dumps(result),
                        stamp(),
                    ),
                )
        jobs.progress(job, 'calculate', i + 1)


def compute_pulse(conn, job: Dict[str, Any]) -> Dict[str, Any]:
    """Compute Market Pulse using either Plan A Sector ETFs (version=3) or frozen Index Union (version=2)."""
    indices: Dict[str, Any] = {}
    distributions: Dict[str, Any] = {}
    spy_frame = None

    for symbol in ('SPY', 'QQQ', 'IWM', 'VIX'):
        asset = conn.execute('SELECT * FROM run_assets WHERE run_id=? AND symbol=?', (job['run_id'], symbol)).fetchone()
        if not asset or asset['status'] != 'ok':
            indices[symbol] = None
            continue
        valid_rows = [r for r in read_prices(conn, symbol, job['target_date'], asset['input_revision']) if r['quality'] == 'valid']
        frame = dataframe(valid_rows)
        if symbol == 'SPY':
            spy_frame = frame
        if frame is None:
            indices[symbol] = None
            continue
        indices[symbol] = market_pulse.analyze_vix(frame) if symbol == 'VIX' else market_pulse.analyze_index(symbol, frame) if len(frame) >= 252 else None
        if symbol in ('SPY', 'QQQ') and len(frame) >= 30:
            distributions[symbol] = market_pulse.analyze_distribution_days(symbol, frame)
        if indices[symbol] and symbol != 'VIX':
            technical = conn.execute(
                "SELECT payload FROM daily_results WHERE run_id=? AND symbol=? AND strategy_id='technical'",
                (job['run_id'], symbol),
            ).fetchone()
            indices[symbol]['volume_price'] = json.loads(technical[0]).get('metrics', {}).get('volume_price') if technical else None

    run_row = conn.execute('SELECT universe_snapshot FROM update_runs WHERE run_id=?', (job['run_id'],)).fetchone()
    has_index_snapshot = bool(run_row and run_row['universe_snapshot'])

    if has_index_snapshot or settings().breadth_mode == 'index_union':
        from lib.breadth import aggregate
        breadth = aggregate(conn, job['run_id'])
        # Require >= 95% index coverage (prevents 1-2 new IPOs from wiping out the entire Market Pulse,
        # while still rejecting heavily degraded coverage like <95%).
        cov = breadth.get('coverage') or 0
        min_denom = min(breadth['denominators'].values()) if breadth.get('denominators') else 0
        complete = (
            all(indices.values())
            and breadth['total'] > 0
            and breadth['breadth_score'] is not None
            and cov >= 95.0
            and (min_denom / breadth['total'] * 100.0) >= 95.0
        )
    else:
        breadth = aggregate_sector_etfs(conn, job['run_id'], job['target_date'], spy_frame=spy_frame)
        complete = all(indices.values()) and is_breadth_sufficient(breadth)

    score, components = market_pulse.calculate_composite_score(
        indices['SPY'],
        indices['QQQ'],
        indices['IWM'],
        indices['VIX'],
        breadth if breadth.get('breadth_score') is not None else None,
    )
    regime = market_pulse.determine_regime(score, indices['SPY'], indices['VIX'], distributions)[0] if complete else None

    reasons = []
    if complete:
        if indices['VIX']['value'] >= 30:
            reasons.append('VIX ≥ 30（极度恐慌，限制偏空）')
        elif indices['VIX']['value'] < 13 and regime == 'bullish':
            reasons.append('VIX < 13（低波动自满，留意回调）')
        if indices['SPY'].get('pct_vs_sma200', 0) < -3:
            reasons.append('SPY 低于 MA200 超过 3%')
        pressure = max((v['count'] for v in distributions.values() if v), default=0)
        if pressure >= 6:
            reasons.append(f'有效派发日达 {pressure} 次（高危，限制偏空）')
        elif pressure >= 5:
            reasons.append(f'有效派发日达 {pressure} 次（触发谨慎限制）')
        if breadth.get('divergence') == 'narrow_leadership':
            reasons.append(f'权重股抱团：等权 RSP 20日跑输 SPY {breadth.get("rsp_vs_spy_20d"):+.1f}%')

    return clean({
        'status': 'ok' if complete else 'insufficient_data',
        'date': job['target_date'],
        'regime': regime,
        'score': score if complete else None,
        'component_scores': components if complete else {},
        'state_factors': reasons,
        'indices': indices,
        'breadth': breadth,
        'distribution_days': distributions,
    })
