import asyncio
import logging
import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import auth, bots, calendar as cal, db, engine, stats, strategies
from .data import DEMO, DataError, market, now
from .engine import SimError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
ROOT = Path(__file__).resolve().parent.parent


@asynccontextmanager
async def lifespan(app):
    db.app(), db.market()
    if os.environ.get("MARKETSIM_LIVE_LOOP", "1") == "1":
        threading.Thread(target=engine.live_loop, daemon=True).start()
    yield
    for k in list(bots.workers):
        bots.stop_workers(k)


app = FastAPI(title="Market Sim", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
OPEN = {"/api/login", "/api/session", "/api/health"}


@app.middleware("http")
async def guard(request: Request, call_next):
    p = request.url.path
    if p.startswith("/api/") and p not in OPEN and not await asyncio.to_thread(auth.allowed, request):
        return JSONResponse({"detail": "Log in, or send an API key"}, 401)
    r = await call_next(request)
    if not p.startswith("/api/"):
        r.headers["Cache-Control"] = "no-cache"
    r.headers["Content-Security-Policy"] = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                                            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    r.headers["X-Frame-Options"] = "DENY"
    r.headers["X-Content-Type-Options"] = "nosniff"
    return r


@app.exception_handler(SimError)
@app.exception_handler(DataError)
async def refused(request, e):
    return JSONResponse({"detail": str(e)}, 502 if type(e) is DataError else 400)


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/session")
def session(request: Request):
    return {"ok": auth.allowed(request), "password": bool(auth.PASSWORD), "demo": DEMO}


@app.post("/api/login")
def login(request: Request, password: str = Body(embed=True)):
    try:
        t = auth.login(password) if auth.PASSWORD else None
    except PermissionError as e:
        return JSONResponse({"detail": str(e)}, 429)
    if not t:
        return JSONResponse({"detail": "Wrong password"}, 401)
    r = JSONResponse({"ok": True})
    https = "https" in (request.url.scheme, request.headers.get("x-forwarded-proto"))
    r.set_cookie(auth.COOKIE, t, max_age=auth.TTL, httponly=True, samesite="lax", secure=https)
    return r


@app.post("/api/logout")
def logout():
    r = JSONResponse({"ok": True})
    r.delete_cookie(auth.COOKIE)
    return r


# ---- accounts
@app.get("/api/accounts")
def accounts():
    out = []
    for a in db.rows("SELECT * FROM accounts ORDER BY id"):
        e = db.row("SELECT equity FROM equity WHERE account_id=? ORDER BY ts DESC LIMIT 1", a["id"])
        out.append({**a, "clock": engine.clock(a), "equity": e["equity"] if e else a["cash"]})
    return out


@app.post("/api/accounts")
def create(name: str = Body(""), mode: str = Body("live"), cash: float = Body(10000), start: str | None = Body(None),
           step: str = Body("1d"), commission: float = Body(0), slippage_bps: float = Body(5)):
    return engine.create_account(name, mode, cash, start, step, commission, slippage_bps)


@app.delete("/api/accounts/{aid}")
def delete(aid: int):
    engine.delete_account(aid)
    return {"ok": True}


@app.get("/api/accounts/{aid}/stats")
def get_stats(aid: int):
    return stats.stats(aid)


@app.get("/api/accounts/{aid}/equity")
def get_equity(aid: int):
    return stats.equity(aid)


@app.get("/api/accounts/{aid}/orders")
def get_orders(aid: int, limit: int = 200):
    engine.account(aid)
    return db.rows("SELECT * FROM orders WHERE account_id=? ORDER BY (status='open') DESC, coalesce(filled_ts, created_ts) DESC, id DESC LIMIT ?",
                   aid, max(1, min(limit, 5000)))


@app.get("/api/accounts/{aid}/log")
def get_log(aid: int, bot: int | None = None):
    return db.rows("SELECT l.*, b.name FROM bot_log l LEFT JOIN bots b ON b.id=l.bot_id WHERE l.account_id=? "
                   "AND (? IS NULL OR l.bot_id=?) ORDER BY l.id DESC LIMIT 200", aid, bot, bot)


@app.get("/api/accounts/{aid}/bots")
def get_bots(aid: int):
    return [bots.public(b) for b in db.rows("SELECT * FROM bots WHERE account_id=? ORDER BY id", aid)]


@app.post("/api/accounts/{aid}/bots")
def add_bot(aid: int, body: dict = Body()):
    return bots.save(aid, body)


@app.put("/api/accounts/{aid}/bots/{bid}")
def edit_bot(aid: int, bid: int, body: dict = Body()):
    return bots.save(aid, body, bid)


@app.post("/api/accounts/{aid}/bots/{bid}/{what}")
def bot_action(aid: int, bid: int, what: str):
    return bots.action(aid, bid, what)


@app.post("/api/accounts/{aid}/{op}")
def operation(aid: int, op: str, request: Request, args: dict = Body(default={})):
    source = "manual" if request.headers.get("x-ui") else "api"
    return bots.call(aid, op, args, source)


# ---- market
@app.get("/api/search")
def search(q: str):
    return market.search(q[:60])


@app.get("/api/movers/{kind}")
def movers(kind: str):
    if kind not in ("day_gainers", "day_losers", "most_actives"):
        raise SimError("Unknown list")
    return market.yahoo.movers(kind)


@app.get("/api/watchlist")
def watchlist():
    return [r["symbol"] for r in db.rows("SELECT symbol FROM watchlist ORDER BY rowid")]


@app.put("/api/watchlist/{symbol}")
def watch(symbol: str):
    db.app().execute("INSERT OR IGNORE INTO watchlist VALUES(?)", (engine.clean_symbol(symbol),))
    return watchlist()


@app.delete("/api/watchlist/{symbol}")
def unwatch(symbol: str):
    db.app().execute("DELETE FROM watchlist WHERE symbol=?", (symbol.upper(),))
    return watchlist()


# ---- settings
@app.get("/api/config")
def config():
    m = db.market()
    return {
        "strategies": strategies.schema(), "python": auth.python_allowed(), "alpaca": bool(market.alpaca),
        "alpaca_env": bool(os.environ.get("ALPACA_KEY_ID")), "earliest": {k: market.earliest(k) for k in cal.INTERVALS},
        "keys": db.rows("SELECT id,name,created,last_used FROM api_keys ORDER BY id"), "bulk": market.bulk,
        "symbols": m.execute("SELECT count(*) FROM symbols").fetchone()[0],
        "cached": m.execute("SELECT count(*) FROM series WHERE interval='1d'").fetchone()[0],
        "disk": sum(f.stat().st_size for f in db.DATA_DIR.glob("market.db*")), "now": now(),
    }


@app.post("/api/config/alpaca")
def set_alpaca(key: str = Body(""), secret: str = Body("")):
    db.set_setting("alpaca_key", key.strip())
    db.set_setting("alpaca_secret", secret.strip())
    if key and market.alpaca:
        try:
            market.alpaca.quotes(["AAPL"])
        except DataError:
            db.set_setting("alpaca_key", "")
            db.set_setting("alpaca_secret", "")
            raise SimError("Alpaca did not accept these keys") from None
    return {"ok": True}


@app.post("/api/config/bulk")
def bulk(run: bool = Body(embed=True)):
    if run:
        market.start_bulk()
    else:
        market.bulk["running"] = False
    return market.bulk


@app.post("/api/keys")
def add_key(name: str = Body(embed=True)):
    return {"key": auth.new_key(name)}


@app.delete("/api/keys/{kid}")
def del_key(kid: int):
    db.app().execute("DELETE FROM api_keys WHERE id=?", (kid,))
    return {"ok": True}


@app.get("/client/marketsim.py")
def client_file():
    return FileResponse(ROOT / "client" / "marketsim.py", media_type="text/x-python", filename="marketsim.py")


app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="web")
