"""Built-in strategies and the rule engine. They use the same Context as Python bots and remote clients."""
from marketsim import SimError, bollinger, ema, macd, rsi, sma

MAX_SYMBOLS = 200


def F(key, label, type, default, help="", min=None, max=None):
    return dict(key=key, label=label, type=type, default=default, help=help, min=min, max=max)


SYMS = F("symbols", "Symbols", "symbols", "SPY", "Symbols with commas, or a list: @dow30 @large @etfs")
WEIGHT = F("invest_pct", "Part of the account to use (%)", "float", 100, "Divided equally between the symbols", 1, 100)


def _symbols(ctx):
    s = ctx.symbols(ctx.params["symbols"])
    if not s:
        raise SimError("No symbols")
    if len(s) > MAX_SYMBOLS:
        raise SimError(f"Too many symbols: the limit is {MAX_SYMBOLS}")
    return s


def _try(ctx, f, *a, **k):
    try:
        return f(*a, **k)
    except SimError as e:
        ctx.log(f"{a[0] if a else ''}: {e}")


def _close(ctx, s, n):
    try:
        return ctx.history(s, n).close
    except SimError:
        return []


def _every(ctx, n):
    """True on the first bar, then on each n-th bar."""
    k = ctx.state.get("bar", 0)
    ctx.state["bar"] = k + 1
    return k % max(1, int(n)) == 0


def _signals(ctx, decide):
    """decide(symbol, in_position) -> 'buy', 'sell' or None"""
    syms = _symbols(ctx)
    w = ctx.params["invest_pct"] / 100 / len(syms)
    held = ctx.positions
    pending = {o["symbol"] for o in ctx.orders}
    for s in syms:
        if s in pending:
            continue
        d = decide(s, s in held)
        if d == "buy" and s not in held:
            _try(ctx, ctx.target_pct, s, w)
        elif d == "sell" and s in held:
            _try(ctx, ctx.sell, s)


def sma_cross(ctx):
    f, sl = int(ctx.params["fast"]), int(ctx.params["slow"])
    if f >= sl:
        raise SimError("The fast average must be shorter than the slow average")

    def decide(s, held):
        c = _close(ctx, s, sl)
        if len(c) < sl:
            return None
        return "buy" if sma(c, f) > sma(c, sl) else "sell"
    _signals(ctx, decide)


def rsi_reversal(ctx):
    n = int(ctx.params["period"])

    def decide(s, held):
        v = rsi(_close(ctx, s, n * 6), n)
        return None if v is None else "buy" if v < ctx.params["buy_below"] else "sell" if v > ctx.params["sell_above"] else None
    _signals(ctx, decide)


def breakout(ctx):
    a, b = int(ctx.params["entry"]), int(ctx.params["exit"])

    def decide(s, held):
        c = _close(ctx, s, max(a, b) + 1)
        if held and len(c) > b:
            return "sell" if c[-1] < min(c[-b - 1:-1]) else None
        return "buy" if len(c) > a and c[-1] > max(c[-a - 1:-1]) else None
    _signals(ctx, decide)


def bollinger_reversion(ctx):
    n = int(ctx.params["period"])

    def decide(s, held):
        c = _close(ctx, s, n)
        lo, mid, _ = bollinger(c, n, ctx.params["width"])
        return None if lo is None else "buy" if c[-1] < lo else "sell" if c[-1] > mid else None
    _signals(ctx, decide)


def momentum(ctx):
    if not _every(ctx, ctx.params["every"]):
        return
    n, top = int(ctx.params["lookback"]), int(ctx.params["top"])
    score = {}
    for s in _symbols(ctx):
        c = _close(ctx, s, n + 1)
        if len(c) > n:
            score[s] = c[-1] / c[0] - 1
    best = [s for s in sorted(score, key=score.get, reverse=True)[:top] if score[s] > 0 or not ctx.params["only_positive"]]
    for s in ctx.positions:
        if s in score and s not in best:
            _try(ctx, ctx.sell, s)
    held = ctx.positions
    for s in sorted(best, key=lambda s: -held[s].value if s in held else 0):  # reductions first: they pay for the buys
        _try(ctx, ctx.target_pct, s, ctx.params["invest_pct"] / 100 / top, 0.01)


