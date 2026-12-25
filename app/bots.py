"""Automated strategies inside the app: presets, rules and Python code (in a separate process)."""
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import traceback
from pathlib import Path

import marketsim

from . import auth, calendar as cal, db, engine, strategies
from .data import DataError, SETTLE, market, now
from .engine import SimError

log = logging.getLogger("bots")
WORKER = Path(__file__).with_name("worker.py")
BAR_TIMEOUT = 60


# ---------------------------------------------------------------- operations for bots, the UI and remote clients
def history(aid, symbol, n=100, interval=None):
    a = engine.account(aid)
    interval = interval or a["step"]
    if interval not in cal.INTERVALS:
        raise SimError("interval must be one of: " + ", ".join(cal.INTERVALS))
    t = engine.clock(a)
    engine.check_step_range(interval, t)
    return market.history(engine.clean_symbol(symbol), interval, t, n)


def quote(aid, symbol):
    a, symbol = engine.account(aid), engine.clean_symbol(symbol)
    p = engine.prices(a, [symbol]).get(symbol)
    if not p:
        raise SimError(f"{symbol} has no price at this date (not listed yet, or no data)")
    d = market.history(symbol, "1d", engine.clock(a), 2)["close"]
    t = engine.clock(a)
    prev = None
    if a["mode"] == "live":
        prev = (market.quotes([symbol]).get(symbol) or {}).get("prev")
    if not prev and d:
        prev = d[-1] if a["step"] != "1d" and not engine.at_close(t) else d[-2] if len(d) > 1 else None
    s = market.daily(symbol, t)
    return {"symbol": symbol, "name": s.name, "price": p[0], "time": p[1], "change": p[0] / prev - 1 if prev else None}


def write_log(aid, bot_id, msg):
    c = db.app()
    c.execute("INSERT INTO bot_log(bot_id,account_id,ts,msg) VALUES(?,?,?,?)",
              (bot_id, aid, engine.clock(engine.account(aid)), str(msg)[:2000]))
    if bot_id is not None:
        c.execute("DELETE FROM bot_log WHERE bot_id=? AND id < (SELECT id FROM bot_log WHERE bot_id=? ORDER BY id DESC LIMIT 1 OFFSET 500)",
                  (bot_id, bot_id))
    return {"ok": True}


def call(aid, op, args, source="api", bot_id=None):
    if not isinstance(args, dict):
        raise SimError("Arguments must be a JSON object")
    try:
        if op == "snapshot":
            return engine.snapshot(aid)
        if op == "history":
            return history(aid, **args)
        if op == "quote":
            return quote(aid, **args)
        if op == "order":
            args.pop("source", None)
            return engine.place_order(aid, source=source, **args)
        if op == "cancel":
            return engine.cancel_order(aid, int(args["order_id"]))
        if op == "log":
            return write_log(aid, bot_id, args.get("msg", ""))
        if op == "symbols":
            return market.expand(args.get("universe"))
        if op == "screen":
            return market.screen(args.pop("universe", "@all"), engine.clock(engine.account(aid)), **args)
        if op == "advance" and bot_id is None:
            return engine.advance(aid, steps=max(1, min(int(args["steps"]), 100000)) if args.get("steps") else None, to=args.get("to"))
        if op == "step" and bot_id is None:
            return engine.set_step(aid, args.get("step"))
    except TypeError as e:
        if "argument" not in str(e):
            raise
        raise SimError("Wrong arguments: " + str(e).split("()")[-1].strip()) from None
    except KeyError as e:
        raise SimError(f"Missing argument: {e}") from None
    raise SimError(f"Unknown operation: {op}")


# ---------------------------------------------------------------- contexts
class LocalContext(marketsim.Context):
    def __init__(self, aid, bot):
        super().__init__()
        self.aid, self.bot = aid, bot

    def _call(self, op, args):
        try:
            return call(self.aid, op, args, self.bot["name"], self.bot["id"])
        except (SimError, DataError) as e:
            raise marketsim.SimError(str(e)) from None


