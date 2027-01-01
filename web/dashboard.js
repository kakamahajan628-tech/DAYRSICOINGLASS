"use strict";
const $ = id => document.getElementById(id);

let snapshot = { coins: [], gainers: [], onchain: {}, squeezes: {}, paper: {}, sources: {} };
let historyCache = {};
let activeTab = "watchlist";
let setupFilter = "ALL";
let sqFilter = "ALL";
let colPreset = "ALL";
let searchQ = "";
let sortKey = "_rank";
let sortDir = 1;
let drawerCoin = null;

// Exact 25-column Watchlist order matching Excel reports.py
const WL_COLS = [
  { k: "symbol", label: "Coin", sticky: true, g: "ALL" },
  { k: "_setup", label: "Setup", g: "ALL" },
  { k: "price", label: "Price", g: "ALL" },
  { k: "peak", label: "Peak", g: "RSI" },
  { k: "day_gain", label: "Day %", g: "ALL" },
  { k: "from_peak", label: "Peak %", g: "ALL" },
  { k: "vol_x", label: "Vol x", g: "ALL" },
  { k: "rsi_1h", label: "RSI 1H", g: "RSI" },
  { k: "rsi_4h", label: "RSI 4H", g: "RSI" },
  { k: "rsi_1d", label: "RSI 1D", g: "RSI" },
  { k: "rsi_1w", label: "RSI 1W", g: "RSI" },
  { k: "mfi_1d", label: "MFI 1D", g: "RSI" },
  { k: "mfi_1w", label: "MFI 1W", g: "RSI" },
  { k: "oi_usd", label: "OI", g: "SQUEEZE" },
  { k: "mcap", label: "MCap", g: "SQUEEZE" },
  { k: "fdv", label: "FDV", g: "SQUEEZE" },
  { k: "spot_vol", label: "Spot Vol", g: "SQUEEZE" },
  { k: "fut_vol", label: "Fut Vol", g: "SQUEEZE" },
  { k: "oi_mcap", label: "OI/MCap", g: "SQUEEZE" },
  { k: "_supply", label: "Supply", g: "SQUEEZE" },
  { k: "funding_rate", label: "Fund %", g: "SQUEEZE" },
  { k: "prem_pct", label: "Prem %", g: "SQUEEZE" },
  { k: "top10_pct", label: "Top10 %", g: "SQUEEZE" },
  { k: "_src", label: "Source", g: "ALL" },
  { k: "_age", label: "Age", g: "ALL" },
];

function visibleCols() {
  if (colPreset === "ALL") return WL_COLS;
  return WL_COLS.filter(c => c.g === "ALL" || c.g === colPreset);
}

function fmtUsd(v) {
  if (v == null || isNaN(v)) return "—";
  const n = Number(v);
  if (n >= 1e9) return "$" + (n / 1e9).toFixed(2) + "B";
  if (n >= 1e6) return "$" + (n / 1e6).toFixed(1) + "M";
  if (n >= 1e3) return "$" + (n / 1e3).toFixed(0) + "K";
  return "$" + n.toFixed(0);
}
function fmtPrice(v) {
  if (v == null || isNaN(v)) return "—";
  const n = Number(v);
  if (n >= 1000) return "$" + n.toLocaleString("en-US", { maximumFractionDigits: 2 });
  if (n >= 1) return "$" + n.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
  if (n >= 0.01) return "$" + n.toFixed(5);
  return "$" + n.toFixed(7);
}
function fmtPct(v, d = 1) {
  if (v == null || isNaN(v)) return "—";
  const p = Number(v) * 100;
  return (p >= 0 ? "+" : "") + p.toFixed(d) + "%";
}
function fmtFund(v, fiH) {
  if (v == null || isNaN(v)) return "—";
  const p = Number(v) * 100;
  const base = (p >= 0 ? "+" : "") + p.toFixed(3) + "%";
  return (fiH && Number(fiH) < 8) ? `${base} (${fiH}h)` : base;
}
function fmtRate(v, chg) {
  const b = fmtUsd(v);
  if (b === "—" || chg == null || isNaN(chg)) return b;
  const p = Number(chg) * 100;
  return `${b} (${p >= 0 ? "+" : ""}${p.toFixed(0)}%)`;
}
function fmtSupply(c, m) {
  const fn = x => {
    if (x == null || isNaN(x) || x <= 0) return null;
    const v = Number(x);
    if (v >= 1e9) return (v / 1e9).toFixed(2) + "B";
    if (v >= 1e6) return (v / 1e6).toFixed(1) + "M";
    if (v >= 1e3) return (v / 1e3).toFixed(0) + "K";
    return v.toFixed(0);
  };
  const a = fn(c), b = fn(m);
  return a && b ? `${a}/${b}` : (a || b || "—");
}
function fmtAge(iso) {
  if (!iso) return "—";
  const s = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  const h = Math.floor(s / 3600);
  if (h < 1) return Math.max(1, Math.floor(s / 60)) + "m";
  if (h < 48) return h + "h";
  return Math.floor(h / 24) + "d";
}
function fmtDur(sec) {
  if (sec == null) return "—";
  const s = Math.max(0, Math.floor(Number(sec)));
  if (s < 3600) return s > 0 ? Math.max(1, Math.floor(s / 60)) + "m" : "New";
  const h = s / 3600;
  if (h < 48) return h.toFixed(1) + "h";
  const d = Math.floor(h / 24), rh = Math.round(h - d * 24);
  return rh ? `${d}d ${rh}h` : `${d}d`;
}
function fmtIstShort(ts) {
  if (!ts) return "—";
  const s = String(ts);
  return s.length >= 16 ? s.slice(5, 16) : s;
}
function whenIst(iso) {
  if (!iso) return "—";
  return new Date(iso).toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false }) + " IST";
}
function setupInfo(m) {
  const r1h = m?.["1h"]?.rsi, r4h = m?.["4h"]?.rsi, r1d = m?.["1d"]?.rsi, r1w = m?.["1w"]?.rsi;
  const macroHot = (r1d != null && r1d >= 70) || (r1w != null && r1w >= 70);
  const shortCool = (r1h != null && r1h < 70) || (r4h != null && r4h < 70);
  const localHot = (r1h != null && r1h >= 70) || (r4h != null && r4h >= 70);
  if (macroHot && shortCool) return { label: "SHORT WATCH", cls: "t-red", rank: 0 };
  if (macroHot) return { label: "PEAK HEAT", cls: "t-amb", rank: 1 };
  if (localHot) return { label: "LOCAL HEAT", cls: "t-amb", rank: 2 };
  return { label: "COOLED", cls: "t-cool", rank: 3 };
}
function rsiArrow(m) {
  if (!m || m.rsi == null) return "—";
  const v = Number(m.rsi), p = m.previous_rsi;
  const arr = p == null ? "" : (v > p + 0.05 ? " ▲" : (v < p - 0.05 ? " ▼" : ""));
  return v.toFixed(1) + arr;
}
function heatCls(v) {
  if (v == null) return "";
  const n = Number(v);
  if (n >= 80) return "t-red";
  if (n >= 70) return "t-amb";
  if (n <= 30) return "t-grn";
  return "";
}
function pctCls(v) {
  if (v == null) return "";
  const n = Number(v);
  return n > 0.0001 ? "c-grn" : (n < -0.0001 ? "c-red" : "");
}
function el(tag, cls, txt) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (txt !== undefined) e.textContent = txt;
  return e;
}

