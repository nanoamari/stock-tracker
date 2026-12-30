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


STRATEGY_COMPACT_LABELS = {
    'stage2_us': 'S2趋势',
    'contraction_us': 'VCP收缩',
    'bottom_fisher_us': 'BF逆势',
    'checklist_us': 'BC清单',
    'buy_us': 'BUY买点',
}

_VP_SHORT_STATE = {
    'up_high': '放量涨',
    'up_low': '缩量涨',
    'up_normal': '平量涨',
    'down_high': '放量跌',
    'down_low': '缩量跌',
    'down_normal': '平量跌',
    'flat': '平盘',
    'unknown': '量未知',
}


def _score_bar(val) -> str:
    if val is None:
        return ''
    filled = max(0, min(10, int(round(float(val) / 10.0))))
    return '█' * filled + '░' * (10 - filled)


def _short_vp(vp) -> str:
    if not vp:
        return '量价未计算'
    if vp.get('status') in ('insufficient_data', 'unavailable'):
        return '量价不足'
    today = vp.get('today') or {}
    label = _VP_SHORT_STATE.get(today.get('state'), '量未知')
    rvol = today.get('rvol')
    rvol_txt = f'{rvol:.1f}x' if rvol is not None else ''
    confirm = {'bullish': '偏多', 'bearish': '偏空', 'mixed': '混合', 'unknown': ''}.get(vp.get('confirmation'), '')
    tail = f' {confirm}' if confirm else ''
    return f'量价:{label}{rvol_txt}{tail}'


def _chunk(items, size):
    return [items[i:i + size] for i in range(0, len(items), size)]


def _fmt_num(value, percent=False):
    return '—' if value is None else f'{value:+.1f}%' if percent else f'{value:,.2f}'


def _clean_text(value):
    return ' '.join(str(value).split())


def _is_short_history(asset) -> bool:
    valid_n = asset.get('valid_sessions')
    return (
        valid_n is not None
        and valid_n < 252
        and asset.get('strategies', {}).get('stage2_us', {}).get('status') == 'insufficient_data'
    )


def _strategy_badge(asset, sid) -> str:
    short = SHORT_NAMES.get(sid, sid)
    r = asset.get('strategies', {}).get(sid, {})
    if sid == 'buy_us':
        return 'BUY✅'
    sc = r.get('score')
    return f'{short}:{int(round(sc))}' if sc is not None else f'{short}✅'


def _matched_evidence(asset, hit_sids) -> str:
    """Build up to two concise metric snippets prioritized by actionability."""
    priority = ('buy_us', 'contraction_us', 'bottom_fisher_us', 'stage2_us', 'checklist_us')
    ordered = [s for s in priority if s in hit_sids] + [s for s in hit_sids if s not in priority]
    snippets = []
    for sid in ordered:
        r = asset.get('strategies', {}).get(sid, {})
        m = r.get('metrics') or {}
        nested = m.get('metrics') or {}
        if sid == 'buy_us':
            mult = m.get('buy_volume_multiple')
            ref = m.get('reference_price')
            rng = m.get('range_pct')
            parts = []
            if mult is not None:
                parts.append(f'放量{mult:.1f}x')
            elif rng is not None:
                parts.append(f'振幅{rng:.1f}%')
            if ref is not None:
                parts.append(f'破${ref:,.2f}')
            if parts:
                snippets.append(' '.join(parts))
        elif sid == 'contraction_us':
            bbw = nested.get('bbw_percentile')
            vr = nested.get('vol_ratio')
            parts = []
            if bbw is not None:
                parts.append(f'带宽{bbw:.0f}%')
            if vr is not None:
                parts.append(f'量比{vr:.2f}x')
            if parts:
                snippets.append(' '.join(parts))
        elif sid == 'bottom_fisher_us':
            rsi = nested.get('rsi')
            div = nested.get('rsi_divergence') or nested.get('macd_divergence')
            if rsi is not None:
                snippets.append(f'RSI {rsi:.0f}' + (' 底背离' if div else ''))
            elif div:
                snippets.append('底背离')
        elif sid == 'stage2_us':
            pfh = m.get('pct_from_high')
            ret6 = m.get('stock_return_6m')
            if pfh is not None:
                s = f'距高{pfh:+.1f}%'
                if len(ordered) == 1 and ret6 is not None:
                    s += f' 6M{ret6:+.1f}%'
                snippets.append(s)
        elif sid == 'checklist_us':
            imp = _clean_text(m.get('weekly_impulse', '')) if m.get('weekly_impulse') else ''
            passed, total = r.get('passed'), r.get('total')
            if passed is not None and total:
                snippets.append((f'周线{imp} ' if imp else '') + f'{passed}/{total}')
        if len(snippets) >= 2:
            break
    return ' · '.join(snippets)


