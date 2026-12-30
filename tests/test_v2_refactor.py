"""Comprehensive regression tests for the v2 refactoring:
- Unified watchlist & schema migration
- Pluggable strategy engine & unified strategy config tuning
- All audited strategy, indicator, technical, and market pulse bug fixes
- Plan A Sector ETF breadth + RSP divergence
- Short-history IPO (SKHY), offline price audit, budgeted backfill, checkpoint resume
- Post-close Friday scheduling, non-blocking delay alert, Docker auto-digest, new Telegram format
- Web v2 endpoints, bidirectional sort, nested technical indicators, and condition diagnostics
"""
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from lib import db
from lib.market_calendar import sessions


class FakeHub:
    def __init__(self, status='sent'):
        self.calls = []
        self.status = status

    def send(self, item, part, total):
        self.calls.append((item, part, total))
        return self.status, {'request_id': 'synthetic'}, None


def _make_ohlcv(n=300, *, start_price=100.0, drift=0.002, vol=1_000_000.0, end_date='2026-10-20', seed=42):
    rng = np.random.default_rng(seed)
    dates = sessions('2024-01-02', end_date)[-n:]
    closes = [start_price]
    for _ in range(1, len(dates)):
        closes.append(closes[-1] * (1.0 + drift + rng.normal(0, 0.003)))
    closes = np.array(closes)
    opens = closes * 0.997
    highs = np.maximum(opens, closes) * 1.006
    lows = np.minimum(opens, closes) * 0.994
    volumes = np.full(len(dates), vol, dtype=float)
    return pd.DataFrame(
        {'Open': opens, 'High': highs, 'Low': lows, 'Close': closes, 'Volume': volumes},
        index=pd.to_datetime(dates),
    )


# ------------------------------------------------------------------
# 1. Unified Watchlist & Yahoo Symbol Normalization
# ------------------------------------------------------------------
def test_unified_watchlist_config_and_sync(database, tmp_path):
    from lib.config import load_watchlist_config, sync_watchlist_config
    from lib.universe import yahoo_symbol

    # Share-class fix: US single-letter classes convert '.' -> '-', exchange suffixes preserved.
    assert yahoo_symbol('BRK.B') == 'BRK-B'
    assert yahoo_symbol('BF.B') == 'BF-B'
    assert yahoo_symbol('SIVE.ST') == 'SIVE.ST'
    assert yahoo_symbol('000660.KS') == '000660.KS'
    assert yahoo_symbol('^VIX') == '^VIX'

    # Repo's unified config/watchlist.json validates cleanly, includes SKHY, excludes SIVE.ST.
    cfg = load_watchlist_config()
    stock_syms = [s['symbol'] for s in cfg['stocks']]
    etf_syms = [e['symbol'] for e in cfg['breadth_etfs']]
    assert len(cfg['benchmarks']) == 4
    assert len(etf_syms) == 12
    assert 'RSP' in etf_syms and 'XLK' in etf_syms
    assert 'SKHY' in stock_syms
    assert {'BUG', 'PANW', 'NTSK', 'CRWD'}.issubset(stock_syms)
    assert 'SIVE.ST' not in stock_syms
    assert len(stock_syms) == len(set(stock_syms)) == 59

    # sync_watchlist_config() marks stocks public and soft-disables removed stocks without deleting prices.
    custom = tmp_path / 'watchlist.json'
    custom.write_text(json.dumps({
        'version': 2,
        'benchmarks': [{'symbol': 'SPY', 'yf_ticker': 'SPY', 'name': 'S&P 500'}],
        'breadth_etfs': [{'symbol': 'XLK', 'yf_ticker': 'XLK', 'name': 'Tech', 'sector_zh': '科技'}],
        'stocks': [
            {'symbol': 'NVDA', 'name': 'NVIDIA', 'sector': 'Tech', 'enabled': True},
            {'symbol': 'SKHY', 'name': 'SK hynix', 'sector': 'Semis', 'enabled': True},
        ],
    }), encoding='utf-8')
    summary = sync_watchlist_config(custom)
    assert summary['stocks'] == 2 and summary['breadth_etfs'] == 1

    with db.get_db() as conn:
        nvda = conn.execute("SELECT is_public, is_personal, enabled, source_type FROM watchlist WHERE symbol='NVDA'").fetchone()
        xlk = conn.execute("SELECT is_public, source_type, asset_group FROM watchlist WHERE symbol='XLK'").fetchone()
        assert nvda['is_public'] == 1 and nvda['is_personal'] == 1 and nvda['enabled'] == 1
        assert xlk['is_public'] == 1 and xlk['source_type'] == 'breadth_etf'
        # Seed a price row for SKHY then remove SKHY from watchlist.json -> soft-disabled, prices preserved!
        conn.execute(
            "INSERT INTO stock_prices(symbol,date,open,high,low,close,volume) VALUES ('SKHY','2026-10-20',10,11,9,10.5,1000)"
        )

    custom.write_text(json.dumps({
        'version': 2,
        'benchmarks': [{'symbol': 'SPY', 'yf_ticker': 'SPY', 'name': 'S&P 500'}],
        'breadth_etfs': [{'symbol': 'XLK', 'yf_ticker': 'XLK', 'name': 'Tech', 'sector_zh': '科技'}],
        'stocks': [{'symbol': 'NVDA', 'name': 'NVIDIA', 'sector': 'Tech', 'enabled': True}],
    }), encoding='utf-8')
    summary2 = sync_watchlist_config(custom)
    assert summary2['disabled'] == 1
    with db.get_db() as conn:
        assert conn.execute("SELECT enabled FROM watchlist WHERE symbol='SKHY'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM stock_prices WHERE symbol='SKHY'").fetchone()[0] == 1


