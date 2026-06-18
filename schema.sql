CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT,
    name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    category TEXT,
    price REAL NOT NULL,
    currency TEXT DEFAULT 'RUB',
    attributes TEXT,  -- JSON
    only_on_source INTEGER DEFAULT 0,
    collected_at TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS price_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id INTEGER REFERENCES products(id),
    price REAL NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS matched_products (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fanpay_id INTEGER REFERENCES products(id),
    playrock_id INTEGER REFERENCES products(id),
    similarity_score REAL NOT NULL,
    price_diff_abs REAL,
    price_diff_pct REAL,
    cheaper_on TEXT,
    matched_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS parse_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    records_cnt INTEGER DEFAULT 0,
    error_msg TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
