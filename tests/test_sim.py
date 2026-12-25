import json
import os
import tempfile
import threading
import time
from datetime import date

os.environ.update(MARKETSIM_PROVIDER="demo", APP_PASSWORD="pw", MARKETSIM_LIVE_LOOP="0", DATA_DIR=tempfile.mkdtemp())

import pytest
import uvicorn

import marketsim
from app import auth, bots, calendar as cal, data, db, engine, stats
from app.data import Series, market
from app.main import app


def put(sym, rows, start=date(2010, 1, 4), divs=(), splits=()):
    """Install a hand-made daily series: rows of (open, high, low, close)."""
    days, d = [], start
    while len(days) < len(rows):
        if cal.is_session(d):
            days.append(cal.session(d)[0])
        d = date.fromordinal(d.toordinal() + 1)
    o, h, l, c = zip(*rows)
    s = Series(days, o, h, l, c, [1000] * len(rows), divs=[(days[i], a) for i, a in divs], splits=splits, fetched_at=data.now() + 10**6)
    market._store(sym, "1d", "all", s)
    return s


def acct(start="2010-01-05", **k):
    k = dict(name="t", mode="historic", cash=1000, start=start, slippage_bps=0) | k
    return engine.create_account(**k)["id"]


FLAT = (10, 10, 10, 10)


def test_calendar():
    assert not cal.is_session(date(2026, 12, 25)) and not cal.is_session(date(2024, 3, 29)) and not cal.is_session(date(2021, 12, 24))
    assert cal.is_session(date(2021, 12, 31))  # Saturday New Year is not moved to Friday
    o, c = cal.session(date(2024, 11, 29))
    assert c - o == 3.5 * 3600
    o, c = cal.session(date(2024, 7, 5))
    assert c - o == 6.5 * 3600


def test_market_order_fills_at_next_open_without_lookahead():
    put("AAA", [FLAT, (12, 13, 11, 12.5), (13, 14, 12, 13)])
    a = acct()
    assert engine.snapshot(a)["clock"] == cal.session(date(2010, 1, 4))[1]
    assert bots.history(a, "AAA", 50)["close"] == [10]
    engine.place_order(a, "AAA", "buy", notional=1000)
    engine.advance(a, 1)
    s = engine.snapshot(a)
    assert s["positions"][0]["avg_cost"] == 12 and s["cash"] == pytest.approx(0, abs=.01)
    assert s["equity"] == pytest.approx(1000 / 12 * 12.5)


def test_limit_stop_and_rejections():
    put("BBB", [FLAT, (10, 10.5, 9, 10), (8, 8.5, 7, 8), FLAT])
    a = acct()
    o = engine.place_order(a, "BBB", "buy", qty=10, limit_price=9.5)
    with pytest.raises(engine.SimError):
        engine.place_order(a, "BBB", "buy", qty=1000)
    with pytest.raises(engine.SimError):
        engine.place_order(a, "BBB", "sell", qty=1)
    engine.advance(a, 1)
    assert db.row("SELECT fill_price FROM orders WHERE id=?", o["id"])["fill_price"] == 9.5
    o = engine.place_order(a, "BBB", "sell", qty=10, stop_price=9)
    engine.advance(a, 1)  # gap below the stop: the fill is at the open, not at the stop price
    r = db.row("SELECT * FROM orders WHERE id=?", o["id"])
    assert r["fill_price"] == 8 and r["realized"] == pytest.approx(-15)


def test_bracket_uses_stop_first_and_cancels_the_other():
    put("CCC", [FLAT, (10, 12, 8, 10), FLAT])
    a = acct()
    engine.place_order(a, "CCC", "buy", qty=10, stop_loss_pct=.1, take_profit_pct=.1)
    engine.advance(a, 1)
    s = engine.snapshot(a)
    assert not s["positions"] and not s["orders"] and s["cash"] == pytest.approx(990)


def test_dividend_only_for_holders_before_ex_date():
    put("DDD", [FLAT] * 5, divs=[(1, 1.0), (3, 0.5)])
    a = acct()
    engine.place_order(a, "DDD", "buy", qty=10)
    engine.advance(a, 1)  # bought on the first ex-date: no dividend
    assert engine.account(a)["cash"] == pytest.approx(900)
    engine.advance(a, 3)
    assert engine.account(a)["cash"] == pytest.approx(905)


def test_sell_funds_buy_at_the_same_open():
    put("EEE", [FLAT] * 5)
    put("FFF", [FLAT] * 5)
    a = acct()
    engine.place_order(a, "EEE", "buy", notional=1000)
    engine.advance(a, 1)
    engine.place_order(a, "EEE", "sell", qty=100)
    engine.place_order(a, "FFF", "buy", notional=1000)
    engine.advance(a, 1)
    assert [p["symbol"] for p in engine.snapshot(a)["positions"]] == ["FFF"]


def test_split_rescales_holdings():
    put("GGG", [FLAT] * 3)
    a = acct()
    engine.place_order(a, "GGG", "buy", qty=10)
    engine.advance(a, 1)
    engine.on_split("GGG", 4)
    p = db.row("SELECT * FROM positions WHERE account_id=?", a)
    assert p["qty"] == 40 and p["avg_cost"] == 2.5