# ------------------------------------------------------------------
# 2. Pluggable Strategy Engine & Unified Config Validation
# ------------------------------------------------------------------
def test_pluggable_strategy_config_presets_and_disable(database, tmp_path, monkeypatch):
    from lib.strategies import load_strategy_config, topological_plugins, plugin_metadata
    from tests.fixtures import seed_watchlist, update

    # Topological ordering guarantees stage2_us before contraction_us & checklist_us.
    order = [p.strategy_id for p in topological_plugins(['checklist_us', 'contraction_us', 'stage2_us', 'buy_us'])]
    assert order.index('stage2_us') < order.index('contraction_us')
    assert order.index('stage2_us') < order.index('checklist_us')

    # Presets shift thresholds and yield different parameter_id fingerprints.
    p_strict = tmp_path / 'strict.json'
    p_relaxed = tmp_path / 'relaxed.json'
    p_strict.write_text(json.dumps({'version': 1, 'strategies': {'stage2_us': {'enabled': True, 'preset': 'strict'}}}))
    p_relaxed.write_text(json.dumps({'version': 1, 'strategies': {'stage2_us': {'enabled': True, 'preset': 'relaxed'}}}))
    cfg_strict = load_strategy_config(p_strict)
    cfg_relaxed = load_strategy_config(p_relaxed)
    assert cfg_strict['stage2_us']['parameter_id'] != cfg_relaxed['stage2_us']['parameter_id']
    assert cfg_strict['stage2_us']['params']['min_above_52w_low_pct'] > cfg_relaxed['stage2_us']['params']['min_above_52w_low_pct']

    # Invalid configs fail clearly.
    for bad in (
        {'version': 2, 'strategies': {}},
        {'version': 1, 'strategies': {'no_such_strategy': {'enabled': True}}},
        {'version': 1, 'strategies': {'stage2_us': {'preset': 'ultra'}}},
        {'version': 1, 'strategies': {'stage2_us': {'params': {'unknown_key': 1}}}},
        {'version': 1, 'strategies': {'stage2_us': {'params': {'sma200_slope_sessions': 'bad'}}}},
    ):
        bad_path = tmp_path / 'bad.json'
        bad_path.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            load_strategy_config(bad_path)

    # Disabling a strategy cleanly skips it during calculate_run + publish.
    disabled_cfg = tmp_path / 'disabled.json'
    disabled_cfg.write_text(json.dumps({
        'version': 1,
        'strategies': {
            'stage2_us': {'enabled': True, 'preset': 'balanced'},
            'contraction_us': {'enabled': True, 'preset': 'balanced'},
            'bottom_fisher_us': {'enabled': False, 'preset': 'balanced'},
            'checklist_us': {'enabled': True, 'preset': 'balanced'},
            'buy_us': {'enabled': True, 'preset': 'balanced'},
        },
    }))
    monkeypatch.setenv('STRATEGIES_CONFIG', str(disabled_cfg))
    meta_ids = [m['id'] for m in plugin_metadata()]
    assert 'bottom_fisher_us' not in meta_ids and 'stage2_us' in meta_ids

    seed_watchlist(('AAA',))
    batch = update()
    with db.get_db() as conn:
        sids = {r[0] for r in conn.execute("SELECT strategy_id FROM daily_results WHERE run_id=? AND symbol='AAA'", (batch,))}
        assert 'bottom_fisher_us' not in sids
        assert {'stage2_us', 'contraction_us', 'checklist_us', 'buy_us', 'technical'}.issubset(sids)


