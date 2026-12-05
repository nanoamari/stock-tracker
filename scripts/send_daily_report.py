"""Send one owner digest directly; defaults to unified config/watchlist.json when --config is omitted."""
import argparse
import json
import os
import sqlite3

from lib import digest
from lib.settings import settings


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=os.getenv('DAILY_REPORT_CONFIG'), help='Config JSON path (defaults to DAILY_REPORT_CONFIG or config/watchlist.json)')
    parser.add_argument('--date', help='Target XNYS trading date; default latest closed session')
    parser.add_argument('--dry-run', action='store_true', help='Validate/render only; no database writes or hub calls')
    parser.add_argument('--manual-reissue', action='store_true', help='Explicit additional delivery; requires --date; original stays frozen')
    args = parser.parse_args(argv)
    config_path = args.config
    if not config_path:
        default_cfg = settings().watchlist_config
        if default_cfg.is_file():
            config_path = str(default_cfg)
        else:
            parser.error('--config or DAILY_REPORT_CONFIG is required')
    if args.manual_reissue and not args.date:
        parser.error('--manual-reissue requires --date and intentionally permits another delivery')
    try:
        target = digest.target_date(args.date)
        with digest.readonly() as conn:
            config = digest.load_config(config_path, conn)
            if args.dry_run:
                batch, body, _ = digest.preview(conn, config, target)
                print(body)
                return 0 if batch else 3
        result = digest.send(config, target, manual=args.manual_reissue)
        print(json.dumps(result))
        if result['status'] not in ('sent', 'resolved'):
            return 4 if result['status'] in ('unknown', 'partial', 'sending') else 5
        return 3 if result['readiness'] == 'missing' else 0
    except (ValueError, OSError) as exc:
        print('Configuration/file error: ' + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
        return 2
    except sqlite3.Error:
        print('Database unavailable or schema not migrated. Check STOCK_DB and run python -m lib.cli init.')
        return 6


if __name__ == '__main__':
    raise SystemExit(main())
