"""Live price collector (batch + incremental + checkpoint resume) & offline price integrity audit.

Uses explicit adjusted yfinance daily OHLC + native volume.
Immutable revisions in price_revisions retain exact values used by published inputs.
"""
import hashlib
import json
import logging
import math
import random
import time
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from lib import db, provider_guard
from lib.jobs import fence
from lib.market_calendar import completed_session, sessions
from lib.settings import settings, stamp

logger = logging.getLogger(__name__)

BASIS = 'yfinance_auto_adjust_ohlc_native_volume_v1'


def _is_rate_limit(exc: Exception) -> bool:
    try:
        from yfinance.exceptions import YFRateLimitError
        if isinstance(exc, YFRateLimitError):
            return True
    except Exception:
        pass
    return getattr(getattr(exc, 'response', None), 'status_code', None) == 429


def download(symbol, start, target):
    import yfinance as yf
    yf.set_tz_cache_location(str(settings().database.parent / 'yfinance-cache'))
    last_error = None
    for attempt in range(3):
        provider_guard.before_call()
        try:
            data = yf.Ticker(symbol).history(
                start=start,
                end=str(date.fromisoformat(target) + timedelta(days=1)),
                interval='1d',
                auto_adjust=True,
                back_adjust=False,
                repair=False,
                actions=True,
                keepna=True,
                timeout=20,
                raise_errors=True,
            )
            if data is None or data.empty:
                raise ValueError('Source returned no daily bars')
            return data
        except Exception as exc:
            if _is_rate_limit(exc):
                provider_guard.rate_limited()
                raise provider_guard.YahooCooldownActive('Yahoo rate limited; run stopped and requests paused') from exc
            last_error = exc
            if attempt < 2:
                time.sleep(10 * 3 ** attempt)
    raise RuntimeError(f'yfinance download failed: {type(last_error).__name__}') from last_error


def download_batch(yf_symbols: List[str], start: str, target: str, provider=download) -> Dict[str, pd.DataFrame]:
    """Download multiple Yahoo symbols sequentially through provider_guard so 429 halts immediately.

    Note: yfinance.download() internally loops over per-symbol Ticker.history() without pacing
    and swallows YFRateLimitError into shared._ERRORS, which risks IP bans. Driving each ticker
    through guarded download() preserves strict pacing, immediate cooldown on first 429, and
    clean per-symbol fault isolation.
    """
    result: Dict[str, pd.DataFrame] = {}
    for sym in yf_symbols:
        try:
            df = provider(sym, start, target)
            if df is not None and not df.empty:
                result[sym] = df
        except provider_guard.YahooCooldownActive:
            raise
        except Exception as exc:
            logger.warning('Symbol %s download failed (%s)', sym, type(exc).__name__)
    return result


def normalize(frame, target):
    result = []
    if frame is None or frame.empty:
        return result
    days = [idx.date().isoformat() for idx in frame.index]
    allowed = set(sessions(min(days), target)) if min(days) <= target else set()
    for (idx, row), day in zip(frame.iterrows(), days):
        if day not in allowed:
            continue  # Includes unfinished and non-session bars.
        values = []
        for key in ('Open', 'High', 'Low', 'Close', 'Volume'):
            value = row.get(key)
            values.append(float(value) if value is not None and pd.notna(value) and math.isfinite(float(value)) else None)
        o, h, l, c, v = values
        # Drop completely empty rows produced by multi-ticker outer joins before a stock's IPO date.
        if all(x is None for x in (o, h, l, c, v)):
            continue
        quality = 'valid'
        if any(x is None or x <= 0 for x in (o, h, l, c)) or not l <= min(o, c) <= max(o, c) <= h:
            quality = 'invalid_ohlc'
        elif v is None or v < 0:
            quality = 'missing_volume'
        result.append({'date': day, 'open': o, 'high': h, 'low': l, 'close': c, 'volume': v, 'quality': quality})
    if len({r['date'] for r in result}) != len(result):
        raise ValueError('Duplicate source session')
    return result


def read_prices(conn, symbol, target, watermark=None):
    sql = '''SELECT p.* FROM price_revisions p JOIN
        (SELECT date,MAX(id) id FROM price_revisions WHERE symbol=? AND date<=? AND id<=? GROUP BY date) v
        ON p.id=v.id ORDER BY p.date'''
    return [dict(r) for r in conn.execute(sql, (symbol, target, watermark if watermark is not None else 9223372036854775807))]


