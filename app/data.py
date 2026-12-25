"""Market data: providers (Yahoo, Alpaca, demo) and the local cache.

Prices are split-adjusted, dividends are separate cash events. Every series knows when each bar became
visible (`end`), so callers can cut it at an account's clock.
"""
import json
import logging
import math
import os
import threading
import time
import zlib
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone

import httpx
import numpy as np

from . import calendar as cal
from . import db
from .universe import SETS

log = logging.getLogger("data")
SETTLE = 900         # a bar counts as final this long after it ends (daily)
CALENDAR = "^GSPC"
DEMO = os.environ.get("MARKETSIM_PROVIDER") == "demo"


class DataError(Exception):
    pass


class NotFound(DataError):
    pass


def now():
    return int(time.time())


class Series:
    __slots__ = ("ts", "end", "o", "h", "l", "c", "v", "adj", "divs", "splits", "fetched_at", "name")

    def __init__(self, ts, o, h, l, c, v, adj=None, divs=(), splits=(), fetched_at=0, name="", interval="1d"):
        self.ts = np.asarray(ts, np.int64)
        self.o, self.h, self.l, self.c, self.v = (np.asarray(x, float) for x in (o, h, l, c, v))
        self.adj = self.c if adj is None else np.asarray(adj, float)
        self.divs = [(int(a), float(b)) for a, b in divs]
        self.splits = [(int(a), float(b)) for a, b in splits]
        self.fetched_at, self.name = fetched_at, name
        if interval == "1d":
            self.end = np.array([cal.session(cal.et_date(int(t)))[1] for t in self.ts], np.int64)
        else:
            closes = {}
            end = []
            for t in self.ts:
                k = int(t) // 86400  # regular US hours never cross midnight UTC
                if k not in closes:
                    closes[k] = cal.session(cal.et_date(int(t)))[1]
                end.append(min(int(t) + cal.INTERVALS[interval], closes[k]))
            self.end = np.array(end, np.int64)

    def __len__(self):
        return len(self.ts)

    def upto(self, t):
        """Number of bars visible at time t."""
        return int(np.searchsorted(self.end, t, "right"))

    def take(self, mask):
        s = object.__new__(Series)
        for k in ("ts", "end", "o", "h", "l", "c", "v", "adj"):
            setattr(s, k, getattr(self, k)[mask])
        s.divs, s.splits, s.fetched_at, s.name = self.divs, self.splits, self.fetched_at, self.name
        return s

    def pack(self):
        f = [np.round(x, 4).astype("<f4").tobytes() for x in (self.o, self.h, self.l, self.c, self.v, self.adj)]
        return zlib.compress(b"".join([self.ts.astype("<i8").tobytes(), *f]), 6)

    @staticmethod
    def unpack(blob, meta, fetched_at, interval):
        raw = zlib.decompress(blob)
        n = len(raw) // 32
        ts = np.frombuffer(raw, "<i8", n)
        f = [np.round(np.frombuffer(raw, "<f4", n, 8 * n + 4 * n * i).astype(float), 4) for i in range(6)]
        return Series(ts, *f, divs=meta.get("divs", []), splits=meta.get("splits", []),
                      name=meta.get("name", ""), fetched_at=fetched_at, interval=interval)


def clean(ts, o, h, l, c, v, adj):
    a = [np.array([math.nan if x is None else x for x in col], float) for col in (o, h, l, c, v, adj)]
    ts = np.asarray(ts, np.int64)
    ok = ~np.isnan(a[3]) & (a[3] > 0)
    ts, a = ts[ok], [x[ok] for x in a]
    o, h, l, c, v, adj = a
    # Old Yahoo rows have open = 0 or missing. The close is the only price known for that day.
    o = np.where(np.isnan(o) | (o <= 0), c, o)
    h = np.fmax(np.fmax(h, o), c)
    l = np.fmin(np.fmin(np.where(l <= 0, c, l), o), c)
    ts, i = np.unique(ts, return_index=True)
    return ts, o[i], h[i], l[i], c[i], np.nan_to_num(v[i]), np.where(np.isnan(adj[i]), c[i], adj[i])


