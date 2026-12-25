# Market Sim

Trade the real US stock market with fake money. Web app for desktop and mobile, with a Python API.

- **Live mode:** real clock, current prices, orders fill in market hours.
- **Historic mode:** start on a date in the past and move the clock. Time steps: 1 day, 1 hour, 15, 5 or 1 minute.
- **Bots in the app:** 7 preset strategies, a rule builder, and a Python editor.
- **Python on another computer:** one client file, no other packages. The same strategy code runs in the app.
- Market, limit and stop orders, stop-loss and take-profit, fractional shares, dividends, splits, slippage, comparison with SPY.

## Install (CasaOS)

1. App Store > Custom Install > Import. Paste [`docker-compose.yml`](docker-compose.yml).
2. Change `APP_PASSWORD`. Install. Open `http://<server>:3020`.
3. To install it as an app: use the browser menu > **Install app** / **Add to Home Screen**. Browsers require HTTPS for a full
   install, so open it through your HTTPS domain.

Other Docker servers: change the volume path, then `docker compose up -d`.

GitHub Actions tests and builds the image (amd64, arm64) after each push to `main`.

## Python API

Download `marketsim.py` in **Settings**, or:

```bash
pip install git+https://github.com/daviied/market-sim
```

```python
from marketsim import Client, sma

def on_bar(ctx):
    close = ctx.history("SPY", 200).close
    if len(close) == 200:
        ctx.target_pct("SPY", 1.0 if close[-1] > sma(close, 200) else 0)

sim = Client("http://192.168.1.10:3020", api_key="ms_...")          # make the key in Settings
acct = sim.create_account("SMA test", start="2005-01-03", cash=10000)
print(acct.run(on_bar, until="2015-01-02"))                         # historic

sim.account("Live").run(on_bar, every=60)                           # live: runs until you stop it
```

| `ctx` / account | |
|---|---|
| `history(symbol, n, interval)` | Last n bars: `.open .high .low .close .volume .time`, `.to_pandas()` |
| `buy(symbol, qty= / notional= / pct=, limit=, stop=, stop_loss_pct=, take_profit_pct=)` | `pct=0.1` is 10% of the account |
| `sell(symbol, qty=)` | Without `qty`: the full position |
| `target_pct(symbol, pct)` | Buy or sell to reach this part of the account |
| `price(symbol)`, `positions`, `position(symbol)`, `orders`, `cash`, `equity`, `now` | State at the account's clock |
| `screen(universe, sort, limit, min_price, min_dollar_volume)` | Rank many stocks. `@all` = all downloaded |
| `state` | Dictionary that stays between bars |
| `advance(steps)`, `stats()`, `equity_curve()`, `set_step(step)`, `delete()` | Remote client only |

Indicators: `sma, ema, rsi, macd, bollinger`. Example: [`examples/sma_backtest.py`](examples/sma_backtest.py).

Other languages: `POST /api/accounts/{id}/{snapshot|history|quote|order|cancel|screen|advance}` with JSON and
`Authorization: Bearer <key>`.

## Data

| Source | Use | Limits |
|---|---|---|
| Yahoo Finance (no key) | Daily history, dividends, splits, live prices, recent minute data | Unofficial: it can change or refuse requests. 1 min: 29 days. 5 and 15 min: 59 days. 1 hour: 2 years. |
| Alpaca (optional free key) | Live prices, minute data from 2016 | Free live prices come from one exchange (IEX). |
| Nasdaq Trader | List of all US stocks and ETFs | |

A stock is downloaded when you open it, then it stays in `/data`. **Settings > Download all stocks** gets daily history for the
full market (hours, approximately 1 to 2 GB). Only `@all` scans need this.

## Know the limits of a simulation

- Most delisted companies are missing, and `@dow30` / `@large` are current members. Tests on old dates look better than reality.
- Old prices are split-adjusted: Apple in 1990 shows less than $1.
- Orders do not move the price. Very large orders in small stocks are not realistic.
- Historic orders fill at the next bar. If a bar reaches the stop-loss and the take-profit, the stop-loss is used.
- No short sales, options, interest or taxes.

## Security

- Set `APP_PASSWORD`. Without it, anyone on your network can use the app, and Python bots in the app are off.
- Python bots run in a separate process, but it is **not a sandbox**: the code can read the app's data folder. Only paste code you trust.

## Development

```bash
pip install -r requirements.txt pytest && python -m pytest
```

```bash
MARKETSIM_PROVIDER=demo PYTHONPATH=client uvicorn app.main:app --port 3020
```

`MARKETSIM_PROVIDER=demo` uses simulated prices (no internet). To reset prices only, delete `/data/market.db*`. Accounts are in `/data/app.db`.
