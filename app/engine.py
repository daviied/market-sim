"""Accounts, orders, fills and the clock.

Rules that keep historic mode honest:
- The clock is the end of a bar. A strategy sees only bars that ended at or before the clock.
- An order fills on the NEXT bar: market orders at its open, limit/stop orders when its range reaches the price.
- If one bar reaches both the stop-loss and the take-profit, the stop-loss is used.
"""
import logging
import re
import threading
import time
import uuid
from datetime import datetime

from . import calendar as cal
from . import db
from .data import CALENDAR, DataError, NotFound, market, now

log = logging.getLogger("engine")
EPS = 1e-9
_locks, _locks_guard = {}, threading.Lock()


class SimError(Exception):
    pass


def lock(aid):
    with _locks_guard:
        return _locks.setdefault(aid, threading.RLock())


def account(aid):
    a = db.row("SELECT * FROM accounts WHERE id=?", aid)
    if not a:
        raise SimError("This account does not exist")
    return a


def clock(a):
    return a["clock"] if a["mode"] == "historic" else now()


def clean_symbol(s):
    s = str(s or "").strip().upper().replace(".", "-")
    if not re.fullmatch(r"\^?[A-Z0-9][A-Z0-9\-]{0,11}", s):
        raise SimError(f"Not a valid symbol: {s[:20]!r}")
    return s


# ---------------------------------------------------------------- calendar
def next_clock(t, step):
    """(clock after one step, open of that session), or None at the end of the available data."""
    s = market.daily(CALENDAR, min(t + 15 * 86400, now()))
    if step != "1d":
        i = int(s.end.searchsorted(t, "right"))
        if i < len(s):
            o, c = cal.session(cal.et_date(int(s.ts[i])))
            if t < c:
                return (o + cal.INTERVALS[step] if t < o else min(c, t + cal.INTERVALS[step] - (t - o) % cal.INTERVALS[step])), o
        return None
    i = int(s.end.searchsorted(t, "right"))
    return (int(s.end[i]), cal.session(cal.et_date(int(s.end[i])))[0]) if i < len(s) else None


def at_close(t):
    return cal.session(cal.et_date(t))[1] == t