def _format_regular_item(asset) -> str:
    sym = _clean_text(asset['symbol'])
    chg = asset.get('change_1d')
    return f'{sym} {chg:+.1f}%' if chg is not None else f'{sym} —'


def notification_text(document, mode='standard'):
    env = Environment(
        loader=FileSystemLoader(str(Path(__file__).resolve().parents[1] / 'templates')),
        undefined=StrictUndefined,
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
    )

    cfg = document.get('config') or {}
    # Keep default legacy 4 strategies when config.strategies is absent on legacy docs (without checklist),
    # while v2 watchlist.json explicitly includes all 5 strategies!
    default_list = ['stage2_us', 'contraction_us', 'bottom_fisher_us', 'buy_us']
    selected = cfg.get('strategies', default_list)
    include_table = bool(cfg.get('include_all_watchlist_table', False))
    compact = mode == 'compact'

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

    # Highlighted multi-strategy resonance & BUY-pool waiting list (Message 1)
    resonance = [a for a in eligible if overlaps.get(a['symbol'], 0) >= 2]
    resonance.sort(key=lambda a: (-overlaps[a['symbol']], -(a.get('change_1d') or -999), a['symbol']))
    buy_pool_waiting = [
        a for a in eligible
        if a.get('status') == 'ok'
        and a['strategies'].get('buy_us', {}).get('status') == 'ok'
        and a['strategies']['buy_us'].get('metrics', {}).get('in_buy_pool')
        and not a['strategies']['buy_us'].get('is_signal')
    ]
    buy_pool_waiting.sort(key=lambda a: a['symbol'])

    # Strategy overview strip (Message 2 header)
    strategy_summary = []
    has_uncomputed_strategy = False
    for sid in selected:
        g = groups[sid]
        uncomputed = g['evaluated'] == 0 and g['expected'] > 0
        if uncomputed:
            has_uncomputed_strategy = True
        strategy_summary.append(dict(
            sid=sid,
            label=STRATEGY_COMPACT_LABELS.get(sid, SHORT_NAMES.get(sid, sid)),
            matched=len(g['matched']),
            valid=g['valid'],
            expected=g['expected'],
            uncomputed=uncomputed,
        ))

    # Aggregated matched cards (Message 2): include stocks in Top 10 of at least one selected strategy
    all_matched_syms = {a['symbol'] for g in groups.values() for a in g['matched']}
    top_matched_syms = {a['symbol'] for g in groups.values() for a in g['matched'][:10]}

    def _matched_rank(a):
        top_sids = [s for s in selected if a in groups[s]['matched'][:10]]
        best_sc = max((a['strategies'][s].get('score') or 0 for s in top_sids), default=0)
        best_passed = max((a['strategies'][s].get('passed') or 0 for s in top_sids), default=0)
        return (-len(top_sids), -best_sc, -best_passed, a['symbol'])

    top_matched_assets = sorted(
        [a for a in eligible if a['symbol'] in top_matched_syms],
        key=_matched_rank,
    )
    max_cards = 15 if compact else 20
    matched_cards = []
    for a in top_matched_assets[:max_cards]:
        hit_sids = [s for s in selected if a in groups[s]['matched']]
        badges = ' '.join(_strategy_badge(a, s) for s in hit_sids)
        is_new = any(c['change'] == 'entry' and c['strategy'] in groups for c in a.get('changes', []))
        matched_cards.append(dict(
            asset=a,
            symbol=_clean_text(a['symbol']),
            price=_fmt_num(a.get('price')),
            change=_fmt_num(a.get('change_1d'), True),
            badges=badges,
            is_new=is_new,
            vp_short=_short_vp(a.get('volume_price')),
            evidence=_matched_evidence(a, hit_sids),
            volume_price=a.get('volume_price'),
        ))
    matched_total = len(all_matched_syms)
    matched_omitted = max(0, matched_total - len(matched_cards))

    # Near-signal & BUY-pool stocks (excluding already matched and short-history IPOs)
    near_items = []
    near_syms = set()
    for a in sorted(eligible, key=lambda x: (-(x.get('change_1d') or -999), x['symbol'])):
        if a.get('status') != 'ok' or a['symbol'] in all_matched_syms or _is_short_history(a):
            continue
        tags = []
        for s in selected:
            r = a['strategies'].get(s, {})
            if r.get('status') != 'ok':
                continue
            if s == 'buy_us' and r.get('metrics', {}).get('in_buy_pool'):
                tags.append('BUY池')
            elif r.get('near'):
                tags.append(f'{SHORT_NAMES.get(s, s)}⏳')
        if tags:
            near_syms.add(a['symbol'])
            chg = _fmt_num(a.get('change_1d'), True)
            near_items.append(f"{_clean_text(a['symbol'])} {chg}({'·'.join(tags)})")

    # Short-history IPOs (e.g. SKHY)
    short_history_items = []
    short_syms = set()
    for a in sorted(eligible, key=lambda x: x['symbol']):
        if a.get('status') != 'ok' or not _is_short_history(a):
            continue
        short_syms.add(a['symbol'])
        chg = _fmt_num(a.get('change_1d'), True)
        buy_r = a.get('strategies', {}).get('buy_us', {})
        extra = ''
        if buy_r.get('status') == 'ok' and buy_r.get('is_signal'):
            extra = ' BUY✅'
        elif buy_r.get('status') == 'ok' and buy_r.get('metrics', {}).get('in_buy_pool'):
            extra = ' BUY池'
        short_history_items.append(f"{_clean_text(a['symbol'])} {chg}({a['valid_sessions']}日{extra})")

    # Compact 3-per-line regular watchlist gain/loss grid (when include_table is enabled)
    regular_grid = {'total': 0, 'up': [], 'down': [], 'flat': [], 'up_count': 0, 'down_count': 0, 'flat_count': 0}
    if include_table:
        regular_assets = [
            a for a in eligible
            if a.get('status') == 'ok'
            and a['symbol'] not in all_matched_syms
            and a['symbol'] not in near_syms
            and a['symbol'] not in short_syms
        ]
        ups = sorted(
            [a for a in regular_assets if a.get('change_1d') is not None and a['change_1d'] > 0],
            key=lambda x: (-x['change_1d'], x['symbol']),
        )
        downs = sorted(
            [a for a in regular_assets if a.get('change_1d') is not None and a['change_1d'] < 0],
            key=lambda x: (x['change_1d'], x['symbol']),
        )
        flats = sorted(
            [a for a in regular_assets if a.get('change_1d') is None or a['change_1d'] == 0],
            key=lambda x: x['symbol'],
        )
        regular_grid = dict(
            total=len(regular_assets),
            up=_chunk([_format_regular_item(a) for a in ups], 3),
            down=_chunk([_format_regular_item(a) for a in downs], 3),
            flat=_chunk([_format_regular_item(a) for a in flats], 3),
            up_count=len(ups),
            down_count=len(downs),
            flat_count=len(flats),
        )

    missing_assets = [a for a in document['assets'] if a.get('status') != 'ok']

    # Pre-formatted lines for clean, deterministic newlines in Jinja2
    change_lines = []
    for a in document['assets']:
        for c in a.get('changes', []):
            if c['strategy'] not in groups:
                continue
            icon = '🆕' if c['change'] == 'entry' else '⚪'
            verb = '触发' if (c['change'] == 'entry' and c['strategy'] == 'buy_us') else ('新增' if c['change'] == 'entry' else '退出')
            res_tag = f'（{overlaps[a["symbol"]]}策略共振）' if (c['change'] == 'entry' and overlaps.get(a['symbol'], 0) >= 2) else ''
            change_lines.append(
                f"{icon} {_clean_text(a['symbol'])} (${_fmt_num(a.get('price'))}, {_fmt_num(a.get('change_1d'), True)}) {verb} {SHORT_NAMES[c['strategy']]}{res_tag}"
            )

    resonance_line = ' · '.join(f"{_clean_text(a['symbol'])}({overlaps[a['symbol']]})" for a in resonance[:8])
    buy_pool_line = ' · '.join(_clean_text(a['symbol']) for a in buy_pool_waiting[:12])
    missing_line = ' · '.join(_clean_text(a['symbol']) for a in missing_assets)

    breadth = document['pulse'].get('breadth') or {}
    breadth_leaders_line = ' · '.join(
        f"{s['symbol']}({s['sector_zh']}){_fmt_num(s.get('chg_5d'), True)}"
        for s in (breadth.get('leaders') or [])[:3]
    )
    breadth_laggards_line = ' · '.join(
        f"{s['symbol']}({s['sector_zh']}){_fmt_num(s.get('chg_5d'), True)}"
        for s in (breadth.get('laggards') or [])[:3]
    )

    strategy_summary_lines = []
    for idx, row in enumerate(_chunk(strategy_summary, 3)):
        prefix = '策略：' if idx == 0 else '      '
        body_str = ' · '.join(f"{s['label']} {'未计算' if s['uncomputed'] else s['matched']}" for s in row)
        strategy_summary_lines.append(prefix + body_str)

    component_scores_line = ' · '.join(
        f'{k} {int(v)}' for k, v in (document['pulse'].get('component_scores') or {}).items()
    )

    def _fmt_pct_plain(value):
        return '—' if value is None else f'{value:.1f}%'

    return env.get_template('daily_notification.txt.j2').render(
        d=document,
        names=NAMES,
        short_names=SHORT_NAMES,
        groups=groups,
        compact=compact,
        fmt=_fmt_num,
        fmt_pct=_fmt_pct_plain,
        clean=_clean_text,
        score_bar=_score_bar,
        short_vp=_short_vp,
        volume_summary=volume_summary,
        overlaps=overlaps,
        include_table=include_table,
        resonance=resonance,
        resonance_line=resonance_line,
        buy_pool_waiting=buy_pool_waiting,
        buy_pool_line=buy_pool_line,
        change_lines=change_lines,
        component_scores_line=component_scores_line,
        breadth_leaders_line=breadth_leaders_line,
        breadth_laggards_line=breadth_laggards_line,
        selected_strategies=selected,
        strategy_summary=strategy_summary,
        strategy_summary_lines=strategy_summary_lines,
        has_uncomputed_strategy=has_uncomputed_strategy,
        matched_cards=matched_cards,
        matched_total=matched_total,
        matched_omitted=matched_omitted,
        near_rows=_chunk(near_items, 2),
        near_count=len(near_items),
        regular_grid=regular_grid,
        short_history_items=short_history_items,
        missing_assets=missing_assets,
        missing_line=missing_line,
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
