"""Market Sim client: test trading strategies from any computer. Standard library only.

    from marketsim import Client

    def on_bar(ctx):
        close = ctx.history("SPY", 200).close
        if len(close) == 200:
            ctx.target_pct("SPY", 1.0 if close[-1] > sma(close, 200) else 0.0)

    sim = Client("http://192.168.1.10:3020", api_key="ms_...")
    acct = sim.create_account("SMA test", mode="historic", start="2005-01-03", cash=10000)
    print(acct.run(on_bar, until="2015-01-02"))

The same on_bar(ctx) code runs without change in the app (Bots > Python).
"""
import json
import time as _time
import urllib.error
import urllib.request
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # Windows without the tzdata package
    _ET = timezone.utc

__version__ = "1.0.0"


class SimError(Exception):
    """The simulator refused a request."""


# ---------- indicators (plain lists in, latest value out; None when there is too little data) ----------
def sma(x, n):
    return sum(x[-n:]) / n if n > 0 and len(x) >= n else None


def ema(x, n):
    if n < 1 or len(x) < n:
        return None
    v, k = sum(x[:n]) / n, 2 / (n + 1)
    for p in x[n:]:
        v += k * (p - v)
    return v


def rsi(x, n=14):
    if len(x) <= n:
        return None
    ch = [b - a for a, b in zip(x, x[1:])]
    up = sum(max(c, 0) for c in ch[:n]) / n
    dn = sum(max(-c, 0) for c in ch[:n]) / n
    for c in ch[n:]:
        up, dn = (up * (n - 1) + max(c, 0)) / n, (dn * (n - 1) + max(-c, 0)) / n
    return 50.0 if up == dn == 0 else 100 * up / (up + dn)


def macd(x, fast=12, slow=26, signal=9):
    """(macd line, signal line)"""
    if len(x) < slow + signal:
        return None, None
    kf, ks = 2 / (fast + 1), 2 / (slow + 1)
    f, s, line = sum(x[:fast]) / fast, sum(x[:slow]) / slow, []
    for p in x[fast:slow]:
        f += kf * (p - f)
    line.append(f - s)
    for p in x[slow:]:
        f += kf * (p - f)
        s += ks * (p - s)
        line.append(f - s)
    return line[-1], ema(line, signal)


def bollinger(x, n=20, k=2):
    """(lower, middle, upper)"""
    m = sma(x, n)
    if m is None:
        return None, None, None
    sd = (sum((p - m) ** 2 for p in x[-n:]) / n) ** 0.5
    return m - k * sd, m, m + k * sd


class Bars:
    """Price bars, oldest first: .time (bar end, epoch) .open .high .low .close .volume lists."""
    def __init__(self, d):
        self.time, self.open, self.high, self.low, self.close, self.volume = (
            d["time"], d["open"], d["high"], d["low"], d["close"], d["volume"])

    def __len__(self):
        return len(self.close)

    def to_pandas(self):
        import pandas as pd
        return pd.DataFrame({k: getattr(self, k) for k in ("open", "high", "low", "close", "volume")},
                            index=pd.to_datetime(self.time, unit="s", utc=True).tz_convert("America/New_York"))


class Position:
    def __init__(self, d):
        self.__dict__.update(d)

    def __repr__(self):
        return "Position(%s qty=%.4f avg=%.2f price=%.2f)" % (self.symbol, self.qty, self.avg_cost, self.price)