function enrichCoins() {
  const ocMap = snapshot.onchain?.coins || {};
  return (snapshot.coins || []).map(c => {
    const m = c.metrics || {};
    const s = setupInfo(m);
    const t10 = c.top10_pct != null ? c.top10_pct : ocMap[c.symbol]?.top10_pct;
    const volX = m["1h"]?.vol_ratio ?? m["4h"]?.vol_ratio ?? null;
    const takerPct = m["1h"]?.taker_buy_pct ?? m["4h"]?.taker_buy_pct ?? null;
    const macroMax = Math.max(m["1d"]?.rsi ?? -1, m["1w"]?.rsi ?? -1);
    const localMax = Math.max(m["1h"]?.rsi ?? -1, m["4h"]?.rsi ?? -1);
    return {
      ...c,
      _setup: s.label, _setupCls: s.cls, _rank: s.rank, _macroMax: macroMax, _localMax: localMax,
      vol_x: volX, taker_buy_pct: takerPct,
      rsi_1h: m["1h"]?.rsi ?? null, rsi_4h: m["4h"]?.rsi ?? null,
      rsi_1d: m["1d"]?.rsi ?? null, rsi_1w: m["1w"]?.rsi ?? null,
      mfi_1d: m["1d"]?.mfi ?? null, mfi_1w: m["1w"]?.mfi ?? null,
      _r1h_txt: rsiArrow(m["1h"]), _r4h_txt: rsiArrow(m["4h"]),
      _r1d_txt: m["1d"]?.rsi != null ? Number(m["1d"].rsi).toFixed(1) : "—",
      _r1w_txt: m["1w"]?.rsi != null ? Number(m["1w"].rsi).toFixed(1) : "—",
      _m1d_txt: m["1d"]?.mfi != null ? Number(m["1d"].mfi).toFixed(1) : "—",
      _m1w_txt: m["1w"]?.mfi != null ? Number(m["1w"].mfi).toFixed(1) : "—",
      top10_pct: t10 ?? null,
      _src: (c.exchange || "—") + (c.market === "spot" ? " (S)" : ""),
      _age: fmtAge(c.admitted_at),
      _supply: fmtSupply(c.circ_supply, c.max_supply),
    };
  });
}

function sortCoins(list) {
  return list.slice().sort((a, b) => {
    if (sortKey === "_rank") {
      if (a._rank !== b._rank) return a._rank - b._rank;
      if (b._macroMax !== a._macroMax) return b._macroMax - a._macroMax;
      return b._localMax - a._localMax;
    }
    const va = a[sortKey], vb = b[sortKey];
    if (va == null && vb == null) return 0;
    if (va == null) return 1;
    if (vb == null) return -1;
    if (typeof va === "string") return va.localeCompare(vb) * sortDir;
    return (Number(va) - Number(vb)) * sortDir;
  });
}

function buildWatchlistHead() {
  const tr = $("wl-head"); tr.replaceChildren();
  for (const col of visibleCols()) {
    const th = el("th", (col.sticky ? "sticky-1 " : "") + (sortKey === col.k ? "sorted" : ""),
      col.label + (sortKey === col.k ? (sortDir > 0 ? " ▲" : " ▼") : ""));
    th.onclick = () => {
      if (sortKey === col.k) sortDir *= -1;
      else { sortKey = col.k; sortDir = col.k === "symbol" ? 1 : -1; }
      buildWatchlistHead(); renderWatchlist();
    };
    tr.append(th);
  }
}