class Worker:
    """A child process that runs the user's Python code. Messages are JSON lines."""
    def __init__(self, bot, code):
        env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(Path(marketsim.__file__).parent), "HOME": "/tmp",
               "OPENBLAS_NUM_THREADS": "1"}
        self.p = subprocess.Popen([sys.executable, "-u", str(WORKER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, env=env, cwd="/tmp", start_new_session=True)
        self.q, self.bot = queue.Queue(), bot
        threading.Thread(target=self._read, daemon=True).start()
        self.send({"code": code})

    def _read(self):
        for line in self.p.stdout:
            self.q.put(line)
        self.q.put(None)

    def send(self, m):
        try:
            self.p.stdin.write(json.dumps(m) + "\n")
            self.p.stdin.flush()
        except OSError:
            pass  # the reader reports the end of the process

    def run(self, aid, interval, state, params):
        self.send({"bar": engine.snapshot(aid), "interval": interval, "state": state, "params": params})
        while True:
            try:
                line = self.q.get(timeout=BAR_TIMEOUT)
            except queue.Empty:
                self.stop()
                raise RuntimeError(f"on_bar did not finish in {BAR_TIMEOUT} seconds") from None
            if line is None:
                raise RuntimeError("The Python process stopped (possibly out of memory)")
            m = json.loads(line)
            if "op" in m:
                try:
                    self.send({"ok": call(aid, m["op"], m["args"], self.bot["name"], self.bot["id"])})
                except (SimError, DataError) as e:
                    self.send({"err": str(e)})
            elif "refused" in m:
                raise marketsim.SimError(m["refused"])
            elif "error" in m:
                raise RuntimeError(m["error"])
            else:
                return m["state"]

    def stop(self):
        self.p.kill()
        self.p.wait()


workers = {}


def stop_workers(bot_id=None, account_id=None):
    for k in [k for k, w in list(workers.items()) if k == bot_id or w.bot["account_id"] == account_id]:
        w = workers.pop(k, None)
        if w:
            w.stop()


# ---------------------------------------------------------------- run
def run_bot(bot, interval):
    aid, cfg, state = bot["account_id"], json.loads(bot["config"]), json.loads(bot["state"] or "{}")
    error, fatal = None, False
    try:
        if bot["kind"] == "python":
            if not auth.python_allowed():
                raise RuntimeError("Python bots need an app password (APP_PASSWORD)")
            w = workers.get(bot["id"])
            if w is None or w.p.poll() is not None:
                w = workers[bot["id"]] = Worker(bot, cfg["code"])
            state = w.run(aid, interval, state, cfg.get("params") or {})
        else:
            ctx = LocalContext(aid, bot)
            ctx.interval, ctx.state = interval, state
            if bot["kind"] == "rules":
                strategies.run_rules(ctx, cfg)
            else:
                ctx.params = cfg["params"]
                strategies.PRESETS[cfg["preset"]]["run"](ctx)
            state = ctx.state
    except (marketsim.SimError, SimError, DataError) as e:
        error = str(e)  # refused order or a temporary data problem: the bot stays on
    except Exception as e:
        fatal = True
        error = str(e) if isinstance(e, RuntimeError) else "".join(traceback.format_exception_only(e)).strip()
        log.warning("bot %s: %s", bot["id"], error)
    if error and error != bot["error"]:
        write_log(aid, bot["id"], ("Bot stopped: " if fatal else "") + error)
    if fatal:
        stop_workers(bot["id"])
    db.app().execute("UPDATE bots SET state=?, error=?, enabled=CASE WHEN ? THEN 0 ELSE enabled END WHERE id=?",
                     (json.dumps(state), error, fatal, bot["id"]))


def run_due(aid, t, step):
    """Historic accounts: after each step."""
    for b in db.rows("SELECT * FROM bots WHERE account_id=? AND enabled=1 ORDER BY id", aid):
        iv = "1d" if step == "1d" else b["interval"]
        o, c = cal.session(cal.et_date(t))
        if t == c or iv != "1d" and (t - o) % cal.INTERVALS[iv] == 0:
            run_bot(b, iv)


def live_slot(interval, t):
    if interval == "1d":
        return cal.last_close(t - SETTLE - 60)
    t -= 20  # give the data source time to publish the bar
    o, c = cal.next_session(t)
    return o + (t - o) // cal.INTERVALS[interval] * cal.INTERVALS[interval] if t >= o + cal.INTERVALS[interval] else cal.last_close(t)


def run_due_live(aid, t):
    for b in db.rows("SELECT * FROM bots WHERE account_id=? AND enabled=1 ORDER BY id", aid):
        slot = live_slot(b["interval"], t)
        if slot > (b["last_slot"] or 0):
            db.app().execute("UPDATE bots SET last_slot=? WHERE id=?", (slot, b["id"]))
            with engine.lock(aid):
                run_bot(b, b["interval"])


# ---------------------------------------------------------------- management
def public(b):
    b = {**b, "config": json.loads(b["config"])}
    b.pop("state", None)
    return b


def save(aid, body, bot_id=None):
    engine.account(aid)
    kind, cfg = body.get("kind"), body.get("config") or {}
    interval = body.get("interval") or "1d"
    if interval not in cal.INTERVALS:
        raise SimError("Unknown interval")
    try:
        if kind == "preset":
            cfg = {"preset": cfg.get("preset"), "params": strategies.clean_params(cfg.get("preset"), cfg.get("params") or {})}
            if "symbols" in cfg["params"]:
                market.expand(cfg["params"]["symbols"])
        elif kind == "rules":
            cfg = strategies.clean_rules(cfg)
            market.expand(cfg["symbols"])
        elif kind == "python":
            if not auth.python_allowed():
                raise SimError("Set APP_PASSWORD to use Python bots in the app")
            code = str(cfg.get("code") or "")
            try:
                compile(code, "strategy.py", "exec")
            except (SyntaxError, ValueError) as e:
                raise SimError(f"Python error, line {getattr(e, 'lineno', '?')}: {getattr(e, 'msg', e)}") from None
            if "def on_bar" not in code:
                raise SimError("The code must have a function: def on_bar(ctx):")
            cfg = {"code": code, "params": {}}
        else:
            raise SimError("kind must be preset, rules or python")
    except (marketsim.SimError, DataError) as e:
        raise SimError(str(e)) from None
    name = str(body.get("name") or "").strip()[:60] or {"preset": strategies.PRESETS.get(cfg.get("preset"), {}).get("name"),
                                                       "rules": "Rules", "python": "Python"}[kind]
    enabled = int(bool(body.get("enabled", True)))
    slot = live_slot(interval, now())
    with engine.lock(aid):
        if bot_id:
            stop_workers(bot_id)
            if not db.app().execute("UPDATE bots SET name=?,kind=?,interval=?,config=?,enabled=?,last_slot=?,error=NULL,state='{}' "
                                    "WHERE id=? AND account_id=?",
                                    (name, kind, interval, json.dumps(cfg), enabled, slot, bot_id, aid)).rowcount:
                raise SimError("This bot does not exist")
        else:
            bot_id = db.app().execute("INSERT INTO bots(account_id,name,kind,interval,config,state,enabled,last_slot,created)"
                                      " VALUES(?,?,?,?,?,'{}',?,?,?)",
                                      (aid, name, kind, interval, json.dumps(cfg), enabled, slot, now())).lastrowid
    return get(aid, bot_id)


def get(aid, bot_id):
    b = db.row("SELECT * FROM bots WHERE id=? AND account_id=?", bot_id, aid)
    if not b:
        raise SimError("This bot does not exist")
    return public(b)


def action(aid, bot_id, what):
    with engine.lock(aid):
        b = get(aid, bot_id)
        if what == "start":
            db.app().execute("UPDATE bots SET enabled=1, error=NULL, last_slot=? WHERE id=?", (live_slot(b["interval"], now()), bot_id))
        elif what == "stop":
            db.app().execute("UPDATE bots SET enabled=0 WHERE id=?", (bot_id,))
            stop_workers(bot_id)
        elif what == "run":
            step = engine.account(aid)
            run_bot(db.row("SELECT * FROM bots WHERE id=?", bot_id),
                    "1d" if step["mode"] == "historic" and step["step"] == "1d" else b["interval"])
        elif what == "delete":
            stop_workers(bot_id)
            db.app().execute("DELETE FROM bots WHERE id=?", (bot_id,))
            db.app().execute("DELETE FROM bot_log WHERE bot_id=?", (bot_id,))
            return {"ok": True}
        else:
            raise SimError("Unknown action")
        return get(aid, bot_id)