# ------------------------------------------------------------------
# 3. Audited Strategy & Indicator Math Bug Fixes
# ------------------------------------------------------------------
def test_stage2_vol_signal_monotonic_power_and_overextension():
    from lib.strategies.base import StrategyContext
    from lib.strategies.stage2 import Stage2Plugin

    plugin = Stage2Plugin()
    df = _make_ohlcv(280, drift=0.0022, vol=1_000_000.0, seed=7)
    spy = _make_ohlcv(280, drift=0.0005, vol=5_000_000.0, seed=11)
    # Elevate recent 20-day mean volume > 1.3x 50-day mean volume on rising price -> MUST be '放量上涨' (NOT '缩量上涨'!)
    df.iloc[-20:, df.columns.get_loc('Volume')] = 1_800_000.0
    df.iloc[-1, df.columns.get_loc('Volume')] = 1_600_000.0
    df.iloc[-1, df.columns.get_loc('Close')] = df['Close'].iloc[-5] * 1.03
    df.iloc[-1, df.columns.get_loc('High')] = df['Close'].iloc[-1] * 1.005

    ctx = StrategyContext(
        symbol='TEST', name='Test', sector='Tech',
        target_date=str(df.index[-1].date()), frame=df, valid_session_count=len(df),
        benchmarks={'SPY': spy},
    )
    res = plugin.evaluate(ctx, plugin.default_params)
    assert res['status'] == 'ok'
    assert res['is_signal'] is True
    assert res['metrics']['vol_signal'] == '放量上涨'

    # Monotonic trend_power: stronger uptrend scores >= moderate uptrend (no cliff drop above 30% SMA200).
    df_mid = _make_ohlcv(280, drift=0.0018, vol=1_000_000.0, seed=7)
    df_high = _make_ohlcv(280, drift=0.0032, vol=1_000_000.0, seed=7)
    r_mid = plugin.evaluate(
        StrategyContext('M', 'M', 'Tech', str(df_mid.index[-1].date()), df_mid, len(df_mid), {'SPY': spy}),
        plugin.default_params,
    )
    r_high = plugin.evaluate(
        StrategyContext('H', 'H', 'Tech', str(df_high.index[-1].date()), df_high, len(df_high), {'SPY': spy}),
        plugin.default_params,
    )
    assert r_high['score'] >= r_mid['score']

    # Overextension guard flags parabolic extension above SMA50 and reduces score smoothly.
    df_parabolic = df.copy()
    df_parabolic.iloc[-1, df_parabolic.columns.get_loc('Close')] = df_parabolic['Close'].tail(50).mean() * 1.50
    df_parabolic.iloc[-1, df_parabolic.columns.get_loc('High')] = df_parabolic['Close'].iloc[-1] * 1.01
    r_over = plugin.evaluate(
        StrategyContext('O', 'O', 'Tech', str(df_parabolic.index[-1].date()), df_parabolic, len(df_parabolic), {'SPY': spy}),
        plugin.default_params,
    )
    assert r_over['metrics']['is_overextended'] is True


def test_vcp_hard_contraction_gate_and_continuous_stage2_days():
    from lib.strategies.base import StrategyContext
    from lib.strategies.contraction import ContractionPlugin

    plugin = ContractionPlugin()
    df = _make_ohlcv(280, drift=0.002, vol=1_000_000.0, seed=13)
    # Create high volatility and expanding volume on recent bars so C3 (BBW) & C4 (dry volume) BOTH fail,
    # while C1, C2, C5, C6 still pass -> hard gate require_any_of=['C3','C4'] MUST block is_signal!
    for i in range(-15, 0):
        swing = 1.04 if i % 2 == 0 else 0.96
        df.iloc[i, df.columns.get_loc('Close')] = df['Close'].iloc[-16] * swing
        df.iloc[i, df.columns.get_loc('High')] = df['Close'].iloc[i] * 1.02
        df.iloc[i, df.columns.get_loc('Low')] = df['Close'].iloc[i] * 0.98
        df.iloc[i, df.columns.get_loc('Volume')] = 2_000_000.0
    sma10_last = df['Close'].tail(10).mean()
    df.iloc[-1, df.columns.get_loc('Close')] = sma10_last
    df.iloc[-1, df.columns.get_loc('High')] = max(df['High'].iloc[-1], sma10_last)
    df.iloc[-1, df.columns.get_loc('Low')] = min(df['Low'].iloc[-1], sma10_last)

    ctx = StrategyContext(
        symbol='VCPTEST', name='VCP', sector='Tech',
        target_date=str(df.index[-1].date()), frame=df, valid_session_count=len(df),
        upstream={'stage2_us': {'status': 'ok', 'is_signal': True}},
        prior_state={'stage2_us': {'is_active': True, 'entry_date': '2026-10-16'}},
    )
    res = plugin.evaluate(ctx, plugin.default_params)
    assert res['status'] == 'ok'
    assert res['conditions']['C3'] is False and res['conditions']['C4'] is False
    assert res['is_signal'] is False  # Hard gate prevents false VCP without contraction or dry-up!
    assert res['metrics']['days_in_stage2'] <= 5


