"""NYSE sessions. Rule-based (used for live mode); historic mode takes trading days from index data."""
from datetime import date, datetime, timedelta, time
from functools import lru_cache
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
INTERVALS = {"1d": 86400, "1h": 3600, "15m": 900, "5m": 300, "1m": 60}


def _easter(y):
    a, b, c = y % 19, y // 100, y % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    mo, dy = divmod(h + m - 7 * n + 114, 31)
    return date(y, mo, dy + 1)


def _nth(y, m, wd, n):
    d = date(y, m, 1)
    return d + timedelta((wd - d.weekday()) % 7 + 7 * (n - 1))


@lru_cache(None)
def holidays(y):
    def obs(d):
        return d - timedelta(1) if d.weekday() == 5 else d + timedelta(1) if d.weekday() == 6 else d
    memorial = date(y, 5, 31)
    memorial -= timedelta(memorial.weekday())
    out = {_nth(y, 2, 0, 3), _easter(y) - timedelta(2), memorial, obs(date(y, 7, 4)),
           _nth(y, 9, 0, 1), _nth(y, 11, 3, 4), obs(date(y, 12, 25))}
    ny = date(y, 1, 1)
    if ny.weekday() != 5:  # a Saturday New Year is not observed on the Friday before
        out.add(obs(ny))
    if y >= 1998:
        out.add(_nth(y, 1, 0, 3))
    if y >= 2022:
        out.add(obs(date(y, 6, 19)))
    return out


def is_session(d):
    return d.weekday() < 5 and d not in holidays(d.year)


def _half_day(d):
    if d.year < 1993:
        return False
    if d == _nth(d.year, 11, 3, 4) + timedelta(1):
        return True
    if (d.month, d.day) == (12, 24):
        return is_session(d)
    return (d.month, d.day) == (7, 3) and is_session(d) and date(d.year, 7, 4).weekday() < 5


@lru_cache(40000)
def session(d):
    """(open, close) epoch seconds of the session on date d."""
    o = datetime.combine(d, time(9, 30), ET)
    c = datetime.combine(d, time(13 if _half_day(d) else 16, 0), ET)
    return int(o.timestamp()), int(c.timestamp())


def et_date(ts):
    return datetime.fromtimestamp(ts, ET).date()


def last_close(ts):
    """Close of the most recent session that ended at or before ts."""
    d = et_date(ts)
    while not (is_session(d) and session(d)[1] <= ts):
        d -= timedelta(1)
    return session(d)[1]


def next_session(ts):
    """(open, close) of the first session that closes after ts."""
    d = et_date(ts)
    while not (is_session(d) and session(d)[1] > ts):
        d += timedelta(1)
    return session(d)


def is_open(ts):
    o, c = next_session(ts)
    return o <= ts < c
