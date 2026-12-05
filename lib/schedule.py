"""Timezone-aware market update scheduler and optional post-publish Docker auto-digest."""
import json
import logging
import re
from datetime import datetime, time
from zoneinfo import ZoneInfo

from lib import db
from lib.market_calendar import completed_session, is_trading_day
from lib.pipeline import request_update
from lib.settings import settings, utcnow

logger = logging.getLogger(__name__)


def get_schedule(conn=None):
    if conn is None:
        with db.get_db() as own:
            return get_schedule(own)
    defaults = dict(
        update_time=settings().update_time,
        notify_time=settings().notify_time,
        channel='trading',
        enabled=False,
        report_scope='personal',
        report_mode='standard',
    )
    row = conn.execute("SELECT value FROM settings WHERE key='schedule'").fetchone()
    return {**defaults, **(json.loads(row[0]) if row else {})}


def save_schedule(value):
    required = {'update_time', 'notify_time', 'channel', 'enabled'}
    if not required <= set(value) or set(value) - required - {'report_scope', 'report_mode'}:
        raise ValueError('Unknown configuration field')
    value = {**get_schedule(), **value}
    if value['report_scope'] not in ('following', 'held', 'personal') or value['report_mode'] not in ('standard', 'compact'):
        raise ValueError('Invalid report scope or mode')
    for field in ('update_time', 'notify_time'):
        if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value[field]):
            raise ValueError('Time must be HH:MM')
    if not re.fullmatch(r'[a-z0-9_-]{1,50}', value['channel']):
        raise ValueError('Use a hub channel alias, not a recipient or credential')
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO settings VALUES ('schedule',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(value),),
        )


def tick(now=None, hub_client=None):
    now = now or utcnow()
    if now.tzinfo is None:
        raise ValueError('Clock must be timezone-aware')
    cfg = settings()
    local = now.astimezone(ZoneInfo(cfg.market_timezone))
    fired = []

    if is_trading_day(local.date()):
        with db.get_db() as conn:
            conn.execute('BEGIN IMMEDIATE')
            config = get_schedule(conn)
            due = datetime.combine(local.date(), time.fromisoformat(config['update_time']), tzinfo=local.tzinfo)
            if local >= due and not conn.execute(
                'SELECT 1 FROM schedule_fires WHERE kind=? AND local_date=?',
                ('update', str(local.date())),
            ).fetchone():
                identifier = request_update('scheduled', due, conn)
                conn.execute('INSERT INTO schedule_fires VALUES (?,?,?)', ('update', str(local.date()), identifier))
                fired.append(('update', identifier))

    # Optional Docker-native auto-digest after publication completes (controlled by AUTO_NOTIFY_ENABLED).
    if cfg.auto_notify_enabled and cfg.watchlist_config.is_file():
        from lib import digest
        target = completed_session(now)
        try:
            sent = digest.send_auto_digest(target, client=hub_client)
            if sent:
                fired.append(('digest', sent['delivery_id']))
            elif is_trading_day(local.date()):
                config = get_schedule()
                notify_due = datetime.combine(local.date(), time.fromisoformat(config['notify_time']), tzinfo=local.tzinfo)
                if local >= notify_due:
                    delayed = digest.send_delay_notice(target, client=hub_client)
                    if delayed:
                        fired.append(('delay_notice', delayed['delivery_id']))
        except Exception:
            logger.exception('Auto-digest step failed; update scheduling unaffected')

    return fired