def dca(ctx):
    if _every(ctx, ctx.params["every"]):
        syms = _symbols(ctx)
        for s in syms:
            amount = min(ctx.params["amount"] / len(syms), ctx.cash)
            if amount >= 1:
                _try(ctx, ctx.buy, s, notional=amount)


def rebalance(ctx):
    if not _every(ctx, ctx.params["every"]):
        return
    targets = {}
    for part in str(ctx.params["targets"]).replace("\n", ",").split(","):
        if part.strip():
            try:
                s, p = part.split(":")
                targets[s.strip().upper().replace(".", "-")] = float(p.strip().rstrip("%")) / 100
            except ValueError:
                raise SimError(f"Write targets as SPY:60, AGG:40 (problem: {part.strip()!r})") from None
    if any(p < 0 for p in targets.values()) or sum(targets.values()) > 1.0001:
        raise SimError("Targets must be positive and add up to 100% or less")
    held = {s: p.value for s, p in ctx.positions.items()}
    for s in sorted(targets, key=lambda s: targets[s] * ctx.equity - held.get(s, 0)):  # sells first
        _try(ctx, ctx.target_pct, s, targets[s], 0.01)


PRESETS = {
    "sma_cross": dict(name="Moving average cross", run=sma_cross,
                      about="Owns a stock while its fast average is above its slow average.",
                      fields=[SYMS, F("fast", "Fast average (bars)", "int", 50, "", 1, 500), F("slow", "Slow average (bars)", "int", 200, "", 2, 1000), WEIGHT]),
    "rsi": dict(name="RSI reversal", run=rsi_reversal, about="Buys after a strong fall (low RSI). Sells after a recovery (high RSI).",
                fields=[SYMS, F("period", "RSI period", "int", 14, "", 2, 200), F("buy_below", "Buy when RSI is below", "float", 30, "", 1, 99),
                        F("sell_above", "Sell when RSI is above", "float", 60, "", 1, 99), WEIGHT]),
    "momentum": dict(name="Momentum rotation", run=momentum, about="Owns the strongest stocks of a list. Checks the ranking again after a fixed number of bars.",
                     fields=[{**SYMS, "default": "@dow30"}, F("lookback", "Look back (bars)", "int", 126, "126 days = 6 months", 2, 1000),
                             F("top", "Number of stocks to own", "int", 5, "", 1, 50), F("every", "Rebalance after (bars)", "int", 21, "21 days = 1 month", 1, 1000),
                             F("only_positive", "Only stocks that went up", "bool", True), {**WEIGHT, "help": "Divided equally between the owned stocks"}]),
    "breakout": dict(name="Breakout", run=breakout, about="Buys at a new high. Sells at a new low of a shorter period.",
                     fields=[SYMS, F("entry", "Buy above the high of (bars)", "int", 55, "", 2, 500), F("exit", "Sell below the low of (bars)", "int", 20, "", 2, 500), WEIGHT]),
    "bollinger": dict(name="Bollinger reversion", run=bollinger_reversion, about="Buys below the lower band. Sells above the average.",
                      fields=[SYMS, F("period", "Period (bars)", "int", 20, "", 2, 500), F("width", "Band width (standard deviations)", "float", 2, "", 0.5, 5), WEIGHT]),
    "dca": dict(name="Dollar-cost averaging", run=dca, about="Buys for a fixed amount after a fixed number of bars.",
                fields=[SYMS, F("amount", "Amount each time ($)", "float", 500, "Divided between the symbols", 1, 1e9), F("every", "Buy after (bars)", "int", 21, "21 days = 1 month", 1, 1000)]),
    "rebalance": dict(name="Fixed mix (rebalance)", run=rebalance, about="Keeps fixed percentages, for example 60% stocks and 40% bonds.",
                      fields=[F("targets", "Targets", "text", "SPY:60, AGG:40", "SYMBOL:percent, with commas"), F("every", "Rebalance after (bars)", "int", 63, "63 days = 3 months", 1, 1000)]),
}


