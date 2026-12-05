"""Frozen, structured daily reports & high-signal Telegram digest renderer.

Reads saved measurements only; never downloads prices or recomputes strategies.
"""
import json
from datetime import date, timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from lib.listing import DEFAULT_STRATEGIES, STRATEGIES, in_scope, near, score
from lib.settings import settings, stamp
from lib.strategies import all_plugins
from lib.volume_price import LABELS as VP_LABELS, summary as volume_summary

NAMES = {
    p.strategy_id: (p.name_zh if p.name_zh == p.name_en else f'{p.name_zh} ({p.name_en})')
    for p in all_plugins()
}
SHORT_NAMES = {p.strategy_id: p.short_label or p.strategy_id for p in all_plugins()}
SCOPES = ('following', 'held', 'personal')


def report_id(batch, scope):
    return batch if scope == 'all' else f'{batch}-{scope}'


def build_document(conn, batch, target, pulse, scope, symbols=None):
    assets = []
    from lib.market_calendar import calendar, sessions
    previous_date = calendar(int(target[:4])).previous_session(target).date().isoformat()
    chart_dates = sessions(str(date.fromisoformat(target) - timedelta(days=45)), target)[-20:]
    prior = conn.execute(
        'SELECT batch_id FROM publications WHERE target_date=? ORDER BY published_at DESC,batch_id DESC LIMIT 1',
        (previous_date,),
    ).fetchone()
    previous = {}
    if prior:
        previous = {
            (r['symbol'], r['strategy_id']): json.loads(r['payload'])
            for r in conn.execute('SELECT symbol,strategy_id,payload FROM daily_results WHERE run_id=?', (prior[0],))
        }
    saved = {}
    for row in conn.execute('SELECT symbol,strategy_id,payload FROM daily_results WHERE run_id=?', (batch,)):
        saved.setdefault(row['symbol'], {})[row['strategy_id']] = json.loads(row['payload'])

    for row in conn.execute(
        '''SELECT a.*,w.is_followed,w.is_held,w.asset_group,w.ipo_date_verified FROM run_assets a
           LEFT JOIN watchlist w USING(symbol) WHERE run_id=? ORDER BY a.symbol''',
        (batch,),
    ):
        a = dict(row)
        if not (a['symbol'] in symbols if symbols is not None else a['is_public'] if scope == 'all' else in_scope(a, scope)):
            continue
        if scope == 'all':
            a.pop('is_followed', None)
            a.pop('is_held', None)
        a['strategies'] = saved.get(a['symbol'], {})
        a['volume_price'] = a['strategies'].get('technical', {}).get('metrics', {}).get('volume_price')
        if a['status'] != 'ok':
            a['volume_price'] = {'status': 'unavailable'}
        if a['role'] in ('benchmark', 'breadth_etf'):
            a['strategies'] = {k: v for k, v in a['strategies'].items() if k == 'technical'}
        a['changes'] = []
        for key in STRATEGIES:
            r = a['strategies'].get(key, {})
            old = previous.get((a['symbol'], key))
            if not r:
                continue
            r['score'] = score(r, key)
            r['near'] = near(r, key)
            r['previous'] = None
            if old and old.get('status') == 'ok' and r.get('status') == 'ok':
                r['previous'] = dict(passed=old.get('passed'), score=score(old, key), is_signal=old.get('is_signal'))
                if bool(old.get('is_signal')) != bool(r.get('is_signal')):
                    a['changes'].append(dict(strategy=key, change='entry' if r['is_signal'] else 'exit'))
        s2_metrics = a['strategies'].get('stage2_us', {}).get('metrics', {})
        a['change_5d'] = s2_metrics.get('chg_5d')
        a['change_20d'] = s2_metrics.get('chg_20d')
        for r in a['strategies'].values():
            raw = r.get('metrics', {})
            r['details'] = r.get('condition_details') or raw.get('condition_details', {})
        from lib.prices import read_prices
        history = read_prices(conn, a['symbol'], target, a['input_revision'] or 0)
        valid_hist = [r for r in history if r['quality'] == 'valid']
        a['valid_sessions'] = len(valid_hist)
        closes = {r['date']: r['close'] for r in valid_hist}
        a['sparkline'] = [closes.get(day) for day in chart_dates]
        assets.append(a)

    assets.sort(key=lambda a: (not a.get('is_held'), not bool(a['changes']), a['symbol']))
    return dict(
        version=2,
        batch_id=batch,
        target_date=target,
        scope=scope,
        assets=assets,
        pulse=pulse,
        report_id=report_id(batch, scope),
        previous_batch=prior[0] if prior else None,
        previous_date=previous_date,
        followed=sum(bool(a.get('is_followed')) for a in assets),
        held=sum(bool(a.get('is_held')) for a in assets),
        missing=sum(a['status'] != 'ok' for a in assets),
        strategy_missing=sum(
            a['role'] == 'stock' and any(a['strategies'].get(s, {}).get('status') != 'ok' for s in STRATEGIES if s in a['strategies'])
            for a in assets
        ),
        changes=sum(len(a['changes']) for a in assets),
        url=f'{settings().public_url}/reports/{report_id(batch, scope)}',
    )