def test_bottom_fisher_upward_b2_l3_guard_and_deterministic_c2():
    from lib.strategies.base import StrategyContext
    from lib.strategies.bottom_fisher import BottomFisherPlugin

    plugin = BottomFisherPlugin()
    df = _make_ohlcv(280, drift=0.001, vol=1_000_000.0, seed=21)
    # Sharp selloff on massive volume on the last day -> B2 (volume confirmation) MUST be False!
    df.iloc[-1, df.columns.get_loc('Open')] = df['Close'].iloc[-2] * 0.99
    df.iloc[-1, df.columns.get_loc('Close')] = df['Close'].iloc[-2] * 0.93
    df.iloc[-1, df.columns.get_loc('Low')] = df['Close'].iloc[-1] * 0.99
    df.iloc[-1, df.columns.get_loc('Volume')] = 3_000_000.0

    ctx = StrategyContext(
        symbol='FALL', name='Fall', sector='Tech',
        target_date=str(df.index[-1].date()), frame=df, valid_session_count=len(df),
    )
    res = plugin.evaluate(ctx, plugin.default_params)
    assert res['status'] == 'ok'
    assert res['metrics']['bonuses']['B2'] is False  # Down-day volume spike is NOT bottom buying!

    # Deterministic rolling C2: same recent 260 bars yield identical C2 regardless of extra historical bars.
    df_long = _make_ohlcv(400, drift=0.0015, vol=1_000_000.0, seed=31)
    df_short = df_long.tail(260).copy()
    r_long = plugin.evaluate(StrategyContext('L', 'L', 'Tech', str(df_long.index[-1].date()), df_long, len(df_long)), plugin.default_params)
    r_short = plugin.evaluate(StrategyContext('S', 'S', 'Tech', str(df_short.index[-1].date()), df_short, len(df_short)), plugin.default_params)
    assert r_long['conditions']['C2'] == r_short['conditions']['C2']


def test_checklist_c6_sma200_c10_up_volume_and_elder_flat_blue():
    from lib.indicators import elder_impulse
    from lib.strategies.base import StrategyContext
    from lib.strategies.checklist import ChecklistPlugin

    # Elder impulse: flat series (ema_diff == 0, hist_diff == 0) MUST be 'blue', never 'red'!
    flat = pd.Series([100.0] * 60)
    colors, _, _ = elder_impulse(flat)
    assert colors.iloc[-1] == 'blue'

    # Checklist C6 requires price > SMA50 AND price > SMA200; C10 requires volume expansion on an UP day.
    plugin = ChecklistPlugin()
    df = _make_ohlcv(280, drift=-0.001, vol=1_000_000.0, seed=55)
    sma50 = df['Close'].tail(50).mean()
    sma200 = df['Close'].tail(200).mean()
    assert sma50 < sma200
    mid = (sma50 + sma200) / 2.0
    df.iloc[-2, df.columns.get_loc('Close')] = mid * 1.01
    df.iloc[-1, df.columns.get_loc('Open')] = mid * 1.005
    df.iloc[-1, df.columns.get_loc('Close')] = mid * 0.995  # Down day!
    df.iloc[-1, df.columns.get_loc('Volume')] = 3_000_000.0  # Huge down-day volume!
    ctx = StrategyContext(
        symbol='CHK', name='Chk', sector='Tech',
        target_date=str(df.index[-1].date()), frame=df, valid_session_count=len(df),
        upstream={'stage2_us': {'status': 'ok', 'is_signal': False}},
    )
    res = plugin.evaluate(ctx, plugin.default_params)
    assert res['status'] == 'ok'
    assert res['conditions']['C6'] is False  # Below SMA200!
    assert res['conditions']['C10'] is False  # Heavy volume was on a down day!