def clean_params(key, raw):
    if key not in PRESETS:
        raise SimError("Unknown strategy")
    out = {}
    for f in PRESETS[key]["fields"]:
        v = raw.get(f["key"], f["default"])
        if f["type"] in ("int", "float"):
            try:
                v = int(float(v)) if f["type"] == "int" else float(v)
            except (TypeError, ValueError):
                raise SimError(f"{f['label']}: a number is required") from None
            if not f["min"] <= v <= f["max"]:
                raise SimError(f"{f['label']}: use {f['min']} to {f['max']:g}")
        elif f["type"] == "bool":
            v = bool(v)
        else:
            v = str(v).strip()[:3000]
            if not v:
                raise SimError(f"{f['label']} is required")
        out[f["key"]] = v
    return out


# ---------------------------------------------------------------- rules
OPERANDS = {  # key: (label, default period or None)
    "price": ("Price", None), "open": ("Open", None), "high": ("High", None), "low": ("Low", None), "volume": ("Volume", None),
    "sma": ("Moving average (SMA)", 50), "ema": ("Moving average (EMA)", 20), "rsi": ("RSI", 14),
    "change": ("% change over", 5), "highest": ("Highest high of last", 20), "lowest": ("Lowest low of last", 20),
    "avg_volume": ("Average volume", 20), "bb_lower": ("Bollinger lower", 20), "bb_upper": ("Bollinger upper", 20),
    "macd": ("MACD line", None), "macd_signal": ("MACD signal", None),
    "gain": ("Position gain %", None), "bars_held": ("Bars since last trade", None), "value": ("Number", None),
}
OPS = {"<": "is below", ">": "is above", "crosses_above": "crosses above", "crosses_below": "crosses below"}
SIZES = {"pct_cash": "% of cash", "pct_equity": "% of account", "dollars": "$", "shares": "shares", "pct_position": "% of position"}


def clean_rules(cfg):
    def operand(x):
        k = (x or {}).get("ind")
        if k not in OPERANDS:
            raise SimError("Unknown item in a condition")
        if k == "value":
            try:
                return {"ind": k, "value": float(x.get("value"))}
            except (TypeError, ValueError):
                raise SimError("A condition needs a number") from None
        if OPERANDS[k][1]:
            try:
                n = int(x.get("n") or OPERANDS[k][1])
            except (TypeError, ValueError):
                raise SimError("The period must be a number") from None
            if not 1 <= n <= 500:
                raise SimError("The period must be from 1 to 500")
            return {"ind": k, "n": n}
        return {"ind": k}

    def pct(v, name):
        if v in (None, "", 0):
            return None
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = -1
        if not 0 < v < 1000:
            raise SimError(f"{name} must be a percentage above 0")
        return v
    syms = str(cfg.get("symbols") or "").strip()
    if not syms:
        raise SimError("Symbols are required")
    if "@all" in syms.lower():
        raise SimError("Rules cannot use @all. Use @large, or a Python bot with ctx.screen().")
    rules = []
    for r in cfg.get("rules") or []:
        conds = [{"left": operand(c.get("left")), "op": c.get("op"), "right": operand(c.get("right"))} for c in r.get("when") or []]
        if not conds or any(c["op"] not in OPS for c in conds):
            raise SimError("Each rule needs at least one complete condition")
        if r.get("side") not in ("buy", "sell") or r.get("size_type") not in SIZES:
            raise SimError("Each rule needs an action")
        size = pct(r.get("size"), "The size") if r["size_type"].startswith("pct") else float(r.get("size") or 0)
        if not size or size <= 0 or r["size_type"].startswith("pct") and size > 100:
            raise SimError("The size must be above 0 (percentages up to 100)")
        if r["side"] == "buy" and r["size_type"] == "pct_position":
            raise SimError("% of position is for sell rules")
        stop = pct(r.get("stop_loss"), "Stop-loss")
        if stop and stop >= 100:
            raise SimError("Stop-loss must be below 100%")
        rules.append(dict(when=conds, side=r["side"], size_type=r["size_type"], size=size, stop_loss=stop,
                          take_profit=pct(r.get("take_profit"), "Take-profit"), add=bool(r.get("add"))))
    if not rules:
        raise SimError("Add at least one rule")
    return {"symbols": syms, "rules": rules}


