import math

import numpy as np

from . import calendar as cal
from . import db, engine
from .data import CALENDAR, DataError, market


def benchmark(ts):
    """Growth of $1 in SPY with dividends (before 1993: the S&P 500 index without dividends)."""
    for sym in ("SPY", CALENDAR):
        try:
            s = market.daily(sym, ts[-1])
        except DataError:
            continue
        i = np.searchsorted(s.end, ts, "right") - 1
        if len(s) and i[0] >= 0:
            v = s.adj[i]
            return sym, (v / v[0]).tolist()
    return None, None


def equity(aid, points=1200):
    a = engine.account(aid)
    r = db.app().execute("SELECT ts,equity FROM equity WHERE account_id=? ORDER BY ts", (aid,)).fetchall()
    ts, eq = [x[0] for x in r], [x[1] for x in r]
    if len(ts) > points:
        k = sorted(set(np.linspace(0, len(ts) - 1, points).astype(int).tolist()))
        ts, eq = [ts[i] for i in k], [eq[i] for i in k]
    name, b = benchmark(np.array(ts))
    return {"time": ts, "equity": eq, "benchmark": [x * a["start_cash"] for x in b] if b else None, "benchmark_name": name}


def stats(aid):
    a = engine.account(aid)
    r = db.app().execute("SELECT ts,equity FROM equity WHERE account_id=? ORDER BY ts", (aid,)).fetchall()
    day = {}
    peak, dd = 0, 0
    for t, e in r:
        day[cal.et_date(t)] = e
        peak = max(peak, e)
        dd = min(dd, e / peak - 1 if peak else 0)
    v = np.array(list(day.values()))
    end, years = float(r[-1][1]), (r[-1][0] - r[0][0]) / (365.25 * 86400)
    ret = np.diff(v) / v[:-1] if len(v) > 1 and (v[:-1] > 0).all() else np.array([])
    sd = float(ret.std(ddof=1)) if len(ret) > 20 else 0
    q = db.row("SELECT count(*) n, sum(realized>0) wins, sum(realized IS NOT NULL) closed, sum(realized) pnl, sum(commission) fees "
               "FROM orders WHERE account_id=? AND status='filled'", aid)
    _, b = benchmark(np.array([r[0][0], r[-1][0]]))
    return {
        "equity": end, "total_return": end / a["start_cash"] - 1,
        "annual_return": (end / a["start_cash"]) ** (1 / years) - 1 if years > 0.25 and end > 0 else None,
        "max_drawdown": dd, "volatility": sd * math.sqrt(252) if sd else None,
        "sharpe": float(ret.mean()) / sd * math.sqrt(252) if sd else None,
        "benchmark_return": b[-1] - 1 if b else None, "trades": q["n"],
        "win_rate": q["wins"] / q["closed"] if q["closed"] else None, "realized": q["pnl"] or 0, "fees": q["fees"] or 0,
        "dividends": db.row("SELECT sum(amount) s FROM dividends WHERE account_id=?", aid)["s"] or 0,
        "start": r[0][0], "end": r[-1][0],
    }