# ---------------------------------------------------------------- accounts
def create_account(name, mode, cash, start=None, step="1d", commission=0.0, slippage_bps=5.0):
    name = (name or "").strip()[:60] or "Account"
    if mode not in ("live", "historic"):
        raise SimError("mode must be live or historic")
    if step not in cal.INTERVALS:
        raise SimError("step must be one of: " + ", ".join(cal.INTERVALS))
    if not 1 <= cash <= 1e12:
        raise SimError("cash must be from 1 to 1,000,000,000,000")
    if not 0 <= commission <= 1000 or not 0 <= slippage_bps <= 1000:
        raise SimError("commission and slippage must be from 0 to 1000")
    t = now()
    if mode == "historic":
        try:
            d = datetime.strptime(start or "", "%Y-%m-%d").date()
        except ValueError:
            raise SimError("start must be a date: YYYY-MM-DD") from None
        s = market.daily(CALENDAR, t)
        o = cal.session(d)[0]
        i = int(s.ts.searchsorted(o - 34200))
        if i >= len(s) or i < 1:
            raise SimError(f"start must be from {cal.et_date(int(s.ts[1]))} to {cal.et_date(int(s.ts[-1]))}")
        check_step_range(step, int(s.ts[i]))
        t = int(s.end[i - 1])  # the evening before the first trading day
    with db.tx() as c:
        aid = c.execute("INSERT INTO accounts(name,mode,step,cash,start_cash,start_ts,clock,commission,slippage_bps,created)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (name, mode, step, cash, cash, t, t, commission, slippage_bps, now())).lastrowid
        c.execute("INSERT INTO equity VALUES(?,?,?,?)", (aid, t, cash, cash))
    return account(aid)


def check_step_range(step, t):
    first = market.earliest(step)
    if t < first:
        raise SimError(f"{step} data starts at {cal.et_date(first)}. Use a later date or the 1d step"
                       + ("." if market.alpaca else ", or add a free Alpaca key (data from 2016)."))


def set_step(aid, step):
    with lock(aid):
        a = account(aid)
        if step not in cal.INTERVALS:
            raise SimError("step must be one of: " + ", ".join(cal.INTERVALS))
        if a["mode"] == "historic":
            if step == "1d" and not at_close(a["clock"]):
                # Daily steps start at a session close, so finish the current day first.
                end = cal.session(cal.et_date(a["clock"]))[1]
                while account(aid)["clock"] < end and step_once(aid):
                    pass
            check_step_range(step, account(aid)["clock"])
        db.app().execute("UPDATE accounts SET step=? WHERE id=?", (step, aid))
        return snapshot(aid)


def delete_account(aid):
    from . import bots
    with lock(aid):
        account(aid)
        bots.stop_workers(account_id=aid)
        with db.tx() as c:
            for t in ("positions", "orders", "equity", "dividends", "bots", "bot_log"):
                c.execute(f"DELETE FROM {t} WHERE account_id=?", (aid,))
            c.execute("DELETE FROM accounts WHERE id=?", (aid,))


def prices(a, symbols):
    """{symbol: (price, time)} at the account's clock. Symbols without a price are left out."""
    out = {}
    if a["mode"] == "live":
        q = market.quotes(symbols)
        out = {s: (x["price"], x["ts"]) for s, x in q.items()}
    for s in symbols:
        if s not in out:
            try:
                p = market.price_at(s, "1d" if a["mode"] == "live" else a["step"], clock(a))
                if p:
                    out[s] = p
            except DataError as e:
                log.warning("%s: %s", s, e)
    return out


def positions(aid):
    return db.rows("SELECT * FROM positions WHERE account_id=? ORDER BY symbol", aid)


def open_orders(aid):
    return db.rows("SELECT * FROM orders WHERE account_id=? AND status='open' ORDER BY id", aid)


def snapshot(aid):
    a = account(aid)
    ps = positions(aid)
    px = prices(a, [p["symbol"] for p in ps])
    total = a["cash"]
    for p in ps:
        price = px.get(p["symbol"], (p["avg_cost"],))[0]
        p.pop("account_id")
        p.update(price=price, value=price * p["qty"], gain=(price - p["avg_cost"]) * p["qty"],
                 gain_pct=price / p["avg_cost"] - 1 if p["avg_cost"] else 0)
        total += p["value"]
    t = clock(a)
    first = db.row("SELECT equity FROM equity WHERE account_id=? AND ts<? ORDER BY ts DESC LIMIT 1",
                   aid, cal.session(cal.et_date(t))[0])
    return {**a, "clock": t, "equity": total, "positions": ps, "orders": open_orders(aid), "buying_power": max(0, buying_power(a)),
            "market_open": cal.is_open(t), "day_change": total - (first["equity"] if first else a["start_cash"]),
            "next_open": cal.next_session(t)[0] if a["mode"] == "live" else None}


# ---------------------------------------------------------------- orders
def _num(v, name, required=False):
    if v is None or v == "":
        if required:
            raise SimError(f"{name} is required")
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        raise SimError(f"{name} must be a number") from None
    if not 0 < v < 1e13:
        raise SimError(f"{name} must be more than 0")
    return v


def place_order(aid, symbol, side, qty=None, notional=None, limit_price=None, stop_price=None, tif=None,
                stop_loss_pct=None, take_profit_pct=None, source="manual"):
    symbol = clean_symbol(symbol)
    if symbol.startswith("^"):
        raise SimError("An index cannot be traded. Use an ETF (for example SPY).")
    if side not in ("buy", "sell"):
        raise SimError("side must be buy or sell")
    qty, notional = _num(qty, "qty"), _num(notional, "notional")
    limit_price, stop_price = _num(limit_price, "limit_price"), _num(stop_price, "stop_price")
    stop_loss_pct, take_profit_pct = _num(stop_loss_pct, "stop_loss_pct"), _num(take_profit_pct, "take_profit_pct")
    if (qty is None) == (notional is None):
        raise SimError("Give qty (shares) or notional (dollars), not both")
    if limit_price and stop_price:
        raise SimError("Give a limit price or a stop price, not both")
    if stop_loss_pct and stop_loss_pct >= 1:
        raise SimError("stop_loss_pct is a fraction: 0.05 = 5%")
    kind = "limit" if limit_price else "stop" if stop_price else "market"
    tif = tif or ("gtc" if kind != "market" else "day")
    if tif not in ("day", "gtc"):
        raise SimError("tif must be day or gtc")
    with lock(aid):
        a = account(aid)
        t = clock(a)
        live_open = a["mode"] == "live" and cal.is_open(t)
        if a["mode"] == "live":
            market.daily(symbol)  # applies new splits, and refuses unknown symbols
        px = prices(a, [symbol]).get(symbol)
        if not px:
            raise SimError(f"{symbol} has no price at this date (not listed yet, or no data)")
        if a["mode"] == "historic" and t - px[1] > 14 * 86400:
            raise SimError(f"{symbol} did not trade in the last 14 days before this date")
        price = limit_price or stop_price or px[0]
        if side == "sell":
            p = db.row("SELECT qty FROM positions WHERE account_id=? AND symbol=?", aid, symbol)
            have = p["qty"] if p else 0
            if qty is None:
                qty, notional = min(notional / price, have), None
            if have <= EPS or qty > have * (1 + 1e-6):
                raise SimError(f"You have {have:g} shares of {symbol}. Short sales are not supported.")
            qty = min(qty, have)
            stop_loss_pct = take_profit_pct = None
        else:
            free = buying_power(a)
            cost = notional or qty * price * (1 + (a["slippage_bps"] / 1e4 if kind != "limit" else 0)) + a["commission"]
            if notional and free < notional <= free * 1.01 + a["commission"]:
                notional = cost = free  # rounding: "all my cash"
            if cost > free + 0.005 or free < 0.01:
                raise SimError(f"Not enough cash: the order needs ${cost:,.2f}, you have ${max(free, 0):,.2f}")
        o, c = cal.next_session(t)
        oid = db.app().execute(
            "INSERT INTO orders(account_id,symbol,side,type,qty,notional,limit_price,stop_price,tif,status,created_ts,expire_ts,"
            "source,stop_loss_pct,take_profit_pct) VALUES(?,?,?,?,?,?,?,?,?,'open',?,?,?,?,?)",
            (aid, symbol, side, kind, qty, notional, limit_price, stop_price, tif, t, c, source,
             stop_loss_pct, take_profit_pct)).lastrowid
        if live_open:
            process_live(aid)
        return db.row("SELECT * FROM orders WHERE id=?", oid)


def buying_power(a):
    """Cash that is not reserved. Open market sells count, because they fill before buys."""
    free = a["cash"]
    oo = open_orders(a["id"])
    px = prices(a, list({o["symbol"] for o in oo if o["type"] == "market"})) if oo else {}
    sells = {}
    for o in oo:
        p = o["limit_price"] or o["stop_price"] or px.get(o["symbol"], (0,))[0]
        if o["side"] == "buy":
            free -= o["notional"] or o["qty"] * p + a["commission"]
        elif o["type"] == "market":
            sells[o["symbol"]] = sells.get(o["symbol"], 0) + o["qty"]
    if sells:
        for p in positions(a["id"]):
            if p["symbol"] in sells:
                free += min(sells[p["symbol"]], p["qty"]) * px.get(p["symbol"], (0,))[0]
    return free


def cancel_order(aid, oid):
    with lock(aid):
        n = db.app().execute("UPDATE orders SET status='cancelled', reason='Cancelled' WHERE id=? AND account_id=? AND status='open'",
                             (oid, aid)).rowcount
        if not n:
            raise SimError("This order is not open")
        return {"ok": True}


def _close(c, oid, status, reason, t):
    c.execute("UPDATE orders SET status=?, reason=?, filled_ts=? WHERE id=?", (status, reason, t, oid))


def _fill(c, aid, o, price, t):
    """Execute an order inside transaction c. Returns True when shares changed hands."""
    a = account(aid)
    slip = 0 if o["type"] == "limit" else a["slippage_bps"] / 1e4
    price *= 1 + slip if o["side"] == "buy" else 1 - slip
    fee, realized = a["commission"], None
    pos = db.row("SELECT * FROM positions WHERE account_id=? AND symbol=?", aid, o["symbol"])
    if o["side"] == "buy":
        if o["notional"]:
            budget = min(o["notional"], a["cash"]) - fee
            qty = budget / price
        else:
            qty = o["qty"]
        if qty * price < 0.01 or qty * price + fee > a["cash"] + 0.005:
            _close(c, o["id"], "rejected", "Not enough cash at the fill price", t)
            return False
        old = pos["qty"] if pos else 0
        avg = ((pos["avg_cost"] * old if pos else 0) + qty * price + fee) / (old + qty)
        c.execute("INSERT INTO positions VALUES(?,?,?,?,?) ON CONFLICT(account_id,symbol) DO UPDATE SET qty=excluded.qty,"
                  "avg_cost=excluded.avg_cost", (aid, o["symbol"], old + qty, avg, t))
        cash = a["cash"] - qty * price - fee
    else:
        qty = min(o["qty"], pos["qty"] if pos else 0)
        if qty <= EPS:
            _close(c, o["id"], "cancelled", "The position is already closed", t)
            return False
        realized = (price - pos["avg_cost"]) * qty - fee
        left = pos["qty"] - qty
        if left * price < 0.005:
            c.execute("DELETE FROM positions WHERE account_id=? AND symbol=?", (aid, o["symbol"]))
            c.execute("UPDATE orders SET status='cancelled', reason='The position is closed', filled_ts=? "
                      "WHERE account_id=? AND symbol=? AND side='sell' AND status='open' AND id!=?", (t, aid, o["symbol"], o["id"]))
        else:
            c.execute("UPDATE positions SET qty=? WHERE account_id=? AND symbol=?", (left, aid, o["symbol"]))
        cash = a["cash"] + qty * price - fee
    if -0.01 < cash < 0:
        cash = 0
    c.execute("UPDATE accounts SET cash=? WHERE id=?", (cash, aid))
    c.execute("UPDATE orders SET status='filled', qty=?, fill_price=?, filled_ts=?, commission=?, realized=? WHERE id=?",
              (qty, price, t, fee, realized, o["id"]))
    if o["oco"]:
        c.execute("UPDATE orders SET status='cancelled', reason='The linked order filled', filled_ts=? "
                  "WHERE account_id=? AND oco=? AND status='open'", (t, aid, o["oco"]))
    if o["side"] == "buy" and (o["stop_loss_pct"] or o["take_profit_pct"]):
        oco = uuid.uuid4().hex[:12]
        for kind, pct, sign in (("stop", o["stop_loss_pct"], -1), ("limit", o["take_profit_pct"], 1)):
            if pct:
                c.execute("INSERT INTO orders(account_id,symbol,side,type,qty,limit_price,stop_price,tif,status,created_ts,source,oco)"
                          " VALUES(?,?,'sell',?,?,?,?,'gtc','open',?,?,?)",
                          (aid, o["symbol"], kind, qty, price * (1 + pct) if kind == "limit" else None,
                           price * (1 - pct) if kind == "stop" else None, t, o["source"], oco))
    return True


def _trigger(o, op, hi, lo):
    """Fill price of an order on a bar, or None."""
    if o["type"] == "market":
        return op
    buy = o["side"] == "buy"
    if o["type"] == "limit":
        p = o["limit_price"]
        return (min(op, p) if lo <= p else None) if buy else (max(op, p) if hi >= p else None)
    p = o["stop_price"]
    return (max(op, p) if hi >= p else None) if buy else (min(op, p) if lo <= p else None)


_rank = {"market": 0, "stop": 1, "limit": 2}
_priority = lambda o: (_rank[o["type"]], o["side"] == "buy", o["id"])


def pay_dividends(c, aid, series, day_open, late=False):
    """Credit dividends with ex-date at this session (late=True: also earlier ones that were missed)."""
    for p in positions(aid):
        s = series.get(p["symbol"])
        for d, amt in reversed(s.divs if s else []):
            ex = cal.session(cal.et_date(d))[0]
            if ex < day_open and not late or ex <= p["opened_ts"]:
                break
            if ex <= day_open and c.execute("INSERT OR IGNORE INTO dividends VALUES(?,?,?,?)",
                                            (aid, p["symbol"], ex, amt * p["qty"])).rowcount:
                c.execute("UPDATE accounts SET cash=cash+? WHERE id=?", (amt * p["qty"], aid))


def step_once(aid):
    """Move a historic account one step. Returns False at the end of the data."""
    from . import bots
    a = account(aid)
    nxt = next_clock(a["clock"], a["step"])
    if not nxt:
        return False
    t, day_open = nxt
    ps, oo = positions(aid), open_orders(aid)
    symbols = {x["symbol"] for x in ps + oo}
    # Load everything first: no downloads inside the transaction.
    bars, last, series = {}, {}, {}
    for s in symbols:
        try:
            bars[s] = market.bar_at(s, a["step"], t)
            series[s] = market.daily(s, t)
            last[s] = market.price_at(s, a["step"], t)
        except NotFound:
            pass
    with db.tx() as c:
        if a["clock"] <= day_open:
            pay_dividends(c, aid, series, day_open)
        for o in sorted(open_orders(aid), key=_priority):
            if db.row("SELECT status FROM orders WHERE id=?", o["id"])["status"] != "open":
                continue
            b = bars.get(o["symbol"])
            if not b:
                continue
            p = _trigger(o, b[0], b[1], b[2])
            if p is None:
                continue
            at_open = p == b[0]
            if _fill(c, aid, o, p, b[4] if at_open else t) and at_open and (o["stop_loss_pct"] or o["take_profit_pct"]):
                # Bought at the open: the new stop-loss and take-profit are active for the rest of this bar.
                for k in sorted((x for x in open_orders(aid) if x["oco"] and x["symbol"] == o["symbol"] and x["id"] > o["id"]),
                                key=_priority):
                    p = _trigger(k, b[0], b[1], b[2])
                    if p is not None and db.row("SELECT status FROM orders WHERE id=?", k["id"])["status"] == "open":
                        _fill(c, aid, k, p, t)
        expire_day_orders(aid, t)
        cash = account(aid)["cash"]
        eq = cash + sum(p["qty"] * (last[p["symbol"]][0] if last.get(p["symbol"]) else p["avg_cost"]) for p in positions(aid))
        c.execute("UPDATE accounts SET clock=? WHERE id=?", (t, aid))
        c.execute("INSERT OR REPLACE INTO equity VALUES(?,?,?,?)", (aid, t, eq, cash))
    bots.run_due(aid, t, a["step"])
    return True


def advance(aid, steps=None, to=None, budget=2.0):
    """Move the clock. Stops after `budget` seconds (reason 'time'), so the caller can show progress and continue."""
    t0, n = time.monotonic(), 0
    target = None
    if steps is None and not to:
        steps = 1
    if to:
        try:
            target = cal.session(datetime.strptime(str(to), "%Y-%m-%d").date())[1]
        except ValueError:
            raise SimError("to must be a date: YYYY-MM-DD") from None
    with lock(aid):
        a = account(aid)
        if a["mode"] != "historic":
            raise SimError("A live account follows the real clock")
        reason = "done"
        while True:
            if target:
                nxt = next_clock(account(aid)["clock"], a["step"])
                if nxt and nxt[0] > target:
                    break
            if steps is not None and n >= steps:
                break
            if n and time.monotonic() - t0 > budget:
                reason = "time"
                break
            if not step_once(aid):
                reason = "end"
                break
            n += 1
        return {"steps": n, "reason": reason, "snapshot": snapshot(aid)}


# ---------------------------------------------------------------- live
def expire_day_orders(aid, t):
    db.app().execute("UPDATE orders SET status='expired', reason='Not filled by the end of the day', filled_ts=? "
                     "WHERE account_id=? AND status='open' AND tif='day' AND expire_ts<=?", (t, aid, t))


def process_live(aid, record=False):
    """Fill open orders of a live account at the current quotes (market hours only)."""
    with lock(aid):
        a, t = account(aid), now()
        if not cal.is_open(t):
            return
        ps, oo = positions(aid), open_orders(aid)
        symbols = sorted({x["symbol"] for x in ps + oo})
        if not symbols:
            if record:
                db.app().execute("INSERT OR REPLACE INTO equity VALUES(?,?,?,?)", (aid, t, a["cash"], a["cash"]))
            return
        series = {}
        for s in symbols:
            try:
                series[s] = market.daily(s)
            except DataError as e:
                log.warning("%s: %s", s, e)
        q = market.quotes(symbols)
        o, _ = cal.session(cal.et_date(t))
        fresh = {s: x["price"] for s, x in q.items() if x["ts"] >= o}  # a price from today's session
        filled = False
        with db.tx() as c:
            pay_dividends(c, aid, series, o, late=True)
            for od in sorted(open_orders(aid), key=_priority):
                if db.row("SELECT status FROM orders WHERE id=?", od["id"])["status"] != "open":
                    continue
                p = fresh.get(od["symbol"])
                if p is not None and (p := _trigger(od, p, p, p)) is not None:
                    filled |= _fill(c, aid, od, p, t)
        if filled or record:
            s = snapshot(aid)
            db.app().execute("INSERT OR REPLACE INTO equity VALUES(?,?,?,?)", (aid, t, s["equity"], s["cash"]))


def on_split(symbol, ratio):
    """The data source rescaled all prices of this symbol: rescale holdings the same way."""
    with db.tx() as c:
        c.execute("UPDATE positions SET qty=qty*?, avg_cost=avg_cost/? WHERE symbol=?", (ratio, ratio, symbol))
        c.execute("UPDATE orders SET qty=qty*?, limit_price=limit_price/?, stop_price=stop_price/? WHERE symbol=? AND status='open'",
                  (ratio, ratio, ratio, symbol))


market.on_split = on_split


def live_loop():
    from . import bots
    last_record, bucket = {}, 0
    while True:
        try:
            t = now()
            is_open = cal.is_open(t)
            for a in db.rows("SELECT id FROM accounts WHERE mode='live'"):
                aid = a["id"]
                try:
                    expire_day_orders(aid, t)
                    if is_open:
                        rec = t - last_record.get(aid, 0) >= 300
                        process_live(aid, rec)
                        if rec:
                            last_record[aid] = t
                    elif last_record.pop(aid, None):  # first pass after the close: final value of the day
                        s = snapshot(aid)
                        db.app().execute("INSERT OR REPLACE INTO equity VALUES(?,?,?,?)", (aid, cal.last_close(t), s["equity"], s["cash"]))
                    bots.run_due_live(aid, t)
                except Exception:
                    log.exception("live account %s", aid)
            if t // 86400 != bucket:
                bucket = t // 86400
                if market.symbols_stale():
                    try:
                        market.load_symbols()
                    except Exception as e:
                        bucket = 0
                        log.warning("symbol list: %s", e)
        except Exception:
            log.exception("live loop")
        time.sleep(15)