def test_new_split_is_found_on_refresh(monkeypatch):
    t = data.now()
    old = market.yahoo.daily("SPLT")
    old.fetched_at = t - 30 * 86400
    old = old.take(old.end <= old.fetched_at)
    market._store("SPLT", "1d", "all", old)
    seen = []
    monkeypatch.setattr(market, "on_split", lambda *a: seen.append(a))
    new = market.yahoo.daily("SPLT")
    new.splits = [(int(new.ts[-5]), 2.0)]
    monkeypatch.setattr(market.yahoo, "daily", lambda s: new)
    market.daily("SPLT")
    assert seen == [("SPLT", 2.0)]


def test_step_change_and_intraday_clock():
    a = acct(start="2024-03-05", step="1h", cash=10000)
    engine.advance(a, 1)
    assert engine.account(a)["clock"] == cal.session(date(2024, 3, 5))[0] + 3600
    h = bots.history(a, "AAPL", 3, "1h")
    assert h["time"][-1] == engine.account(a)["clock"]
    assert bots.history(a, "AAPL", 1, "1d")["time"][-1] == cal.session(date(2024, 3, 4))[1]  # today's day bar is hidden
    engine.place_order(a, "AAPL", "buy", notional=5000)
    engine.set_step(a, "1d")
    assert engine.account(a)["clock"] == cal.session(date(2024, 3, 5))[1]
    assert engine.snapshot(a)["positions"]
    engine.advance(a, to="2024-03-08")
    assert cal.et_date(engine.account(a)["clock"]) == date(2024, 3, 8)


def test_end_of_data():
    a = acct(start=str(cal.et_date(cal.last_close(data.now() - 86400 * 7))))
    r = engine.advance(a, 1000, budget=60)
    assert r["reason"] == "end" and engine.advance(a, 1)["reason"] == "end"


@pytest.mark.parametrize("key", list(bots.strategies.PRESETS))
def test_presets_run(key):
    a = acct(start="2005-01-03", cash=100000)
    p = {"symbols": "AAPL MSFT KO"} if key not in ("rebalance",) else {}
    b = bots.save(a, {"kind": "preset", "config": {"preset": key, "params": p}})
    engine.advance(a, 400, budget=60)
    assert bots.get(a, b["id"])["error"] is None
    s = stats.stats(a)
    assert s["trades"] > 0 and engine.account(a)["cash"] >= 0


def test_rules_bot():
    a = acct(start="2005-01-03", cash=10000)
    cfg = {"symbols": "AAPL, MSFT", "rules": [
        {"when": [{"left": {"ind": "price"}, "op": "crosses_above", "right": {"ind": "sma", "n": 20}}], "side": "buy", "size_type": "pct_cash",
         "size": 40, "stop_loss": 5, "take_profit": 8},
        {"when": [{"left": {"ind": "rsi", "n": 14}, "op": ">", "right": {"ind": "value", "value": 65}}], "side": "sell", "size_type": "pct_position", "size": 100}]}
    b = bots.save(a, {"kind": "rules", "config": cfg})
    engine.advance(a, 300, budget=60)
    assert bots.get(a, b["id"])["error"] is None and stats.stats(a)["trades"] > 4
    with pytest.raises(engine.SimError):
        bots.save(a, {"kind": "rules", "config": {"symbols": "AAPL", "rules": []}})


CODE = """
def on_bar(ctx):
    ctx.state["n"] = ctx.state.get("n", 0) + 1
    c = ctx.history("SPY", 20).close
    if len(c) == 20:
        ctx.target_pct("SPY", 1.0 if c[-1] > sma(c, 20) else 0)
    if ctx.state["n"] == 3:
        print("three", ctx.params, ctx.now.year)
"""


def test_python_bot_and_errors():
    a = acct(start="2005-01-03", cash=10000)
    b = bots.save(a, {"kind": "python", "config": {"code": CODE}})
    engine.advance(a, 60, budget=60)
    assert bots.get(a, b["id"])["error"] is None and stats.stats(a)["trades"] > 0
    assert json.loads(db.row("SELECT state FROM bots WHERE id=?", b["id"])["state"])["n"] == 60
    assert any("three {} 2005" in x["msg"] for x in db.rows("SELECT msg FROM bot_log WHERE bot_id=?", b["id"]))
    bad = bots.save(a, {"kind": "python", "config": {"code": "def on_bar(ctx):\n    1/0"}})
    engine.advance(a, 1)
    bad = bots.get(a, bad["id"])
    assert not bad["enabled"] and "ZeroDivisionError" in bad["error"] and "line 2" in bad["error"]
    with pytest.raises(engine.SimError):
        bots.save(a, {"kind": "python", "config": {"code": "def on_bar(:"}})
    engine.delete_account(a)
    assert not bots.workers