def _value(o, h, end, pos, held_bars):
    k, n = o["ind"], o.get("n")
    c = h.close[:end]
    if k == "value":
        return o["value"]
    if k == "gain":
        return pos.gain_pct * 100 if pos else None
    if k == "bars_held":
        return held_bars
    if not c:
        return None
    if k == "price":
        return c[-1]
    if k in ("open", "high", "low", "volume"):
        return getattr(h, k)[end - 1]
    if k == "sma":
        return sma(c, n)
    if k == "ema":
        return ema(c, n)
    if k == "rsi":
        return rsi(c, n)
    if k == "change":
        return (c[-1] / c[-1 - n] - 1) * 100 if len(c) > n else None
    if k in ("highest", "lowest"):  # bars before the current one, so that "price is above highest" can be true
        x = (h.high if k == "highest" else h.low)[max(0, end - 1 - n):end - 1]
        return (max if k == "highest" else min)(x) if len(x) == n else None
    if k == "avg_volume":
        return sma(h.volume[:end], n)
    if k in ("bb_lower", "bb_upper"):
        return bollinger(c, n)[0 if k == "bb_lower" else 2]
    return macd(c)[0 if k == "macd" else 1]


def run_rules(ctx, cfg):
    ctx.params = cfg
    need = 2
    for r in cfg["rules"]:
        for c in r["when"]:
            for o in (c["left"], c["right"]):
                n = o.get("n") or 0
                need = max(need, 160 if o["ind"].startswith("macd") else n * 5 if o["ind"] in ("ema", "rsi") else n + 2)
    bar = ctx.state["bar"] = ctx.state.get("bar", 0) + 1
    last = ctx.state.setdefault("last", {})
    held = ctx.positions
    pending = {o["symbol"] for o in ctx.orders if not o["oco"]}
    for s in _symbols(ctx):
        if s in pending:
            continue
        try:
            h = ctx.history(s, need)
        except SimError:
            continue
        if len(h) < 2:
            continue
        pos = held.get(s)
        for r in cfg["rules"]:
            if r["side"] == "sell" and not pos or r["side"] == "buy" and pos and not r["add"]:
                continue

            def true(c):
                hb = bar - last[s] if s in last else None
                a, b = (_value(c[k], h, len(h), pos, hb) for k in ("left", "right"))
                if a is None or b is None:
                    return False
                if c["op"] == "<":
                    return a < b
                if c["op"] == ">":
                    return a > b
                a0, b0 = (_value(c[k], h, len(h) - 1, pos, hb) for k in ("left", "right"))
                if a0 is None or b0 is None:
                    return False
                return a0 <= b0 and a > b if c["op"] == "crosses_above" else a0 >= b0 and a < b
            if not all(true(c) for c in r["when"]):
                continue
            z, t = r["size"], r["size_type"]
            kw = {"qty": z} if t == "shares" else {"notional": z if t == "dollars" else (ctx.cash if t == "pct_cash" else ctx.equity) * z / 100}
            if r["side"] == "buy":
                done = _try(ctx, ctx.buy, s, stop_loss_pct=r["stop_loss"] and r["stop_loss"] / 100,
                            take_profit_pct=r["take_profit"] and r["take_profit"] / 100, **kw)
            else:
                qty = pos.qty * z / 100 if t == "pct_position" else z if t == "shares" else kw["notional"] / pos.price
                done = _try(ctx, ctx.sell, s, qty=min(qty, pos.qty))
            if done:
                last[s] = bar
            break  # one trade for each symbol and bar


def schema():
    return {"presets": {k: {x: v[x] for x in ("name", "about", "fields")} for k, v in PRESETS.items()},
            "operands": {k: {"label": v[0], "n": v[1]} for k, v in OPERANDS.items()}, "ops": OPS, "sizes": SIZES}