def test_technical_analysis_252d_52w_zero_vol_vwap_and_macd_cross():
    from lib.technical_analysis import compute_momentum, compute_support_resistance

    # 52-week high MUST strictly use last 252 bars (ignore spike 300 bars ago).
    df = _make_ohlcv(340, start_price=100.0, drift=0.0005, vol=500_000.0, seed=9)
    df.iloc[10, df.columns.get_loc('High')] = 9999.0
    sr = compute_support_resistance(df)
    assert sr['52week']['high'] < 500.0

    # Zero-volume ticker (e.g. VIX) -> vwap20 is None without crashing or producing NaN/Inf.
    vix_df = df.copy()
    vix_df['Volume'] = 0.0
    sr_vix = compute_support_resistance(vix_df)
    assert sr_vix['vwap20'] is None

    # Flat price series -> Stoch K/D None handled cleanly without TypeError!
    flat_df = df.copy()
    for col in ('Open', 'High', 'Low', 'Close'):
        flat_df[col] = 50.0
    mom = compute_momentum(flat_df)
    assert mom['stoch']['K'] is None and mom['stoch']['label'] == '—'
    assert 'position' in mom['macd'] and 'cross' in mom['macd']


def test_market_pulse_permanent_5pct_expiration_and_stalling_lower_half():
    from scripts.market_pulse import analyze_distribution_days

    df = _make_ohlcv(60, start_price=100.0, drift=0.0, vol=1_000_000.0, seed=3)
    for col in ('Open', 'High', 'Low', 'Close'):
        df[col] = 100.0
    df['High'] = 101.0
    df['Low'] = 99.0
    df['Volume'] = 1_000_000.0

    # Day -10: Distribution day (-1% close on higher volume)
    df.iloc[-10, df.columns.get_loc('Close')] = 99.0
    df.iloc[-10, df.columns.get_loc('Volume')] = 1_500_000.0
    # Day -5: +6% rally above day -10 close (99 * 1.06 = 104.94) -> PERMANENTLY expires day -10!
    df.iloc[-5, df.columns.get_loc('Close')] = 105.0
    df.iloc[-5, df.columns.get_loc('High')] = 106.0
    # Day -1: pulls back to 100.0 -> expired distribution day MUST NOT resurrect!
    df.iloc[-1, df.columns.get_loc('Close')] = 100.0
    df.iloc[-1, df.columns.get_loc('Volume')] = 900_000.0

    res = analyze_distribution_days('SPY', df)
    assert res['count'] == 0

    # Stalling day test: slight gain (+0.1%), high volume, closing near HIGH (upper half -> NOT stalling)
    df2 = df.copy()
    df2['Close'] = 100.0
    df2['High'] = 102.0
    df2['Low'] = 98.0
    df2['Volume'] = 1_000_000.0
    df2.iloc[-1, df2.columns.get_loc('Close')] = 100.3  # +0.3% gain, close_position = 0.575 (upper half)
    df2.iloc[-1, df2.columns.get_loc('Volume')] = 1_500_000.0
    res_upper = analyze_distribution_days('SPY', df2)
    assert res_upper['stalling_count'] == 0

    # Same slight gain (+0.1%), high volume, closing in LOWER half (close_position <= 0.50 -> IS stalling!)
    df3 = df2.copy()
    df3.iloc[-2, df3.columns.get_loc('Close')] = 99.0
    df3.iloc[-1, df3.columns.get_loc('High')] = 102.0
    df3.iloc[-1, df3.columns.get_loc('Low')] = 98.0
    df3.iloc[-1, df3.columns.get_loc('Close')] = 99.1  # +0.1% gain, close_position = 0.275 <= 0.50!
    df3.iloc[-1, df3.columns.get_loc('Volume')] = 1_500_000.0
    res_lower = analyze_distribution_days('SPY', df3)
    assert res_lower['stalling_count'] >= 1