def dataframe(rows):
    if not rows:
        return None
    data = pd.DataFrame(rows).rename(columns={k: k.title() for k in ('open', 'high', 'low', 'close', 'volume')})
    data.index = pd.to_datetime(data['date'])
    return data[['Open', 'High', 'Low', 'Close', 'Volume']]


def _known_gaps(conn, symbol: str) -> set:
    try:
        return {r[0] for r in conn.execute('SELECT date FROM known_market_gaps WHERE symbol=?', (symbol,))}
    except Exception:
        return set()


def _plan_fetch_start(old: List[Dict[str, Any]], floor: str, known_gaps: set) -> Tuple[str, bool]:
    """Return (start_date, is_incremental)."""
    relevant = [r for r in old if r['date'] >= floor]
    if not relevant:
        return floor, False
    valid_dates = {r['date'] for r in relevant if r['quality'] == 'valid'}
    holes = set(sessions(relevant[0]['date'], relevant[-1]['date'])) - valid_dates - known_gaps
    if holes:
        return floor, False
    return relevant[-1]['date'], True


def collect_asset(job, asset, provider=download, prefetched=None):
    cfg = settings()
    source = 'yfinance' if provider is download else 'synthetic_test'
    target = job['target_date']
    with db.get_db() as conn:
        old = read_prices(conn, asset['symbol'], target)
        known_gaps = _known_gaps(conn, asset['symbol'])
    floor = str(date.fromisoformat(target) - timedelta(days=cfg.history_days))
    start, _is_inc = _plan_fetch_start(old, floor, known_gaps)

    try:
        if prefetched is not None and not prefetched.empty:
            raw = prefetched.loc[start:]
            if raw.empty:
                raw = provider(asset['yf_ticker'], start, target)
        else:
            raw = provider(asset['yf_ticker'], start, target)
        rows = normalize(raw, target)
        if not rows:
            raise ValueError('No closed session in source response')
        old_by_date = {r['date']: r for r in old}
        # Adjusted history revisions or corporate actions require a full window,
        # never splice differently adjusted old and new portions.
        revised = any(
            r['date'] in old_by_date and any(
                old_by_date[r['date']][key] is not None and r[key] is not None
                and not math.isclose(r[key], old_by_date[r['date']][key], rel_tol=1e-5, abs_tol=1e-5)
                for key in ('open', 'high', 'low', 'close')
            )
            for r in rows
        )
        returned = {r['date'] for r in rows}
        latest = old[-1]['date'] if old else ''
        action = any(
            idx.date().isoformat() in returned and idx.date().isoformat() > latest
            and any(pd.notna(row.get(k)) and row.get(k) != 0 for k in ('Stock Splits', 'Dividends') if k in raw)
            for idx, row in raw.iterrows()
        )
        omitted = any(start <= r['date'] <= target and r['date'] not in returned and r['date'] not in known_gaps for r in old)
        backfill_start = min(floor, old[0]['date']) if old and (revised or action) else floor
        if (revised or action or omitted) and start > backfill_start:
            raw = provider(asset['yf_ticker'], backfill_start, target)
            rows = normalize(raw, target)
            start = backfill_start
            if not rows:
                raise ValueError('Full revision recollection returned no bars')

        returned = {r['date'] for r in rows}
        for prior in old:
            if start <= prior['date'] <= target and prior['date'] not in returned and prior['date'] not in known_gaps:
                rows.append(dict(date=prior['date'], open=None, high=None, low=None, close=None, volume=None, quality='source_missing'))

        fetched = stamp()
        with db.get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            fence(conn, job)
            for row in rows:
                fingerprint = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
                previous = old_by_date.get(row['date'])
                if not previous or previous['fingerprint'] != fingerprint:
                    conn.execute(
                        '''INSERT INTO price_revisions(symbol,date,open,high,low,close,volume,source,basis,fetched_at,quality,fingerprint,run_id)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                        (asset['symbol'], row['date'], row['open'], row['high'], row['low'], row['close'],
                         row['volume'], source, BASIS, fetched, row['quality'], fingerprint, job['run_id']),
                    )
                if row['close'] is not None:
                    conn.execute(
                        '''INSERT INTO stock_prices(symbol,date,open,high,low,close,volume,source,basis,fetched_at,quality)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?)
                           ON CONFLICT(symbol,date) DO UPDATE SET open=excluded.open,high=excluded.high,low=excluded.low,
                               close=excluded.close,volume=excluded.volume,source=excluded.source,basis=excluded.basis,
                               fetched_at=excluded.fetched_at,quality=excluded.quality''',
                        (asset['symbol'], row['date'], row['open'], row['high'], row['low'], row['close'],
                         row['volume'], source, BASIS, fetched, row['quality']),
                    )
            watermark = conn.execute('SELECT MAX(id) FROM price_revisions WHERE symbol=?', (asset['symbol'],)).fetchone()[0]
            stored = read_prices(conn, asset['symbol'], target, watermark)
            valid = [r for r in stored if r['quality'] == 'valid']
            actual = valid[-1]['date'] if valid else None
            required = sessions(max(floor, stored[0]['date']), target) if stored else []
            missing = len(set(required) - {r['date'] for r in valid} - known_gaps)
            status = 'ok' if actual == target and missing == 0 else ('stale' if actual and actual < target else 'insufficient_data')
            conn.execute(
                'UPDATE run_assets SET status=?,reason=?,actual_date=?,input_revision=?,fetched_at=?,missing_count=? WHERE run_id=? AND symbol=?',
                (status, None if status == 'ok' else 'missing_or_invalid_sessions', actual, watermark, fetched, missing, job['run_id'], asset['symbol']),
            )
            # Record healthy status and verified IPO date for short-history new listings (e.g., SKHY).
            try:
                if status == 'ok' and start == floor and valid and valid[0]['date'] > floor:
                    conn.execute(
                        "UPDATE watchlist SET ipo_date_verified=COALESCE(ipo_date_verified, ?), health_status='ok', consecutive_failures=0 WHERE symbol=?",
                        (valid[0]['date'], asset['symbol']),
                    )
                else:
                    conn.execute(
                        "UPDATE watchlist SET health_status='ok', consecutive_failures=0 WHERE symbol=?",
                        (asset['symbol'],),
                    )
            except Exception:
                pass
    except Exception as exc:
        from lib.jobs import LostLease
        if isinstance(exc, LostLease):
            raise
        with db.get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            fence(conn, job)
            watermark = conn.execute('SELECT MAX(id) FROM price_revisions WHERE symbol=?', (asset['symbol'],)).fetchone()[0]
            actual = next((r['date'] for r in reversed(old) if r['quality'] == 'valid'), None)
            conn.execute(
                "UPDATE run_assets SET status='failed',reason=?,actual_date=?,input_revision=? WHERE run_id=? AND symbol=?",
                (f'source_failed:{type(exc).__name__}', actual, watermark, job['run_id'], asset['symbol']),
            )
            if not isinstance(exc, provider_guard.YahooCooldownActive):
                try:
                    conn.execute(
                        """UPDATE watchlist SET consecutive_failures=consecutive_failures+1,
                           health_status=CASE WHEN consecutive_failures+1>=3 THEN 'failing' ELSE health_status END
                           WHERE symbol=?""",
                        (asset['symbol'],),
                    )
                except Exception:
                    pass
        if isinstance(exc, provider_guard.YahooCooldownActive):
            raise  # Stop this batch, preserve the last publication, do not try more symbols.


def collect_assets_for_run(job: Dict[str, Any], assets: List[Dict[str, Any]], provider=download, on_progress=None, check_errors=None):
    """Collect all pending assets with checkpoint resume, incremental fetches, and immediate 429 halt."""
    completed = sum(1 for a in assets if a.get('status') == 'ok')
    pending = [a for a in assets if a.get('status') != 'ok']
    if not pending:
        return

    for asset in pending:
        if check_errors:
            check_errors()
        collect_asset(job, asset, provider)
        completed += 1
        if on_progress:
            on_progress(completed)


# ============================================================
# Offline Historical Integrity Audit & Budgeted Backfill
# ============================================================
def audit_prices(target: Optional[str] = None) -> Dict[str, Any]:
    """Offline (0 network calls) historical completeness audit across all active symbols."""
    from lib.jobs import dependencies

    cfg = settings()
    target_date = target or completed_session()
    floor = str(date.fromisoformat(target_date) - timedelta(days=cfg.history_days))

    items = []
    counts = {'ok': 0, 'ipo_short': 0, 'no_data': 0, 'tail_stale': 0, 'mid_gap': 0, 'head_short': 0, 'basis_drift': 0}

    with db.get_db() as conn:
        assets = dependencies(conn)
        wl_meta = {
            r['symbol']: dict(r)
            for r in conn.execute('SELECT symbol, ipo_date_verified, health_status, consecutive_failures, source_type FROM watchlist')
        }
        for asset in assets:
            sym = asset['symbol']
            meta = wl_meta.get(sym, {})
            known_gaps = _known_gaps(conn, sym)
            rows = read_prices(conn, sym, target_date)
            valid = [r for r in rows if r['quality'] == 'valid']
            legacy = [r for r in rows if r['basis'] == 'legacy_unknown' or r['quality'] == 'legacy_unknown']

            entry: Dict[str, Any] = {
                'symbol': sym,
                'yf_ticker': asset['yf_ticker'],
                'role': 'benchmark' if sym in ('SPY', 'QQQ', 'IWM', 'VIX') else ('breadth_etf' if meta.get('source_type') == 'breadth_etf' else 'stock'),
                'valid_days': len(valid),
                'first_valid': valid[0]['date'] if valid else None,
                'last_valid': valid[-1]['date'] if valid else None,
                'ipo_date_verified': meta.get('ipo_date_verified'),
                'health_status': meta.get('health_status', 'ok'),
                'consecutive_failures': meta.get('consecutive_failures', 0),
                'missing_dates': [],
                'issues': [],
                'suggested_window': None,
            }

            if not valid:
                entry['status'] = 'no_data'
                entry['issues'].append('no_data')
                entry['suggested_window'] = [floor, target_date]
                counts['no_data'] += 1
            else:
                first_d, last_d = valid[0]['date'], valid[-1]['date']
                valid_set = {r['date'] for r in valid}
                # Check mid gaps inside [max(floor, first_d), last_d]
                check_start = max(floor, first_d)
                expected_mid = set(sessions(check_start, last_d))
                mid_missing = sorted(expected_mid - valid_set - known_gaps)
                if mid_missing:
                    entry['missing_dates'] = mid_missing
                    entry['issues'].append('mid_gap')
                if last_d < target_date:
                    entry['issues'].append('tail_stale')
                if legacy:
                    entry['issues'].append('basis_drift')
                if len(valid) < 252 and first_d > floor:
                    if meta.get('ipo_date_verified'):
                        entry['issues'].append('ipo_short')
                    else:
                        entry['issues'].append('head_short')

                # Classify primary status
                if 'basis_drift' in entry['issues']:
                    entry['status'] = 'basis_drift'
                    entry['suggested_window'] = [floor, target_date]
                    counts['basis_drift'] += 1
                elif 'mid_gap' in entry['issues']:
                    entry['status'] = 'mid_gap'
                    g0 = str(date.fromisoformat(mid_missing[0]) - timedelta(days=3))
                    g1 = str(min(date.fromisoformat(target_date), date.fromisoformat(mid_missing[-1]) + timedelta(days=3)))
                    entry['suggested_window'] = [g0, g1]
                    counts['mid_gap'] += 1
                elif 'tail_stale' in entry['issues']:
                    entry['status'] = 'tail_stale'
                    entry['suggested_window'] = [last_d, target_date]
                    counts['tail_stale'] += 1
                elif 'head_short' in entry['issues']:
                    entry['status'] = 'head_short'
                    entry['suggested_window'] = [floor, first_d]
                    counts['head_short'] += 1
                elif 'ipo_short' in entry['issues']:
                    entry['status'] = 'ipo_short'
                    counts['ipo_short'] += 1
                else:
                    entry['status'] = 'ok'
                    counts['ok'] += 1
            items.append(entry)

    return {
        'target_date': target_date,
        'history_floor': floor,
        'total_assets': len(items),
        'summary': counts,
        'needs_repair': [i for i in items if i['status'] not in ('ok', 'ipo_short')],
        'assets': items,
    }


def backfill_prices(budget: Optional[int] = None, target: Optional[str] = None, provider=download) -> Dict[str, Any]:
    """Budgeted, targeted historical gap repair that minimizes Yahoo requests and marks permanent halts/IPOs."""
    import uuid
    cfg = settings()
    max_calls = cfg.backfill_budget if budget is None else budget
    report = audit_prices(target)
    target_date = report['target_date']
    floor = report['history_floor']

    role_rank = {'benchmark': 0, 'breadth_etf': 1, 'stock': 2}
    issue_rank = {'mid_gap': 0, 'tail_stale': 1, 'no_data': 2, 'head_short': 3, 'basis_drift': 4}
    queue = sorted(
        report['needs_repair'],
        key=lambda x: (role_rank.get(x['role'], 9), issue_rank.get(x['status'], 9), x['symbol']),
    )[:max_calls]

    if not queue:
        return {'target_date': target_date, 'processed': 0, 'repaired': [], 'gaps_marked': [], 'ipos_verified': [], 'errors': []}

    source = 'yfinance' if provider is download else 'synthetic_test'
    # Create an audit run record so price_revisions foreign key to update_runs(run_id) stays valid.
    run_id = 'backfill-' + uuid.uuid4().hex[:16]
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute(
            "INSERT INTO update_runs(run_id,trigger,target_date,status,created_at,finished_at,stage,completed,total) VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, 'manual', target_date, 'published', stamp(), stamp(), 'backfill', 0, len(queue)),
        )

    repaired, gaps_marked, ipos_verified, errors = [], [], [], []
    for item in queue:
        sym = item['symbol']
        yf_sym = item['yf_ticker']
        win_start, win_end = item['suggested_window']
        try:
            raw = provider(yf_sym, win_start, win_end)
            rows = normalize(raw, target_date)
            returned_dates = {r['date'] for r in rows if r['quality'] == 'valid'}
            fetched = stamp()
            with db.get_db() as conn:
                conn.execute('BEGIN IMMEDIATE')
                old = read_prices(conn, sym, target_date)
                old_by_date = {r['date']: r for r in old}
                inserted = 0
                for row in rows:
                    fp = hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
                    prev = old_by_date.get(row['date'])
                    if not prev or prev['fingerprint'] != fp:
                        conn.execute(
                            '''INSERT INTO price_revisions(symbol,date,open,high,low,close,volume,source,basis,fetched_at,quality,fingerprint,run_id)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                            (sym, row['date'], row['open'], row['high'], row['low'], row['close'],
                             row['volume'], source, BASIS, fetched, row['quality'], fp, run_id),
                        )
                        inserted += 1
                    if row['close'] is not None:
                        conn.execute(
                            '''INSERT INTO stock_prices(symbol,date,open,high,low,close,volume,source,basis,fetched_at,quality)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?)
                               ON CONFLICT(symbol,date) DO UPDATE SET open=excluded.open,high=excluded.high,low=excluded.low,
                                   close=excluded.close,volume=excluded.volume,source=excluded.source,basis=excluded.basis,
                                   fetched_at=excluded.fetched_at,quality=excluded.quality''',
                            (sym, row['date'], row['open'], row['high'], row['low'], row['close'],
                             row['volume'], source, BASIS, fetched, row['quality']),
                        )
                # Mark unfillable mid-gaps as known_market_gaps (halts / non-US holidays) to stop infinite redownloads.
                if item['status'] == 'mid_gap':
                    for gap_day in item['missing_dates']:
                        if gap_day not in returned_dates:
                            conn.execute(
                                'INSERT OR IGNORE INTO known_market_gaps(symbol,date,reason,verified_at) VALUES (?,?,?,?)',
                                (sym, gap_day, 'source_unavailable', fetched),
                            )
                            gaps_marked.append({'symbol': sym, 'date': gap_day})
                # If head_short backfill returned no earlier bar than existing first_valid, verify IPO date!
                if item['status'] == 'head_short':
                    new_all = [r for r in read_prices(conn, sym, target_date) if r['quality'] == 'valid']
                    if new_all and new_all[0]['date'] > floor:
                        conn.execute('UPDATE watchlist SET ipo_date_verified=? WHERE symbol=?', (new_all[0]['date'], sym))
                        ipos_verified.append({'symbol': sym, 'ipo_date': new_all[0]['date']})
                repaired.append({'symbol': sym, 'status': item['status'], 'inserted': inserted})
        except provider_guard.YahooCooldownActive:
            errors.append({'symbol': sym, 'error': 'YahooCooldownActive'})
            break
        except Exception as exc:
            errors.append({'symbol': sym, 'error': f'{type(exc).__name__}: {exc}'})

    return {
        'target_date': target_date,
        'processed': len(repaired) + len(errors),
        'repaired': repaired,
        'gaps_marked': gaps_marked,
        'ipos_verified': ipos_verified,
        'errors': errors,
    }
