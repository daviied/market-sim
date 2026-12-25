import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
_local = threading.local()

APP_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS api_keys(id INTEGER PRIMARY KEY, name TEXT, hash TEXT UNIQUE, created INTEGER, last_used INTEGER);
CREATE TABLE IF NOT EXISTS accounts(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, mode TEXT, step TEXT, cash REAL,
  start_cash REAL, start_ts INTEGER, clock INTEGER, commission REAL, slippage_bps REAL, created INTEGER);
CREATE TABLE IF NOT EXISTS positions(account_id INTEGER, symbol TEXT, qty REAL, avg_cost REAL, opened_ts INTEGER,
  PRIMARY KEY(account_id, symbol));
CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER, symbol TEXT, side TEXT, type TEXT,
  qty REAL, notional REAL, limit_price REAL, stop_price REAL, tif TEXT, status TEXT, created_ts INTEGER, expire_ts INTEGER,
  filled_ts INTEGER, fill_price REAL, commission REAL, realized REAL, source TEXT, reason TEXT, oco TEXT,
  stop_loss_pct REAL, take_profit_pct REAL);
CREATE INDEX IF NOT EXISTS orders_acct ON orders(account_id, status);
CREATE TABLE IF NOT EXISTS equity(account_id INTEGER, ts INTEGER, equity REAL, cash REAL, PRIMARY KEY(account_id, ts)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dividends(account_id INTEGER, symbol TEXT, ts INTEGER, amount REAL, PRIMARY KEY(account_id, symbol, ts));
CREATE TABLE IF NOT EXISTS bots(id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER, name TEXT, kind TEXT, interval TEXT,
  config TEXT, state TEXT, enabled INTEGER, last_slot INTEGER, error TEXT, created INTEGER);
CREATE TABLE IF NOT EXISTS bot_log(id INTEGER PRIMARY KEY AUTOINCREMENT, bot_id INTEGER, account_id INTEGER, ts INTEGER, msg TEXT);
CREATE INDEX IF NOT EXISTS bot_log_i ON bot_log(account_id, id);
CREATE TABLE IF NOT EXISTS watchlist(symbol TEXT PRIMARY KEY);
"""
MARKET_SCHEMA = """
CREATE TABLE IF NOT EXISTS symbols(symbol TEXT PRIMARY KEY, name TEXT, exchange TEXT, etf INTEGER);
CREATE TABLE IF NOT EXISTS series(symbol TEXT, interval TEXT, chunk TEXT, fetched_at INTEGER, meta TEXT, data BLOB,
  PRIMARY KEY(symbol, interval, chunk));
CREATE TABLE IF NOT EXISTS missing(symbol TEXT, interval TEXT, chunk TEXT, ts INTEGER, PRIMARY KEY(symbol, interval, chunk));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def _open(name, schema):
    key = f"{DATA_DIR}/{name}"
    conns = _local.__dict__.setdefault("conns", {})
    if key not in conns:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(key, timeout=60, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.executescript(schema)
        conns[key] = c
    return conns[key]


def app():
    return _open("app.db", APP_SCHEMA)


def market():
    return _open("market.db", MARKET_SCHEMA)


@contextmanager
def tx():
    c = app()
    if c.in_transaction:
        yield c
        return
    c.execute("BEGIN IMMEDIATE")
    try:
        yield c
        c.execute("COMMIT")
    except BaseException:
        c.execute("ROLLBACK")
        raise


def rows(sql, *a):
    return [dict(r) for r in app().execute(sql, a)]


def row(sql, *a):
    r = app().execute(sql, a).fetchone()
    return dict(r) if r else None


def get_setting(key, default=None):
    r = row("SELECT value FROM settings WHERE key=?", key)
    return json.loads(r["value"]) if r else default


def set_setting(key, value):
    app().execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (key, json.dumps(value)))