function renderWatchlist() {
  const all = enrichCoins();
  const swN = all.filter(c => c._setup === "SHORT WATCH").length;
  $("cnt-wl").textContent = all.length;
  $("kpi-sw").textContent = swN;
  $("b-wl").textContent = swN > 0 ? String(swN) : "";

  const filtered = sortCoins(all.filter(c => {
    if (setupFilter !== "ALL" && c._setup !== setupFilter) return false;
    if (searchQ && !c.symbol.toLowerCase().includes(searchQ)) return false;
    return true;
  }));

  const cols = visibleCols();
  const tbody = $("wl-body"); tbody.replaceChildren();
  $("wl-empty").classList.toggle("hidden", filtered.length > 0);
  const mkHeat = (txt, val) => {
    const td = el("td", "num");
    const cls = heatCls(val);
    if (cls && cls.startsWith("t-")) td.append(el("span", "tag " + cls, txt));
    else { td.textContent = txt; if (cls) td.classList.add(cls); }
    return td;
  };

  for (const c of filtered) {
    const tr = document.createElement("tr");
    tr.onclick = () => openDrawer(c.symbol);
    for (const col of cols) {
      let td;
      switch (col.k) {
        case "symbol": td = el("td", "sticky-1 sym", c.symbol); break;
        case "_setup": td = el("td"); td.append(el("span", "tag " + c._setupCls, c._setup)); break;
        case "price": td = el("td", "num", fmtPrice(c.price)); break;
        case "peak": td = el("td", "num c-muted", fmtPrice(c.peak)); break;
        case "day_gain": td = el("td", "num " + pctCls(c.day_gain), fmtPct(c.day_gain)); break;
        case "from_peak": td = el("td", "num " + pctCls(c.from_peak), fmtPct(c.from_peak)); break;
        case "vol_x": td = el("td", "num", c.vol_x != null ? Number(c.vol_x).toFixed(1) + "x" : "—"); break;
        case "rsi_1h": td = mkHeat(c._r1h_txt, c.rsi_1h); break;
        case "rsi_4h": td = mkHeat(c._r4h_txt, c.rsi_4h); break;
        case "rsi_1d": td = mkHeat(c._r1d_txt, c.rsi_1d); break;
        case "rsi_1w": td = mkHeat(c._r1w_txt, c.rsi_1w); break;
        case "mfi_1d": td = mkHeat(c._m1d_txt, c.mfi_1d); break;
        case "mfi_1w": td = mkHeat(c._m1w_txt, c.mfi_1w); break;
        case "oi_usd": td = el("td", "num", fmtRate(c.oi_usd, c.oi_chg)); break;
        case "mcap": td = el("td", "num c-muted", fmtUsd(c.mcap)); break;
        case "fdv": td = el("td", "num c-muted", fmtUsd(c.fdv)); break;
        case "spot_vol": td = el("td", "num", fmtRate(c.spot_vol, c.spot_vol_chg)); break;
        case "fut_vol": td = el("td", "num", fmtRate(c.fut_vol, c.fut_vol_chg)); break;
        case "oi_mcap": td = el("td", "num", c.oi_mcap != null ? (Number(c.oi_mcap) * 100).toFixed(1) + "%" : "—"); break;
        case "_supply": td = el("td", "num c-muted", c._supply); break;
        case "funding_rate": td = el("td", "num " + (c.funding_interval_h === 1 ? "c-red" : pctCls(c.funding_rate)), fmtFund(c.funding_rate, c.funding_interval_h)); break;
        case "prem_pct": td = el("td", "num " + pctCls(c.prem_pct), fmtPct(c.prem_pct, 2)); break;
        case "top10_pct": {
          td = el("td", "num");
          if (c.top10_pct != null) {
            const p = Number(c.top10_pct) * 100;
            const cls = p >= 70 ? "t-red" : (p >= 50 ? "t-amb" : (p < 30 ? "t-grn" : "t-cool"));
            td.append(el("span", "tag " + cls, (p >= 70 ? "⚠ " : "") + p.toFixed(0) + "%"));
          } else td.textContent = "—";
          break;
        }
        case "_src": td = el("td", "c-muted", c._src); break;
        case "_age": td = el("td", "num c-muted", c._age); break;
      }
      tr.append(td);
    }
    tbody.append(tr);
  }

  // Mobile Cards
  const mob = $("wl-mobile"); mob.replaceChildren();
  if (!filtered.length) { mob.append(el("div", "empty", "No matching coins in watchlist.")); return; }
  for (const c of filtered) {
    const card = el("div", "mcard");
    const top = el("div", "mcard-top");
    const left = el("div", "mcard-left");
    left.append(el("span", "mcard-sym", c.symbol), el("span", "tag " + c._setupCls, c._setup));
    if (c.top10_pct != null && c.top10_pct * 100 >= 70) left.append(el("span", "tag t-red", "⚠ " + (c.top10_pct * 100).toFixed(0) + "%"));
    const right = el("div", "mcard-right");
    right.append(el("div", "mcard-price num", fmtPrice(c.price)), el("div", "num " + pctCls(c.day_gain), fmtPct(c.day_gain)));
    top.append(left, right);
    top.onclick = () => card.classList.toggle("open");

    const rsiRow = el("div", "mcard-rsi");
    for (const [lbl, txt, val] of [["1H", c._r1h_txt, c.rsi_1h], ["4H", c._r4h_txt, c.rsi_4h], ["1D", c._r1d_txt, c.rsi_1d], ["1W", c._r1w_txt, c.rsi_1w]]) {
      const box = el("div", "rsi-box");
      const hc = heatCls(val);
      box.append(el("span", "tf", lbl), el("span", "rv num " + (hc === "t-red" ? "c-red" : hc === "t-amb" ? "c-amb" : hc === "t-grn" ? "c-grn" : ""), txt));
      rsiRow.append(box);
    }
    const meta = el("div", "mcard-meta");
    meta.append(
      el("span", "num", `OI ${fmtUsd(c.oi_usd)} · Fund ${fmtFund(c.funding_rate, c.funding_interval_h)}`),
      el("span", "", `${c._src} · ${c._age} ▾`)
    );

    const det = el("div", "mcard-details");
    const kvs = [
      ["Peak", fmtPrice(c.peak) + " (" + fmtPct(c.from_peak) + ")"],
      ["Vol x / Taker", (c.vol_x != null ? Number(c.vol_x).toFixed(1) + "x" : "—") + (c.taker_buy_pct != null ? " · " + (c.taker_buy_pct * 100).toFixed(0) + "%" : "")],
      ["MCap / FDV", `${fmtUsd(c.mcap)} / ${fmtUsd(c.fdv)}`],
      ["Spot / Fut", `${fmtUsd(c.spot_vol)} / ${fmtUsd(c.fut_vol)}`],
    ];
    for (const [k, v] of kvs) {
      const box = el("div", "kv");
      box.append(el("span", "", k), el("strong", "num", v));
      det.append(box);
    }
    const foot = el("div", "mcard-foot");
    const btn = el("button", "btn btn-accent", "Open Full Terminal →");
    btn.type = "button";
    btn.onclick = ev => { ev.stopPropagation(); openDrawer(c.symbol); };
    foot.append(btn);
    det.append(foot);

    card.append(top, rsiRow, meta, det);
    mob.append(card);
  }
}

function renderGainers() {
  const bySym = new Map();
  for (const g of (snapshot.gainers || [])) {
    const sym = g.coin || g.symbol;
    if (!sym) continue;
    const prev = bySym.get(sym);
    if (!prev) bySym.set(sym, { ...g, coin: sym, _ex: new Set([g.exchange]) });
    else {
      prev._ex.add(g.exchange);
      if ((g.day_gain ?? -9) > (prev.day_gain ?? -9)) prev.day_gain = g.day_gain;
      if ((g.turnover ?? 0) > (prev.turnover ?? 0)) { prev.turnover = g.turnover; prev.price = g.price || prev.price; }
    }
  }
  const coinMap = new Map(enrichCoins().map(c => [c.symbol, c]));
  let rows = Array.from(bySym.values()).sort((a, b) => (b.day_gain ?? -9) - (a.day_gain ?? -9));
  $("cnt-tg").textContent = rows.length;
  if (searchQ) rows = rows.filter(r => r.coin.toLowerCase().includes(searchQ));

  const tbody = $("tg-body"); tbody.replaceChildren();
  const mob = $("tg-mobile"); mob.replaceChildren();
  $("tg-empty").classList.toggle("hidden", rows.length > 0);

  rows.forEach((g, i) => {
    const c = coinMap.get(g.coin);
    const tr = document.createElement("tr");
    tr.onclick = () => openDrawer(g.coin);
    tr.append(
      el("td", "sticky-1 num c-muted", String(i + 1)),
      el("td", "sym", g.coin),
      el("td", "c-muted", g.exchange || "—"),
      el("td", "num", fmtPrice(g.price)),
      el("td", "num " + pctCls(g.day_gain), fmtPct(g.day_gain)),
      el("td", "num", fmtUsd(g.turnover)),
      el("td", "num", fmtUsd(c?.oi_usd ?? g.oi_usd)),
      el("td", "num " + pctCls(c?.funding_rate ?? g.funding_rate), fmtFund(c?.funding_rate ?? g.funding_rate, c?.funding_interval_h)),
      el("td", "num " + pctCls(c?.prem_pct ?? g.prem_pct), fmtPct(c?.prem_pct ?? g.prem_pct, 2)),
      el("td", "num", c?.vol_x != null ? Number(c.vol_x).toFixed(1) + "x" : "—"),
      el("td", "num", c ? c._r1h_txt : "—"),
      el("td", "num", c ? c._r4h_txt : "—"),
      el("td", "num", c ? c._r1d_txt : "—"),
      el("td", "num", c ? c._r1w_txt : "—"),
      el("td", "num", c ? c._m1d_txt : "—"),
      el("td", "c-muted", Array.from(g._ex).sort().join(", "))
    );
    tbody.append(tr);

    const card = el("div", "mcard");
    const top = el("div", "mcard-top");
    const hl = el("div", "mcard-left");
    hl.append(el("span", "c-muted num", "#" + (i + 1)), el("span", "mcard-sym", g.coin));
    if (c) hl.append(el("span", "tag " + c._setupCls, c._setup));
    const hr = el("div", "mcard-right");
    hr.append(el("div", "mcard-price num", fmtPrice(g.price)), el("div", "num " + pctCls(g.day_gain), fmtPct(g.day_gain)));
    top.append(hl, hr);
    const meta = el("div", "mcard-meta");
    meta.append(el("span", "num", `Vol ${fmtUsd(g.turnover)} · OI ${fmtUsd(c?.oi_usd ?? g.oi_usd)}`), el("span", "", Array.from(g._ex).join(", ")));
    card.append(top, meta);
    card.onclick = () => openDrawer(g.coin);
    mob.append(card);
  });
}


