"""
Stock Tracker — 配置加载 & 观察列表同步
从 tickers.json 读取配置，同步到数据库 watchlist 表。

用法:
  from lib.config import load_config, sync_watchlist

  config = load_config()               # 读取 JSON
  sync_watchlist(config)               # 同步到 DB
  tickers = get_enabled_tickers()      # 获取启用的 ticker 列表
"""

import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Any

# 确保项目根目录在 sys.path 中（支持 python lib/config.py 直接运行）
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from lib.db import upsert_watchlist, get_watchlist, init_db
from lib.models import TickerInfo
try:
    from lib.encoding_fix import ensure_utf8_output
    ensure_utf8_output()
except ImportError:
    pass  # encoding fix already applied via lib.db import

# 配置文件路径
CONFIG_DIR = Path(__file__).parent.parent / "config"
TICKERS_CONFIG = CONFIG_DIR / "tickers.json"


def load_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """
    加载 tickers.json 配置文件。
    返回原始 dict，包含 monitored, yfinance_only, benchmark 等字段。
    """
    path = config_path or TICKERS_CONFIG
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"❌ 配置文件不存在: {path}")
        sys.exit(1)
    except json.JSONDecodeError as e:
        print(f"❌ 配置文件 JSON 解析失败: {e}")
        sys.exit(1)


def parse_tickers(config: Dict) -> List[TickerInfo]:
    """
    将配置 dict 解析为 TickerInfo 列表。
    合并 monitored 和 yfinance_only 两组。
    """
    tickers = []

    # monitored 组
    for item in config.get('monitored', []):
        t = TickerInfo.from_json(item)
        t.source_type = 'monitored'
        tickers.append(t)

    # yfinance_only 组
    for item in config.get('yfinance_only', []):
        t = TickerInfo.from_json(item)
        t.source_type = 'yfinance_only'
        tickers.append(t)

    return tickers


def sync_watchlist(config: Optional[Dict] = None, config_path: Optional[Path] = None, *, explicit=False):
    """
    将 tickers.json 同步到数据库 watchlist 表。
    幂等操作：存在则更新，不存在则插入。
    """
    if get_watchlist(enabled_only=False) and not explicit:
        return  # Database is authoritative after initialization.
    if config is None:
        config = load_config(config_path)

    tickers = parse_tickers(config)
    db_records = [t.to_db_dict() for t in tickers]
    existing = {row['symbol'] for row in get_watchlist(enabled_only=False)}
    upsert_watchlist(db_records)
    from lib import db
    with db.get_db() as conn:
        conn.executemany('UPDATE watchlist SET is_personal=1 WHERE symbol=?', [(r['symbol'],) for r in db_records])
        conn.executemany('UPDATE watchlist SET is_followed=1 WHERE symbol=?',
                         [(r['symbol'],) for r in db_records if r['symbol'] not in existing])
    print(f"✅ Watchlist 已同步: {len(db_records)} 只股票")


def get_enabled_tickers(source_type: Optional[str] = None) -> List[TickerInfo]:
    """
    从数据库获取启用的 ticker 列表。
    source_type: 'monitored' | 'yfinance_only' | None (全部)
    """
    rows = get_watchlist(enabled_only=True, source_type=source_type)
    return [
        TickerInfo(
            symbol=r['symbol'],
            name=r['name'],
            sector=r['sector'],
            enabled=bool(r['enabled']),
            source_type=r['source_type'],
            yf_ticker=r.get('yf_ticker'),
        )
        for r in rows
    ]


def get_monitored_tickers() -> List[TickerInfo]:
    """获取 monitored 组的启用 ticker"""
    return get_enabled_tickers(source_type='monitored')


def get_yfinance_tickers() -> List[TickerInfo]:
    """获取 yfinance_only 组的启用 ticker"""
    return get_enabled_tickers(source_type='yfinance_only')


def get_benchmark(config: Optional[Dict] = None) -> str:
    """获取基准 ticker (默认 SPY)"""
    if config is None:
        config = load_config()
    return config.get('benchmark', 'SPY')


# ============================================================
# Unified v2 Watchlist Configuration (config/watchlist.json)
# ============================================================
def load_watchlist_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """Load and validate the single-source config/watchlist.json."""
    from lib.settings import settings
    from lib.universe import yahoo_symbol

    path = Path(config_path) if config_path else settings().watchlist_config
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or data.get('version') != 2:
        raise ValueError('watchlist.json must be a version 2 JSON object')
    for section in ('benchmarks', 'breadth_etfs', 'stocks'):
        if not isinstance(data.get(section), list):
            raise ValueError(f'watchlist.json missing list field: {section}')
    # Normalize symbols and reject duplicates within a section.
    for section in ('benchmarks', 'breadth_etfs', 'stocks'):
        seen = set()
        cleaned = []
        for item in data[section]:
            if not isinstance(item, dict) or not item.get('symbol'):
                raise ValueError(f'Invalid entry in watchlist.json[{section}]')
            sym = yahoo_symbol(item['symbol'])
            if sym in seen:
                continue
            seen.add(sym)
            entry = dict(item)
            entry['symbol'] = sym
            entry['yf_ticker'] = yahoo_symbol(item.get('yf_ticker') or sym)
            entry.setdefault('name', sym)
            entry.setdefault('sector', '')
            cleaned.append(entry)
        data[section] = cleaned
    return data


