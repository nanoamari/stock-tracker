ALTER TABLE watchlist ADD COLUMN asset_group TEXT NOT NULL DEFAULT '';
ALTER TABLE watchlist ADD COLUMN notify INTEGER NOT NULL DEFAULT 1 CHECK(notify IN (0,1));
ALTER TABLE watchlist ADD COLUMN ipo_date_verified TEXT;
ALTER TABLE watchlist ADD COLUMN health_status TEXT NOT NULL DEFAULT 'ok';
ALTER TABLE watchlist ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS known_market_gaps (
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    reason TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    PRIMARY KEY (symbol, date)
);