function renderPaper() {
  const pp = snapshot.paper || {};
  const openPos = pp.open_positions || [];
  const closed = pp.closed_trades || [];
  const blocked = pp.blocked_signals || [];
  const cfg = pp.config || {};
  $("cnt-pp").textContent = String(openPos.length);
  const bpp = $("b-pp");
  if (bpp) bpp.textContent = openPos.length ? String(openPos.length) : "";

  const eq = pp.equity != null ? Number(pp.equity) : 115;
  const sc = pp.start_capital != null ? Number(pp.start_capital) : 115;
  const pnl = pp.total_pnl != null ? Number(pp.total_pnl) : 0;
  const pnlp = pp.total_pnl_pct != null ? Number(pp.total_pnl_pct) * 100 : 0;
  $("pp-k-eq").textContent = `$${eq.toFixed(2)}`;
  $("pp-k-cap").textContent = `Start $${sc.toFixed(0)} · ${cfg.leverage || 3}x Iso`;
  const pnlEl = $("pp-k-pnl");
  pnlEl.textContent = `${pnl >= 0 ? "+" : ""}$${pnl.toFixed(2)}`;
  pnlEl.className = `kpi-val num ${pnl > 0.05 ? "c-grn" : pnl < -0.05 ? "c-red" : ""}`;
  $("pp-k-pnlp").textContent = `${pnlp >= 0 ? "+" : ""}${pnlp.toFixed(1)}% (Realized ${pp.realized_pnl != null ? (pp.realized_pnl >= 0 ? "+" : "") + "$" + Number(pp.realized_pnl).toFixed(2) : "$0.00"})`;
  $("pp-k-wr").textContent = pp.win_rate != null ? `${Number(pp.win_rate).toFixed(1)}%` : "-";
  $("pp-k-wl").textContent = `${pp.wins || 0}W·${pp.losses || 0}L · Exp ${pp.expectancy != null ? (pp.expectancy >= 0 ? "+" : "") + "$" + pp.expectancy : "-"} · DD ${pp.max_drawdown_pct != null ? pp.max_drawdown_pct + "%" : "0%"}`;
  const vb = $("pp-verdict-bar");
  if (vb) vb.textContent = `Verdict: ${pp.deploy_verdict || "TESTING"} · Sharpe ${pp.sharpe != null ? pp.sharpe : "-"} · Blacklisted: ${(pp.blacklisted_coins || []).length ? pp.blacklisted_coins.join(", ") : "None"}`;
  const shEl = $("pp-k-sh");
  shEl.textContent = pp.kill_switch_active ? "LOCKED" : "ACTIVE";
  shEl.className = `kpi-val num ${pp.kill_switch_active ? "c-red" : "c-grn"}`;
  $("pp-k-open").textContent = `Open ${openPos.length}/${cfg.max_open || 2} · Daily SL ${pp.daily_sl_count || 0}/${cfg.daily_max_sl || 2}`;

  // Open positions
  const ob = $("pp-open-body");
  ob.textContent = "";
  $("pp-open-empty").classList.toggle("hidden", openPos.length > 0);
  for (const p of openPos) {
    const tr = document.createElement("tr");
    tr.className = "clickable";
    tr.onclick = () => openDrawer(p.symbol);
    const totalP = Number(p.unrealized_pnl || 0) + Number(p.partial_pnl || 0);
    const pCls = totalP > 0.05 ? "c-grn" : totalP < -0.05 ? "c-red" : "";
    const stCls = String(p.status || "").includes("TP1") ? "badge b-grn" : "badge b-amb";
    const cells = [
      el("strong", "", p.symbol),
      el("span", stCls, p.status || "OPEN"),
      fmtPrice(p.entry_price),
      fmtPrice(p.current_price),
      fmtPrice(p.sl_price),
      `${fmtPrice(p.tp1_price)} / ${fmtPrice(p.tp2_price)}`,
      `$${Number(p.initial_margin || 15).toFixed(0)} (${p.leverage || 3}x)`,
      el("span", `num ${pCls}`, `${totalP >= 0 ? "+" : ""}$${totalP.toFixed(2)} (${(Number(p.pnl_pct || 0) * 100).toFixed(1)}%)`),
      fmtDur(p.duration_sec),
      p.entry_note || "-",
    ];
    for (const c of cells) { const td = document.createElement("td"); if (c instanceof Node) td.append(c); else td.textContent = c; tr.append(td); }
    ob.append(tr);
  }

  // Blocked signals
  const bb = $("pp-blk-body");
  bb.textContent = "";
  $("pp-blk-empty").classList.toggle("hidden", blocked.length > 0);
  for (const b of blocked) {
    const tr = document.createElement("tr");
    tr.className = "clickable";
    tr.onclick = () => openDrawer(b.symbol);
    const cells = [el("strong", "", b.symbol), fmtPrice(b.price), el("span", "c-amb", b.reasons || "-")];
    for (const c of cells) { const td = document.createElement("td"); if (c instanceof Node) td.append(c); else td.textContent = c; tr.append(td); }
    bb.append(tr);
  }

  // Closed trades
  const cb = $("pp-cls-body");
  cb.textContent = "";
  $("pp-cls-empty").classList.toggle("hidden", closed.length > 0);
  for (const t of closed) {
    const tr = document.createElement("tr");
    tr.className = "clickable";
    tr.onclick = () => openDrawer(t.symbol);
    const np = Number(t.net_pnl || 0);
    const pCls = np > 0.05 ? "c-grn" : np < -0.05 ? "c-red" : "";
    const cells = [
      el("strong", "", t.symbol),
      fmtShortIst(t.opened_at),
      fmtShortIst(t.closed_at),
      fmtPrice(t.entry_price),
      fmtPrice(t.exit_price),
      fmtDur(t.duration_sec),
      el("span", `num ${pCls}`, `${np >= 0 ? "+" : ""}$${np.toFixed(2)} (${(Number(t.pnl_pct || 0) * 100).toFixed(1)}%)`),
      t.close_reason || "-",
    ];
    for (const c of cells) { const td = document.createElement("td"); if (c instanceof Node) td.append(c); else td.textContent = c; tr.append(td); }
    cb.append(tr);
  }
}

