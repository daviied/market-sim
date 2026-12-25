"""Compare moving averages in historic mode. Put marketsim.py in this folder first (Settings > Python API).

    python sma_backtest.py http://192.168.1.10:3020 ms_yourkey
"""
import sys

from marketsim import Client, sma

sim = Client(sys.argv[1], api_key=sys.argv[2] if len(sys.argv) > 2 else None)


def strategy(n):
    def on_bar(ctx):
        close = ctx.history("SPY", n).close
        if len(close) == n:
            ctx.target_pct("SPY", 1.0 if close[-1] > sma(close, n) else 0)
    return on_bar


for n in (50, 100, 200):
    acct = sim.create_account(f"SMA {n}", start="2005-01-03", cash=10000)
    r = acct.run(strategy(n), until="2015-01-02")
    print(f"SMA {n:3}: return {r['total_return']:7.1%}  SPY {r['benchmark_return']:7.1%}  "
          f"largest fall {r['max_drawdown']:6.1%}  trades {r['trades']}")