# ---------------------------------------------------------------- providers
class Yahoo:
    BASE = "https://query1.finance.yahoo.com"
    LIMIT_DAYS = {"1h": 729, "15m": 59, "5m": 59, "1m": 29}
    WINDOW = {"1h": 100, "15m": 50, "5m": 50, "1m": 7}

    def __init__(self):
        self.http = httpx.Client(timeout=25, headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=True)
        self.lock, self.next, self.blocked = threading.Lock(), 0.0, 0.0

    def get(self, path, **params):
        if time.time() < self.blocked:
            raise DataError("Yahoo rate limit. Try again in a minute.")
        with self.lock:
            wait = self.next - time.time()
            self.next = max(time.time(), self.next) + 0.12
        if wait > 0:
            time.sleep(wait)
        try:
            r = self.http.get(self.BASE + path, params=params)
        except httpx.HTTPError as e:
            raise DataError(f"Yahoo is not reachable ({type(e).__name__})") from None
        if r.status_code == 429:
            self.blocked = time.time() + 60
            raise DataError("Yahoo rate limit. Try again in a minute.")
        if r.status_code == 404:
            raise NotFound("No data for this symbol")
        try:
            return r.json()
        except ValueError:
            raise DataError(f"Yahoo returned HTTP {r.status_code}") from None

    def chart(self, symbol, interval, a, b):
        j = self.get(f"/v8/finance/chart/{symbol}", period1=a, period2=b, interval=interval, events="div,split")
        ch = j.get("chart") or {}
        if ch.get("error") or not ch.get("result"):
            msg = (ch.get("error") or {}).get("description") or "No data for this symbol"
            raise NotFound(msg)
        r = ch["result"][0]
        ts, q = r.get("timestamp") or [], (r.get("indicators", {}).get("quote") or [{}])[0]
        if not ts or not q.get("close"):
            return r["meta"], None, [], []
        adj = (r["indicators"].get("adjclose") or [{}])[0].get("adjclose") or q["close"]
        ev = r.get("events") or {}
        divs = sorted((e["date"], e["amount"]) for e in (ev.get("dividends") or {}).values() if e.get("amount"))
        splits = sorted((e["date"], e["numerator"] / e["denominator"]) for e in (ev.get("splits") or {}).values()
                        if e.get("denominator") and e.get("numerator"))
        return r["meta"], clean(ts, q["open"], q["high"], q["low"], q["close"], q["volume"], adj), divs, splits

    def daily(self, symbol):
        meta, bars, divs, splits = self.chart(symbol, "1d", -2208988800, now() + 86400)
        if meta.get("currency") not in ("USD", None):
            raise NotFound("Only stocks priced in US dollars are supported")
        if bars is None:
            raise NotFound("No price history for this symbol")
        return Series(*bars, divs, splits, now(), meta.get("longName") or meta.get("shortName") or symbol)

    def intraday(self, symbol, interval, a, b):
        a = max(a, now() - self.LIMIT_DAYS[interval] * 86400)
        out = []
        while a < b:
            e = min(b, a + self.WINDOW[interval] * 86400)
            bars = self.chart(symbol, interval, a, e)[1]
            if bars is not None:
                out.append(bars)
            a = e
        return [np.concatenate(x) for x in zip(*out)] if out else None

    def quotes(self, symbols):
        out = {}
        for i in range(0, len(symbols), 20):
            j = self.get("/v7/finance/spark", symbols=",".join(symbols[i:i + 20]), range="1d", interval="5m")
            for r in (j.get("spark") or {}).get("result") or []:
                m = ((r.get("response") or [{}])[0]).get("meta") or {}
                if m.get("regularMarketPrice"):
                    out[r["symbol"]] = {"price": float(m["regularMarketPrice"]), "ts": int(m["regularMarketTime"]),
                                        "prev": m.get("previousClose") or m.get("chartPreviousClose")}
        return out

    def search(self, q):
        j = self.get("/v1/finance/search", q=q, quotesCount=12, newsCount=0)
        return [{"symbol": x["symbol"], "name": x.get("longname") or x.get("shortname") or "",
                 "exchange": x.get("exchDisp", "")} for x in j.get("quotes", [])
                if x.get("quoteType") in ("EQUITY", "ETF") and "." not in x["symbol"]]

    def movers(self, kind):
        j = self.get("/v1/finance/screener/predefined/saved", scrIds=kind, count=50)
        q = ((j.get("finance") or {}).get("result") or [{}])[0].get("quotes") or []
        return [{"symbol": x["symbol"], "name": x.get("longName") or x.get("shortName") or "",
                 "price": x.get("regularMarketPrice"), "change_1d": (x.get("regularMarketChangePercent") or 0) / 100,
                 "dollar_volume": (x.get("regularMarketPrice") or 0) * (x.get("regularMarketVolume") or 0)} for x in q]