function renderSqueezes() {
  const sq = snapshot.squeezes || {};
  const act = sq.active || [];
  const hist = sq.history || [];
  const stats = sq.stats || {};
  const all = [...act, ...hist];
  $("cnt-sq").textContent = act.length;
  $("kpi-sq").textContent = act.length;
  $("b-sq").textContent = act.length > 0 ? String(act.length) : "";

  const sN = act.filter(x => x.type === "SHORT SQUEEZE").length;
  const lN = act.filter(x => x.type === "LONG SQUEEZE").length;
  const exN = act.filter(x => x.status === "EXHAUSTED").length;
  $("kpi-sq-sub").textContent = `Short: ${sN} · Long: ${lN}${exN ? " · " + exN + " Ready" : ""}`;
  $("sq-k-live").textContent = act.length;
  $("sq-k-split").textContent = `Short: ${sN} · Long: ${lN}`;
  $("sq-k-exh").textContent = exN;
  const ss = stats.short || {}, sl = stats.long || {};
  $("sq-k-savg").textContent = ss.count ? `${fmtDur(ss.avg_dur_sec)} (${fmtPct(ss.avg_move_pct, 0)})` : "—";
  $("sq-k-scnt").textContent = ss.count ? `${ss.count} squeezes (14d)` : "Tracking live";
  $("sq-k-lavg").textContent = sl.count ? `${fmtDur(sl.avg_dur_sec)} (${fmtPct(sl.avg_move_pct, 0)})` : "—";
  $("sq-k-lcnt").textContent = sl.count ? `${sl.count} squeezes (14d)` : "Tracking live";

  const filtered = all.filter(ev => {
    if (searchQ && !String(ev.symbol || "").toLowerCase().includes(searchQ)) return false;
    if (sqFilter === "ALL") return true;
    return ev.type === sqFilter || ev.status === sqFilter;
  });

  const tbody = $("sq-body"); tbody.replaceChildren();
  const mob = $("sq-mobile"); mob.replaceChildren();
  $("sq-empty").classList.toggle("hidden", filtered.length > 0);
  if (!filtered.length) mob.append(el("div", "empty", "No active or recent squeezes yet."));

  const phaseCls = st => st === "EXHAUSTED" ? "t-grn" : (st === "ACTIVE" ? "t-red" : (st === "PRE-SQUEEZE" ? "t-amb" : "t-cool"));

  for (const ev of filtered) {
    const tr = document.createElement("tr");
    tr.onclick = () => openDrawer(ev.symbol);
    const tdSym = el("td", "sticky-1 sym");
    if (ev.status === "ACTIVE") tdSym.append(el("span", "pdot pdot-red"));
    else if (ev.status === "EXHAUSTED") tdSym.append(el("span", "pdot pdot-grn"));
    else if (ev.status === "PRE-SQUEEZE") tdSym.append(el("span", "pdot pdot-amb"));
    tdSym.append(document.createTextNode(ev.symbol));

    const tdType = el("td"); tdType.append(el("span", "tag " + (ev.type === "SHORT SQUEEZE" ? "t-grn" : "t-red"), ev.type));
    const tdPh = el("td"); tdPh.append(el("span", "tag " + phaseCls(ev.status), ev.status));
    const tdS = el("td", "num c-muted", fmtIstShort(ev.start_at));
    const tdE = el("td", "num " + (ev.status === "ENDED" ? "c-muted" : "c-amb"), ev.status === "ENDED" ? fmtIstShort(ev.end_at) : "LIVE");
    const tdD = el("td", "num", fmtDur(ev.duration_sec));
    const tdSp = el("td", "num", fmtPrice(ev.start_price));
    const tdEp = el("td", "num", fmtPrice(ev.extreme_price));
    const tdCp = el("td", "num", fmtPrice(ev.current_price));
    const tdMv = el("td", "num " + pctCls(ev.move_pct), fmtPct(ev.move_pct));
    const fTxt = fmtFund(ev.extreme_fund, ev.fund_interval_h);
    const tdF = el("td", "num " + (ev.fund_interval_h === 1 ? "c-red" : pctCls(ev.extreme_fund)), fTxt);
    const tdOi = el("td", "num " + pctCls(ev.oi_chg_pct), ev.oi_chg_pct != null ? fmtPct(ev.oi_chg_pct) : "—");

    const tdTb = el("td", "num");
    if (ev.taker_buy_pct != null) {
      const p = Math.round(Number(ev.taker_buy_pct) * 100);
      tdTb.append(el("span", p <= 45 ? "c-red" : (p >= 55 ? "c-grn" : ""), p + "%"));
      const mb = el("span", "mbar");
      const g = el("span", "mbar-g"); g.style.width = p + "%";
      const r = el("span", "mbar-r"); r.style.width = (100 - p) + "%";
      mb.append(g, r); tdTb.append(mb);
    } else tdTb.textContent = "—";

    const tdVx = el("td", "num", ev.max_vol_x != null ? Number(ev.max_vol_x).toFixed(1) + "x" : "—");
    const trig = (ev.trigger || "—") + (ev.status === "ENDED" && ev.end_reason ? " | End: " + ev.end_reason : "");
    const tdTr = el("td", "c-muted", trig);
    tr.append(tdSym, tdType, tdPh, tdS, tdE, tdD, tdSp, tdEp, tdCp, tdMv, tdF, tdOi, tdTb, tdVx, tdTr);
    tbody.append(tr);

    // Mobile Squeeze Card with Progress Bar
    const card = el("div", "mcard");
    const top = el("div", "mcard-top");
    const hl = el("div", "mcard-left");
    if (ev.status === "ACTIVE") hl.append(el("span", "pdot pdot-red"));
    else if (ev.status === "EXHAUSTED") hl.append(el("span", "pdot pdot-grn"));
    hl.append(el("span", "mcard-sym", ev.symbol), el("span", "tag " + phaseCls(ev.status), ev.status));
    const hr = el("div", "mcard-right");
    hr.append(el("div", "mcard-price num " + pctCls(ev.move_pct), fmtPct(ev.move_pct)), el("div", "c-muted num", fmtDur(ev.duration_sec)));
    top.append(hl, hr);

    const rwrap = el("div", "rbar-wrap");
    const rlbl = el("div", "rbar-lbls num");
    rlbl.append(el("span", "", "Start " + fmtPrice(ev.start_price)), el("span", "", "Now " + fmtPrice(ev.current_price)), el("span", "", (ev.type === "SHORT SQUEEZE" ? "Peak " : "Low ") + fmtPrice(ev.extreme_price)));
    const rbar = el("div", "rbar");
    const sp = Number(ev.start_price || 0), ep = Number(ev.extreme_price || 0), cp = Number(ev.current_price || 0);
    let pctPos = 100;
    if (Math.abs(ep - sp) > 1e-12) pctPos = Math.max(5, Math.min(100, Math.round(((cp - sp) / (ep - sp)) * 100)));
    const fill = el("div", "rbar-fill" + (ev.type === "LONG SQUEEZE" ? " short-dump" : ""));
    fill.style.width = pctPos + "%";
    rbar.append(fill);
    rwrap.append(rlbl, rbar);

    const meta = el("div", "mcard-meta");
    meta.append(
      el("span", "tag " + (ev.type === "SHORT SQUEEZE" ? "t-grn" : "t-red"), ev.type),
      el("span", "num", `Fund ${fTxt} · OI ${ev.oi_chg_pct != null ? fmtPct(ev.oi_chg_pct) : "—"}${ev.taker_buy_pct != null ? " · Taker " + Math.round(ev.taker_buy_pct * 100) + "%" : ""}`)
    );
    const trEl = el("div", "c-muted", trig); trEl.style.fontSize = "11px"; trEl.style.marginTop = "6px";
    card.append(top, rwrap, meta, trEl);
    card.onclick = () => openDrawer(ev.symbol);
    mob.append(card);
  }
}

