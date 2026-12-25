"""Runs one Python bot in its own process. Talks to the server with JSON lines on stdin/stdout."""
import json
import os
import sys
import traceback

try:
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (2 << 30, 2 << 30))
except Exception:
    pass

out = os.fdopen(os.dup(1), "w", buffering=1)
os.dup2(2, 1)  # prints go to the bot log, not to the message channel

import marketsim  # noqa: E402


def send(m):
    out.write(json.dumps(m) + "\n")
    out.flush()


class PipeContext(marketsim.Context):
    def _call(self, op, args):
        send({"op": op, "args": args})
        r = json.loads(sys.stdin.readline())
        if "err" in r:
            raise marketsim.SimError(r["err"])
        return r["ok"]


ctx = PipeContext()


class Log:
    buf = ""

    def write(self, s):
        self.buf += s
        *lines, self.buf = self.buf.split("\n")
        for x in lines:
            if x.strip():
                ctx.log(x)

    def flush(self):
        pass


sys.stdout = Log()


def report():
    lines = traceback.format_exc().strip().splitlines()
    where = [x.strip() for x in lines if 'File "strategy.py"' in x]
    send({"error": lines[-1] + (" (" + where[-1].replace('File "strategy.py", ', "") + ")" if where else "")})


space = {"__name__": "strategy", **{k: getattr(marketsim, k) for k in ("sma", "ema", "rsi", "macd", "bollinger", "SimError")}}
code = json.loads(sys.stdin.readline())["code"]
ready = False
for line in sys.stdin:
    m = json.loads(line)
    ctx._snap, ctx.interval, ctx.state, ctx.params = m["bar"], m["interval"], m["state"], m["params"]
    try:
        if not ready:
            exec(compile(code, "strategy.py", "exec"), space)
            ready = True
        space["on_bar"](ctx)
        state = json.loads(json.dumps(ctx.state))
    except marketsim.SimError as e:
        send({"refused": str(e)})
    except BaseException:
        report()
    else:
        send({"state": state})