class Alpaca:
    BASE = "https://data.alpaca.markets/v2/stocks"
    START = 1451865600  # 2016-01-04
    TF = {"1d": "1Day", "1h": "30Min", "15m": "15Min", "5m": "5Min", "1m": "1Min"}

    def __init__(self, key, secret):
        self.http = httpx.Client(timeout=25, headers={"APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret})

    def get(self, path, **params):
        for attempt in range(3):
            try:
                r = self.http.get(self.BASE + path, params=params)
            except httpx.HTTPError as e:
                raise DataError(f"Alpaca is not reachable ({type(e).__name__})") from None
            if r.status_code != 429:
                break
            time.sleep(5 * (attempt + 1))
        if r.status_code != 200:
            raise DataError(f"Alpaca returned HTTP {r.status_code}: {r.text[:120]}")
        return r.json()

    @staticmethod
    def _ts(s):
        return int(datetime.fromisoformat(s[:19]).replace(tzinfo=timezone.utc).timestamp())

    def bars(self, symbol, interval, a, b):
        sym = symbol.replace("-", ".")
        a, b = max(a, self.START), min(b, now() - 960)  # free plan: consolidated data is 15 minutes late
        if a >= b:
            return None
        rows, token = [], None
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        while True:
            p = dict(symbols=sym, timeframe=self.TF[interval], start=iso(a), end=iso(b), adjustment="split",
                     feed="sip", limit=10000)
            if token:
                p["page_token"] = token
            j = self.get("/bars", **p)
            rows += (j.get("bars") or {}).get(sym) or []
            token = j.get("next_page_token")
            if not token:
                break
        if not rows:
            return None
        cols = [[self._ts(r["t"]) for r in rows]] + [[r[k] for r in rows] for k in "ohlcv"]
        return clean(*cols, cols[4])

    def intraday(self, symbol, interval, a, b):
        x = self.bars(symbol, interval, a, b)
        if x is None or interval != "1h":
            return x
        # Two 30 minute bars make one hour bar that starts at 9:30, the same as Yahoo.
        groups = OrderedDict()
        for i, t in enumerate(x[0]):
            o, c = cal.session(cal.et_date(int(t)))
            if o <= t < c:
                groups.setdefault(o + (int(t) - o) // 3600 * 3600, []).append(i)
        if not groups:
            return None
        g = list(groups.values())
        o, h, l, c, v = x[1:6]
        cl = np.array([c[i[-1]] for i in g])
        return (np.array(list(groups), np.int64), np.array([o[i[0]] for i in g]), np.array([h[i].max() for i in g]),
                np.array([l[i].min() for i in g]), cl, np.array([v[i].sum() for i in g]), cl)

    def daily(self, symbol):
        x = self.bars(symbol, "1d", self.START, now())
        if x is None:
            raise NotFound("No data for this symbol")
        ts = np.array([cal.session(cal.et_date(int(t)))[0] for t in x[0]], np.int64)
        return Series(ts, *x[1:], fetched_at=now(), name=symbol)

    def quotes(self, symbols):
        m = {s.replace("-", "."): s for s in symbols if not s.startswith("^")}
        out = {}
        keys = list(m)
        for i in range(0, len(keys), 200):
            j = self.get("/snapshots", symbols=",".join(keys[i:i + 200]), feed="iex")
            for k, r in (j.get("snapshots") or j).items():
                t = (r or {}).get("latestTrade")
                if t and k in m:
                    out[m[k]] = {"price": t["p"], "ts": self._ts(t["t"]), "prev": (r.get("prevDailyBar") or {}).get("c")}
        return out


class Demo:
    """Random-walk prices for tests and offline trials. Not real data (the UI shows a banner)."""
    LIMIT_DAYS = {"1h": 9999, "15m": 9999, "5m": 9999, "1m": 9999}
    START = date(2000, 1, 3)

    def daily(self, symbol):
        if symbol.startswith("ZZ"):
            raise NotFound("No data for this symbol")
        days, d, t = [], self.START, now()
        while cal.session(d)[0] <= t:
            if cal.is_session(d):
                days.append(cal.session(d)[0])
            d += timedelta(1)
        rnd = np.random.default_rng(zlib.crc32(symbol.encode()))
        n = len(days)
        c = (20 + rnd.random() * 80) * np.exp(np.cumsum(rnd.normal(0.0003, 0.012, n)))
        o = np.r_[c[0], c[:-1]] * np.exp(rnd.normal(0, 0.003, n))
        h, l = np.maximum(o, c) * 1.004, np.minimum(o, c) * 0.996
        divs = [(days[i], round(c[i] * 0.004, 2)) for i in range(60, n, 63)] if not symbol.startswith("^") else []
        return Series(*clean(days, o, h, l, c, rnd.integers(1e6, 5e7, n), c), divs, [], t, f"{symbol} (demo)")

    def intraday(self, symbol, interval, a, b):
        s, dur = self.daily(symbol), cal.INTERVALS[interval]
        ts, px = [], []
        for i in range(len(s)):
            if a <= s.ts[i] < b:
                k = np.arange(s.ts[i], s.end[i], dur)
                rnd = np.random.default_rng(int(s.ts[i]) % 2**31)
                ts.append(k)
                px.append(np.linspace(s.o[i], s.c[i], len(k) + 1)[1:] * np.exp(rnd.normal(0, 0.001, len(k))))
        if not ts:
            return None
        c = np.concatenate(px)
        o = np.r_[c[0], c[:-1]]
        return clean(np.concatenate(ts), o, np.maximum(o, c) * 1.0005, np.minimum(o, c) * 0.9995, c, c * 0 + 1e5, c)

    def quotes(self, symbols):
        out = {}
        for s in symbols:
            try:
                x = self.daily(s)
                out[s] = {"price": round(float(x.c[-1]) * (1 + 0.002 * math.sin(now() / 60)), 2), "ts": now(),
                          "prev": float(x.c[-2])}
            except NotFound:
                pass
        return out

    def search(self, q):
        return []

    def movers(self, kind):
        return []


# ---------------------------------------------------------------- cache
class Market:
    def __init__(self):
        self.yahoo = Demo() if DEMO else Yahoo()
        self._alpaca, self._akey = None, None
        self.mem, self.mem_lock = OrderedDict(), threading.Lock()
        self.locks, self.qcache, self.retry = {}, {}, {}
        self.on_split = lambda symbol, ratio: None
        self.bulk = {"running": False, "done": 0, "total": 0, "failed": 0, "error": None}

    @property
    def alpaca(self):
        if DEMO:
            return None
        key = (os.environ.get("ALPACA_KEY_ID") or db.get_setting("alpaca_key") or "",
               os.environ.get("ALPACA_SECRET_KEY") or db.get_setting("alpaca_secret") or "")
        if key != self._akey:
            self._alpaca, self._akey = (Alpaca(*key) if all(key) else None), key
        return self._alpaca

    def _lock(self, k):
        with self.mem_lock:
            return self.locks.setdefault(k, threading.Lock())

    def _mem(self, k, s=None):
        with self.mem_lock:
            if s is not None:
                self.mem[k] = s
                while len(self.mem) > 600:
                    self.mem.popitem(last=False)
            elif k in self.mem:
                self.mem.move_to_end(k)
            return self.mem.get(k)

    def _load(self, sym, interval, chunk, remember=True):
        k = (sym, interval, chunk)
        s = self._mem(k)
        if s is None:
            r = db.market().execute("SELECT * FROM series WHERE symbol=? AND interval=? AND chunk=?", k).fetchone()
            if r:
                s = Series.unpack(r["data"], json.loads(r["meta"]), r["fetched_at"], interval)
                if remember:
                    self._mem(k, s)
        return s

    def _store(self, sym, interval, chunk, s):
        meta = json.dumps({"divs": s.divs, "splits": s.splits, "name": s.name})
        db.market().execute("INSERT OR REPLACE INTO series VALUES(?,?,?,?,?,?)",
                            (sym, interval, chunk, s.fetched_at, meta, s.pack()))
        # Use the stored form, so results are the same before and after a restart.
        s = Series.unpack(s.pack(), json.loads(meta), s.fetched_at, interval)
        self._mem((sym, interval, chunk), s)
        return s

    def _missing(self, sym, interval, chunk, mark=None):
        k = (sym, interval, chunk)
        if mark:
            db.market().execute("INSERT OR REPLACE INTO missing VALUES(?,?,?,?)", (*k, now()))
        r = db.market().execute("SELECT ts FROM missing WHERE symbol=? AND interval=? AND chunk=?", k).fetchone()
        return bool(r and now() - r["ts"] < 86400)

    def daily(self, sym, need=None):
        """Daily series that is complete up to `need` (default: now)."""
        t = now()
        goal = cal.last_close(min(need or t, t) - SETTLE) + SETTLE
        s = self._load(sym, "1d", "all")
        if s is not None and s.fetched_at >= goal:
            return s
        with self._lock((sym, "1d")):
            s = self._load(sym, "1d", "all")
            if s is not None and (s.fetched_at >= goal or t < self.retry.get(sym, 0)):
                return s
            if s is None and self._missing(sym, "1d", "all"):
                raise NotFound(f"No data for {sym}")
            try:
                try:
                    new = self.yahoo.daily(sym)
                except NotFound:
                    raise
                except DataError:
                    if not self.alpaca or s is not None or sym.startswith("^"):
                        raise
                    new = self.alpaca.daily(sym)
            except DataError as e:
                if s is not None:
                    self.retry[sym] = t + 120
                    log.warning("%s: %s (cached data is used)", sym, e)
                    return s
                if isinstance(e, NotFound):
                    self._missing(sym, "1d", "all", True)
                    raise NotFound(f"No data for {sym}") from None
                raise
            final = new.take(new.end <= new.fetched_at - SETTLE)
            if not len(final):
                raise NotFound(f"No finished trading day for {sym}")
            old = s
            s = self._store(sym, "1d", "all", final)
        if old is not None:
            known = {cal.et_date(d) for d, _ in old.splits}
            for d, ratio in s.splits:
                if cal.et_date(d) not in known and d > old.ts[-1]:
                    log.info("%s split %s:1", sym, ratio)
                    db.market().execute("DELETE FROM series WHERE symbol=? AND interval!='1d'", (sym,))
                    with self.mem_lock:
                        for k in [k for k in self.mem if k[0] == sym and k[1] != "1d"]:
                            del self.mem[k]
                    self.qcache.pop(sym, None)
                    self.on_split(sym, ratio)
        return s

    def earliest(self, interval):
        if interval == "1d":
            return 0
        a = now() - self.yahoo.LIMIT_DAYS[interval] * 86400
        return min(a, Alpaca.START) if self.alpaca else a

    def _month(self, sym, interval, y, m, need):
        """Intraday bars of one month."""
        a = cal.session(date(y, m, 1))[0] - 34200
        b = cal.session(date(y + m // 12, m % 12 + 1, 1))[0] - 34200
        chunk, t, dur = f"{y}-{m:02d}", now(), cal.INTERVALS[interval]
        if a > t or b < self.earliest(interval):
            return None
        need = min(need, b, t)
        s = self._load(sym, interval, chunk)

        so, sc = cal.next_session(need)
        # End of the newest finished bar at `need`. A copy fetched after that has all bars.
        last_end = so + (need - so) // dur * dur if so + dur <= need else cal.last_close(need)

        def fresh(x):
            return x.fetched_at >= min(need, last_end + 10)
        if s is not None and fresh(s):
            return s if len(s) else None
        self.daily(sym)  # same split basis for daily and intraday prices
        with self._lock((sym, interval)):
            s = self._load(sym, interval, chunk)
            if s is not None and (fresh(s) or t < self.retry.get((sym, interval), 0)):
                return s if len(s) else None
            if s is None and self._missing(sym, interval, chunk):
                return None
            try:
                bars = None
                if self.alpaca:
                    try:
                        bars = self.alpaca.intraday(sym, interval, a, min(b, t))
                    except DataError as e:
                        log.warning("%s: %s", sym, e)
                if (bars is None or t - int(bars[0][-1]) < 7200) and b > t - self.yahoo.LIMIT_DAYS[interval] * 86400:
                    try:  # Alpaca's free data is 15 minutes late: take the newest part from Yahoo
                        y_bars = self.yahoo.intraday(sym, interval, a if bars is None else int(bars[0][-1]) + 1, min(b, t))
                        if y_bars is not None:
                            bars = y_bars if bars is None else [np.concatenate(p) for p in zip(bars, y_bars)]
                    except DataError:
                        if bars is None:
                            raise
            except NotFound:
                bars = None
            except DataError as e:
                if s is None:
                    raise
                self.retry[(sym, interval)] = t + 60
                log.warning("%s: %s (cached data is used)", sym, e)
                return s if len(s) else None
            if bars is None:
                if s is None:
                    self._missing(sym, interval, chunk, True)
                    return None
                return s if len(s) else None
            n = Series(*clean(*bars), fetched_at=t, interval=interval)
            opens = {}
            keep = []
            for ts, end in zip(n.ts, n.end):
                k = int(ts) // 86400
                if k not in opens:
                    opens[k] = cal.session(cal.et_date(int(ts)))
                so, sc = opens[k]
                keep.append(so <= ts < sc and (ts - so) % dur == 0 and end <= t - 5)
            n = n.take(np.array(keep, bool))
            if s is not None and len(s):  # Yahoo drops old intraday data: keep what was saved before
                old = s.take(~np.isin(s.ts, n.ts))
                cols = [np.concatenate([getattr(old, k), getattr(n, k)]) for k in ("ts", "o", "h", "l", "c", "v", "adj")]
                n = Series(*clean(*cols), fetched_at=t, interval=interval)
            n = self._store(sym, interval, chunk, n)
            return n if len(n) else None

    def bar_at(self, sym, interval, end):
        """(o, h, l, c, bar start) of the bar that ends at `end`, or None if the stock did not trade."""
        if interval == "1d":
            s = self.daily(sym, end + SETTLE)
        else:
            d = cal.et_date(end)
            s = self._month(sym, interval, d.year, d.month, end)
        if s is None:
            return None
        i = s.upto(end) - 1
        if i < 0 or s.end[i] != end:
            return None
        return float(s.o[i]), float(s.h[i]), float(s.l[i]), float(s.c[i]), int(s.ts[i])

    def history(self, sym, interval, end, n):
        """dict of lists: the last n bars visible at `end`."""
        n = max(1, min(int(n), 20000))
        keys = ("end", "o", "h", "l", "c", "v")
        if interval == "1d":
            s = self.daily(sym, end)
            i = s.upto(end)
            cols = [getattr(s, k)[max(0, i - n):i] for k in keys]
        else:
            d, parts, got, empty = cal.et_date(end), [], 0, 0
            y, m = d.year, d.month
            while got < n and empty < 3:
                s = self._month(sym, interval, y, m, end)
                k = s.upto(end) if s is not None else 0
                empty = 0 if k else empty + 1
                if k:
                    parts.insert(0, [getattr(s, x)[:k] for x in keys])
                    got += k
                y, m = (y, m - 1) if m > 1 else (y - 1, 12)
            cols = [np.concatenate(x)[-n:] for x in zip(*parts)] if parts else [np.array([])] * 6
        return dict(zip(("time", "open", "high", "low", "close", "volume"), (x.tolist() for x in cols)))

    def price_at(self, sym, step, t):
        """(price, time) last known at t, or None when the stock was not listed yet."""
        best = None
        if step != "1d":
            d = cal.et_date(t)
            s = self._month(sym, step, d.year, d.month, t)
            if s is not None and s.upto(t):
                i = s.upto(t) - 1
                best = (float(s.c[i]), int(s.end[i]))
        s = self.daily(sym, t)
        i = s.upto(t) - 1
        if i >= 0 and (best is None or s.end[i] > best[1]):
            best = (float(s.c[i]), int(s.end[i]))
        return best

    def quotes(self, symbols, max_age=5):
        """Live prices."""
        t = time.time()
        want = [s for s in dict.fromkeys(symbols) if t - self.qcache.get(s, (0, 0))[0] > max_age]
        if want:
            got = {}
            if self.alpaca:
                try:
                    got = self.alpaca.quotes(want)
                    if cal.is_open(int(t)):  # one exchange only: a thinly traded stock can have an old price
                        got = {s: q for s, q in got.items() if t - q["ts"] < 120}
                except DataError as e:
                    log.warning("%s", e)
            rest = [s for s in want if s not in got]
            if rest:
                try:
                    got.update(self.yahoo.quotes(rest))
                except DataError as e:
                    log.warning("%s", e)
            for s, q in got.items():
                self.qcache[s] = (t, q)
        # An old quote is better than none for display. Fills check its age.
        return {s: self.qcache[s][1] for s in symbols if s in self.qcache}

    # ---- symbols
    def load_symbols(self):
        if DEMO:
            rows = [(s, f"{s} (demo)", "DEMO", 0) for s in dict.fromkeys(sum(SETS.values(), []))]
        else:
            rows = []
            with httpx.Client(timeout=40, headers={"User-Agent": "Mozilla/5.0"}) as h:
                for f, etf_i, test_i, ex in (("nasdaqlisted", 6, 3, "NASDAQ"), ("otherlisted", 4, 6, None)):
                    r = h.get(f"https://www.nasdaqtrader.com/dynamic/SymDir/{f}.txt")
                    r.raise_for_status()
                    for line in r.text.splitlines()[1:-1]:
                        p = line.split("|")
                        if len(p) < 8 or p[test_i] == "Y":
                            continue
                        sym = p[0].replace("$", "-P").replace(".", "-")
                        name = p[1].split(" - ")[0] if ex else p[1]
                        where = ex or {"N": "NYSE", "A": "NYSE American", "P": "NYSE Arca", "Z": "Cboe BZX"}.get(p[2], p[2])
                        rows.append((sym, name, where, int(p[etf_i] == "Y")))
        if len(rows) < 100:
            raise DataError("The symbol list is not complete")
        c = db.market()
        c.execute("BEGIN IMMEDIATE")
        c.execute("DELETE FROM symbols")
        c.executemany("INSERT OR REPLACE INTO symbols VALUES(?,?,?,?)", rows)
        c.execute("INSERT OR REPLACE INTO meta VALUES('symbols_at',?)", (str(now()),))
        c.execute("COMMIT")

    def symbols_stale(self):
        r = db.market().execute("SELECT value FROM meta WHERE key='symbols_at'").fetchone()
        return not r or now() - int(r["value"]) > 7 * 86400

    def search(self, q):
        q = q.strip().upper()
        if not q:
            return []
        esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = db.market().execute(
            "SELECT symbol,name,exchange FROM symbols WHERE symbol LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\' "
            "ORDER BY symbol=? DESC, symbol LIKE ? ESCAPE '\\' DESC, length(symbol), symbol LIMIT 15",
            (esc + "%", "%" + esc + "%", q, esc + "%")).fetchall()
        out = [dict(r) for r in rows]
        if len(out) < 3:
            try:
                out += [x for x in self.yahoo.search(q) if x["symbol"] not in {o["symbol"] for o in out}]
            except DataError:
                pass
        return out

    def expand(self, universe):
        """'@large, AAPL' -> list of symbols"""
        out = []
        parts = universe if isinstance(universe, list) else str(universe or "").replace(",", " ").split()
        for p in parts:
            p = p.strip()
            if p.lower() == "@all":
                out += [r[0] for r in db.market().execute(
                    "SELECT symbol FROM series WHERE interval='1d' AND symbol NOT LIKE '^%' ORDER BY symbol")]
            elif p.startswith("@"):
                if p[1:].lower() not in SETS:
                    raise DataError(f"Unknown list {p}. Use @all, " + ", ".join("@" + k for k in SETS))
                out += SETS[p[1:].lower()]
            elif p:
                out.append(p.upper().replace(".", "-"))
        return list(dict.fromkeys(out))

    def screen(self, universe, t, sort="change_1d", desc=True, limit=50, min_price=0, min_dollar_volume=0):
        cols = ("change_1d", "change_1m", "change_3m", "change_1y", "dollar_volume", "price")
        if sort not in cols:
            raise DataError("sort must be one of: " + ", ".join(cols))
        syms = self.expand(universe)
        names = {r[0]: r[1] for r in db.market().execute("SELECT symbol,name FROM symbols")}
        fetch = "@all" not in str(universe).lower()
        out = []
        for s in syms:
            try:
                # Do not fill the memory cache with thousands of stocks.
                x = self.daily(s, t) if fetch else self._load(s, "1d", "all", remember=False)
            except NotFound:
                continue
            i = x.upto(t) if x is not None else 0
            if i < 2 or t - x.end[i - 1] > 10 * 86400:
                continue
            c = x.c[max(0, i - 253):i]
            chg = lambda n: float(c[-1] / c[-1 - n] - 1) if len(c) > n else None
            r = {"symbol": s, "name": names.get(s) or x.name, "price": float(c[-1]), "change_1d": chg(1), "change_1m": chg(21),
                 "change_3m": chg(63), "change_1y": chg(252), "dollar_volume": float(np.mean(c[-20:] * x.v[max(0, i - 20):i][-len(c[-20:]):]))}
            if r["price"] >= min_price and r["dollar_volume"] >= min_dollar_volume:
                out.append(r)
        out.sort(key=lambda r: (r[sort] is not None, (r[sort] or 0) if desc else -(r[sort] or 0)), reverse=True)
        return out[:max(1, min(int(limit), 2000))]

    # ---- full market download
    def start_bulk(self):
        if self.bulk["running"]:
            return
        self.bulk = {"running": True, "done": 0, "total": 0, "failed": 0, "error": None}
        threading.Thread(target=self._bulk, daemon=True).start()

    def _bulk(self):
        b = self.bulk
        try:
            if self.symbols_stale():
                self.load_symbols()
            have = {r[0] for r in db.market().execute("SELECT symbol FROM series WHERE interval='1d'")}
            todo = [r[0] for r in db.market().execute("SELECT symbol FROM symbols ORDER BY symbol")]
            b["total"] = len(todo)
            for s in todo:
                if not b["running"]:
                    return
                if s not in have:
                    for _ in range(20):
                        try:
                            self.daily(s)
                            break
                        except NotFound:
                            b["failed"] += 1
                            break
                        except DataError as e:  # rate limit or network: wait, then try again
                            b["error"] = str(e)
                            time.sleep(65)
                            if not b["running"]:
                                return
                    else:
                        raise DataError("Stopped: the data source does not answer")
                    b["error"] = None
                    with self.mem_lock:
                        self.mem.pop((s, "1d", "all"), None)
                    time.sleep(0.3)
                b["done"] += 1
        except Exception as e:
            log.exception("bulk download")
            b["error"] = str(e)
        finally:
            b["running"] = False


market = Market()