function renderHealth(health) {
  const s = snapshot.sources || {};
  const btc = s["BTC regime"] || {};
  $("kpi-btc").textContent = btc.price ? `${fmtPrice(btc.price)} (${fmtPct(btc.day_gain)})` : "—";
  const fng = s["Fear & Greed"];
  $("kpi-fng").textContent = fng?.value != null ? `Fear & Greed: ${fng.value} (${fng.label})` : "Fear & Greed: —";
  $("kpi-time").textContent = whenIst(snapshot.scan_finished_at || snapshot.scheduled_ist);
  $("sub-line").textContent = `Updated ${whenIst(snapshot.scan_finished_at)} · 6-Exchange Consolidated`;

  const ok = snapshot.status === "COMPLETE" && health?.ready;
  $("st-dot").className = "dot" + (ok ? "" : (health?.ready ? " warn" : " err"));
  $("st-txt").textContent = ok ? "Live · OK" : (snapshot.status || "Starting");
  $("health-line").textContent = `Ready: ${health?.ready ? "Yes" : "No"} · Bot: ${health?.bot_state || "—"} · Snapshot: ${snapshot.status || "—"}`;

  const box = $("sources"); box.replaceChildren();
  for (const [k, v] of Object.entries(s)) {
    const card = el("div", "hcard");
    const txt = typeof v === "object" && v !== null ? JSON.stringify(v).slice(0, 140) : String(v);
    card.append(el("div", "hcard-t", k), el("div", "hcard-v num", txt));
    box.append(card);
  }
}

// =========================================================
// Interactive Canvas Chart with Hover & Touch Crosshair
// =========================================================
function attachInteractiveChart(canvasId, tipId, getRows, getSeries) {
  const canvas = $(canvasId), tip = $(tipId);
  let state = { pts: [], pad: null, w: 0, h: 0 };

  function draw(hoverIdx = -1) {
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(260, rect.width || 300), h = canvas.clientHeight || 260;
    canvas.width = w * dpr; canvas.height = h * dpr;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const cs = getComputedStyle(document.documentElement);
    const muted = cs.getPropertyValue("--muted").trim();
    const border = cs.getPropertyValue("--border").trim();
    const accent = cs.getPropertyValue("--accent").trim();
    const textC = cs.getPropertyValue("--text").trim();
    const series = getSeries();
    const raw = (getRows() || []).map(r => ({
      epoch: r.epoch,
      v: series === "price" ? r.price : r.metrics?.[series]?.rsi,
    })).filter(r => r.v != null);

    ctx.clearRect(0, 0, w, h);
    if (!raw.length) {
      ctx.fillStyle = muted; ctx.font = "13px sans-serif";
      ctx.fillText("No observed history yet for this coin.", 18, 40);
      state.pts = []; tip.style.display = "none";
      return;
    }

    const pad = { l: 56, r: 16, t: 18, b: 30 };
    const xs = raw.map(r => r.epoch), ys = raw.map(r => r.v);
    const minX = Math.min(...xs), maxX = Math.max(...xs);
    let minY = Math.min(...ys), maxY = Math.max(...ys);
    if (series !== "price") { minY = Math.min(20, minY); maxY = Math.max(85, maxY); }
    if (minY === maxY) { minY *= 0.98; maxY *= 1.02; }
    const xFn = v => pad.l + (maxX === minX ? 0.5 : (v - minX) / (maxX - minX)) * (w - pad.l - pad.r);
    const yFn = v => h - pad.b - ((v - minY) / (maxY - minY)) * (h - pad.t - pad.b);

    ctx.font = "11px ui-monospace,monospace"; ctx.fillStyle = muted;
    for (let i = 0; i <= 4; i++) {
      const v = minY + (maxY - minY) * i / 4, yy = yFn(v);
      ctx.strokeStyle = border; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(pad.l, yy); ctx.lineTo(w - pad.r, yy); ctx.stroke();
      ctx.fillText(series === "price" ? fmtPrice(v) : v.toFixed(0), 4, yy + 4);
    }
    if (series !== "price") {
      const y70 = yFn(70);
      ctx.strokeStyle = "rgba(248,113,113,.65)"; ctx.setLineDash([4, 4]);
      ctx.beginPath(); ctx.moveTo(pad.l, y70); ctx.lineTo(w - pad.r, y70); ctx.stroke(); ctx.setLineDash([]);
    }

    // Subtle area fill
    const pts = raw.map(r => ({ x: xFn(r.epoch), y: yFn(r.v), epoch: r.epoch, v: r.v }));
    state = { pts, pad, w, h };
    const grad = ctx.createLinearGradient(0, pad.t, 0, h - pad.b);
    grad.addColorStop(0, "rgba(56,189,248,.22)");
    grad.addColorStop(1, "rgba(56,189,248,.0)");
    ctx.beginPath();
    pts.forEach((p, idx) => idx === 0 ? ctx.moveTo(p.x, p.y) : ctx.lineTo(p.x, p.y));
    ctx.lineTo(pts[pts.length - 1].x, h - pad.b);
    ctx.lineTo(pts[0].x, h - pad.b);
    ctx.closePath();
    ctx.fillStyle = grad;
    ctx.fill();

    // Line
    ctx.strokeStyle = accent; ctx.lineWidth = 2.2; ctx.beginPath();
    let prev = null;
    for (const p of pts) {
      if (!prev || p.epoch - prev.epoch > 2400) ctx.moveTo(p.x, p.y);
      else ctx.lineTo(p.x, p.y);
      prev = p;
    }
    ctx.stroke();

    const fmtT = t => new Date(t * 1000).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
    ctx.fillStyle = muted;
    ctx.fillText(fmtT(minX), pad.l, h - 9);
    ctx.textAlign = "right"; ctx.fillText(fmtT(maxX) + " IST", w - pad.r, h - 9); ctx.textAlign = "left";

    // Crosshair
    if (hoverIdx >= 0 && hoverIdx < pts.length) {
      const p = pts[hoverIdx];
      ctx.strokeStyle = "rgba(148,163,184,.55)"; ctx.lineWidth = 1; ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(p.x, pad.t); ctx.lineTo(p.x, h - pad.b); ctx.stroke();
      ctx.beginPath(); ctx.moveTo(pad.l, p.y); ctx.lineTo(w - pad.r, p.y); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = accent; ctx.beginPath(); ctx.arc(p.x, p.y, 4.5, 0, Math.PI * 2); ctx.fill();
      ctx.strokeStyle = textC; ctx.lineWidth = 1.5; ctx.stroke();

      const valStr = series === "price" ? fmtPrice(p.v) : `RSI ${series.toUpperCase()}: ${p.v.toFixed(1)}`;
      tip.textContent = `${valStr} · ${fmtT(p.epoch)} IST`;
      tip.style.display = "block";
      const tw = tip.offsetWidth || 150;
      const left = Math.min(w - tw - 8, Math.max(8, p.x + 10));
      const top = Math.max(6, p.y - 34);
      tip.style.left = left + "px"; tip.style.top = top + "px";
    } else {
      tip.style.display = "none";
    }
  }

  function onMove(clientX) {
    if (!state.pts.length) return;
    const rect = canvas.getBoundingClientRect();
    const mx = clientX - rect.left;
    let best = 0, bestD = Infinity;
    state.pts.forEach((p, idx) => { const d = Math.abs(p.x - mx); if (d < bestD) { bestD = d; best = idx; } });
    draw(best);
  }
  canvas.addEventListener("mousemove", e => onMove(e.clientX));
  canvas.addEventListener("mouseleave", () => draw(-1));
  canvas.addEventListener("touchmove", e => { if (e.touches[0]) onMove(e.touches[0].clientX); }, { passive: true });
  canvas.addEventListener("touchend", () => draw(-1));
  return { draw };
}