def store_document(conn, document):
    conn.execute(
        'INSERT INTO report_documents VALUES (?,1,?,?)',
        (document['report_id'], document['scope'], json.dumps(document, ensure_ascii=False, allow_nan=False)),
    )


def freeze_private(conn, batch, target, pulse):
    for scope in SCOPES:
        document = build_document(conn, batch, target, pulse, scope)
        conn.execute(
            'INSERT INTO report_snapshots VALUES (?,?,?,?,?,?,0)',
            (document['report_id'], batch, target, 'personal', notification_text(document), stamp()),
        )
        store_document(conn, document)


def load_document(conn, identifier):
    row = conn.execute('SELECT payload FROM report_documents WHERE report_id=?', (identifier,)).fetchone()
    return json.loads(row[0]) if row else None


def _short_vp(vp) -> str:
    if not vp or vp.get('status') in ('insufficient_data', 'unavailable'):
        return '量价—'
    today = vp.get('today') or {}
    label = VP_LABELS.get(today.get('state'), '未知')
    rvol = today.get('rvol')
    return f'{label}{rvol:.1f}x' if rvol is not None else label


def _format_stock_score_row(asset, selected_strategies) -> str:
    """Compact one-line scoreboard entry for a single watchlist stock across selected strategies."""
    sym = asset['symbol']
    price = f'{asset["price"]:,.2f}' if asset.get('price') is not None else '—'
    chg = f'{asset["change_1d"]:+.1f}%' if asset.get('change_1d') is not None else '—'
    if asset.get('status') != 'ok':
        return f'{sym} {price} ({chg}) | 行情异常({asset.get("status", "missing")})'

    # Short-history new listing (e.g. SKHY)
    valid_n = asset.get('valid_sessions')
    if valid_n is not None and valid_n < 252 and asset.get('strategies', {}).get('stage2_us', {}).get('status') == 'insufficient_data':
        buy_r = asset.get('strategies', {}).get('buy_us', {})
        buy_tag = 'BUY:✅' if (buy_r.get('status') == 'ok' and buy_r.get('is_signal')) else ('BUY:池内' if buy_r.get('metrics', {}).get('in_buy_pool') else '')
        extra = f' · {buy_tag}' if buy_tag else ''
        return f'{sym} ${price} ({chg}) | 新股 {valid_n}/252日{extra} | {_short_vp(asset.get("volume_price"))}'

    parts = []
    for sid in selected_strategies:
        short = SHORT_NAMES.get(sid, sid)
        r = asset.get('strategies', {}).get(sid, {})
        if not r or r.get('status') != 'ok':
            parts.append(f'{short}:—')
            continue
        if sid == 'buy_us':
            if r.get('is_signal'):
                parts.append('BUY:✅')
            elif r.get('metrics', {}).get('in_buy_pool'):
                parts.append('BUY:池内')
            else:
                parts.append('BUY:·')
        else:
            sc = r.get('score')
            sc_txt = f'{int(round(sc))}' if sc is not None else '—'
            mark = '✅' if r.get('is_signal') else ('⏳' if r.get('near') else '')
            parts.append(f'{short}:{sc_txt}{mark}')
    return f'{sym} ${price} ({chg}) | ' + ' '.join(parts) + f' | {_short_vp(asset.get("volume_price"))}'


