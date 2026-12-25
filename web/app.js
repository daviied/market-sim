const $ = (s, r = document) => r.querySelector(s), $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const css = (v) => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const S = { accounts: [], id: +localStorage.acct || 0, snap: null, cfg: null, symbol: localStorage.sym || "SPY", interval: localStorage.iv || "1d", watch: [], playing: false, speed: localStorage.speed || "2" };

// ---------- helpers
async function api(path, body, method) {
  const r = await fetch("/api" + path, { method: method || (body ? "POST" : "GET"), headers: { "Content-Type": "application/json", "X-UI": "1" }, body: body && JSON.stringify(body) })
    .catch(() => { throw new Error("The server does not answer"); });
  const j = await r.json().catch(() => null);
  if (r.status === 401 && path !== "/login") { showLogin(); throw new Error("Log in first"); }
  if (!r.ok) throw new Error(typeof j?.detail === "string" ? j.detail : j?.detail?.[0]?.msg || "Error " + r.status);
  return j;
}
const op = (name, args = {}) => api(`/accounts/${S.id}/${name}`, args);
let toastT;
function toast(m, bad) { const t = $("#toast"); t.textContent = m; t.className = "show" + (bad ? " bad" : ""); clearTimeout(toastT); toastT = setTimeout(() => (t.className = ""), bad ? 6000 : 3000); }
const guard = (f) => async (...a) => { try { return await f(...a); } catch (e) { toast(e.message, true); } };
const usd = (v, d = 2) => (v == null ? "–" : (v < 0 ? "−$" : "$") + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }));
const price = (v) => usd(v, v != null && Math.abs(v) < 1 ? 4 : 2);
const pct = (v, sign = true) => (v == null ? "–" : (v < 0 ? "−" : sign ? "+" : "") + Math.abs(v * 100).toFixed(2) + "%");
const signed = (v) => (v > 0 ? "+" : "") + usd(v);
const cls = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
const qty = (v) => v?.toLocaleString("en-US", { maximumFractionDigits: 4 });
const big = (v) => (v == null ? "–" : "$" + Intl.NumberFormat("en-US", { notation: "compact", maximumFractionDigits: 1 }).format(v));
const TZ = "America/New_York";
const fmtD = new Intl.DateTimeFormat("en-CA", { timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit" });
const fmtDT = new Intl.DateTimeFormat("en-US", { timeZone: TZ, month: "short", day: "numeric", year: "numeric", hour: "numeric", minute: "2-digit" });
const fmtLong = new Intl.DateTimeFormat("en-US", { timeZone: TZ, weekday: "short", month: "short", day: "numeric", year: "numeric" });
const day = (t) => fmtD.format(t * 1000), when = (t) => fmtDT.format(t * 1000);
const parts = new Intl.DateTimeFormat("en-US", { timeZone: TZ, hourCycle: "h23", year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric" });
// The chart library shows UTC, so give it New York time as if it were UTC.
const etAsUtc = (t) => { const p = Object.fromEntries(parts.formatToParts(t * 1000).map((x) => [x.type, +x.value])); return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) / 1000; };
const STEPS = { "1d": "1 day", "1h": "1 hour", "15m": "15 min", "5m": "5 min", "1m": "1 min" };
const live = () => S.snap?.mode === "live";

// ---------- frame
const ICON = { portfolio: "M4 19V9m5 10V5m5 14v-7m5 7V8", trade: "M4 16l5-6 4 4 7-9M15 5h5v5", market: "M4 6h16M4 12h16M4 18h10", bots: "M7 9h10a2 2 0 012 2v6a2 2 0 01-2 2H7a2 2 0 01-2-2v-6a2 2 0 012-2zM12 9V5M9.5 14h.01M14.5 14h.01", orders: "M12 7v5l3 2M12 21a9 9 0 110-18 9 9 0 010 18z", settings: "M5 7h8M17 7h2M5 17h2M11 17h8M15 5v4M9 15v4" };
const VIEWS = { portfolio: ["Portfolio", viewPortfolio], trade: ["Trade", viewTrade], market: ["Market", viewMarket], bots: ["Bots", viewBots], orders: ["Orders", viewOrders], settings: ["Settings", viewSettings] };
const route = () => (VIEWS[location.hash.slice(1)] ? location.hash.slice(1) : "portfolio");
let charts = [], token = 0;
function drawNav() { $("#nav").innerHTML = Object.entries(VIEWS).map(([k, [n]]) => `<a href="#${k}" ${route() === k ? 'aria-current="page"' : ""}><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${ICON[k]}"/></svg>${n}</a>`).join(""); }
function drawTop() {
  $("#top").innerHTML = `<span class="brand">Market Sim</span>` + (S.accounts.length ? `<select id="acct" aria-label="Account">${S.accounts.map((a) => `<option value="${a.id}" ${a.id === S.id ? "selected" : ""}>${esc(a.name)} (${a.mode})</option>`).join("")}</select>` : "") + `<button id="newacct">New account</button>`;
  $("#acct")?.addEventListener("change", guard(async (e) => { stopPlay(); S.id = +e.target.value; localStorage.acct = S.id; await refresh(); render(); }));
  $("#newacct").onclick = newAccount;
}
function drawClock() {
  const s = S.snap, el = $("#clock");
  if (!s) return (el.innerHTML = "");
  if (live()) { el.dataset.k = ""; el.innerHTML = `<span class="when">${s.market_open ? "Market is open" : "Market is closed"}</span><span class="mut small">${s.market_open ? "Orders fill at the current price" : "Opens " + when(s.next_open) + " ET. Orders wait until then."}</span>`; return; }
  const label = s.step === "1d" ? fmtLong.format(s.clock * 1000) + ", after the close" : when(s.clock) + " ET";
  const key = s.id + s.step + S.playing;
  if (el.dataset.k === key) { $(".when", el).textContent = label; return; }
  el.dataset.k = key;
  const jump = s.step === "1d" ? [[1, "+1 day"], [5, "+1 week"], [21, "+1 month"], [252, "+1 year"]] : [[1, "+" + STEPS[s.step]], [Math.ceil(23400 / { "1h": 3600, "15m": 900, "5m": 300, "1m": 60 }[s.step]), "+1 day"]];
  el.innerHTML = `<span class="when">${label}</span>
    <label class="row small">Step <select id="step" ${S.playing ? "disabled" : ""}>${Object.entries(STEPS).map(([k, n]) => `<option value="${k}" ${k === s.step ? "selected" : ""}>${n}</option>`).join("")}</select></label>
    ${jump.map(([n, t]) => `<button class="btn" data-n="${n}" ${S.playing ? "disabled" : ""}>${t}</button>`).join("")}
    <button class="btn" id="goto" ${S.playing ? "disabled" : ""}>Go to date</button>
    <select id="speed" aria-label="Play speed"><option value="1">1 step/s</option><option value="2">2 steps/s</option><option value="10">10 steps/s</option><option value="max">Fastest</option></select>
    <button class="btn pri" id="play">${S.playing ? "Pause" : "Play"}</button>`;
  $("#speed").value = S.speed;
  $("#speed").onchange = (e) => (localStorage.speed = S.speed = e.target.value);
  $("#step").onchange = guard(async (e) => { try { S.snap = await op("step", { step: e.target.value }); } finally { el.dataset.k = ""; drawClock(); } S.interval = S.snap.step; tick(); });
  $$("[data-n]", el).forEach((b) => (b.onclick = guard(() => move({ steps: +b.dataset.n }))));
  $("#play").onclick = () => (S.playing ? stopPlay() : play());
  $("#goto").onclick = () => dialog(`<h1>Go to date</h1><form class="form" id="g"><label class="f">Date<input type="date" name="to" required min="${day(s.clock)}"></label><p class="mut small">Your orders and bots continue to operate on each step until this date.</p>${foot("Go")}</form>`, (d) => ($("#g", d).onsubmit = guard(async (e) => { e.preventDefault(); d.close(); await move({ to: e.target.to.value }); })));
}
let moving = false;
async function move(args) {
  if (moving) return;
  moving = true;
  const id = S.id;
  try {
    let left = args.steps;
    for (;;) {
      const r = await op("advance", args.to ? args : { steps: left });
      if (S.id !== id) return false;
      S.snap = r.snapshot; drawClock();
      if (r.reason === "end") { toast("This is the end of the available data"); return false; }
      if (r.reason !== "time") return true;
      if (left) left -= r.steps;
    }
  } finally { moving = false; if (S.id === id) await tick(); }
}
async function play() {
  S.playing = true; drawClock();
  while (S.playing) {
    const t = Date.now(), n = S.speed === "max" ? (S.snap.step === "1d" ? 21 : 60) : S.speed === "10" ? 5 : 1;
    try { if (!(await move({ steps: n }))) break; } catch (e) { toast(e.message, true); break; }
    const wait = S.speed === "max" ? 0 : (1000 * n) / +S.speed - (Date.now() - t);
    await new Promise((r) => setTimeout(r, Math.max(0, wait)));
  }
  stopPlay();
}
function stopPlay() { S.playing = false; drawClock(); }
async function refresh() {
  S.accounts = await api("/accounts");
  if (!S.accounts.some((a) => a.id === S.id)) S.id = S.accounts[0]?.id || 0;
  S.snap = S.id ? await op("snapshot") : null;
  $("#clock").dataset.k = ""; drawTop(); drawClock();
}
let onTick = null;
const tick = async () => { drawClock(); if (onTick) await onTick(); };
async function render() {
  charts.forEach((c) => c.remove()); charts = []; onTick = null;
  drawNav(); const my = ++token, v = $("#view");
  if (!S.snap && route() !== "settings") { v.innerHTML = `<div class="card empty"><h2>Make your first account</h2><p>Trade live with the real clock, or go back in time and move through history.</p><button class="btn pri" id="first">New account</button></div>`; $("#first").onclick = newAccount; return; }
  v.innerHTML = "";
  try { await VIEWS[route()][1](v, () => my === token); } catch (e) { if (my === token) { v.innerHTML = `<div class="card err">${esc(e.message)}</div>`; } }
}
function dialog(html, init) { const d = $("#dlg"); d.innerHTML = html; $$("[data-close]", d).forEach((b) => (b.onclick = () => d.close())); d.showModal(); d.scrollTop = 0; init?.(d); return d; }
const foot = (ok, extra = "") => `<div class="row sp"><div>${extra}</div><div class="row"><button type="button" class="btn" data-close>Cancel</button><button class="btn pri">${ok}</button></div></div>`;
function confirmBox(title, text, ok) { return new Promise((res) => { const d = dialog(`<h1>${esc(title)}</h1><p>${esc(text)}</p><form method="dialog" class="row" style="justify-content:flex-end"><button class="btn" value="">Cancel</button><button class="btn sell" value="1">${esc(ok)}</button></form>`); d.returnValue = ""; d.onclose = () => { d.onclose = null; res(d.returnValue === "1"); }; }); }

function newAccount() {
  dialog(`<h1>New account</h1><form class="form" id="na">
    <label class="f">Name<input name="name" maxlength="60" placeholder="My account"></label>
    <div class="seg" role="group" aria-label="Mode"><button type="button" data-m="live" aria-pressed="true">Live</button><button type="button" data-m="historic" aria-pressed="false">Historic</button></div>
    <p class="mut small" id="mh"></p>
    <div class="two"><label class="f">Start cash ($)<input name="cash" type="number" min="1" step="any" value="10000" required></label>
    <label class="f h">Start date<input name="start" type="date" value="2010-01-04"></label>
    <label class="f h">Time step<select name="step">${Object.entries(STEPS).map(([k, n]) => `<option value="${k}">${n}</option>`).join("")}</select><small id="sh"></small></label></div>
    <details><summary>Trading costs</summary><div class="two" style="margin-top:10px"><label class="f">Commission for each trade ($)<input name="commission" type="number" min="0" step="any" value="0"></label>
    <label class="f">Slippage (0.01%)<input name="slippage_bps" type="number" min="0" step="any" value="5"><small>5 = you pay 0.05% more than the market price</small></label></div></details>
    ${foot("Create")}</form>`, (d) => {
    let mode = "live"; const f = $("#na", d);
    const upd = () => {
      $$("[data-m]", d).forEach((b) => b.setAttribute("aria-pressed", b.dataset.m === mode)); $$(".h", d).forEach((x) => (x.hidden = mode === "live"));
      $("#mh", d).textContent = mode === "live" ? "Uses today's market and the real clock." : "Starts on a date in the past. You control the clock.";
      const e = S.cfg?.earliest?.[f.step.value]; $("#sh", d).textContent = f.step.value === "1d" ? "Decades of data" : e ? "Data from " + day(e) : "";
    };
    $$("[data-m]", d).forEach((b) => (b.onclick = () => { mode = b.dataset.m; upd(); })); f.step.onchange = upd; upd();
    f.onsubmit = guard(async (e) => {
      e.preventDefault();
      const a = await api("/accounts", { name: f.name.value || (mode === "live" ? "Live" : "From " + f.start.value.slice(0, 4)), mode, cash: +f.cash.value, start: mode === "live" ? null : f.start.value, step: mode === "live" ? "1d" : f.step.value, commission: +f.commission.value, slippage_bps: +f.slippage_bps.value });
      d.close(); stopPlay(); S.id = a.id; localStorage.acct = a.id; S.interval = a.step; await refresh(); render();
    });
  });
}

// ---------- charts
function mkChart(el, intraday) {
  const c = LightweightCharts.createChart(el, {
    autoSize: true, layout: { background: { color: "transparent" }, textColor: css("--ink2"), fontFamily: "system-ui, sans-serif", attributionLogo: true },
    grid: { vertLines: { visible: false }, horzLines: { color: css("--line") } }, rightPriceScale: { borderVisible: false },
    timeScale: { borderColor: css("--line"), timeVisible: intraday, minBarSpacing: 0.05 }, crosshair: { mode: 0 }, handleScroll: { vertTouchDrag: false },
  });
  charts.push(c); return c;
}
const uniq = (a) => a.filter((x, i) => !i || x.time !== a[i - 1].time);

// ---------- portfolio
async function viewPortfolio(v, ok) {
  v.innerHTML = `<section class="card"><div class="row sp"><div><span class="mut">Account value</span><div class="hero" id="eq"></div><div id="chg" class="num"></div></div><div class="stats" id="cash"></div></div></section>
    <section class="card"><div class="row sp"><h2>Account value over time</h2><button class="btn" id="csv">Download CSV</button></div><div class="legend" id="leg"></div><div class="chart" id="ec" role="img" aria-label="Line chart of the account value and the benchmark"></div></section>
    <section class="card"><h2>Positions</h2><div class="scroll" id="pos"></div></section>
    <section class="card" id="oosec"><h2>Open orders</h2><div class="scroll" id="oo"></div></section>
    <section class="card"><h2>Performance</h2><div class="stats" id="st"></div></section>`;
  let chart, a, b, data, key;
  const legend = (i) => {
    const n = data.time.length - 1, k = i ?? n;
    $("#leg").innerHTML = `<span>${data.time[k] ? day(data.time[k]) : ""}</span><span class="key" style="--c:var(--s1)">Account ${usd(data.equity[k])}</span>` + (data.benchmark ? `<span class="key" style="--c:var(--s2)">${data.benchmark_name === "SPY" ? "Same money in SPY" : "Same money in S&P 500"} ${usd(data.benchmark[k])}</span>` : "");
  };
  const head = () => {
    const s = S.snap, tot = s.equity - s.start_cash;
    $("#eq").textContent = usd(s.equity);
    $("#chg").innerHTML = `<span class="${cls(tot)}">${signed(tot)} (${pct(tot / s.start_cash)})</span> <span class="mut">total</span> · <span class="${cls(s.day_change)}">${signed(s.day_change)}</span> <span class="mut">${live() ? "today" : "last day"}</span>`;
    $("#cash").innerHTML = `<div><span>Cash</span><b>${usd(s.cash)}</b></div><div><span>Invested</span><b>${usd(s.equity - s.cash)}</b></div><div><span>Started with</span><b>${usd(s.start_cash)}</b></div>`;
    $("#pos").innerHTML = s.positions.length ? `<table><thead><tr><th>Stock<th class="r">Shares<th class="r">Price<th class="r hide-s">Average cost<th class="r">Value<th class="r">Gain</tr></thead><tbody>${s.positions.map((p) => `<tr><td><button class="link" data-sym="${esc(p.symbol)}">${esc(p.symbol)}</button><td class="r">${qty(p.qty)}<td class="r">${price(p.price)}<td class="r hide-s">${price(p.avg_cost)}<td class="r">${usd(p.value)}<td class="r ${cls(p.gain)}">${signed(p.gain)}<br><span class="small">${pct(p.gain_pct)}</span></tr>`).join("")}</tbody></table>` : `<p class="mut">You own no stocks. <a href="#trade">Go to Trade</a> or <a href="#bots">start a bot</a>.</p>`;
    $("#oosec").hidden = !s.orders.length; $("#oo").innerHTML = ordersTable(s.orders);
  };
  let busy = false;
  const load = async () => {
    head();
    if (busy) return; busy = true;
    try {
      const [e, st] = await Promise.all([api(`/accounts/${S.id}/equity`), api(`/accounts/${S.id}/stats`)]);
      if (!ok()) return;
      data = e;
      const span = e.time.at(-1) - e.time[0], intraday = span < 5 * 86400, k = String(intraday);
      if (k !== key) { chart?.remove(); charts = charts.filter((c) => c !== chart); chart = mkChart($("#ec"), intraday); key = k;
        b = chart.addLineSeries({ color: css("--s2"), lineWidth: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerRadius: 4 });
        a = chart.addLineSeries({ color: css("--s1"), lineWidth: 2, priceLineVisible: false, crosshairMarkerRadius: 4 });
        chart.subscribeCrosshairMove((p) => { const i = p.time == null ? null : data.idx.get(typeof p.time === "object" ? `${p.time.year}-${String(p.time.month).padStart(2, "0")}-${String(p.time.day).padStart(2, "0")}` : p.time); legend(i); }); }
      data.idx = new Map();
      const T = e.time.map((t, i) => { const x = intraday ? etAsUtc(t) : day(t); data.idx.set(x, i); return x; });
      const line = (y) => [...data.idx].map(([t, i]) => ({ time: t, value: y[i] }));
      a.setData(line(e.equity)); b.setData(e.benchmark ? line(e.benchmark) : []); chart.timeScale().fitContent(); legend();
      const x = (n, val, c = "") => `<div><span>${n}</span><b class="${c}">${val}</b></div>`;
      $("#st").innerHTML = x("Total return", pct(st.total_return), cls(st.total_return)) + x("SPY return", pct(st.benchmark_return)) + x("Return each year", pct(st.annual_return)) + x("Largest fall", pct(st.max_drawdown)) + x("Volatility", pct(st.volatility, false)) + x("Sharpe ratio", st.sharpe?.toFixed(2) ?? "–") + x("Trades", st.trades) + x("Winning sales", pct(st.win_rate, false)) + x("Realized gain", signed(st.realized)) + x("Dividends", usd(st.dividends)) + x("Commissions", usd(st.fees));
    } finally { busy = false; }
  };
  $("#csv").onclick = () => { const u = URL.createObjectURL(new Blob(["time,account,benchmark\n" + data.time.map((t, i) => `${new Date(t * 1000).toISOString()},${data.equity[i]},${data.benchmark?.[i] ?? ""}`).join("\n")], { type: "text/csv" })); Object.assign(document.createElement("a"), { href: u, download: "account.csv" }).click(); setTimeout(() => URL.revokeObjectURL(u), 1000); };
  onTick = load; await load();
}
const KIND = (o) => o.type === "market" ? "Market" : o.type === "limit" ? "Limit " + price(o.limit_price) : "Stop " + price(o.stop_price);
const ordersTable = (os, all) => os.length ? `<table><thead><tr><th>Stock<th>Order<th class="r">Amount${all ? '<th class="r">Fill price<th class="r">Gain' : ""}<th class="hide-s">Source<th>${all ? "Status" : ""}</tr></thead><tbody>${os.map((o) => `<tr><td><button class="link" data-sym="${esc(o.symbol)}">${esc(o.symbol)}</button><td><span class="${o.side === "buy" ? "up" : "down"}">${o.side === "buy" ? "Buy" : "Sell"}</span> ${KIND(o)}<span class="sub">${when(o.filled_ts || o.created_ts)}</span><td class="r">${o.qty ? qty(o.qty) : usd(o.notional)}${all ? `<td class="r">${price(o.fill_price)}<td class="r ${cls(o.realized)}">${o.realized == null ? "" : signed(o.realized)}` : ""}<td class="hide-s">${esc(o.source)}<td>${o.status === "open" ? `<button class="btn" data-cancel="${o.id}">Cancel</button>` : `${o.status[0].toUpperCase() + o.status.slice(1)}${o.reason && o.status !== "filled" ? `<span class="sub" title="${esc(o.reason)}">${esc(o.reason)}</span>` : ""}`}</tr>`).join("")}</tbody></table>` : `<p class="mut">No orders.</p>`;
document.addEventListener("click", guard(async (e) => {
  const s = e.target.closest?.("[data-sym]"), c = e.target.closest?.("[data-cancel]");
  if (s) { S.symbol = s.dataset.sym; localStorage.sym = S.symbol; if (route() === "trade") render(); else location.hash = "trade"; }
  if (c) { await op("cancel", { order_id: +c.dataset.cancel }); S.snap = await op("snapshot"); toast("Order cancelled"); tick(); }
}));

// ---------- trade
function searchBox(el, pick) {
  el.innerHTML = `<input type="search" placeholder="Search a stock or ETF" aria-label="Search a stock or ETF" autocomplete="off" autocapitalize="characters" spellcheck="false"><div class="hits" hidden></div>`;
  const i = $("input", el), h = $(".hits", el); let t, n = 0;
  i.oninput = () => { clearTimeout(t); t = setTimeout(guard(async () => { const q = i.value.trim(), my = ++n; if (!q) return (h.hidden = true); const r = await api("/search?q=" + encodeURIComponent(q)); if (my !== n) return; h.hidden = false; h.innerHTML = r.length ? r.map((x) => `<button data-p="${esc(x.symbol)}"><b>${esc(x.symbol)}</b><span class="mut">${esc(x.name)}</span></button>`).join("") : `<p class="mut" style="padding:10px 12px;margin:0">No match</p>`; }), 200); };
  i.onkeydown = (e) => { if (e.key === "Enter" && i.value.trim()) { n++; clearTimeout(t); pick($("[data-p]", h)?.dataset.p && !h.hidden ? $("[data-p]", h).dataset.p : i.value.trim().toUpperCase()); } if (e.key === "Escape") h.hidden = true; };
  h.onclick = (e) => { const b = e.target.closest("[data-p]"); if (b) pick(b.dataset.p); };
  i.onblur = () => setTimeout(() => (h.hidden = true), 200);
}
async function viewTrade(v, ok) {
  const sym = S.symbol; S.watch = await api("/watchlist"); if (!ok()) return;
  const chips = [...new Set([...S.snap.positions.map((p) => p.symbol), ...S.watch])];
  v.innerHTML = `<div class="search" id="sb"></div>${chips.length ? `<div class="chips">${chips.map((s) => `<button class="chip" data-sym="${esc(s)}">${esc(s)}</button>`).join("")}</div>` : ""}
    <div class="trade"><section class="card"><div class="row sp"><div><h1>${esc(sym)}</h1><span class="mut small" id="nm"></span></div><button class="btn" id="star" aria-pressed="${S.watch.includes(sym)}">${S.watch.includes(sym) ? "Remove from watchlist" : "Add to watchlist"}</button></div>
    <div class="row" style="margin:6px 0"><span class="hero" id="px">–</span><span id="pc" class="num"></span></div>
    <div class="row sp"><div class="legend" id="leg"></div><div class="seg" id="iv" role="group" aria-label="Bar size">${Object.entries(STEPS).map(([k, n]) => `<button data-i="${k}" aria-pressed="${k === S.interval}">${n}</button>`).join("")}</div></div>
    <div class="chart" id="pcg" role="img" aria-label="Price chart of ${esc(sym)}"></div><p class="mut small" id="cn"></p></section>
    <section class="card"><form class="form" id="ot"><div class="seg" id="side"><button type="button" data-s="buy" aria-pressed="true">Buy</button><button type="button" data-s="sell" aria-pressed="false">Sell</button></div>
    <div class="two"><label class="f">Amount in<select name="unit"><option value="notional">Dollars</option><option value="qty">Shares</option></select></label><label class="f">Amount<input name="amt" type="number" min="0" step="any" inputmode="decimal" required></label></div>
    <div class="chips" id="quick"></div>
    <label class="f">Order type<select name="type"><option value="market">Market</option><option value="limit">Limit</option><option value="stop">Stop</option></select></label>
    <label class="f" id="lp" hidden><span></span><input name="lim" type="number" min="0" step="any" inputmode="decimal"></label>
    <label class="f" id="tif" hidden>Valid<select name="tif"><option value="gtc">Until cancelled</option><option value="day">This day only</option></select></label>
    <details id="br"><summary>Automatic exit</summary><div class="two" style="margin-top:8px"><label class="f">Stop-loss (%)<input name="sl" type="number" min="0" max="99" step="any"></label><label class="f">Take-profit (%)<input name="tp" type="number" min="0" step="any"></label></div></details>
    <div class="mut small num" id="info"></div><button class="btn buy" id="go">Buy</button></form></section></div>`;
  searchBox($("#sb"), (s) => { S.symbol = s; localStorage.sym = s; render(); });
  $("#star").onclick = guard(async () => { await api("/watchlist/" + encodeURIComponent(sym), null, S.watch.includes(sym) ? "DELETE" : "PUT"); render(); });
  const f = $("#ot"); let side = "buy", q = null;
  const held = () => S.snap.positions.find((p) => p.symbol === sym);
  const upd = () => {
    const h = held(), typ = f.type.value;
    $$("[data-s]", f).forEach((b) => b.setAttribute("aria-pressed", b.dataset.s === side));
    $("#lp").hidden = $("#tif").hidden = typ === "market"; f.lim.required = typ !== "market"; $("#lp span").textContent = typ === "limit" ? `${side === "buy" ? "Highest" : "Lowest"} price you accept ($)` : `Order starts at price ($)`;
    $("#br").hidden = side === "sell"; const go = $("#go"); go.className = "btn " + side; go.textContent = (side === "buy" ? "Buy " : "Sell ") + sym; go.disabled = !q;
    const amt = +f.amt.value || 0, p = +f.lim.value || q?.price; let est = "";
    if (amt && p) est = f.unit.value === "qty" ? `About ${usd(amt * p)}` : `About ${qty(amt / p)} shares`;
    $("#info").innerHTML = `${est ? est + "<br>" : ""}Cash: ${usd(S.snap.cash)}<br>You own: ${h ? qty(h.qty) : 0} shares<br>${live() && S.snap.market_open ? "Fills at the current price." : "Market orders fill at the next open."}`;
    $("#quick").innerHTML = [25, 50, 100].map((x) => `<button type="button" class="chip" data-q="${x}">${x}% of ${side === "buy" ? "cash" : "position"}</button>`).join("");
  };
  f.oninput = upd; f.onclick = (e) => {
    const s = e.target.dataset?.s, k = +e.target.dataset?.q; if (s) { side = s; upd(); }
    if (k) { if (side === "buy") { f.unit.value = "notional"; f.amt.value = Math.floor(S.snap.cash * k) / 100; } else { f.unit.value = "qty"; f.amt.value = held() ? (k === 100 ? held().qty : +(held().qty * k / 100).toFixed(4)) : ""; } upd(); }
  };
  f.onsubmit = guard(async (e) => {
    e.preventDefault(); const go = $("#go"); go.disabled = true;
    try {
      const o = await op("order", { symbol: sym, side, [f.unit.value]: +f.amt.value, ...(f.type.value === "market" ? {} : { [f.type.value + "_price"]: +f.lim.value, tif: f.tif.value }), ...(side === "buy" && +f.sl.value ? { stop_loss_pct: f.sl.value / 100 } : {}), ...(side === "buy" && +f.tp.value ? { take_profit_pct: f.tp.value / 100 } : {}) });
      toast(o.status === "filled" ? `${side === "buy" ? "Bought" : "Sold"} ${qty(o.qty)} ${sym} at ${price(o.fill_price)}` : o.status === "open" ? "Order placed" : o.reason, o.status === "rejected"); f.amt.value = ""; S.snap = await op("snapshot");
    } finally { upd(); }
  });
  let chart, cs, vs, bars, key;
  const legend = (i) => { const k = i ?? bars.time.length - 1; if (k < 0) return ($("#leg").textContent = ""); $("#leg").innerHTML = `<span>${S.interval === "1d" ? day(bars.time[k]) : when(bars.time[k])}</span><span>O ${price(bars.open[k])}</span><span>H ${price(bars.high[k])}</span><span>L ${price(bars.low[k])}</span><span>C ${price(bars.close[k])}</span>`; };
  const loadChart = async () => {
    const intr = S.interval !== "1d";
    try { bars = await op("history", { symbol: sym, n: intr ? 600 : 5000, interval: S.interval }); $("#cn").textContent = bars.time.length ? "" : "No data for this bar size at this date."; }
    catch (e) { if (ok()) { bars = { time: [], open: [], high: [], low: [], close: [], volume: [] }; $("#cn").textContent = e.message; } }
    if (!ok()) return;
    if (key !== S.interval) {
      if (chart) { chart.remove(); charts = charts.filter((c) => c !== chart); }
      chart = mkChart($("#pcg"), intr); key = S.interval;
      cs = chart.addCandlestickSeries({ upColor: css("--upc"), downColor: css("--downc"), wickUpColor: css("--upc"), wickDownColor: css("--downc"), borderVisible: false, priceLineVisible: false });
      vs = chart.addHistogramSeries({ priceScaleId: "v", color: css("--line"), priceFormat: { type: "volume" }, lastValueVisible: false, priceLineVisible: false }); chart.priceScale("v").applyOptions({ scaleMargins: { top: 0.85, bottom: 0 }, visible: false }); cs.priceScale().applyOptions({ scaleMargins: { top: 0.08, bottom: 0.2 } });
      chart.subscribeCrosshairMove((p) => legend(p.time == null || p.logical == null ? null : Math.min(p.logical, bars.time.length - 1)));
      key = S.interval; loadChart.fit = true;
    }
    const T = bars.time.map((t) => (intr ? etAsUtc(t) : day(t)));
    cs.setData(uniq(T.map((t, i) => ({ time: t, open: bars.open[i], high: bars.high[i], low: bars.low[i], close: bars.close[i] }))));
    vs.setData(uniq(T.map((t, i) => ({ time: t, value: bars.volume[i] }))));
    if (loadChart.fit) { chart.timeScale().setVisibleLogicalRange({ from: Math.max(0, T.length - 130), to: T.length + 2 }); loadChart.fit = false; }
    legend();
  };
  const loadQuote = async () => { try { q = await op("quote", { symbol: sym }); if (!ok()) return; $("#px").textContent = price(q.price); $("#nm").textContent = q.name; $("#pc").innerHTML = q.change == null ? "" : `<span class="${cls(q.change)}">${pct(q.change)}</span> <span class="mut">1 day</span>`; } catch (e) { q = null; if (ok()) { $("#px").textContent = "–"; $("#nm").textContent = e.message; } } if (ok()) upd(); };
  $("#iv").onclick = guard(async (e) => { const i = e.target.dataset.i; if (!i) return; S.interval = localStorage.iv = i; $$("[data-i]").forEach((b) => b.setAttribute("aria-pressed", b.dataset.i === i)); await loadChart(); });
  let busy = false, lastChart = 0;
  onTick = async () => { if (busy) return upd(); busy = true; try { await loadQuote(); if (ok() && (!live() || Date.now() - lastChart > 60000)) { lastChart = Date.now(); await loadChart(); } } finally { busy = false; } };
  upd(); await onTick();
}

// ---------- market
const LISTS = { "@large": "Large companies", "@dow30": "Dow 30", "@etfs": "ETFs", "@all": "All downloaded" }, MOVERS = { day_gainers: "Top gainers", day_losers: "Top losers", most_actives: "Most active" };
async function viewMarket(v, ok) {
  let list = localStorage.list || "@large", sort = "change_1d", desc = true, my = 0;
  const opts = { ...(live() ? MOVERS : {}), ...LISTS }; if (!opts[list]) list = "@large";
  v.innerHTML = `<div class="search" id="sb"></div><section class="card"><div class="row sp"><label class="row">List <select id="ls">${Object.entries(opts).map(([k, n]) => `<option value="${k}" ${k === list ? "selected" : ""}>${n}</option>`).join("")}</select></label><span class="mut small" id="mn"></span></div><div class="scroll" id="mt"></div></section>`;
  searchBox($("#sb"), (s) => { S.symbol = s; localStorage.sym = s; location.hash = "trade"; });
  const COL = { price: "Price", change_1d: "1 day", change_1m: "1 month", change_1y: "1 year", dollar_volume: "$ traded each day" };
  const load = async () => {
    const n = ++my, mv = !!MOVERS[list]; $("#mn").textContent = "Loading… The first time can take a minute.";
    let r; try { r = mv ? await api("/movers/" + list) : await op("screen", { universe: list, sort, desc, limit: 200 }); } catch (e) { if (n === my && ok()) { $("#mn").textContent = ""; $("#mt").innerHTML = `<p class="err">${esc(e.message)}</p>`; } return; }
    if (n !== my || !ok()) return;
    $("#mn").textContent = mv ? "Today's market" : "Prices at the last close" + (list !== "@all" ? ". Current members of the list." : "");
    const cols = mv ? ["price", "change_1d", "dollar_volume"] : Object.keys(COL);
    $("#mt").innerHTML = r.length ? `<table><thead><tr><th>Stock${cols.map((c) => `<th class="r ${c === "change_1y" || c === "dollar_volume" ? "hide-s" : ""}">${mv ? COL[c] : `<button class="link" data-c="${c}">${COL[c]}${c === sort ? (desc ? " ↓" : " ↑") : ""}</button>`}`).join("")}</tr></thead><tbody>${r.map((x) => `<tr><td><button class="link" data-sym="${esc(x.symbol)}">${esc(x.symbol)}</button><span class="sub">${esc(x.name)}</span>${cols.map((c) => c === "price" ? `<td class="r">${price(x[c])}` : c === "dollar_volume" ? `<td class="r hide-s">${big(x[c])}` : `<td class="r ${c === "change_1y" ? "hide-s" : ""} ${cls(x[c])}">${pct(x[c])}`).join("")}</tr>`).join("")}</tbody></table>` : `<p class="mut">No stocks. ${list === "@all" ? 'Download the market in <a href="#settings">Settings</a>.' : ""}</p>`;
  };
  $("#ls").onchange = (e) => { list = localStorage.list = e.target.value; load(); };
  $("#mt").onclick = (e) => { const c = e.target.dataset?.c; if (c) { desc = c === sort ? !desc : true; sort = c; load(); } };
  let last = S.snap.clock; onTick = async () => { if (!live() && !S.playing && S.snap.clock !== last) { last = S.snap.clock; await load(); } };
  await load();
}

// ---------- orders
async function viewOrders(v, ok) {
  v.innerHTML = `<section class="card"><h2>Orders</h2><div class="scroll" id="o"></div></section>`;
  onTick = async () => { const r = await api(`/accounts/${S.id}/orders?limit=300`); if (ok()) $("#o").innerHTML = ordersTable(r, true); }; await onTick();
}

// ---------- bots
const SAMPLE = `# This function runs after each bar. Orders fill at the next open.
def on_bar(ctx):
    symbol = "SPY"
    close = ctx.history(symbol, 200).close
    if len(close) < 200:
        return
    if close[-1] > sma(close, 200):
        ctx.target_pct(symbol, 1.0)   # 100% of the account
    else:
        ctx.target_pct(symbol, 0)     # sell all
`;
async function viewBots(v, ok) {
  v.innerHTML = `<div class="row"><button class="btn pri" data-new="preset">Add preset strategy</button><button class="btn" data-new="rules">Add rules</button><button class="btn" data-new="python">Add Python bot</button></div>
    <section class="card"><h2>Bots in this account</h2><div id="bl"></div></section>
    <section class="card"><h2>Bot log</h2><div class="log" id="lg"></div></section>
    <section class="card"><h2>Python on another computer</h2><p>Your strategy can also run on your own computer and trade in this account. See <a href="#settings">Settings</a> for the key and an example.</p></section>`;
  let bots = [];
  const desc = (b) => b.kind === "preset" ? `${S.cfg.strategies.presets[b.config.preset]?.name}: ${b.config.params.symbols || b.config.params.targets}` : b.kind === "rules" ? `${b.config.rules.length} rule${b.config.rules.length > 1 ? "s" : ""}: ${b.config.symbols}` : "Python code";
  onTick = async () => {
    const [b, l] = await Promise.all([api(`/accounts/${S.id}/bots`), api(`/accounts/${S.id}/log`)]); if (!ok()) return; bots = b;
    $("#bl").innerHTML = b.length ? `<table><tbody>${b.map((x) => `<tr><td><b>${esc(x.name)}</b> <span class="tag ${x.enabled ? "on" : x.error ? "err" : ""}">${x.enabled ? "On" : x.error ? "Stopped by an error" : "Off"}</span><div class="mut small">${esc(desc(x))}</div>${x.error ? `<div class="err small">${esc(x.error)}</div>` : ""}<div class="row" style="margin-top:8px"><button class="btn" data-a="${x.enabled ? "stop" : "start"}" data-b="${x.id}">${x.enabled ? "Stop" : "Start"}</button><button class="btn" data-a="run" data-b="${x.id}">Run now</button><button class="btn" data-a="edit" data-b="${x.id}">Edit</button><button class="btn bad" data-a="delete" data-b="${x.id}">Delete</button></div></tr>`).join("")}</tbody></table>` : `<p class="mut">No bots. A bot trades for you each time the clock moves${live() ? "" : ". Add one, then press Play or Go to date"}.</p>`;
    $("#lg").innerHTML = l.length ? l.map((x) => `<div><span class="mut">${when(x.ts)} ${esc(x.name || "API")}:</span> ${esc(x.msg)}</div>`).join("") : `<p class="mut">No messages.</p>`;
  };
  v.onclick = guard(async (e) => {
    const n = e.target.dataset?.new, a = e.target.dataset?.a, id = +e.target.dataset?.b;
    if (n) return editBot({ kind: n });
    if (!a) return; const b = bots.find((x) => x.id === id);
    if (a === "edit") return editBot(b);
    if (a === "delete" && !(await confirmBox("Delete this bot?", `"${b.name}" and its log go away. The positions stay.`, "Delete"))) return;
    await api(`/accounts/${S.id}/bots/${id}/${a}`, {}); if (a === "run") toast("The bot ran one time"); S.snap = await op("snapshot"); tick();
  });
  await onTick();
}
function editBot(b) {
  const sch = S.cfg.strategies, edit = !!b.id, cfg = b.config || {};
  if (b.kind === "python" && !S.cfg.python) return dialog(`<h1>Python bots need a password</h1><p>Python bots run code on your server. Set <code>APP_PASSWORD</code> in the Docker Compose file, then start the container again.</p><p>Python on another computer operates without this.</p><div class="row" style="justify-content:flex-end"><button class="btn" data-close>Close</button></div>`);
  let rules = structuredClone(cfg.rules || [{ when: [{ left: { ind: "rsi", n: 14 }, op: "<", right: { ind: "value", value: 30 } }], side: "buy", size_type: "pct_cash", size: 25, stop_loss: 8, take_profit: null }, { when: [{ left: { ind: "rsi", n: 14 }, op: ">", right: { ind: "value", value: 65 } }], side: "sell", size_type: "pct_position", size: 100 }]);
  let preset = cfg.preset || "sma_cross", cm;
  const field = (f, val) => `<label class="f">${f.label}${f.type === "bool" ? `<select name="p_${f.key}"><option value="1" ${val ? "selected" : ""}>Yes</option><option value="" ${val ? "" : "selected"}>No</option></select>` : `<input name="p_${f.key}" ${f.type === "int" || f.type === "float" ? `type="number" step="${f.type === "int" ? 1 : "any"}" min="${f.min}" max="${f.max}"` : ""} value="${esc(val)}" required>`}${f.help ? `<small>${esc(f.help)}</small>` : ""}</label>`;
  const presetForm = () => { const p = sch.presets[preset], ps = cfg.preset === preset ? cfg.params : {}; return `<p class="mut">${esc(p.about)}</p><div class="two">${p.fields.map((f) => field(f, ps[f.key] ?? f.default)).join("")}</div>`; };
  const opnd = (o, path) => `<select data-r="${path}.ind" aria-label="Item">${Object.entries(sch.operands).map(([k, x]) => `<option value="${k}" ${o.ind === k ? "selected" : ""}>${x.label}</option>`).join("")}</select>${sch.operands[o.ind].n ? `<input type="number" min="1" max="500" data-r="${path}.n" value="${o.n ?? sch.operands[o.ind].n}" aria-label="Period (bars)">` : o.ind === "value" ? `<input type="number" step="any" data-r="${path}.value" value="${o.value ?? ""}" aria-label="Number" required>` : ""}`;
  const rulesForm = () => rules.map((r, i) => `<div class="rule"><div class="row sp"><b>Rule ${i + 1}</b>${rules.length > 1 ? `<button type="button" class="btn bad" data-x="del.${i}">Remove</button>` : ""}</div>
    ${r.when.map((c, j) => `<div class="cond"><span>${j ? "and" : "If"}</span>${opnd(c.left, `${i}.when.${j}.left`)}<select data-r="${i}.when.${j}.op" aria-label="Comparison">${Object.entries(sch.ops).map(([k, n]) => `<option value="${esc(k)}" ${c.op === k ? "selected" : ""}>${n}</option>`).join("")}</select>${opnd(c.right, `${i}.when.${j}.right`)}${r.when.length > 1 ? `<button type="button" class="btn" data-x="delc.${i}.${j}" aria-label="Remove condition">✕</button>` : ""}</div>`).join("")}
    <div><button type="button" class="btn" data-x="addc.${i}">Add condition</button></div>
    <div class="cond"><span>then</span><select data-r="${i}.side" aria-label="Action"><option value="buy" ${r.side === "buy" ? "selected" : ""}>buy</option><option value="sell" ${r.side === "sell" ? "selected" : ""}>sell</option></select><input type="number" min="0" step="any" data-r="${i}.size" value="${r.size}" aria-label="Size" required><select data-r="${i}.size_type" aria-label="Size unit">${Object.entries(sch.sizes).filter(([k]) => r.side === "sell" || k !== "pct_position").map(([k, n]) => `<option value="${k}" ${r.size_type === k ? "selected" : ""}>${n}</option>`).join("")}</select></div>
    ${r.side === "buy" ? `<div class="cond"><label>Stop-loss % <input type="number" min="0" max="99" step="any" data-r="${i}.stop_loss" value="${r.stop_loss ?? ""}"></label><label>Take-profit % <input type="number" min="0" step="any" data-r="${i}.take_profit" value="${r.take_profit ?? ""}"></label><label><input type="checkbox" data-r="${i}.add" ${r.add ? "checked" : ""}> Buy more when already owned</label></div>` : ""}</div>`).join("") + `<div><button type="button" class="btn" data-x="add">Add rule</button></div>`;
  const body = { preset: () => `<label class="f">Strategy<select name="preset">${Object.entries(sch.presets).map(([k, p]) => `<option value="${k}" ${k === preset ? "selected" : ""}>${p.name}</option>`).join("")}</select></label><div id="pf">${presetForm()}</div>`,
    rules: () => `<label class="f">Symbols<input name="symbols" value="${esc(cfg.symbols || "SPY, AAPL, MSFT")}" required><small>Symbols with commas, or a list: @dow30 @large @etfs</small></label><div class="form" id="rf">${rulesForm()}</div>`,
    python: () => `<textarea name="code" aria-label="Python code">${esc(cfg.code || SAMPLE)}</textarea><p class="mut small">Available: <code>ctx.history, ctx.price, ctx.buy, ctx.sell, ctx.target_pct, ctx.positions, ctx.cash, ctx.equity, ctx.now, ctx.screen, ctx.state, ctx.log</code>, and <code>sma, ema, rsi, macd, bollinger</code>. You can import numpy and pandas.</p>` }[b.kind]();
  dialog(`<h1>${edit ? "Edit" : "New"} ${{ preset: "strategy", rules: "rules", python: "Python bot" }[b.kind]}</h1><form class="form" id="bf"><div class="two"><label class="f">Name<input name="name" maxlength="60" value="${esc(b.name || "")}" placeholder="Optional"></label><label class="f">Check after each<select name="interval">${Object.entries(STEPS).map(([k, n]) => `<option value="${k}" ${(b.interval || S.snap.step) === k ? "selected" : ""}>${n}</option>`).join("")}</select><small>${live() ? "1 day: checks after the close, trades at the next open" : "Not shorter than the time step of the account"}</small></label></div>${body}${foot(edit ? "Save" : "Add and start")}</form>`, (d) => {
    const f = $("#bf", d);
    if (b.kind === "preset") f.preset.onchange = () => { preset = f.preset.value; $("#pf").innerHTML = presetForm(); };
    if (b.kind === "python") { cm = CodeMirror.fromTextArea(f.code, { mode: "python", lineNumbers: true, indentUnit: 4, extraKeys: { Tab: (c) => c.execCommand("insertSoftTab") } }); setTimeout(() => cm.refresh(), 50); }
    if (b.kind === "rules") {
      const set = (el) => { const p = el.dataset.r.split("."), k = p.pop(); let o = rules; for (const x of p) o = o[x]; o[k] = el.type === "checkbox" ? el.checked : el.type === "number" ? (el.value === "" ? null : +el.value) : el.value; return k; };
      const redraw = () => ($("#rf").innerHTML = rulesForm());
      $("#rf").oninput = (e) => { if (e.target.dataset.r && e.target.tagName === "INPUT") set(e.target); };
      $("#rf").onchange = (e) => { if (!e.target.dataset.r) return; const k = set(e.target); if (k === "ind") { const p = e.target.dataset.r.split("."); p.pop(); let o = rules; for (const x of p) o = o[x]; delete o.n; } if (k === "side") { const r = rules[+e.target.dataset.r.split(".")[0]]; r.size_type = r.side === "sell" ? "pct_position" : "pct_cash"; r.size = r.side === "sell" ? 100 : 25; } if (k === "ind" || k === "side") redraw(); };
      $("#rf").onclick = (e) => { const x = e.target.dataset?.x?.split("."); if (!x) return; const c = () => ({ left: { ind: "price" }, op: ">", right: { ind: "sma", n: 50 } }); if (x[0] === "add") rules.push({ when: [c()], side: "buy", size_type: "pct_cash", size: 25 }); if (x[0] === "del") rules.splice(+x[1], 1); if (x[0] === "addc") rules[+x[1]].when.push(c()); if (x[0] === "delc") rules[+x[1]].when.splice(+x[2], 1); redraw(); };
    }
    f.onsubmit = guard(async (e) => {
      e.preventDefault(); let config;
      if (b.kind === "preset") config = { preset, params: Object.fromEntries(sch.presets[preset].fields.map((x) => { const el = f["p_" + x.key]; return [x.key, x.type === "bool" ? !!el.value : x.type === "int" || x.type === "float" ? +el.value : el.value]; })) };
      if (b.kind === "rules") config = { symbols: f.symbols.value, rules };
      if (b.kind === "python") config = { code: cm.getValue() };
      await api(`/accounts/${S.id}/bots${edit ? "/" + b.id : ""}`, { kind: b.kind, name: f.name.value, interval: f.interval.value, config, enabled: edit ? !!b.enabled || !!b.error : true }, edit ? "PUT" : "POST");
      d.close(); toast(edit ? "Saved" : live() ? "The bot is on" : "The bot is on. Press Play to move the clock."); tick();
    });
  });
}

// ---------- settings
async function viewSettings(v, ok) {
  const c = (S.cfg = await api("/config")); if (!ok()) return; const a = S.snap;
  const code = `from marketsim import Client, sma

def on_bar(ctx):
    close = ctx.history("SPY", 200).close
    if len(close) == 200:
        ctx.target_pct("SPY", 1.0 if close[-1] > sma(close, 200) else 0)

sim = Client("${location.origin}", api_key="YOUR KEY")
acct = sim.create_account("SMA test", start="2005-01-03", cash=10000)
print(acct.run(on_bar, until="2015-01-02"))`;
  v.innerHTML = `<section class="card"><h2>Python API</h2><p>1. Download <a href="/client/marketsim.py" download>marketsim.py</a> and put it next to your script. It needs no other packages.</p><p>2. ${S.pw ? "Make a key." : "This app has no password, so a key is not necessary."}</p>
    <form class="row" id="kf"><input name="name" placeholder="Key name" maxlength="40" aria-label="Key name"><button class="btn">Make key</button></form><div id="nk"></div>
    ${c.keys.length ? `<table><tbody>${c.keys.map((k) => `<tr><td>${esc(k.name)}<span class="sub">${k.last_used ? "Last used " + when(k.last_used) : "Not used"}</span><td class="r"><button class="btn bad" data-dk="${k.id}">Delete</button></tr>`).join("")}</tbody></table>` : ""}
    <p style="margin-top:12px">3. Run a strategy:</p><pre>${esc(code)}</pre><p class="mut small">For a live account: <code>sim.account("Live").run(on_bar, every=60)</code></p></section>
    <section class="card"><h2>Market data</h2><div class="stats"><div><span>US stocks and ETFs in the list</span><b>${c.symbols.toLocaleString()}</b></div><div><span>With saved price history</span><b>${c.cached.toLocaleString()}</b></div><div><span>Disk use</span><b>${(c.disk / 1e6).toFixed(0)} MB</b></div></div>
    <p style="margin-top:12px">The app downloads a stock when you open it. To scan the full market (@all), download all daily history one time. This takes hours and continues in the background.</p><div id="bk"></div></section>
    <section class="card"><h2>Alpaca key (optional)</h2><p>A free <a href="https://alpaca.markets/" target="_blank" rel="noopener">Alpaca</a> account gives an official source for live prices, and minute data from 2016.</p>${c.alpaca ? `<p><span class="tag on">Connected</span></p>` : ""}${c.alpaca_env ? `<p class="mut">Set in Docker Compose.</p>` : `<form class="form" id="al"><div class="two"><label class="f">Key ID<input name="key" autocomplete="off"></label><label class="f">Secret key<input name="secret" type="password" autocomplete="off"></label></div><div class="row"><button class="btn">Save</button>${c.alpaca ? `<button type="button" class="btn bad" id="ar">Remove key</button>` : ""}</div></form>`}</section>
    ${a ? `<section class="card"><h2>Account "${esc(a.name)}"</h2><button class="btn bad" id="da">Delete account</button></section>` : ""}
    <section class="card small mut"><p>For learning only. No real money and no real orders. Prices can be late or wrong.</p><p>Charts: <a href="https://www.tradingview.com/" target="_blank" rel="noopener">TradingView Lightweight Charts™</a>.</p>${S.pw ? `<button class="btn" id="lo">Log out</button>` : ""}</section>`;
  const bulk = (b) => { $("#bk").innerHTML = b.running ? `<progress max="${b.total || 1}" value="${b.done}"></progress><div class="row sp"><span class="num small">${b.done.toLocaleString()} of ${b.total.toLocaleString()}${b.error ? " · " + esc(b.error) : ""}</span><button class="btn" data-bk="">Pause</button></div>` : `<div class="row"><button class="btn" data-bk="1">Download all stocks</button><span class="err small">${esc(b.error || "")}</span></div>`; };
  bulk(c.bulk);
  $("#bk").onclick = guard(async (e) => { const b = e.target.dataset?.bk; if (b != null) bulk(await api("/config/bulk", { run: !!b })); });
  const poll = setInterval(async () => { if (!ok()) return clearInterval(poll); if ($("#bk progress")) api("/config").then((x) => ok() && bulk(x.bulk)).catch(() => {}); }, 3000);
  $("#kf").onsubmit = guard(async (e) => { e.preventDefault(); const r = await api("/keys", { name: e.target.name.value }); $("#nk").innerHTML = `<p>Copy this key now. The app does not show it again.</p><pre>${esc(r.key)}</pre>`; });
  $$("[data-dk]").forEach((b) => (b.onclick = guard(async () => { await api("/keys/" + b.dataset.dk, null, "DELETE"); render(); })));
  if ($("#al")) $("#al").onsubmit = guard(async (e) => { e.preventDefault(); await api("/config/alpaca", { key: e.target.key.value, secret: e.target.secret.value }); toast("Saved"); render(); });
  if ($("#ar")) $("#ar").onclick = guard(async () => { await api("/config/alpaca", { key: "", secret: "" }); render(); });
  if ($("#lo")) $("#lo").onclick = async () => { await api("/logout", {}); location.reload(); };
  if ($("#da")) $("#da").onclick = guard(async () => { if (!(await confirmBox("Delete this account?", `"${a.name}", its orders and its bots go away. You cannot undo this.`, "Delete"))) return; stopPlay(); await api("/accounts/" + a.id, null, "DELETE"); S.id = 0; await refresh(); location.hash = "portfolio"; render(); });
}

// ---------- start
function showLogin() {
  stopPlay(); $("#top").innerHTML = `<span class="brand">Market Sim</span>`; $("#nav").innerHTML = ""; $("#clock").innerHTML = ""; onTick = null; token++;
  $("#view").innerHTML = `<form class="card form" id="lf" style="max-width:340px;width:100%;margin:8vh auto"><h1>Log in</h1><label class="f">Password<input type="password" name="p" autocomplete="current-password" required autofocus></label><button class="btn pri">Log in</button></form>`;
  $("#lf").onsubmit = guard(async (e) => { e.preventDefault(); await api("/login", { password: e.target.p.value }); start(); });
}
async function start() {
  const s = await api("/session"); S.pw = s.password; $("#demo").hidden = !s.demo; drawTop();
  if (!s.ok) return showLogin();
  S.cfg = await api("/config"); await refresh(); if (S.snap && !live()) S.interval = S.snap.step; render();
}
window.addEventListener("hashchange", render);
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", render);
setInterval(async () => { if (document.hidden || !live() || !S.snap || $("#lf")) return; try { S.snap = await op("snapshot"); await tick(); } catch { /* next time */ } }, 10000);
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
start().catch((e) => toast(e.message, true));