let mainChartRows = [];
let drawerChartRows = [];
const mainChart = attachInteractiveChart("chart", "chart-tip", () => mainChartRows, () => $("series").value);
const drawerChart = attachInteractiveChart("d-chart", "d-chart-tip", () => drawerChartRows, () => $("d-series").value);

async function fetchHistory(sym) {
  if (!sym) return [];
  if (historyCache[sym] && Date.now() - historyCache[sym].ts < 60000) return historyCache[sym].rows;
  const r = await fetch("/api/history?coin=" + encodeURIComponent(sym), { credentials: "same-origin" });
  if (!r.ok) return [];
  const rows = await r.json();
  historyCache[sym] = { ts: Date.now(), rows };
  return rows;
}

async function loadMainHistory() {
  const sym = $("coin").value;
  mainChartRows = await fetchHistory(sym);
  mainChart.draw();
}

// =========================================================
// Coin Detail Slide-Over Drawer
// =========================================================
function closeDrawer() {
  $("drawer").classList.remove("open");
  $("drawer-bg").classList.remove("open");
  $("drawer").setAttribute("aria-hidden", "true");
  drawerCoin = null;
}

async function openDrawer(sym) {
  if (!sym) return;
  drawerCoin = sym;
  const c = enrichCoins().find(x => x.symbol === sym);
  const g = (snapshot.gainers || []).find(x => (x.coin || x.symbol) === sym);
  const sq = [...(snapshot.squeezes?.active || []), ...(snapshot.squeezes?.history || [])].find(x => x.symbol === sym);

  $("d-sym").textContent = sym;
  const stEl = $("d-setup");
  if (c) { stEl.className = "tag " + c._setupCls; stEl.textContent = c._setup; }
  else if (sq) { stEl.className = "tag " + (sq.status === "EXHAUSTED" ? "t-grn" : "t-red"); stEl.textContent = sq.status; }
  else { stEl.className = "tag t-cool"; stEl.textContent = "GAINER"; }
  $("d-src").textContent = c ? `${c._src} · Age ${c._age}` : (g?.exchange || "");

  const price = c?.price ?? g?.price ?? sq?.current_price;
  const dg = c?.day_gain ?? g?.day_gain;
  const fp = c?.from_peak;
  $("d-price").textContent = fmtPrice(price);
  const sub = $("d-sub-chg"); sub.replaceChildren();
  sub.append(el("span", pctCls(dg), "24h " + fmtPct(dg)));
  if (fp != null) sub.append(el("span", "c-muted", "  ·  From Peak "), el("span", pctCls(fp), fmtPct(fp)));

  const links = $("d-links"); links.replaceChildren();
  const mkLink = (lbl, href) => { const a = el("a", "btn", lbl); a.href = href; a.target = "_blank"; a.rel = "noopener noreferrer"; return a; };
  links.append(
    mkLink("TradingView ↗", `https://www.tradingview.com/chart/?symbol=BINANCE:${encodeURIComponent(sym)}USDT.P`),
    mkLink("Binance ↗", `https://www.binance.com/en/futures/${encodeURIComponent(sym)}USDT`),
    mkLink("CoinGlass ↗", `https://www.coinglass.com/tv/Binance_${encodeURIComponent(sym)}USDT`)
  );

  // RSI/MFI Gauges
  const gg = $("d-gauges"); gg.replaceChildren();
  const gItems = [
    ["RSI 1H", c?.rsi_1h, c?._r1h_txt],
    ["RSI 4H", c?.rsi_4h, c?._r4h_txt],
    ["RSI 1D", c?.rsi_1d, c?._r1d_txt],
    ["RSI 1W", c?.rsi_1w, c?._r1w_txt],
  ];
  for (const [lbl, val, txt] of gItems) {
    const box = el("div", "gauge");
    const hc = heatCls(val);
    const color = hc === "t-red" ? "var(--red)" : (hc === "t-amb" ? "var(--amb)" : (hc === "t-grn" ? "var(--grn)" : "var(--accent)"));
    box.append(el("div", "tf", lbl), el("div", "val num " + (hc === "t-red" ? "c-red" : hc === "t-amb" ? "c-amb" : hc === "t-grn" ? "c-grn" : ""), txt || "—"));
    const gb = el("div", "gauge-bar"), gf = el("div", "gauge-fill");
    gf.style.width = (val != null ? Math.min(100, Math.max(4, Number(val))) : 0) + "%";
    gf.style.background = color;
    gb.append(gf); box.append(gb);
    gg.append(box);
  }

  // Visual Ratio Bars
  const bars = $("d-bars"); bars.replaceChildren();
  if (c?.spot_vol || c?.fut_vol) {
    const sv = Number(c.spot_vol || 0), fv = Number(c.fut_vol || 0), tot = sv + fv;
    if (tot > 0) {
      const spPct = Math.round((sv / tot) * 100), fpPct = 100 - spPct;
      const bc = el("div", "bar-card");
      const bh = el("div", "bar-head num");
      bh.append(el("span", "c-grn", `Spot ${fmtUsd(sv)} (${spPct}%)`), el("span", "c-amb", `Futures ${fmtUsd(fv)} (${fpPct}%)`));
      const sb = el("div", "split-bar");
      const s1 = el("div", "mbar-g"); s1.style.width = spPct + "%";
      const s2 = el("div", "mbar-a"); s2.style.width = fpPct + "%";
      sb.append(s1, s2); bc.append(bh, sb); bars.append(bc);
    }
  }
  const tb = c?.taker_buy_pct ?? sq?.taker_buy_pct;
  if (tb != null) {
    const bp = Math.round(Number(tb) * 100), sp = 100 - bp;
    const bc = el("div", "bar-card");
    const bh = el("div", "bar-head num");
    bh.append(el("span", bp >= 55 ? "c-grn" : "", `Taker Buy ${bp}%`), el("span", bp <= 45 ? "c-red" : "", `Taker Sell ${sp}%`));
    const sb = el("div", "split-bar");
    const s1 = el("div", "mbar-g"); s1.style.width = bp + "%";
    const s2 = el("div", "mbar-r"); s2.style.width = sp + "%";
    sb.append(s1, s2); bc.append(bh, sb); bars.append(bc);
  }
  if (c?.top10_pct != null) {
    const p = Math.round(Number(c.top10_pct) * 100);
    const bc = el("div", "bar-card");
    const bh = el("div", "bar-head num");
    bh.append(el("span", "c-muted", "Top 10 Holder Concentration"), el("span", p >= 70 ? "c-red" : (p >= 50 ? "c-amb" : "c-grn"), (p >= 70 ? "⚠ " : "") + p + "%"));
    const sb = el("div", "split-bar");
    const s1 = el("div", p >= 70 ? "mbar-r" : (p >= 50 ? "mbar-a" : "mbar-g")); s1.style.width = p + "%";
    sb.append(s1); bc.append(bh, sb); bars.append(bc);
  }

  // Key Metrics Grid
  const kvs = $("d-kvs"); kvs.replaceChildren();
  const rows = [
    ["Peak Price", fmtPrice(c?.peak ?? sq?.extreme_price)],
    ["Funding", fmtFund(c?.funding_rate ?? g?.funding_rate ?? sq?.extreme_fund, c?.funding_interval_h ?? sq?.fund_interval_h)],
    ["Prem %", fmtPct(c?.prem_pct ?? g?.prem_pct, 2)],
    ["Open Interest", fmtRate(c?.oi_usd ?? g?.oi_usd, c?.oi_chg)],
    ["OI / MCap", c?.oi_mcap != null ? (Number(c.oi_mcap) * 100).toFixed(1) + "%" : "—"],
    ["MCap / FDV", `${fmtUsd(c?.mcap)} / ${fmtUsd(c?.fdv)}`],
    ["Vol x", c?.vol_x != null ? Number(c.vol_x).toFixed(1) + "x" : "—"],
    ["MFI 1D / 1W", `${c?._m1d_txt || "—"} / ${c?._m1w_txt || "—"}`],
    ["Supply", c?._supply || "—"],
  ];
  for (const [k, v] of rows) {
    const box = el("div", "kv");
    box.append(el("span", "", k), el("strong", "num", v));
    kvs.append(box);
  }

  $("drawer-bg").classList.add("open");
  $("drawer").classList.add("open");
  $("drawer").setAttribute("aria-hidden", "false");

  drawerChartRows = [];
  drawerChart.draw();
  drawerChartRows = await fetchHistory(sym);
  if (drawerCoin === sym) drawerChart.draw();
}