# ------------------------------------------------------------------
# 4. Plan A Sector ETF Breadth
# ------------------------------------------------------------------
def test_plan_a_sector_etf_breadth_and_coverage(database):
    from lib.breadth_etf import aggregate_sector_etfs, is_breadth_sufficient
    from lib.config import get_breadth_etfs
    from tests.fixtures import bars, seed_watchlist, update

    etf_defs = get_breadth_etfs()
    assert len(etf_defs) == 12
    seed_watchlist(('AAA',))
    with db.get_db() as conn:
        for item in etf_defs:
            conn.execute(
                """INSERT INTO watchlist(symbol,name,sector,yf_ticker,is_personal,is_followed,is_held,is_public,enabled,source_type,asset_group)
                   VALUES (?,?,?,?,0,0,0,1,1,'breadth_etf','Market ETFs')
                   ON CONFLICT(symbol) DO UPDATE SET source_type='breadth_etf',is_public=1,enabled=1""",
                (item['symbol'], item['name'], item.get('sector', ''), item['yf_ticker']),
            )

    batch = update()
    with db.get_db() as conn:
        from lib.prices import dataframe, read_prices
        spy_df = dataframe([r for r in read_prices(conn, 'SPY', '2026-10-20') if r['quality'] == 'valid'])
        b = aggregate_sector_etfs(conn, batch, '2026-10-20', spy_frame=spy_df, etf_defs=etf_defs)
        assert b['version'] == 3
        assert b['scope'] == 'sector_etf_v1'
        assert is_breadth_sufficient(b) is True
        assert b['total'] == 12 and b['analyzed'] == 12 and b['coverage'] == 100.0
        assert len(b['leaders']) == 3 and len(b['laggards']) == 3
        assert b['rsp_vs_spy_20d'] is not None
        assert 0 <= b['breadth_score'] <= 100

        # Fail 6 ETFs (only 50% coverage < 75%) -> breadth insufficient!
        for item in etf_defs[:6]:
            conn.execute("UPDATE run_assets SET status='failed' WHERE run_id=? AND symbol=?", (batch, item['symbol']))
        b_sparse = aggregate_sector_etfs(conn, batch, '2026-10-20', spy_frame=spy_df, etf_defs=etf_defs)
        assert is_breadth_sufficient(b_sparse) is False


# ------------------------------------------------------------------
# 5. Short-History IPO (SKHY), Offline Audit, Backfill & Resume
# ------------------------------------------------------------------
def test_short_history_ipo_audit_backfill_and_checkpoint_resume(database):
    from lib import jobs, prices
    from lib.pipeline import request_update
    from tests.fixtures import bars, seed_watchlist, update

    seed_watchlist(('AAA', 'SKHY', 'EMPTY'))

    def provider(symbol, start, target):
        if symbol == 'SKHY':
            return bars('SKHY', '2026-09-10', target)  # ~28 valid trading sessions (new IPO!)
        if symbol == 'EMPTY':
            raise RuntimeError('not_found')
        return bars(symbol, start, target)

    batch = update(provider)
    with db.get_db() as conn:
        skhy_asset = conn.execute("SELECT status, actual_date FROM run_assets WHERE run_id=? AND symbol='SKHY'", (batch,)).fetchone()
        skhy_wl = conn.execute("SELECT ipo_date_verified, health_status FROM watchlist WHERE symbol='SKHY'").fetchone()
        skhy_s2 = conn.execute("SELECT status FROM daily_results WHERE run_id=? AND symbol='SKHY' AND strategy_id='stage2_us'", (batch,)).fetchone()
        assert skhy_asset['status'] == 'ok' and skhy_asset['actual_date'] == '2026-10-20'
        assert skhy_wl['ipo_date_verified'] is not None and skhy_wl['health_status'] == 'ok'
        assert skhy_s2['status'] == 'insufficient_data'

    # Offline audit (0 network calls!) accurately categorizes ipo_short, no_data, and mid_gap.
    with db.get_db() as conn:
        conn.execute("DELETE FROM price_revisions WHERE symbol='AAA' AND date='2026-10-12'")
        conn.execute("DELETE FROM stock_prices WHERE symbol='AAA' AND date='2026-10-12'")

    report = prices.audit_prices(target='2026-10-20')
    by_sym = {i['symbol']: i for i in report['assets']}
    assert by_sym['SKHY']['status'] == 'ipo_short'
    assert by_sym['EMPTY']['status'] == 'no_data'
    assert by_sym['AAA']['status'] == 'mid_gap' and '2026-10-12' in by_sym['AAA']['missing_dates']

    # Budgeted backfill repairs AAA and records known gap if provider genuinely lacks a date!
    def gap_provider(symbol, start, target):
        df = bars(symbol, start, target)
        return df[df.index != pd.Timestamp('2026-10-12')]

    bf = prices.backfill_prices(target='2026-10-20', budget=5, provider=gap_provider)
    assert bf['processed'] >= 1
    assert any(g['symbol'] == 'AAA' and g['date'] == '2026-10-12' for g in bf['gaps_marked'])

    # Re-auditing AAA now reports ok (the verified halt day is exempted in known_market_gaps)!
    report_after = prices.audit_prices(target='2026-10-20')
    aaa_after = next(i for i in report_after['assets'] if i['symbol'] == 'AAA')
    assert aaa_after['status'] == 'ok'

    # Checkpoint resume skips assets already marked 'ok' in the same run.
    run_id = request_update('manual', now=datetime(2026, 10, 21, 10, 0, tzinfo=ZoneInfo('America/New_York')))
    job = jobs.claim()
    with db.get_db() as conn:
        conn.execute("UPDATE run_assets SET status='ok' WHERE run_id=? AND symbol='AAA'", (run_id,))
        all_assets = [dict(r) for r in conn.execute('SELECT * FROM run_assets WHERE run_id=?', (run_id,))]
    fetched_syms = []

    def tracking_provider(sym, start, target):
        fetched_syms.append(sym)
        return bars(sym, start, target)

    prices.collect_assets_for_run(job, all_assets, provider=tracking_provider)
    assert 'AAA' not in fetched_syms
    assert 'SKHY' in fetched_syms


