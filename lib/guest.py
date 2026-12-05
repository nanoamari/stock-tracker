"""Public projections. Never return owner labels or trust client visibility flags."""
import json
from lib import db
from lib.queries import dashboard_data, publication, permitted, watchlist_access_cache
from lib.symbols import normalize, resolve
from lib.listing import select, paginate, STRATEGIES, near, score
from lib.volume_display import describe

PRIVATE_FIELDS = {
    'is_followed', 'is_held', 'is_personal', 'yf_ticker', 'input_revision', 'run_id',
    'reason', 'error', 'owner', 'receipt', 'source_type', 'added_at', 'updated_at',
    'notify', 'health_status', 'consecutive_failures',
}
NON_STOCK_ROLES = ('benchmark', 'breadth_etf')


def public_value(value):
    if isinstance(value, dict):
        return {k: public_value(v) for k, v in value.items() if k not in PRIVATE_FIELDS}
    if isinstance(value, list):
        return [public_value(v) for v in value]
    return value


def summary(batch=None):
    with db.get_db() as conn:
        from lib.universe import summary as universe_summary
        universe = universe_summary(conn)
        universe.pop('error', None)
        pub = publication(conn, batch)
    return dict(
        universe=universe,
        batch_id=pub['batch_id'] if pub else None,
        latest_date=pub['target_date'] if pub else None,
        published_at=pub['published_at'] if pub else None,
        pulse=json.loads(pub['pulse']) if pub else None,
    )


def collection(batch=None, symbols=None, report_id=None, **filters):
    with db.get_db() as conn:
        conn.execute('BEGIN')
        chosen = resolve(conn, symbols, public=True) if symbols is not None else None
        if report_id:
            row = conn.execute(
                '''SELECT r.*,d.payload FROM report_snapshots r
                   LEFT JOIN report_documents d USING(report_id)
                   WHERE r.report_id=? AND r.public=1''',
                (report_id,),
            ).fetchone()
            if not row or not row['payload']:
                raise LookupError('Public structured report not found')
            doc = json.loads(row['payload'])
            cache = watchlist_access_cache(conn)
            rows = [a for a in doc['assets'] if permitted(conn, a['symbol'], a, _cache=cache)]
            data = dict(batch_id=row['batch_id'], latest_date=row['target_date'], pulse=doc['pulse'], assets=rows, changes=[])
        else:
            data = dashboard_data(batch, include_pending=True)
            rows = data['assets']
            # Changes require two successful adjacent-session evaluations, as in frozen reports.
            saved = conn.execute('SELECT payload FROM report_documents WHERE report_id=?', (data['batch_id'],)).fetchone()
            frozen = {a['symbol']: a for a in json.loads(saved[0])['assets']} if saved else {}
            for a in rows:
                historical = frozen.get(a['symbol'], {})
                a['changes'] = historical.get('changes', [])
                for key, result in a['strategies'].items():
                    result['previous'] = historical.get('strategies', {}).get(key, {}).get('previous')
        mapping = {a['symbol']: a for a in rows}
        if chosen is not None:
            rows = [
                mapping.get(
                    s,
                    dict(
                        symbol=s, status='unavailable', name='', price=None,
                        actual_date=None, change_1d=None, role='stock', strategies={}, changes=[],
                    ),
                )
                for s in chosen
            ]

    for a in rows:
        a.setdefault('changes', [])
        vp = a['strategies'].get('technical', {}).get('metrics', {}).get('volume_price')
        a['volume_view'] = describe(vp if a['status'] == 'ok' else {'status': 'unavailable'})
        if a['symbol'] in ('VIX', '^VIX'):
            a['volume_view'] = dict(summary=[('Volume analysis not applicable to VIX', 'VIX 不适用成交量分析')], details=[])
        if a.get('role') in NON_STOCK_ROLES:
            a['strategies'] = {k: v for k, v in a['strategies'].items() if k == 'technical'}
            a['changes'] = []
        for key, result in a['strategies'].items():
            result['near'] = near(result, key)
            result['score'] = score(result, key)

    candidates = {
        key: [
            dict(symbol=a['symbol'], price=a.get('price'), actual_date=a.get('actual_date'))
            for a in rows
            if a['strategies'].get(key, {}).get('is_signal')
            and a['strategies'][key].get('status') == 'ok'
            and a.get('role') not in NON_STOCK_ROLES
        ]
        for key in STRATEGIES
    }
    changes = [dict(symbol=a['symbol'], **c) for a in rows for c in a['changes']]
    comparisons = [
        a['strategies'].get(key, {})
        for a in rows
        if a.get('role') not in NON_STOCK_ROLES
        for key in STRATEGIES
    ]
    page, size = filters.pop('page', 1), filters.pop('size', 20)
    sort = filters.get('sort', 'order')
    selected = select(rows, **filters)
    if sort == 'order' and chosen is not None:
        order_map = {s: i for i, s in enumerate(chosen)}
        selected.sort(key=lambda a: order_map[a['symbol']])
    result = paginate(selected, page, size)

    # Batch-query provenance following the publication's revision watermark (no N+1).
    item_symbols = [a['symbol'] for a in result['items']]
    prov_map = {}
    if data['batch_id'] and item_symbols:
        with db.get_db() as conn:
            marks = ','.join('?' for _ in item_symbols)
            prov_rows = conn.execute(
                f'''SELECT p.symbol, p.source, p.basis
                    FROM price_revisions p
                    JOIN run_assets r ON r.symbol = p.symbol AND r.run_id = ?
                    WHERE p.symbol IN ({marks}) AND p.date <= r.actual_date AND p.id <= r.input_revision
                      AND p.id = (
                          SELECT p2.id FROM price_revisions p2
                          WHERE p2.symbol = p.symbol AND p2.date <= r.actual_date AND p2.id <= r.input_revision
                          ORDER BY p2.date DESC, p2.id DESC LIMIT 1
                      )''',
                (data['batch_id'], *item_symbols),
            ).fetchall()
            prov_map = {r['symbol']: (r['source'], r['basis']) for r in prov_rows}
    for a in result['items']:
        src, basis = prov_map.get(a['symbol'], (None, None))
        a['price_source'] = src
        a['price_basis'] = basis

    return public_value(
        dict(
            **result,
            batch_id=data['batch_id'],
            latest_date=data['latest_date'],
            pulse=data['pulse'],
            counts={k: len(v) for k, v in candidates.items()},
            candidates={k: v[:5] for k, v in candidates.items()},
            changes=changes,
            evaluated_counts={
                k: sum(k in a['strategies'] for a in rows if a.get('role') not in NON_STOCK_ROLES)
                for k in STRATEGIES
            },
            stock_count=sum(a.get('role') not in NON_STOCK_ROLES for a in rows),
            comparison_count=sum(r.get('previous') is not None for r in comparisons),
            comparison_missing=sum(r.get('previous') is None for r in comparisons),
            selected_count=len(rows),
            missing_count=sum(a['status'] != 'ok' for a in rows),
        )
    )