function populateCoinSelect() {
  const sel = $("coin"), cur = sel.value;
  sel.replaceChildren();
  const syms = Array.from(new Set([...(snapshot.coins || []).map(c => c.symbol), ...(snapshot.gainers || []).map(g => g.coin || g.symbol)])).filter(Boolean).sort();
  for (const sym of syms) { const o = document.createElement("option"); o.value = o.textContent = sym; sel.append(o); }
  if (cur && syms.includes(cur)) sel.value = cur;
}

async function refresh() {
  try {
    const [wlRes, hRes] = await Promise.all([
      fetch("/api/watchlist", { credentials: "same-origin" }),
      fetch("/api/health", { credentials: "same-origin" }),
    ]);
    if (wlRes.status === 401) { location.href = "/login"; return; }
    snapshot = await wlRes.json();
    const health = hRes.ok ? await hRes.json() : {};
    buildWatchlistHead();
    renderWatchlist();
    renderGainers();
    renderSqueezes();
  renderPaper();
    renderPaper();
    renderHealth(health);
    populateCoinSelect();
    if (activeTab === "chart") loadMainHistory();
  } catch (e) {
    $("st-dot").className = "dot err";
    $("st-txt").textContent = "Offline";
  }
}

function switchTab(tab) {
  activeTab = tab;
  document.querySelectorAll(".tab, .bnav-btn").forEach(b => b.classList.toggle("active", b.dataset.tab === tab));
  for (const t of ["watchlist", "gainers", "squeezes", "paper", "chart", "health"]) {
    $("view-" + t).classList.toggle("hidden", t !== tab);
  }
  $("filter-bar").classList.toggle("hidden", tab !== "watchlist" && tab !== "gainers" && tab !== "squeezes");
  $("chips").classList.toggle("hidden", tab !== "watchlist");
  if (tab === "chart") loadMainHistory();
}

// Theme persistence
const savedTheme = localStorage.getItem("dayrsi_theme") || "dark";
document.documentElement.setAttribute("data-theme", savedTheme);
$("themeBtn").textContent = savedTheme === "dark" ? "Light" : "Dark";
$("themeBtn").onclick = () => {
  const cur = document.documentElement.getAttribute("data-theme");
  const nxt = cur === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", nxt);
  localStorage.setItem("dayrsi_theme", nxt);
  $("themeBtn").textContent = nxt === "dark" ? "Light" : "Dark";
  if (activeTab === "chart") mainChart.draw();
  if (drawerCoin) drawerChart.draw();
};

document.querySelectorAll(".tab, .bnav-btn").forEach(b => b.onclick = () => switchTab(b.dataset.tab));
document.querySelectorAll("#chips .chip").forEach(b => b.onclick = () => {
  setupFilter = b.dataset.setup;
  document.querySelectorAll("#chips .chip").forEach(x => x.classList.toggle("active", x === b));
  renderWatchlist();
});
document.querySelectorAll("#sq-chips .chip").forEach(b => b.onclick = () => {
  sqFilter = b.dataset.sq;
  document.querySelectorAll("#sq-chips .chip").forEach(x => x.classList.toggle("active", x === b));
  renderSqueezes();
});
document.querySelectorAll("#preset-chips .chip").forEach(b => b.onclick = () => {
  colPreset = b.dataset.preset;
  document.querySelectorAll("#preset-chips .chip").forEach(x => x.classList.toggle("active", x === b));
  buildWatchlistHead(); renderWatchlist();
});
$("kpi-sw-card").onclick = () => {
  switchTab("watchlist"); setupFilter = "SHORT WATCH";
  document.querySelectorAll("#chips .chip").forEach(x => x.classList.toggle("active", x.dataset.setup === "SHORT WATCH"));
  renderWatchlist();
};
$("kpi-sq-card").onclick = () => switchTab("squeezes");
$("search").oninput = e => { searchQ = e.target.value.trim().toLowerCase(); renderWatchlist(); renderGainers(); renderSqueezes(); };
$("refresh").onclick = refresh;
$("coin").onchange = loadMainHistory;
$("series").onchange = () => mainChart.draw();
$("d-series").onchange = () => drawerChart.draw();
$("drawer-close").onclick = closeDrawer;
$("drawer-bg").onclick = closeDrawer;
window.addEventListener("keydown", e => { if (e.key === "Escape" && drawerCoin) closeDrawer(); });
window.addEventListener("resize", () => { if (activeTab === "chart") mainChart.draw(); if (drawerCoin) drawerChart.draw(); });

refresh();
setInterval(refresh, 60000);