def test_live_fill_expiry_and_slots(monkeypatch):
    o, c = cal.session(date(2026, 12, 22))
    t = [o + 600]
    monkeypatch.setattr(engine, "now", lambda: t[0])
    monkeypatch.setattr(market, "daily", lambda s, need=None: put_live)
    put_live = market.yahoo.daily("AAPL")
    q = {"AAPL": {"price": 100.0, "ts": o - 9999, "prev": 99}}
    monkeypatch.setattr(market, "quotes", lambda s, max_age=5: q)
    a = engine.create_account("live", "live", 1000, slippage_bps=0)["id"]
    r = engine.place_order(a, "AAPL", "buy", qty=5)
    assert r["status"] == "open"  # yesterday's price is not used
    q["AAPL"]["ts"] = t[0]
    engine.process_live(a)
    assert engine.snapshot(a)["positions"][0]["qty"] == 5
    engine.place_order(a, "AAPL", "sell", qty=5, limit_price=200, tif="day")
    t[0] = c + 60
    engine.expire_day_orders(a, t[0])
    assert not engine.open_orders(a)
    r = engine.place_order(a, "AAPL", "sell", qty=5)  # after hours: waits for the next session
    assert r["status"] == "open" and r["expire_ts"] == cal.session(date(2026, 12, 23))[1]
    assert bots.live_slot("1h", o + 1800) == cal.session(date(2026, 12, 21))[1]
    assert bots.live_slot("1h", o + 3630) == o + 3600
    assert bots.live_slot("1d", c + 60) == cal.session(date(2026, 12, 21))[1]
    assert bots.live_slot("1d", c + 1200) == c


@pytest.fixture(scope="module")
def server():
    s = uvicorn.Server(uvicorn.Config(app, port=8765, log_level="error"))
    threading.Thread(target=s.run, daemon=True).start()
    while not s.started:
        time.sleep(.05)
    yield "http://127.0.0.1:8765"
    s.should_exit = True


def test_remote_client_matches_in_app_bot(server):
    with pytest.raises(marketsim.SimError, match="401"):
        marketsim.Client(server).accounts()
    sim = marketsim.Client(server, auth.new_key("test"))
    a = sim.create_account("remote", start="2005-01-03", cash=10000)
    space = {"sma": marketsim.sma}
    exec(CODE, space)
    r = a.run(space["on_bar"], until="2005-06-01")
    assert r["trades"] > 0 and str(a.now.date()) == "2005-06-01"
    b = sim.create_account("in-app", start="2005-01-03", cash=10000)
    bots.save(b.id, {"kind": "python", "config": {"code": CODE}})
    b.advance(1, until="2005-06-01")
    # The in-app bot starts one bar later, so compare against a remote run that also skips the first bar.
    assert b.stats()["trades"] == pytest.approx(r["trades"], abs=1)
    with pytest.raises(marketsim.SimError, match="Not enough cash"):
        a.buy("AAPL", notional=1e9)
    with pytest.raises(marketsim.SimError):
        a.buy("ZZQ", qty=1)
    assert len(a.screen("@dow30", limit=5)) == 5
    a.delete(); b.delete()


def test_login(server):
    import httpx
    with httpx.Client(base_url=server) as h:
        assert h.post("/api/login", json={"password": "no"}).status_code == 401
        assert h.get("/api/config").status_code == 401
        assert h.post("/api/login", json={"password": "pw"}).status_code == 200
        assert h.get("/api/config").json()["python"]


def test_yahoo_cleaning():
    ts, o, h, l, c, v, adj = data.clean([3, 1, 2], [0, 5, None], [0, 6, 7], [0, 4, 3], [10, 5, None], [1, 2, None], [9, 4, None])
    assert ts.tolist() == [1, 3] and o.tolist() == [5, 10] and h.tolist() == [6, 10] and l.tolist() == [4, 10]


def test_alpaca_hour_bars_and_symbols(monkeypatch):
    al, asked = data.Alpaca("k", "s"), []
    bars = [{"t": t, "o": i, "h": i + 1, "l": i - .5, "c": i + .5, "v": 10} for i, t in enumerate(
        ["2024-03-05T14:00:00Z", "2024-03-05T14:30:00Z", "2024-03-05T15:00:00Z", "2024-03-05T15:30:00Z", "2024-03-05T20:30:00Z"], 1)]

    def get(path, **p):
        asked.append((path, p))
        if path == "/snapshots":
            return {"BRK.B": {"latestTrade": {"t": "2024-03-05T15:00:00.123456789Z", "p": 400.5}, "prevDailyBar": {"c": 399}}}
        return {"bars": {"BRK.B": bars[:3]}, "next_page_token": "x"} if "page_token" not in p else {"bars": {"BRK.B": bars[3:]}}
    monkeypatch.setattr(al, "get", get)
    ts, o, h, l, c, v, _ = al.intraday("BRK-B", "1h", 1709600000, 1709700000)
    start = cal.session(date(2024, 3, 5))[0]
    assert ts.tolist() == [start, start + 3600, start + 6 * 3600]  # the 9:00 pre-market bar is removed
    assert o.tolist() == [2, 4, 5] and h.tolist() == [4, 5, 6] and c.tolist() == [3.5, 4.5, 5.5] and v.tolist() == [20, 10, 10]
    assert al.quotes(["BRK-B", "^GSPC"])["BRK-B"]["price"] == 400.5