def get_breadth_etfs(config_path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Return configured Plan A breadth ETF definitions."""
    from lib.settings import settings
    path = Path(config_path) if config_path else settings().watchlist_config
    if not path.is_file():
        return []
    return load_watchlist_config(path).get('breadth_etfs', [])


def get_notification_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """Return notification section + enabled notify symbols from config/watchlist.json."""
    cfg = load_watchlist_config(config_path)
    notif = dict(cfg.get('notification') or {})
    symbols = [s['symbol'] for s in cfg['stocks'] if s.get('enabled', True) and s.get('notify', True)]
    return {
        'version': 1,
        'profile': notif.get('profile', 'owner'),
        'channel': notif.get('channel', 'trading'),
        'mode': notif.get('mode', 'compact'),
        'enabled': bool(notif.get('enabled', True)),
        'auto_send_after_publish': bool(notif.get('auto_send_after_publish', True)),
        'strategies': notif.get('strategies', ['stage2_us', 'contraction_us', 'bottom_fisher_us', 'checklist_us', 'buy_us']),
        'include_all_watchlist_table': bool(notif.get('include_all_watchlist_table', True)),
        'symbols': symbols,
    }


def sync_watchlist_config(config_path: Optional[Path] = None, *, conn=None, prune_removed: bool = True) -> Dict[str, int]:
    """Synchronize config/watchlist.json into SQLite watchlist table without deleting price history.

    - Benchmarks, breadth ETFs, and enabled personal stocks are marked public (is_public=1) so the
      web UI displays them out of the box.
    - Removed/disabled personal stocks are soft-disabled (enabled=0), keeping all price history intact.
    """
    from lib import db
    from lib.settings import stamp

    cfg = load_watchlist_config(config_path)
    if conn is None:
        with db.get_db() as own:
            own.execute('BEGIN IMMEDIATE')
            return sync_watchlist_config(config_path, conn=own, prune_removed=prune_removed)

    now = stamp()
    active_personal = set()
    active_breadth = set()
    active_benchmarks = set()

    def _upsert(symbol, name, sector, source_type, yf_ticker, enabled, is_public, is_personal, is_followed, asset_group='', notify=1):
        conn.execute('''
            INSERT INTO watchlist(
                symbol, name, sector, source_type, yf_ticker, enabled,
                is_public, is_personal, is_followed, asset_group, notify, updated_at
            )
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(symbol) DO UPDATE SET
                name = excluded.name,
                sector = excluded.sector,
                source_type = excluded.source_type,
                yf_ticker = excluded.yf_ticker,
                enabled = excluded.enabled,
                is_public = excluded.is_public,
                is_personal = excluded.is_personal,
                is_followed = excluded.is_followed,
                asset_group = excluded.asset_group,
                notify = excluded.notify,
                updated_at = excluded.updated_at
        ''', (symbol, name, sector, source_type, yf_ticker, int(enabled),
              int(is_public), int(is_personal), int(is_followed), asset_group, int(notify), now))

    for item in cfg['benchmarks']:
        active_benchmarks.add(item['symbol'])
        _upsert(item['symbol'], item['name'], item.get('sector', 'Market Index'),
                'yfinance_only', item['yf_ticker'], 1, 1, 0, 0, 'Benchmarks', 0)

    for item in cfg['breadth_etfs']:
        active_breadth.add(item['symbol'])
        _upsert(item['symbol'], item['name'], item.get('sector', ''),
                'breadth_etf', item['yf_ticker'], 1, 1, 0, 0, 'Market ETFs', 0)

    for item in cfg['stocks']:
        enabled = 1 if item.get('enabled', True) else 0
        if enabled:
            active_personal.add(item['symbol'])
        _upsert(item['symbol'], item['name'], item.get('sector', ''),
                'monitored', item['yf_ticker'], enabled, 1, 1, enabled,
                item.get('group', item.get('sector', '')), 1 if item.get('notify', True) else 0)

    disabled_count = 0
    if prune_removed:
        keep_all = active_benchmarks | active_breadth | active_personal
        for row in conn.execute("SELECT symbol, source_type, is_personal, enabled FROM watchlist WHERE enabled=1").fetchall():
            sym = row['symbol']
            if sym in keep_all:
                continue
            # Soft-disable personal/breadth stocks removed from watchlist.json (never delete price history).
            if row['source_type'] in ('monitored', 'breadth_etf') or row['is_personal'] == 1:
                conn.execute('UPDATE watchlist SET enabled=0, updated_at=? WHERE symbol=?', (now, sym))
                disabled_count += 1

    return {
        'benchmarks': len(active_benchmarks),
        'breadth_etfs': len(active_breadth),
        'stocks': len(active_personal),
        'disabled': disabled_count,
    }



# ============================================================
# CLI 入口
# ============================================================
if __name__ == "__main__":
    print("📋 加载配置并同步 watchlist...")
    from lib.migrations import migrate
    migrate()
    config = load_config()
    sync_watchlist(config)

    tickers = parse_tickers(config)
    monitored = [t for t in tickers if t.source_type == 'monitored']
    yf_only = [t for t in tickers if t.source_type == 'yfinance_only']

    print(f"\n📊 配置摘要:")
    print(f"  Monitored: {len(monitored)} 只")
    print(f"  YFinance Only: {len(yf_only)} 只")
    print(f"  Benchmark: {get_benchmark(config)}")
    print(f"\n  Monitored 列表:")
    for t in monitored:
        status = "✅" if t.enabled else "❌"
        print(f"    {status} {t.symbol:6s} {t.name:30s} [{t.sector}]")
    print(f"\n  YFinance Only 列表:")
    for t in yf_only:
        print(f"    ✅ {t.symbol:6s} {t.name:30s} [{t.sector}]")
