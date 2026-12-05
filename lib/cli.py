"""Server-only administration CLI (Docker exec / host CLI)."""
import argparse
import json
import time
from pathlib import Path

from lib import db


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('init', help='Apply additive migrations and sync unified watchlist.json')
    sw = sub.add_parser('sync-watchlist', help='Synchronize config/watchlist.json into SQLite without deleting history')
    sw.add_argument('--file', help='Optional custom watchlist.json path')
    sw.add_argument('--no-prune', action='store_true', help='Do not disable personal stocks removed from watchlist.json')
    seed = sub.add_parser('seed-watchlist', help='Legacy import from tickers.json, never prices')
    seed.add_argument('--file')
    seed.add_argument('--explicit', action='store_true')
    for name in ('worker', 'scheduler'):
        sub.add_parser(name).add_argument('--once', action='store_true')
    sub.add_parser('backup').add_argument('destination')
    restore = sub.add_parser('restore')
    restore.add_argument('source')
    restore.add_argument('destination')
    sub.add_parser('assets', help='Inspect collection configuration and visibility conflicts')
    add = sub.add_parser('asset-add', help='Add/retain an extra collection asset')
    add.add_argument('symbol')
    add.add_argument('--name')
    add.add_argument('--yahoo')
    add.add_argument('--public', action='store_true')
    for action in ('asset-public', 'asset-private', 'asset-disable', 'asset-enable'):
        sub.add_parser(action).add_argument('symbol')
    sub.add_parser('update', help='Queue a market update')
    sub.add_parser('recalculate', help='Publish current strategy rules using latest frozen inputs; no downloads or sends')
    audit = sub.add_parser('audit-prices', help='Offline (0 network) historical price completeness audit')
    audit.add_argument('--date', help='Target XNYS date (YYYY-MM-DD)')
    bf = sub.add_parser('backfill-prices', help='Budgeted targeted repair of missing/gapped historical bars')
    bf.add_argument('--budget', type=int, help='Max Yahoo single-symbol repair calls (default BACKFILL_BUDGET)')
    bf.add_argument('--date', help='Target XNYS date (YYYY-MM-DD)')
    sub.add_parser('strategies', help='Inspect registered pluggable strategies, active presets, and parameter fingerprints')
    sd = sub.add_parser('send-digest', help='Preview or send Telegram digest via notification-hub using config/watchlist.json')
    sd.add_argument('--config', help='Optional config JSON path')
    sd.add_argument('--date', help='Target XNYS date')
    sd.add_argument('--dry-run', action='store_true')
    sd.add_argument('--manual-reissue', action='store_true')
    run = sub.add_parser('runs', help='Inspect durable market tasks')
    run.add_argument('--id')
    schedule = sub.add_parser('update-schedule', help='Inspect/set market update time in America/New_York')
    schedule.add_argument('--time')
    export = sub.add_parser('export-digest', help='Export old owner labels without sending')
    export.add_argument('--scope', choices=('following', 'held', 'personal'), default='personal')
    export.add_argument('--output', required=True)
    export.add_argument('--profile', default='owner')
    export.add_argument('--channel', default='trading')
    sub.add_parser('deliveries', help='Inspect existing deliveries; never sends').add_argument('--id')
    for action in ('delivery-confirm', 'delivery-retry'):
        sub.add_parser(action).add_argument('id')

    args = parser.parse_args(argv)
    if args.command in ('backup', 'restore'):
        from lib.backup import backup, restore
        print(backup(args.destination) if args.command == 'backup' else restore(args.source, args.destination))
        return
    if args.command == 'init':
        from lib.migrations import migrate
        from lib.universe import initialize
        migrate()
        initialize()
        print('Migration and watchlist synchronization complete.')
        return
    if args.command == 'sync-watchlist':
        from lib.config import sync_watchlist_config
        from lib.migrations import migrate
        migrate()
        output(sync_watchlist_config(Path(args.file) if args.file else None, prune_removed=not args.no_prune))
        return
    if args.command == 'seed-watchlist':
        from lib.config import sync_watchlist
        sync_watchlist(config_path=Path(args.file) if args.file else None, explicit=args.explicit)
        return
    if args.command in ('worker', 'scheduler'):
        if args.command == 'worker':
            from lib.worker import run_once as function
        else:
            from lib.schedule import tick as function
        while True:
            try:
                result = function()
                if result:
                    output(result)
            except Exception:
                if args.once:
                    raise
                import logging
                logging.exception('Service iteration failed')
            if args.once:
                return
            time.sleep(30 if args.command == 'scheduler' else 2)
    elif args.command == 'audit-prices':
        from lib.prices import audit_prices
        output(audit_prices(target=args.date))
    elif args.command == 'backfill-prices':
        from lib.prices import backfill_prices
        output(backfill_prices(budget=args.budget, target=args.date))
    elif args.command == 'strategies':
        from lib.strategies import load_strategy_config, plugin_metadata
        cfg = load_strategy_config()
        output({'strategies': plugin_metadata(cfg), 'config': cfg})
    elif args.command == 'send-digest':
        from scripts.send_daily_report import main as send_main
        argv_send = []
        if args.config:
            argv_send += ['--config', args.config]
        if args.date:
            argv_send += ['--date', args.date]
        if args.dry_run:
            argv_send.append('--dry-run')
        if args.manual_reissue:
            argv_send.append('--manual-reissue')
        code = send_main(argv_send)
        if code:
            raise SystemExit(code)
    elif args.command == 'assets':
        from lib.jobs import dependencies
        from lib.queries import permitted
        from lib.symbols import DEFAULT_WATCHLIST
        with db.get_db() as conn:
            rows = [dict(r) for r in conn.execute('SELECT * FROM watchlist ORDER BY symbol')]
            conflicts = [s for s in DEFAULT_WATCHLIST['symbols'] if not permitted(conn, s)]
            output(dict(
                configuration=rows,
                collection=[r['symbol'] for r in dependencies(conn)],
                default_conflicts=conflicts,
                explicit_commands=['python -m lib.cli asset-public ' + s for s in conflicts],
            ))
    elif args.command.startswith('asset-'):
        from lib.settings import stamp
        from lib.symbols import normalize, resolve
        symbol = normalize([args.symbol])[0]
        with db.get_db() as conn:
            symbol = resolve(conn, [symbol])[0]
            if args.command == 'asset-add':
                yahoo = normalize([args.yahoo or symbol])[0]
                conn.execute(
                    '''INSERT INTO watchlist(symbol,name,yf_ticker,is_public,is_personal,enabled,is_followed,updated_at)
                       VALUES (?,?,?,?,1,1,1,?) ON CONFLICT(symbol) DO UPDATE SET is_personal=1,enabled=1,updated_at=excluded.updated_at''',
                    (symbol, args.name or symbol, yahoo, int(args.public), stamp()),
                )
                print('Saved. Existing visibility/mapping preserved; use asset-public explicitly if required.')
            else:
                field, value = {
                    'asset-public': ('is_public', 1),
                    'asset-private': ('is_public', 0),
                    'asset-enable': ('enabled', 1),
                    'asset-disable': ('enabled', 0),
                }[args.command]
                changed = conn.execute(f'UPDATE watchlist SET {field}=?,updated_at=? WHERE symbol=?', (value, stamp(), symbol)).rowcount
                if not changed:
                    raise ValueError('Unknown configured asset; add it first')
    elif args.command == 'recalculate':
        from lib.recalculate import latest
        output(latest())
    elif args.command == 'update':
        from lib.pipeline import request_update
        print(request_update('manual'))
    elif args.command == 'runs':
        from lib.jobs import get_run
        with db.get_db() as conn:
            output(get_run(args.id) if args.id else [dict(r) for r in conn.execute('SELECT * FROM update_runs ORDER BY created_at DESC LIMIT 100')])
    elif args.command == 'update-schedule':
        from lib.schedule import get_schedule, save_schedule
        value = get_schedule()
        if args.time:
            value['update_time'] = args.time
            save_schedule(value)
        output(dict(update_time=value['update_time'], notify_time=value['notify_time'], timezone='America/New_York'))
    elif args.command == 'export-digest':
        from lib.listing import in_scope
        from lib.symbols import normalize
        with db.get_db() as conn:
            symbols = normalize([r['symbol'] for r in conn.execute('SELECT * FROM watchlist ORDER BY symbol') if in_scope(dict(r), args.scope)])
        value = dict(version=1, profile=args.profile, symbols=symbols, channel=args.channel, mode='compact')
        with open(args.output, 'x', encoding='utf-8') as file:
            json.dump(value, file, ensure_ascii=False, indent=2)
        print('Exported without enabling or sending. Inspect and validate using send_daily_report --dry-run.')
    elif args.command == 'deliveries':
        from lib.delivery import inspect, list_deliveries
        output(inspect(args.id) if args.id else list_deliveries(limit=-1))
    elif args.command == 'delivery-confirm':
        from lib.delivery import resolve
        resolve(args.id)
        print('Acknowledged without resend')
    elif args.command == 'delivery-retry':
        from lib.delivery import list_deliveries, retry, run_once
        retry(args.id)
        run_once(delivery_id=args.id)
        output([r for r in list_deliveries(limit=-1) if r['delivery_id'] == args.id])


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc))