def notification_text(document, mode='standard'):
    env = Environment(
        loader=FileSystemLoader(str(Path(__file__).resolve().parents[1] / 'templates')),
        undefined=StrictUndefined,
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
    )

    def fmt(value, percent=False):
        return '—' if value is None else f'{value:+.1f}%' if percent else f'{value:,.2f}'

    def clean(value):
        return ' '.join(str(value).split())

    cfg = document.get('config') or {}
    # Keep default legacy 4 strategies when config.strategies is absent on legacy docs (without checklist),
    # while v2 watchlist.json explicitly includes all 5 strategies!
    default_list = ['stage2_us', 'contraction_us', 'bottom_fisher_us', 'buy_us']
    selected = cfg.get('strategies', default_list)
    include_table = bool(cfg.get('include_all_watchlist_table', False))

    groups = {}
    eligible = [a for a in document['assets'] if a.get('role') not in ('benchmark', 'breadth_etf')]
    for strategy in selected:
        matched, nearby = [], []
        for a in eligible:
            r = a['strategies'].get(strategy, {})
            if a.get('status') != 'ok' or r.get('status') != 'ok':
                continue
            if r.get('is_signal'):
                matched.append(a)
            elif r.get('near'):
                nearby.append(a)
        key = lambda a: (
            a['strategies'][strategy].get('score') is None,
            -(a['strategies'][strategy].get('score') or 0),
            -a['strategies'][strategy].get('passed', 0),
            a['symbol'],
        )
        valid = sum(a.get('status') == 'ok' and a['strategies'].get(strategy, {}).get('status') == 'ok' for a in eligible)
        evaluated = sum(strategy in a['strategies'] for a in eligible)
        comparisons = sum(a.get('status') == 'ok' and a['strategies'].get(strategy, {}).get('previous') is not None for a in eligible)
        groups[strategy] = dict(
            matched=sorted(matched, key=key),
            near=sorted(nearby, key=key),
            valid=valid,
            evaluated=evaluated,
            expected=len(eligible),
            comparisons=comparisons,
        )

    overlaps = {a['symbol']: sum(a in g['matched'] for g in groups.values()) for a in eligible}

    # Build tiered watchlist scoreboard (strong signals -> near/in-pool -> rest -> short-history IPOs)
    scoreboard = {'matched': [], 'near': [], 'other': [], 'short_history': []}
    if include_table:
        def _heat(a):
            sig_cnt = overlaps.get(a['symbol'], 0)
            best_sc = max((a['strategies'].get(s, {}).get('score') or 0 for s in selected if a['strategies'].get(s, {}).get('status') == 'ok'), default=0)
            return (-sig_cnt, -best_sc, -(a.get('change_1d') or -999), a['symbol'])

        for a in sorted(eligible, key=_heat):
            row_text = _format_stock_score_row(a, selected)
            if a.get('status') != 'ok':
                continue
            valid_n = a.get('valid_sessions')
            is_short = valid_n is not None and valid_n < 252 and a.get('strategies', {}).get('stage2_us', {}).get('status') == 'insufficient_data'
            if overlaps.get(a['symbol'], 0) > 0:
                scoreboard['matched'].append(row_text)
            elif is_short:
                scoreboard['short_history'].append(row_text)
            elif any(a['strategies'].get(s, {}).get('near') for s in selected):
                scoreboard['near'].append(row_text)
            else:
                scoreboard['other'].append(row_text)

    # Highlighted multi-strategy resonance & BUY-pool waiting list
    resonance = [
        a for a in eligible
        if overlaps.get(a['symbol'], 0) >= 2
    ]
    resonance.sort(key=lambda a: (-overlaps[a['symbol']], a['symbol']))
    buy_pool_waiting = [
        a for a in eligible
        if a.get('status') == 'ok'
        and a['strategies'].get('buy_us', {}).get('status') == 'ok'
        and a['strategies']['buy_us'].get('metrics', {}).get('in_buy_pool')
        and not a['strategies']['buy_us'].get('is_signal')
    ]

    return env.get_template('daily_notification.txt.j2').render(
        d=document,
        names=NAMES,
        short_names=SHORT_NAMES,
        groups=groups,
        compact=mode == 'compact',
        fmt=fmt,
        clean=clean,
        volume_summary=volume_summary,
        overlaps=overlaps,
        include_table=include_table,
        scoreboard=scoreboard,
        resonance=resonance,
        buy_pool_waiting=buy_pool_waiting,
        selected_strategies=selected,
    ).strip()


def notification_preview(conn, target, scope='personal', mode='standard'):
    publication = conn.execute('SELECT batch_id FROM publications WHERE target_date=? ORDER BY published_at DESC LIMIT 1', (target,)).fetchone()
    document = load_document(conn, report_id(publication[0], scope)) if publication else None
    if document:
        return document['report_id'], notification_text(document, mode)
    return None, (
        f'Stock Tracker · 延迟/缺失 / Delayed or missing\n目标行情日期 / Expected market date: {target}\n'
        '该日期暂无此范围的私人日报；不会以公开日报或旧日报代替。\n'
        'No private report for this session and scope. An older report is not substituted.'
    )