class Context:
    """What a strategy sees. Data never goes past the account's clock."""
    interval = None

    def __init__(self):
        self._snap = None
        self.state = {}    # kept between bars (JSON values only)
        self.params = {}

    def _call(self, op, args):
        raise NotImplementedError

    @property
    def snapshot(self):
        if self._snap is None:
            self._snap = self._call("snapshot", {})
        return self._snap

    def refresh(self):
        self._snap = None
        return self.snapshot

    time = property(lambda s: s.snapshot["clock"])
    now = property(lambda s: datetime.fromtimestamp(s.snapshot["clock"], _ET))
    cash = property(lambda s: s.snapshot["cash"])
    equity = property(lambda s: s.snapshot["equity"])
    orders = property(lambda s: s.snapshot["orders"])
    market_open = property(lambda s: s.snapshot["market_open"])

    @property
    def positions(self):
        return {p["symbol"]: Position(p) for p in self.snapshot["positions"]}

    def position(self, symbol):
        return self.positions.get(symbol.upper())

    def history(self, symbol, n=100, interval=None):
        """The last n finished bars. interval: 1d, 1h, 15m, 5m, 1m."""
        return Bars(self._call("history", {"symbol": symbol, "n": n, "interval": interval or self.interval}))

    def price(self, symbol):
        return self._call("quote", {"symbol": symbol})["price"]

    def screen(self, universe="@all", sort="change_1d", desc=True, limit=50, min_price=0, min_dollar_volume=0):
        """Rank many stocks. universe: '@all' (all downloaded), '@large', '@etfs', '@dow30' or 'AAPL,MSFT'.
        sort: change_1d, change_1m, change_3m, change_1y, dollar_volume, price."""
        return self._call("screen", dict(universe=universe, sort=sort, desc=desc, limit=limit,
                                         min_price=min_price, min_dollar_volume=min_dollar_volume))

    def symbols(self, universe):
        return self._call("symbols", {"universe": universe})

    def order(self, symbol, side, **kw):
        r = self._call("order", dict(symbol=symbol, side=side, **{k: v for k, v in kw.items() if v is not None}))
        self._snap = None
        return r

    def buy(self, symbol, qty=None, notional=None, pct=None, limit=None, stop=None,
            stop_loss_pct=None, take_profit_pct=None, tif=None):
        """Give one of: qty (shares), notional (dollars), pct (fraction of equity, 0.1 = 10%)."""
        if pct is not None:
            notional = self.equity * pct
        return self.order(symbol, "buy", qty=qty, notional=notional, limit_price=limit, stop_price=stop,
                          stop_loss_pct=stop_loss_pct, take_profit_pct=take_profit_pct, tif=tif)

    def sell(self, symbol, qty=None, notional=None, limit=None, stop=None, tif=None):
        """Without qty or notional: sells the full position."""
        if qty is None and notional is None:
            p = self.position(symbol)
            if not p:
                return None
            qty = p.qty
        return self.order(symbol, "sell", qty=qty, notional=notional, limit_price=limit, stop_price=stop, tif=tif)

    def target_pct(self, symbol, pct, min_trade_pct=0.005):
        """Buy or sell so that the position becomes pct of equity (0 = close it)."""
        p = self.position(symbol)
        if pct <= 0:
            return self.sell(symbol) if p else None
        diff = self.equity * pct - (p.value if p else 0)
        if abs(diff) < max(self.equity * min_trade_pct, 1):
            return None
        if diff > 0:
            diff = min(diff, self.snapshot["buying_power"])
            return self.buy(symbol, notional=diff) if diff >= 1 else None
        return self.sell(symbol, qty=min(p.qty, -diff / p.price))

    def cancel(self, order_id):
        r = self._call("cancel", {"order_id": order_id})
        self._snap = None
        return r

    def log(self, *msg):
        self._call("log", {"msg": " ".join(str(m) for m in msg)})


# ---------- HTTP ----------
class Client:
    def __init__(self, url, api_key=None, timeout=120):
        self.url, self.api_key, self.timeout = url.rstrip("/"), api_key, timeout

    def request(self, method, path, body=None):
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = "Bearer " + self.api_key
        req = urllib.request.Request(self.url + "/api" + path, method=method, headers=h,
                                     data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                raw = json.loads(raw)["detail"]
            except Exception:
                pass
            raise SimError("%s: %s" % (e.code, raw)) from None

    def accounts(self):
        return [Account(self, a) for a in self.request("GET", "/accounts")]

    def account(self, id_or_name):
        for a in self.accounts():
            if id_or_name in (a.id, a.name):
                return a
        raise SimError("No account %r" % id_or_name)

    def create_account(self, name, mode="historic", start=None, cash=10000, step="1d", commission=0, slippage_bps=5):
        """mode: 'historic' (needs start='YYYY-MM-DD') or 'live'."""
        return Account(self, self.request("POST", "/accounts", dict(
            name=name, mode=mode, start=start, cash=cash, step=step, commission=commission, slippage_bps=slippage_bps)))


class Account(Context):
    def __init__(self, client, info):
        super().__init__()
        self.client, self.id, self.name, self.mode = client, info["id"], info["name"], info["mode"]

    def __repr__(self):
        return "Account(%d, %r, %s)" % (self.id, self.name, self.mode)

    def _call(self, op, args):
        return self.client.request("POST", "/accounts/%d/%s" % (self.id, op), args)

    def advance(self, steps=1, until=None):
        """Historic mode: move the clock. Returns False at the end of the data."""
        want = {"to": until} if until else {"steps": steps}
        while True:
            r = self._call("advance", want)
            self._snap = r["snapshot"]
            if r["reason"] != "time":
                return r["reason"] != "end"
            if not until:
                want["steps"] -= r["steps"]

    def set_step(self, step):
        self._snap = None
        return self._call("step", {"step": step})

    def stats(self):
        return self.client.request("GET", "/accounts/%d/stats" % self.id)

    def equity_curve(self):
        return self.client.request("GET", "/accounts/%d/equity" % self.id)

    def delete(self):
        return self.client.request("DELETE", "/accounts/%d" % self.id)

    def run(self, on_bar, until=None, every=60, params=None):
        """Historic: on_bar for each step until the date. Live: on_bar each `every` seconds in market hours."""
        self.params = params or self.params
        if self.mode == "live":
            while True:
                self.refresh()
                if self.market_open:
                    on_bar(self)
                _time.sleep(every)
        while True:
            self.refresh()
            on_bar(self)
            r = self._call("advance", {"steps": 1, "to": until} if until else {"steps": 1})
            if not r["steps"]:
                break
        return self.stats()