# ------------------------------------------------------------------
# 6. Schedule, Auto-Digest, Non-Blocking Delay Notice & New Format
# ------------------------------------------------------------------
def test_friday_post_close_schedule(database):
    from lib import jobs, schedule

    # Friday 2026-10-23 18:35 ET (post-close) MUST enqueue update for 2026-10-23!
    fri_evening = datetime(2026, 10, 23, 18, 35, tzinfo=ZoneInfo('America/New_York'))
    events = schedule.tick(now=fri_evening)
    update_events = [e for e in events if e[0] == 'update']
    assert len(update_events) == 1
    assert jobs.get_run(update_events[0][1])['target_date'] == '2026-10-23'

    # Saturday 2026-10-24 18:35 ET MUST remain idle!
    sat_evening = datetime(2026, 10, 24, 18, 35, tzinfo=ZoneInfo('America/New_York'))
    assert schedule.tick(now=sat_evening) == []


def test_delay_notice_and_redesigned_auto_digest(database, tmp_path, monkeypatch):
    from lib import digest
    from tests.fixtures import seed_watchlist, update

    # Prepare unified v2 watchlist config for digest testing
    seed_watchlist(('AAA', 'BBB', 'SKHY'))
    wl_path = tmp_path / 'watchlist.json'
    wl_path.write_text(json.dumps({
        'version': 2,
        'benchmarks': [
            {'symbol': 'SPY', 'yf_ticker': 'SPY', 'name': 'S&P 500'},
            {'symbol': 'QQQ', 'yf_ticker': 'QQQ', 'name': 'Nasdaq 100'},
        ],
        'breadth_etfs': [
            {'symbol': 'XLK', 'yf_ticker': 'XLK', 'name': 'Tech', 'sector_zh': '科技'},
            {'symbol': 'RSP', 'yf_ticker': 'RSP', 'name': 'Equal Weight', 'sector_zh': '等权'},
        ],
        'stocks': [
            {'symbol': 'AAA', 'name': 'AAA Corp', 'sector': 'Tech', 'enabled': True},
            {'symbol': 'BBB', 'name': 'BBB Corp', 'sector': 'Tech', 'enabled': True},
            {'symbol': 'SKHY', 'name': 'SK hynix', 'sector': 'Semis', 'enabled': True},
            {'symbol': 'NEWIPO', 'name': 'Pending', 'sector': 'Tech', 'enabled': True},
        ],
        'notification': {
            'profile': 'owner',
            'channel': 'trading',
            'mode': 'compact',
            'strategies': ['stage2_us', 'contraction_us', 'bottom_fisher_us', 'checklist_us', 'buy_us'],
            'include_all_watchlist_table': True,
        },
    }), encoding='utf-8')
    monkeypatch.setenv('WATCHLIST_CONFIG', str(wl_path))

    # Delay notice uses separate 'delay:' dedupe key and does NOT block formal digest later!
    hub = FakeHub()
    delay_res = digest.send_delay_notice('2026-10-20', wl_path, client=hub)
    assert delay_res['readiness'] == 'delay_notice' and '延迟' in hub.calls[0][1]['body']

    # Now publish the batch and send formal auto digest -> MUST send cleanly!
    update()
    formal_res = digest.send_auto_digest('2026-10-20', wl_path, client=hub)
    assert formal_res is not None
    assert formal_res['status'] == 'sent' and formal_res['readiness'] == 'ready'
    digest_parts = [call[1]['body'] for call in hub.calls[1:]]
    assert len(digest_parts) == 2
    assert '美股收盘｜' in digest_parts[0]
    assert '策略精编与关注池全览' in digest_parts[1]
    full_body = ''.join(digest_parts)
    assert 'AAA' in full_body and 'BBB' in full_body and 'NEWIPO' in full_body
    assert all(len(part) <= 3000 for part in digest_parts)

    # Repeating formal auto digest is idempotent (returns None, no duplicate send).
    count_before = len(hub.calls)
    again = digest.send_auto_digest('2026-10-20', wl_path, client=hub)
    assert again is None and len(hub.calls) == count_before


