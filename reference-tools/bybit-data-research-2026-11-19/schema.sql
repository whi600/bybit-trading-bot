-- Research schema for local Bybit linear BTCUSDT/ETHUSDT data.
-- UTC epoch times in milliseconds; don't mix trade, candle, exchange and local time.
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS candles_1m (
    venue TEXT NOT NULL DEFAULT 'bybit',
    market TEXT NOT NULL DEFAULT 'linear',
    symbol TEXT NOT NULL CHECK (symbol IN ('BTCUSDT', 'ETHUSDT')),
    open_time_ms INTEGER NOT NULL,
    open_price REAL NOT NULL,
    high_price REAL NOT NULL,
    low_price REAL NOT NULL,
    close_price REAL NOT NULL,
    volume_base REAL NOT NULL,
    turnover_quote REAL NOT NULL,
    ingested_at_ms INTEGER NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (venue, market, symbol, open_time_ms),
    CHECK (high_price >= open_price AND high_price >= close_price),
    CHECK (low_price <= open_price AND low_price <= close_price),
    CHECK (high_price >= low_price),
    CHECK (volume_base >= 0)
);
CREATE INDEX IF NOT EXISTS ix_candles_symbol_time ON candles_1m(symbol, open_time_ms);

CREATE TABLE IF NOT EXISTS data_manifest (
    dataset_id TEXT PRIMARY KEY,
    source_url TEXT NOT NULL,
    symbol TEXT,
    from_ms INTEGER,
    to_ms INTEGER,
    rows INTEGER,
    sha256 TEXT,
    collected_at_ms INTEGER NOT NULL,
    integrity_status TEXT NOT NULL,
    notes TEXT
);

-- Live stream event metadata: do not confuse event_time with observed_time.
CREATE TABLE IF NOT EXISTS market_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    event_type TEXT NOT NULL,
    event_time_ms INTEGER,
    received_time_ms INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    source TEXT NOT NULL,
    UNIQUE (symbol, event_type, event_time_ms, payload_json)
);
CREATE INDEX IF NOT EXISTS ix_market_events_time ON market_events(symbol, event_time_ms);

CREATE TABLE IF NOT EXISTS derivatives_5m (
    symbol TEXT NOT NULL,
    reference_time_ms INTEGER NOT NULL,
    available_time_ms INTEGER NOT NULL,
    open_interest_base REAL,
    long_account_ratio REAL,
    short_account_ratio REAL,
    mark_price REAL,
    index_price REAL,
    funding_rate REAL,
    source TEXT NOT NULL,
    PRIMARY KEY (symbol, reference_time_ms, source)
);

CREATE TABLE IF NOT EXISTS orderbook_features (
    symbol TEXT NOT NULL,
    bucket_time_ms INTEGER NOT NULL,
    available_time_ms INTEGER NOT NULL,
    best_bid REAL,
    best_ask REAL,
    spread_bps REAL,
    bid_depth_10 REAL,
    ask_depth_10 REAL,
    imbalance_10 REAL,
    microprice REAL,
    order_flow_imbalance REAL,
    source TEXT NOT NULL,
    PRIMARY KEY (symbol, bucket_time_ms)
);

CREATE TABLE IF NOT EXISTS signal_log (
    signal_id TEXT PRIMARY KEY,
    created_at_ms INTEGER NOT NULL,
    expires_at_ms INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('LONG','SHORT','WAIT')),
    confidence REAL,
    model_version TEXT NOT NULL,
    data_cutoff_ms INTEGER NOT NULL,
    entry_rule_json TEXT,
    stop_loss REAL,
    take_profit REAL,
    leverage INTEGER NOT NULL DEFAULT 5 CHECK(leverage=5),
    duration_seconds INTEGER NOT NULL DEFAULT 300 CHECK(duration_seconds=300),
    risk_gate_passed INTEGER NOT NULL CHECK(risk_gate_passed IN (0,1)),
    explanation TEXT,
    user_action TEXT,
    actual_fill_at_ms INTEGER,
    actual_entry_price REAL,
    actual_exit_at_ms INTEGER,
    actual_exit_price REAL,
    realized_net_pnl REAL
);

CREATE TABLE IF NOT EXISTS knowledge_sources (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    source_type TEXT NOT NULL,
    valid_from TEXT,
    verified_on TEXT,
    trust_level TEXT NOT NULL,
    notes TEXT
);

-- Similar historic situations for RAG; future outcome is NOT available as input at signal time.
-- The feature_vector may be stored externally in a vector index (FAISS/SQLite extension).
CREATE TABLE IF NOT EXISTS historical_scenarios (
    scenario_id TEXT PRIMARY KEY,
    symbol TEXT NOT NULL,
    decision_time_ms INTEGER NOT NULL,
    outcome_known_after_ms INTEGER NOT NULL,
    feature_version TEXT NOT NULL,
    features_json TEXT NOT NULL,
    outcome_json TEXT NOT NULL,
    market_regime TEXT,
    quality_status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_scenarios_time ON historical_scenarios(symbol, decision_time_ms);
