"""Independent & auto-triggered owner digest: saved publications in, scoped hub outbox out."""
import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from lib import db, delivery
from lib.daily_reports import build_document, notification_text
from lib.listing import DEFAULT_STRATEGIES, STRATEGIES
from lib.market_calendar import completed_session, is_trading_day
from lib.settings import settings, stamp
from lib.symbols import normalize, resolve


@contextmanager
def readonly():
    conn = sqlite3.connect(settings().database.resolve().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        yield conn
    finally:
        conn.close()


def _validate_strategies(selected):
    if (
        not isinstance(selected, list)
        or not selected
        or any(not isinstance(s, str) or s not in STRATEGIES for s in selected)
        or len(set(selected)) != len(selected)
    ):
        raise ValueError('strategies must be a nonempty unique list of supported strategy IDs')
    return selected


def load_config(path, conn):
    """Load either unified v2 config/watchlist.json or legacy v1 daily-report JSON."""
    path = Path(path)
    if path.stat().st_size > 100_000:
        raise ValueError('Configuration is too large')
    raw = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError('Configuration must be a JSON object')

    # Unified v2 config/watchlist.json
    if type(raw.get('version')) is int and raw.get('version') == 2 and 'stocks' in raw:
        from lib.config import get_notification_config
        config = get_notification_config(path)
        for key in ('profile', 'channel'):
            if not isinstance(config[key], str) or not re.fullmatch(r'[a-z0-9_-]{1,50}', config[key]):
                raise ValueError(f'{key} must be a stable alias (a-z, 0-9, underscore, hyphen)')
        if config['mode'] not in ('standard', 'compact'):
            raise ValueError('mode must be standard or compact')
        config['strategies'] = _validate_strategies(config['strategies'])
        config['symbols'] = resolve(conn, normalize(config['symbols']))
        if not config['symbols']:
            raise ValueError('watchlist.json has no enabled notify symbols')
        config['config_version'] = 2
        return config

    # Legacy v1 daily-report.*.json
    required = {'version', 'profile', 'symbols', 'channel', 'mode'}
    if not required <= set(raw) or set(raw) - required - {'strategies', 'include_all_watchlist_table'}:
        raise ValueError('Expected version, profile, symbols, channel, mode and optional strategies')
    if type(raw['version']) is not int or raw['version'] != 1:
        raise ValueError('Unsupported configuration version')
    for key in ('profile', 'channel'):
        if not isinstance(raw[key], str) or not re.fullmatch(r'[a-z0-9_-]{1,50}', raw[key]):
            raise ValueError(f'{key} must be a stable alias (a-z, 0-9, underscore, hyphen)')
    if raw['mode'] not in ('standard', 'compact'):
        raise ValueError('mode must be standard or compact')
    if 'strategies' in raw:
        _validate_strategies(raw['strategies'])
    raw['symbols'] = resolve(conn, normalize(raw['symbols']))
    if not raw['symbols']:
        raise ValueError('symbols must not be empty; no all-market fallback')
    from lib.jobs import dependencies
    covered = {r['symbol'] for r in dependencies(conn)}
    unknown = [s for s in raw['symbols'] if s not in covered]
    if unknown:
        raise ValueError('Not covered: ' + ', '.join(unknown) + '. Add separately with python -m lib.cli asset-add SYMBOL')
    return raw


def target_date(value=None, now=None):
    if value is None:
        return completed_session(now)
    try:
        day = date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError('date must be YYYY-MM-DD') from None
    if day.isoformat() != value or not is_trading_day(day):
        raise ValueError('date must be an XNYS trading session in YYYY-MM-DD format')
    return value


def preview(conn, config, target):
    pub = conn.execute(
        '''SELECT p.* FROM publications p JOIN update_runs r ON r.run_id=p.batch_id
           WHERE p.target_date=? AND r.status='published' ORDER BY p.published_at DESC,p.batch_id DESC LIMIT 1''',
        (target,),
    ).fetchone()
    if pub is None:
        body = (
            f'Stock Tracker · 延迟/缺失 / Delayed or missing\n目标行情日期 / Expected market date: {target}\n'
            '目标交易日尚无完整发布；不以旧日替代。\n'
            'No complete publication for this session yet.\n'
            '关注名单 / Watchlist: ' + ', '.join(config['symbols'])
        )
        return None, body, None
    doc = build_document(conn, pub['batch_id'], target, json.loads(pub['pulse']), 'owner', config['symbols'])
    by_symbol = {a['symbol']: a for a in doc['assets']}
    doc['assets'] = [
        by_symbol.get(
            s,
            dict(symbol=s, name=s, price=None, change_1d=None, actual_date=None,
                 status='pending', strategies={}, changes=[], role='stock', valid_sessions=0),
        )
        for s in config['symbols']
    ]
    selected = config.get('strategies', list(DEFAULT_STRATEGIES))
    doc.update(
        missing=sum(a['status'] != 'ok' for a in doc['assets']),
        strategy_missing=sum(
            a['role'] not in ('benchmark', 'breadth_etf')
            and any(a['strategies'].get(k, {}).get('status') != 'ok' for k in selected)
            for a in doc['assets']
        ),
        url=settings().public_url + '/',
        config=config,
    )
    return pub['batch_id'], notification_text(doc, config['mode']), doc


def freeze(config, target, manual=False):
    """IMMEDIATE transaction plus database uniqueness serializes competing invocations."""
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        old = conn.execute(
            'SELECT delivery_id FROM digest_runs WHERE profile=? AND target_date=? AND channel=?',
            (config['profile'], target, config['channel']),
        ).fetchone()
        if old and not manual:
            return old[0]
        batch, body, doc = preview(conn, config, target)
        identifier = 'owner-' + uuid.uuid4().hex
        conn.execute(
            'INSERT INTO report_snapshots VALUES (?,?,?,?,?,?,0)',
            (identifier, batch, target, 'owner' if batch else 'missing', body, stamp()),
        )
        payload = doc or dict(config=config, symbols=config['symbols'], batch_id=None, target_date=target)
        conn.execute('INSERT INTO report_documents VALUES (?,1,?,?)', (identifier, 'owner', json.dumps(payload, ensure_ascii=False)))
        key = 'manual:' + identifier if manual else 'owner:' + config['profile'] + ':' + target + ':' + config['channel']
        item = delivery.queue_report(conn, identifier, target, config['channel'], key, body)
        if not manual:
            conn.execute(
                'INSERT INTO digest_runs VALUES (?,?,?,?,?,?,?)',
                (config['profile'], target, config['channel'], item, json.dumps(config), batch, 'ready' if batch else 'missing'),
            )
        return item


def send(config, target, client=None, manual=False):
    identifier = freeze(config, target, manual)
    delivery.run_once(client, delivery_id=identifier)
    with db.get_db() as conn:
        row = conn.execute(
            '''SELECT d.status,r.kind FROM deliveries d JOIN report_snapshots r USING(report_id)
               WHERE d.delivery_id=?''',
            (identifier,),
        ).fetchone()
    return dict(delivery_id=identifier, status=row['status'], readiness='missing' if row['kind'] == 'missing' else 'ready')


def send_auto_digest(target, config_path=None, client=None):
    """Docker scheduler hook: send formal digest ONLY when target session is published (never locks on missing)."""
    cfg_path = Path(config_path) if config_path else settings().watchlist_config
    if not cfg_path.is_file():
        return None
    with db.get_db() as conn:
        config = load_config(cfg_path, conn)
        if not config.get('enabled', True) or not config.get('auto_send_after_publish', True):
            return None
        pub = conn.execute(
            "SELECT batch_id FROM publications p JOIN update_runs r ON r.run_id=p.batch_id WHERE p.target_date=? AND r.status='published' LIMIT 1",
            (target,),
        ).fetchone()
        if not pub:
            return None
        existing = conn.execute(
            'SELECT delivery_id FROM digest_runs WHERE profile=? AND target_date=? AND channel=?',
            (config['profile'], target, config['channel']),
        ).fetchone()
        if existing:
            return None
    return send(config, target, client=client, manual=False)


def send_delay_notice(target, config_path=None, client=None):
    """Send a one-time delay alert using a SEPARATE dedupe key so the formal digest still sends once published."""
    cfg_path = Path(config_path) if config_path else settings().watchlist_config
    if not cfg_path.is_file():
        return None
    with db.get_db() as conn:
        conn.execute('BEGIN IMMEDIATE')
        config = load_config(cfg_path, conn)
        if not config.get('enabled', True):
            return None
        pub = conn.execute(
            "SELECT 1 FROM publications p JOIN update_runs r ON r.run_id=p.batch_id WHERE p.target_date=? AND r.status='published' LIMIT 1",
            (target,),
        ).fetchone()
        if pub:
            return None
        delay_key = f"delay:{config['profile']}:{target}:{config['channel']}"
        if conn.execute('SELECT 1 FROM deliveries WHERE schedule_key=?', (delay_key,)).fetchone():
            return None
        body = (
            f'⏰ Stock Tracker · 行情更新延迟提醒｜{target}\n'
            '今日收盘行情尚未完成发布（可能受数据源延迟或限流影响）。\n'
            '本提醒不会阻止正式简报——一旦行情发布完成，系统将自动补发完整收盘简报。'
        )
        rep_id = 'delay-' + uuid.uuid4().hex
        conn.execute('INSERT INTO report_snapshots VALUES (?,NULL,?,?,?,?,0)', (rep_id, target, 'delay', body, stamp()))
        item = delivery.queue_report(conn, rep_id, target, config['channel'], delay_key, body)
    delivery.run_once(client, delivery_id=item)
    return dict(delivery_id=item, readiness='delay_notice')