# ------------------------------------------------------------------
# 7. Web v2 Endpoints, Bidirectional Sort & Rich Ticker Detail UI
# ------------------------------------------------------------------
def test_web_v2_endpoints_sort_and_nested_technical_ui(client):
    from lib.config import get_breadth_etfs
    from tests.fixtures import bars, seed_watchlist, update

    # Seed Plan A sector ETFs + RSP + stocks so Plan A breadth publishes with version=3!
    etf_defs = get_breadth_etfs()
    seed_watchlist(('AAA', 'BBB', 'SKHY'))
    with db.get_db() as conn:
        for item in etf_defs:
            conn.execute(
                """INSERT INTO watchlist(symbol,name,sector,yf_ticker,is_personal,is_followed,is_held,is_public,enabled,source_type,asset_group)
                   VALUES (?,?,?,?,0,0,0,1,1,'breadth_etf','Market ETFs')
                   ON CONFLICT(symbol) DO UPDATE SET source_type='breadth_etf',is_public=1,enabled=1""",
                (item['symbol'], item['name'], item.get('sector', ''), item['yf_ticker']),
            )

    def provider(symbol, start, target):
        if symbol == 'SKHY':
            return bars('SKHY', '2026-09-10', target)
        df = bars(symbol, start, target)
        if symbol == 'BBB':
            df = df.copy()
            for col in ('Open', 'High', 'Low', 'Close'):
                df[col] = df[col] * 2.0
        return df

    batch = update(provider)

    # /api/strategies exposes all active pluggable strategies + conditions + parameters.
    strat_resp = client.get('/api/strategies')
    assert strat_resp.status_code == 200
    strats = strat_resp.json()['strategies']
    assert len(strats) == 5
    assert strats[0]['id'] == 'stage2_us' and 'parameters' in strats[0] and len(strats[0]['conditions']) == 8

    # /api/watchlist/defaults returns valid covered symbols.
    wl_resp = client.get('/api/watchlist/defaults')
    assert wl_resp.status_code == 200
    assert wl_resp.json()['version'] == 1 and len(wl_resp.json()['symbols']) >= 2

    # Bidirectional sorting: price asc vs price desc reverses stock order.
    asc_items = client.get('/api/assets', params={'batch': batch, 'symbols': 'AAA,BBB', 'sort': 'price', 'order': 'asc'}).json()['items']
    desc_items = client.get('/api/assets', params={'batch': batch, 'symbols': 'AAA,BBB', 'sort': 'price', 'order': 'desc'}).json()['items']
    assert [a['symbol'] for a in asc_items] == ['AAA', 'BBB']
    assert [a['symbol'] for a in desc_items] == ['BBB', 'AAA']

    # Homepage renders Market Pulse composite score & Plan A sector breadth in BOTH zh and en!
    home_zh = client.get('/?lang=zh').text
    assert '综合评分' in home_zh
    assert '行业广度（11行业ETF + 等权）' in home_zh
    assert 'RSP vs SPY (20D)' in home_zh
    assert 'favorites-sync' in home_zh
    assert 'strategies-meta' in home_zh
    home_en = client.get('/?lang=en').text
    assert 'Pulse score' in home_en
    assert 'Sector Breadth (11 ETFs + RSP)' in home_en

    # Ticker detail renders nested technical indicators, condition diagnostics, saved params, and chart overlays!
    detail_zh = client.get('/ticker/AAA', params={'batch': batch, 'lang': 'zh'}).text
    assert 'RSI(14)' in detail_zh
    assert 'MACD / Signal' in detail_zh
    assert '布林带（上 / 中 / 下轨）' in detail_zh
    assert 'SMA50' in detail_zh and 'SMA150' in detail_zh and 'SMA200' in detail_zh
    assert '诊断值' in detail_zh
    assert '本批次策略参数' in detail_zh and '本批次 BUY 参数' in detail_zh

    # Short-history stock (SKHY) displays New listing / short history badge on detail page!
    skhy_zh = client.get('/ticker/SKHY', params={'batch': batch, 'lang': 'zh'}).text
    assert '新上市 / 短历史' in skhy_zh
