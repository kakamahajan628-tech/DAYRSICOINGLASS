"""Clean, adaptive Pro Trader Excel report generator (Microstructure Edge + single-green palette + Errors tab)."""
from datetime import datetime
from zoneinfo import ZoneInfo
import xlsxwriter
from domain import EXCHANGES

IST = ZoneInfo("Asia/Kolkata")
EXCHANGE_PRIORITY = {"Binance": 0, "OKX": 1, "Gate": 2, "Bitget": 3, "KuCoin": 4, "Bybit": 5}


def _short_source(exchange, market):
    m = "Fut" if str(market or "").lower() == "futures" else "Spot"
    return f"{exchange or '?'} {m}"


def _pick_best_row(rows):
    def score(r):
        m = r.get("metrics") or {}
        has_1w = 1 if (m.get("1w") or {}).get("rsi") is not None else 0
        has_1d = 1 if (m.get("1d") or {}).get("rsi") is not None else 0
        is_fut = 1 if r.get("market") == "futures" else 0
        ex_pri = EXCHANGE_PRIORITY.get(r.get("exchange"), 99)
        return (-has_1w, -has_1d, -is_fut, ex_pri)
    return min(rows, key=score)


def _dedupe_gainers(gainers):
    grouped = {}
    for r in gainers or []:
        coin = r.get("coin")
        if not coin:
            continue
        grouped.setdefault(coin, []).append(r)
    out = []
    for coin, rows in grouped.items():
        best = dict(_pick_best_row(rows))
        best["gainer_exchanges"] = sorted({r.get("exchange") for r in rows if r.get("exchange")})
        best["max_gain"] = max(
            (r.get("day_gain") for r in rows if r.get("day_gain") is not None),
            default=best.get("day_gain"),
        )
        if best.get("turnover") is None:
            best["turnover"] = max((r.get("turnover") for r in rows if r.get("turnover") is not None), default=None)
        if best.get("funding_rate") is None:
            best["funding_rate"] = next((r.get("funding_rate") for r in rows if r.get("funding_rate") is not None), None)
        if best.get("oi_usd") is None:
            best["oi_usd"] = max((r.get("oi_usd") for r in rows if r.get("oi_usd") is not None), default=None)
        if best.get("prem_pct") is None:
            best["prem_pct"] = next((r.get("prem_pct") for r in rows if r.get("prem_pct") is not None), None)
        out.append(best)
    out.sort(key=lambda r: (-(r.get("max_gain") if r.get("max_gain") is not None else -999), r.get("coin", "")))
    return out


def _fmt_usd_compact(val):
    if val is None:
        return "-"
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "-"
    if v >= 1e9:
        return f"${v/1e9:.2f}B"
    if v >= 1e6:
        return f"${v/1e6:.1f}M"
    if v >= 1e3:
        return f"${v/1e3:.0f}K"
    return f"${v:.0f}"


def _fmt_val_rate(val, chg=None):
    if val is None:
        return "-", None
    base = _fmt_usd_compact(val)
    if base == "-":
        return "-", None
    if chg is not None:
        pct = float(chg) * 100.0
        sign = "+" if pct > 0 else ""
        return f"{base} ({sign}{pct:.1f}%)", chg
    return base, None


def _fmt_supply(circ, max_s):
    def compact_n(v):
        if v is None:
            return None
        v = float(v)
        if v >= 1e12: return f"{v / 1e12:.1f}T"
        if v >= 1e9: return f"{v / 1e9:.2f}B" if v < 10e9 else f"{v / 1e9:.1f}B"
        if v >= 1e6: return f"{v / 1e6:.1f}M"
        if v >= 1e3: return f"{v / 1e3:.0f}K"
        return f"{v:.0f}"
    c_s, m_s = compact_n(circ), compact_n(max_s)
    if c_s and m_s:
        return f"{c_s}/{m_s}"
    return c_s or m_s or "-"



def _fmt_duration(sec):
    if sec is None:
        return "-"
    s = max(0, int(sec))
    if s < 3600:
        return f"{max(1, s // 60)}m" if s > 0 else "New"
    h = s / 3600.0
    if h < 48:
        return f"{h:.1f}h"
    days = int(h // 24)
    rem_h = int(round(h - days * 24))
    return f"{days}d {rem_h}h" if rem_h else f"{days}d"


def _fmt_ist_short(ts_str):
    if not ts_str:
        return "-"
    s = str(ts_str)
    return s[5:16] if len(s) >= 16 else s


def _fmt_top10(val):
    if val is None:
        return "-", None
    pct = float(val) * 100.0
    if pct >= 70.0:
        return f"⚠ {pct:.0f}%", "crit"
    if pct >= 50.0:
        return f"{pct:.0f}%", "warn"
    if pct < 30.0:
        return f"{pct:.0f}%", "safe"
    return f"{pct:.0f}%", "neu"


def _fmt_age(entered_at, now_epoch):
    if not entered_at or not now_epoch:
        return "-"
    try:
        dt = datetime.fromisoformat(str(entered_at))
        secs = max(0, int(float(now_epoch) - dt.timestamp()))
        if secs < 3600:
            return f"{max(1, secs // 60)}m"
        if secs < 86400:
            return f"{secs // 3600}h"
        return f"{secs // 86400}d"
    except Exception:
        return "-"


def _fmt_btc_banner(sources):
    btc = (sources or {}).get("BTC regime") or {}
    p = btc.get("price")
    g = btc.get("day_gain")
    fng = (sources or {}).get("Fear & Greed")
    fng_str = f"   |   F&G: {fng['value']} ({fng['label']})" if isinstance(fng, dict) and fng.get("value") is not None else ""
    if p is None:
        return fng_str
    if g is None:
        return f"   |   BTC: ${p:,.0f}{fng_str}"
    tag = "BULLISH" if g >= 0.015 else ("DUMP" if g <= -0.015 else "NEUTRAL")
    return f"   |   BTC: ${p:,.0f} ({g:+.1%} {tag}){fng_str}"



def _fmt_count_compact(val):
    if val is None:
        return "-"
    v = int(val)
    if v >= 1_000_000:
        return f"{v/1_000_000:.1f}M"
    if v >= 1_000:
        return f"{v/1_000:.1f}K"
    return str(v)


def _fmt_onchain_banner(onchain):
    macro = (onchain or {}).get("macro") or {}
    parts = []
    sm = macro.get("stable_mcap")
    sc = macro.get("stable_7d_chg")
    if sm:
        s_txt = f"Stablecoins: {_fmt_usd_compact(sm)}"
        if sc is not None:
            s_txt += f" ({sc:+.1%} 7d)"
        parts.append(s_txt)
    dv = macro.get("dex_vol_24h")
    dc = macro.get("dex_vol_1d_chg")
    if dv:
        d_txt = f"Global DEX 24h: {_fmt_usd_compact(dv)}"
        if dc is not None:
            d_txt += f" ({dc:+.1%})"
        parts.append(d_txt)
    fee = macro.get("btc_fee_sat")
    if fee is not None:
        parts.append(f"BTC Fee: {fee} sat/vB")
    return ("   |   " + "   |   ".join(parts)) if parts else ""


def _onchain_signal(oc, oi_usd):
    if not oc:
        return "CEX ONLY", "cool"
    liq = oc.get("dex_liq")
    dvol = oc.get("dex_vol_24h") or 0
    bp = oc.get("buy_pct")
    tvl7 = oc.get("tvl_7d_chg")
    if liq is not None and oi_usd and oi_usd >= 5_000_000 and (liq / oi_usd) < 0.03:
        return "THIN LIQ", "red"
    if bp is not None and dvol >= 100_000:
        if bp <= 0.45:
            return "ON-CHAIN SELL", "red"
        if bp >= 0.58:
            return "ON-CHAIN BUY", "grn"
    if tvl7 is not None:
        if tvl7 <= -0.05:
            return "TVL DRAIN", "red"
        if tvl7 >= 0.05:
            return "TVL GROWING", "grn"
    if liq is None and oc.get("tvl") is None:
        return "CEX ONLY", "cool"
    return "NEUTRAL", "neu"


def _setup_tag(metrics):
    r1h = (metrics.get("1h") or {}).get("rsi")
    r4h = (metrics.get("4h") or {}).get("rsi")
    r1d = (metrics.get("1d") or {}).get("rsi")
    r1w = (metrics.get("1w") or {}).get("rsi")
    macro_hot = (r1d is not None and r1d >= 70) or (r1w is not None and r1w >= 70)
    short_cool = (r1h is not None and r1h < 70) or (r4h is not None and r4h < 70)
    local_hot = (r1h is not None and r1h >= 70) or (r4h is not None and r4h >= 70)
    if macro_hot and short_cool:
        return "SHORT WATCH", 0
    if macro_hot:
        return "PEAK HEAT", 1
    if local_hot:
        return "LOCAL HEAT", 2
    return "COOLED", 3


def _rsi_arrow_str(m):
    if not m or m.get("rsi") is None:
        return None, None
    val = float(m["rsi"])
    prev = m.get("previous_rsi")
    arrow = ""
    if prev is not None:
        diff = val - float(prev)
        if diff >= 0.3:
            arrow = " ↑"
        elif diff <= -0.3:
            arrow = " ↓"
    return f"{val:.1f}{arrow}", val


def _apply_adaptive_widths(ws, headers, min_widths, max_lens):
    for i, (h, mw) in enumerate(zip(headers, min_widths)):
        w = max(mw, min(len(h) + 3, max_lens.get(i, len(h)) + 2.5))
        ws.set_column(i, i, round(w, 1))


def make_report(file, snapshot, schedule=None, history=None, weekly=None, bars=None, research=None):
    wb = xlsxwriter.Workbook(str(file), {"nan_inf_to_errors": True})

    # === REFINED PALETTE (STRICTLY ONE SINGLE GREEN SHADE: #DCFCE7 / #166534) ===
    FONT = "Calibri"
    NAVY = "#0F172A"
    SLATE = "#1E293B"
    SUB_BG = "#F1F5F9"
    ZEBRA = "#F8FAFC"
    BORDER = "#E2E8F0"
    TEXT_DARK = "#0F172A"
    TEXT_MUTED = "#64748B"

    RED_BG, RED_FG = "#FEE2E2", "#991B1B"
    AMB_BG, AMB_FG = "#FEF3C7", "#92400E"
    GRN_BG, GRN_FG = "#DCFCE7", "#166534"  # ONLY GREEN SHADE IN ENTIRE WORKBOOK
    COOL_BG, COOL_FG = "#E2E8F0", "#475569"

    def F(**kw):
        base = {"font_name": FONT, "font_size": 10, "valign": "vcenter", "border": 1, "border_color": BORDER}
        base.update(kw)
        return wb.add_format(base)

    fmt_title = wb.add_format({"font_name": FONT, "font_size": 13, "bold": True, "font_color": "#FFFFFF", "bg_color": NAVY, "valign": "vcenter", "indent": 1})
    fmt_kpi = wb.add_format({"font_name": FONT, "font_size": 9.5, "bold": True, "font_color": "#334155", "bg_color": SUB_BG, "valign": "vcenter", "indent": 1, "bottom": 2, "bottom_color": "#CBD5E1"})
    fmt_hdr = wb.add_format({"font_name": FONT, "font_size": 9.5, "bold": True, "font_color": "#FFFFFF", "bg_color": SLATE, "align": "center", "valign": "vcenter", "border": 1, "border_color": "#334155"})

    def pair(extra):
        opts = {"font_color": TEXT_DARK, **extra}
        return (F(bg_color="#FFFFFF", **opts), F(bg_color=ZEBRA, **opts))

    f_coin = pair({"bold": True, "align": "left"})
    f_src = pair({"align": "center", "font_color": TEXT_MUTED, "font_size": 9.5})
    f_price = pair({"align": "right", "num_format": "#,##0.0000"})
    f_price_sm = pair({"align": "right", "num_format": "0.000000"})
    f_pct_neu = pair({"align": "right", "num_format": "+0.0%;-0.0%;0.0%"})
    f_prem_neu = pair({"align": "right", "num_format": "+0.00%;-0.00%;0.00%", "font_size": 9.5})
    f_num_neu = pair({"align": "center", "num_format": "0.0"})
    f_txt_ctr = pair({"align": "center"})
    f_txt_left = pair({"align": "left", "font_size": 9.5})
    f_vol = pair({"align": "right", "font_size": 9.5})
    f_fund_neu = pair({"align": "right", "num_format": "+0.000%;-0.000%;0.000%", "font_size": 9.5})

    # Highlighted semantic formats (1 Red, 1 Amber, 1 Green, 1 Grey)
    f_heat_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="center", num_format="0.0")
    f_heat_amb = F(bg_color=AMB_BG, font_color=AMB_FG, bold=True, align="center", num_format="0.0")
    f_heat_grn = F(bg_color=GRN_BG, font_color=GRN_FG, bold=True, align="center", num_format="0.0")

    f_txt_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="center", font_size=9.5)
    f_txt_amb = F(bg_color=AMB_BG, font_color=AMB_FG, bold=True, align="center", font_size=9.5)
    f_txt_grn = F(bg_color=GRN_BG, font_color=GRN_FG, bold=True, align="center", font_size=9.5)
    f_txt_cool = F(bg_color=COOL_BG, font_color=COOL_FG, bold=True, align="center", font_size=9.5)

    f_pct_grn = F(bg_color=GRN_BG, font_color=GRN_FG, bold=True, align="right", num_format="+0.0%;-0.0%;0.0%")
    f_pct_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="right", num_format="+0.0%;-0.0%;0.0%")

    f_prem_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="right", num_format="+0.00%;-0.00%;0.00%", font_size=9.5)
    f_prem_amb = F(bg_color=AMB_BG, font_color=AMB_FG, bold=True, align="right", num_format="+0.00%;-0.00%;0.00%", font_size=9.5)

    f_fund_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="right", num_format="+0.000%;-0.000%;0.000%", font_size=9.5)
    f_fund_amb = F(bg_color=AMB_BG, font_color=AMB_FG, bold=True, align="right", num_format="+0.000%;-0.000%;0.000%", font_size=9.5)

    f_oi_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="right", font_size=9.5)
    f_oi_grn = F(bg_color=GRN_BG, font_color=GRN_FG, bold=True, align="right", font_size=9.5)

    f_ratio_neu = pair({"align": "right", "num_format": "0.0%"})
    f_ratio_grn = F(bg_color=GRN_BG, font_color=GRN_FG, bold=True, align="right", num_format="0.0%")
    f_ratio_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="right", num_format="0.0%")
    f_ratio_amb = F(bg_color=AMB_BG, font_color=AMB_FG, bold=True, align="right", num_format="0.0%")
    f_err_cat = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="center")
    f_ok_row = F(bg_color=GRN_BG, font_color=GRN_FG, bold=True, align="left")

    def heat_fmt(val, z):
        if val is None:
            return f_num_neu[z]
        if val >= 80:
            return f_heat_red
        if val >= 70:
            return f_heat_amb
        if val < 40:
            return f_heat_grn
        return f_num_neu[z]

    def arrow_heat_fmt(val, z):
        if val is None:
            return f_txt_ctr[z]
        if val >= 80:
            return f_txt_red
        if val >= 70:
            return f_txt_amb
        if val < 40:
            return f_txt_grn
        return f_txt_ctr[z]

    def pct_fmt(val, z):
        if val is None:
            return f_pct_neu[z]
        if val > 0.0001:
            return f_pct_grn
        if val < -0.0001:
            return f_pct_red
        return f_pct_neu[z]

    def fund_fmt(val, z):
        if val is None:
            return f_fund_neu[z]
        if val <= -0.0003:   # <= -0.03% -> Short squeeze trap!
            return f_fund_red
        if val >= 0.0003:    # >= +0.03% -> Crowded longs!
            return f_fund_amb
        return f_fund_neu[z]

    def prem_fmt(val, z):
        if val is None:
            return f_prem_neu[z]
        if val <= -0.003:    # Perp below Spot -> Short squeeze risk!
            return f_prem_red
        if val >= 0.003:     # Perp above Spot -> Degens chasing longs!
            return f_prem_amb
        return f_prem_neu[z]

    def rate_fmt(chg, z):
        if chg is None:
            return f_vol[z]
        if chg >= 0.02:
            return f_oi_grn
        if chg <= -0.02:
            return f_oi_red
        return f_vol[z]

    def oi_mcap_fmt(val, z):
        if val is None:
            return f_pct_neu[z]
        if val >= 0.50:
            return f_pct_red
        if val >= 0.25:
            return f_fund_amb
        return f_pct_neu[z]

    def volx_fmt(val, z):
        if val is None:
            return f_txt_ctr[z]
        if val >= 3.0:       # Blow-off climax spike
            return f_txt_red
        if val >= 2.0:       # High expansion
            return f_txt_amb
        if val <= 0.6:       # Buying drying up
            return f_txt_cool
        return f_txt_ctr[z]

    def setup_fmt(tag):
        if tag == "SHORT WATCH":
            return f_txt_red
        if tag in ("PEAK HEAT", "LOCAL HEAT"):
            return f_txt_amb
        return f_txt_cool

    def write_price(ws, r, c, val, z):
        if val is None:
            ws.write(r, c, "-", f_txt_ctr[z])
        else:
            ws.write_number(r, c, float(val), f_price_sm[z] if abs(float(val)) < 0.01 else f_price[z])

    def setup_sheet(ws, title, kpi, headers):
        ws.hide_gridlines(2)
        ws.set_landscape()
        ws.fit_to_pages(1, 0)
        ws.set_row(0, 26)
        ws.set_row(1, 20)
        ws.set_row(2, 6)
        ws.set_row(3, 24)
        last_col = len(headers) - 1
        ws.merge_range(0, 0, 0, last_col, title, fmt_title)
        ws.merge_range(1, 0, 1, last_col, kpi, fmt_kpi)
        for i, h in enumerate(headers):
            ws.write(3, i, h, fmt_hdr)
        ws.freeze_panes(4, 2)

    sched = str(snapshot.get("scheduled_ist", "")).replace("T", " ")[:16] + " IST"
    now_epoch = snapshot.get("epoch")
    sources = snapshot.get("sources") or {}
    btc_str = _fmt_btc_banner(sources)

    # Cross-venue lookup maps (0 extra API calls!)
    venue_vol, venue_fund, venue_oi, venue_prem = {}, {}, {}, {}
    for er in snapshot.get("exchange_rows") or []:
        sym = er.get("coin")
        if not sym:
            continue
        if er.get("turnover") is not None:
            venue_vol[sym] = max(venue_vol.get(sym, 0.0), float(er["turnover"]))
        if er.get("funding_rate") is not None and sym not in venue_fund:
            venue_fund[sym] = float(er["funding_rate"])
        if er.get("oi_usd") is not None:
            venue_oi[sym] = max(venue_oi.get(sym, 0.0), float(er["oi_usd"]))
        if er.get("prem_pct") is not None and sym not in venue_prem:
            venue_prem[sym] = float(er["prem_pct"])

    # =====================================================================
    # TAB 1: WATCHLIST (ADAPTIVE TOP-DOWN + MICROSTRUCTURE EDGE VIEW)
    # =====================================================================
    coins = list(snapshot.get("coins") or [])
    enriched = []
    for c in coins:
        m = c.get("metrics") or {}
        tag, pri = _setup_tag(m)
        macro_max = max(
            (x for x in ((m.get("1d") or {}).get("rsi"), (m.get("1w") or {}).get("rsi")) if x is not None),
            default=-1.0,
        )
        local_max = max(
            (x for x in ((m.get("1h") or {}).get("rsi"), (m.get("4h") or {}).get("rsi")) if x is not None),
            default=-1.0,
        )
        enriched.append((pri, -macro_max, -local_max, c.get("symbol", ""), tag, c))
    enriched.sort(key=lambda x: (x[0], x[1], x[2], x[3]))

    short_watch_n = sum(1 for x in enriched if x[4] == "SHORT WATCH")
    peak_heat_n = sum(1 for x in enriched if x[4] in ("PEAK HEAT", "LOCAL HEAT"))

    w_headers = [
        "Coin", "Setup", "Price", "Peak", "Day %", "Peak %",
        "Vol x", "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W", "MFI 1D", "MFI 1W",
        "OI", "MCap", "FDV", "Spot Vol", "Fut Vol", "OI/MCap", "Supply",
        "Fund %", "Prem %", "Top10 %", "Source", "Age",
    ]
    w_min_w = [
        9.5, 13, 10, 10, 7.5, 7.5,
        6.5, 8.5, 8.5, 7.5, 7.5, 7.5, 7.5,
        14, 8.5, 8.5, 14, 14, 8.5, 11,
        8.5, 8, 9.5, 12, 5.5,
    ]
    w_lens = {}
    ws1 = wb.add_worksheet("Watchlist")
    setup_sheet(
        ws1,
        "RSI WATCHLIST — TOP-DOWN & MICROSTRUCTURE EDGE",
        f"Time: {sched}{btc_str}   |   Coins: {len(enriched)}   |   SHORT WATCH: {short_watch_n}   |   HEAT: {peak_heat_n}",
        w_headers,
    )

    oc_coins_wl = ((snapshot.get("onchain") or {}).get("coins") or {})
    for idx, (_, _, _, _, tag, c) in enumerate(enriched):
        r = 4 + idx
        z = idx % 2
        ws1.set_row(r, 20)
        sym = c.get("symbol", "")
        m = c.get("metrics") or {}
        mcap = c.get("mcap")
        fdv = c.get("fdv")
        spot_vol, spot_chg = c.get("spot_vol"), c.get("spot_vol_chg")
        fut_vol, fut_chg = c.get("fut_vol"), c.get("fut_vol_chg")
        oi_usd = c.get("oi_usd") if c.get("oi_usd") is not None else venue_oi.get(sym)
        oi_chg = c.get("oi_chg")
        oi_mcap = c.get("oi_mcap")
        fund = c.get("funding_rate") if c.get("funding_rate") is not None else venue_fund.get(sym)
        prem = c.get("prem_pct") if c.get("prem_pct") is not None else venue_prem.get(sym)
        vol_x = (m.get("1h") or {}).get("vol_ratio") or (m.get("4h") or {}).get("vol_ratio")

        src_txt = _short_source(c.get("exchange"), c.get("market"))
        mcap_txt = _fmt_usd_compact(mcap)
        fdv_txt = _fmt_usd_compact(fdv)
        svol_txt, _ = _fmt_val_rate(spot_vol, spot_chg)
        fvol_txt, _ = _fmt_val_rate(fut_vol, fut_chg)
        oi_txt, _ = _fmt_val_rate(oi_usd, oi_chg)
        sup_txt = _fmt_supply(c.get("circ_supply"), c.get("max_supply"))
        age_txt = _fmt_age(c.get("entered_at"), now_epoch)

        ws1.write(r, 0, sym, f_coin[z])
        ws1.write(r, 1, tag, setup_fmt(tag))
        write_price(ws1, r, 2, c.get("price"), z)
        write_price(ws1, r, 3, c.get("peak"), z)

        if c.get("day_gain") is not None:
            ws1.write_number(r, 4, float(c["day_gain"]), pct_fmt(c["day_gain"], z))
        else:
            ws1.write(r, 4, "-", f_txt_ctr[z])

        if c.get("from_peak") is not None:
            ws1.write_number(r, 5, float(c["from_peak"]), pct_fmt(c["from_peak"], z))
        else:
            ws1.write(r, 5, "-", f_txt_ctr[z])

        if vol_x is not None:
            ws1.write(r, 6, f"{float(vol_x):.1f}x", volx_fmt(float(vol_x), z))
        else:
            ws1.write(r, 6, "-", f_txt_ctr[z])

        s1h, v1h = _rsi_arrow_str(m.get("1h"))
        s4h, v4h = _rsi_arrow_str(m.get("4h"))
        ws1.write(r, 7, s1h if s1h is not None else "-", arrow_heat_fmt(v1h, z))
        ws1.write(r, 8, s4h if s4h is not None else "-", arrow_heat_fmt(v4h, z))

        for ci, (tf, key) in enumerate((("1d", "rsi"), ("1w", "rsi"), ("1d", "mfi"), ("1w", "mfi")), 9):
            v = (m.get(tf) or {}).get(key)
            if v is not None:
                ws1.write_number(r, ci, float(v), heat_fmt(v, z))
            else:
                ws1.write(r, ci, "-", f_txt_ctr[z])

        ws1.write(r, 13, oi_txt, rate_fmt(oi_chg, z))
        ws1.write(r, 14, mcap_txt, f_vol[z])
        ws1.write(r, 15, fdv_txt, f_vol[z])
        ws1.write(r, 16, svol_txt, rate_fmt(spot_chg, z))
        ws1.write(r, 17, fvol_txt, rate_fmt(fut_chg, z))

        if oi_mcap is not None:
            ws1.write_number(r, 18, float(oi_mcap), oi_mcap_fmt(float(oi_mcap), z))
        else:
            ws1.write(r, 18, "-", f_txt_ctr[z])

        ws1.write(r, 19, sup_txt, f_src[z])

        if fund is not None:
            ws1.write_number(r, 20, float(fund), fund_fmt(fund, z))
        else:
            ws1.write(r, 20, "-", f_txt_ctr[z])

        if prem is not None:
            ws1.write_number(r, 21, float(prem), prem_fmt(prem, z))
        else:
            ws1.write(r, 21, "-", f_txt_ctr[z])

        t10_val = c.get("top10_pct")
        if t10_val is None:
            t10_val = (oc_coins_wl.get(sym) or {}).get("top10_pct")
        t10_txt, t10_kind = _fmt_top10(t10_val)
        t10_fmt = f_txt_red if t10_kind == "crit" else (f_txt_amb if t10_kind == "warn" else (f_txt_grn if t10_kind == "safe" else f_txt_ctr[z]))

        ws1.write(r, 22, t10_txt, t10_fmt)
        ws1.write(r, 23, src_txt, f_src[z])
        ws1.write(r, 24, age_txt, f_src[z])

        for ci, txt in ((0, sym), (1, tag), (13, oi_txt), (14, mcap_txt), (15, fdv_txt), (16, svol_txt), (17, fvol_txt), (19, sup_txt), (22, t10_txt), (23, src_txt), (24, age_txt)):
            w_lens[ci] = max(w_lens.get(ci, 0), len(str(txt)))

    _apply_adaptive_widths(ws1, w_headers, w_min_w, w_lens)
    if enriched:
        ws1.autofilter(3, 0, 3 + len(enriched), len(w_headers) - 1)

    # =====================================================================
    # TAB 2: TOP GAINERS (DEDUPLICATED + MICROSTRUCTURE)
    # =====================================================================
    gainers = _dedupe_gainers(snapshot.get("gainers") or [])
    g_headers = [
        "#", "Coin", "Source", "Price", "Day %", "Vol 24h", "OI", "Fund %", "Prem %", "Vol x",
        "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W", "MFI 1D", "Gainer On",
    ]
    g_min_w = [4.5, 9.5, 12, 10, 7.5, 8.5, 8.5, 8.5, 8, 6.5, 8.5, 8.5, 7.5, 7.5, 7.5, 22]
    g_lens = {}
    ws2 = wb.add_worksheet("Top Gainers")
    setup_sheet(
        ws2,
        "DAILY TOP GAINERS — DEDUPLICATED",
        f"Time: {sched}{btc_str}   |   Unique Gainers: {len(gainers)}",
        g_headers,
    )

    for idx, g in enumerate(gainers):
        r = 4 + idx
        z = idx % 2
        ws2.set_row(r, 20)
        sym = g.get("coin", "")
        m = g.get("metrics") or {}
        vol = g.get("turnover") if g.get("turnover") is not None else venue_vol.get(sym)
        oi_usd = g.get("oi_usd") if g.get("oi_usd") is not None else venue_oi.get(sym)
        fund = g.get("funding_rate") if g.get("funding_rate") is not None else venue_fund.get(sym)
        prem = g.get("prem_pct") if g.get("prem_pct") is not None else venue_prem.get(sym)
        vol_x = (m.get("1h") or {}).get("vol_ratio") or (m.get("4h") or {}).get("vol_ratio")

        src_txt = _short_source(g.get("exchange"), g.get("market"))
        vol_txt = _fmt_usd_compact(vol)
        oi_txt = _fmt_usd_compact(oi_usd)
        ex_txt = ", ".join(g.get("gainer_exchanges") or [])

        ws2.write_number(r, 0, idx + 1, f_txt_ctr[z])
        ws2.write(r, 1, sym, f_coin[z])
        ws2.write(r, 2, src_txt, f_src[z])
        write_price(ws2, r, 3, g.get("price"), z)

        dg = g.get("max_gain")
        if dg is not None:
            ws2.write_number(r, 4, float(dg), pct_fmt(dg, z))
        else:
            ws2.write(r, 4, "-", f_txt_ctr[z])

        ws2.write(r, 5, vol_txt, f_vol[z])
        ws2.write(r, 6, oi_txt, f_vol[z])

        if fund is not None:
            ws2.write_number(r, 7, float(fund), fund_fmt(fund, z))
        else:
            ws2.write(r, 7, "-", f_txt_ctr[z])

        if prem is not None:
            ws2.write_number(r, 8, float(prem), prem_fmt(prem, z))
        else:
            ws2.write(r, 8, "-", f_txt_ctr[z])

        if vol_x is not None:
            ws2.write(r, 9, f"{float(vol_x):.1f}x", volx_fmt(float(vol_x), z))
        else:
            ws2.write(r, 9, "-", f_txt_ctr[z])

        s1h, v1h = _rsi_arrow_str(m.get("1h"))
        s4h, v4h = _rsi_arrow_str(m.get("4h"))
        ws2.write(r, 10, s1h if s1h is not None else "-", arrow_heat_fmt(v1h, z))
        ws2.write(r, 11, s4h if s4h is not None else "-", arrow_heat_fmt(v4h, z))

        for ci, (tf, key) in enumerate((("1d", "rsi"), ("1w", "rsi"), ("1d", "mfi")), 12):
            v = (m.get(tf) or {}).get(key)
            if v is not None:
                ws2.write_number(r, ci, float(v), heat_fmt(v, z))
            else:
                ws2.write(r, ci, "-", f_txt_ctr[z])

        ws2.write(r, 15, ex_txt, f_txt_left[z])
        for ci, txt in ((1, sym), (2, src_txt), (5, vol_txt), (6, oi_txt), (15, ex_txt)):
            g_lens[ci] = max(g_lens.get(ci, 0), len(str(txt)))

    _apply_adaptive_widths(ws2, g_headers, g_min_w, g_lens)
    if gainers:
        ws2.autofilter(3, 0, 3 + len(gainers), len(g_headers) - 1)

    # =====================================================================
    # TAB 3: ON-CHAIN ANALYTICS (FREE DEX LIQUIDITY, BUY/SELL FLOW & TVL)
    # =====================================================================
    onchain = snapshot.get("onchain") or {}
    oc_coins = onchain.get("coins") or {}
    oc_banner = _fmt_onchain_banner(onchain)
    oc_covered = sum(1 for _, _, _, _, _, c in enriched if oc_coins.get(c.get("symbol", "")))

    has_tvl_data = any(
        (oc_coins.get(c.get("symbol", "")) or {}).get("tvl") is not None
        or (oc_coins.get(c.get("symbol", "")) or {}).get("fees_24h") is not None
        for _, _, _, _, _, c in enriched
    )
    if has_tvl_data:
        oc_headers = [
            "Coin", "Setup", "Price", "Chain / DEX", "DEX Liq", "DEX Vol 24h",
            "Buys / Sells", "Buy %", "Liq / OI", "Protocol TVL", "TVL 7d %",
            "MCap / TVL", "Fees 24h", "Signal",
        ]
        oc_min_w = [9.5, 13, 10, 18, 10, 11, 13, 8, 8.5, 11, 9, 10, 10, 14]
    else:
        oc_headers = [
            "Coin", "Setup", "Price", "Chain / DEX", "DEX Liq", "DEX Vol 24h",
            "Buys / Sells", "Buy %", "Liq / OI", "Signal",
        ]
        oc_min_w = [9.5, 13, 10, 18, 10, 11, 13, 8, 8.5, 14]
    oc_lens = {}
    ws_oc = wb.add_worksheet("On-Chain")
    setup_sheet(
        ws_oc,
        "ON-CHAIN ANALYTICS — DEX LIQUIDITY & FLOW" if not has_tvl_data else "ON-CHAIN ANALYTICS — DEX LIQUIDITY, FLOW & TVL",
        f"Time: {sched}{oc_banner}   |   Covered: {oc_covered}/{len(enriched)}",
        oc_headers,
    )

    for idx, (_, _, _, _, tag, c) in enumerate(enriched):
        r = 4 + idx
        z = idx % 2
        ws_oc.set_row(r, 20)
        sym = c.get("symbol", "")
        oc = oc_coins.get(sym) or {}
        oi_usd = c.get("oi_usd") if c.get("oi_usd") is not None else venue_oi.get(sym)
        mcap = c.get("mcap")

        chain = oc.get("top_chain")
        dex = oc.get("top_dex")
        cd_txt = f"{chain} ({dex})" if (chain and dex) else (chain or dex or "-")
        liq = oc.get("dex_liq")
        dvol = oc.get("dex_vol_24h")
        buys, sells = oc.get("buys_24h"), oc.get("sells_24h")
        bs_txt = f"{_fmt_count_compact(buys)} / {_fmt_count_compact(sells)}" if (buys is not None and sells is not None and (buys + sells) > 0) else "-"
        bp = oc.get("buy_pct")
        liq_oi = (liq / oi_usd) if (liq is not None and oi_usd and oi_usd > 0) else None
        tvl = oc.get("tvl")
        tvl7 = oc.get("tvl_7d_chg")
        mcap_tvl = (mcap / tvl) if (mcap and tvl and tvl > 0) else None
        fees24 = oc.get("fees_24h")
        sig_txt, sig_kind = _onchain_signal(oc, oi_usd)

        liq_txt = _fmt_usd_compact(liq)
        dvol_txt = _fmt_usd_compact(dvol)
        tvl_txt = _fmt_usd_compact(tvl)
        fees_txt = _fmt_usd_compact(fees24)

        ws_oc.write(r, 0, sym, f_coin[z])
        ws_oc.write(r, 1, tag, setup_fmt(tag))
        write_price(ws_oc, r, 2, c.get("price"), z)
        ws_oc.write(r, 3, cd_txt, f_src[z])
        ws_oc.write(r, 4, liq_txt, f_vol[z])
        ws_oc.write(r, 5, dvol_txt, f_vol[z])
        ws_oc.write(r, 6, bs_txt, f_txt_ctr[z])

        if bp is not None:
            bp_fmt = f_ratio_grn if bp >= 0.55 else (f_ratio_red if bp <= 0.45 else f_ratio_neu[z])
            ws_oc.write_number(r, 7, float(bp), bp_fmt)
        else:
            ws_oc.write(r, 7, "-", f_txt_ctr[z])

        if liq_oi is not None:
            lo_fmt = f_ratio_red if liq_oi < 0.05 else (f_ratio_amb if liq_oi < 0.15 else (f_ratio_grn if liq_oi >= 0.25 else f_ratio_neu[z]))
            ws_oc.write_number(r, 8, float(liq_oi), lo_fmt)
        else:
            ws_oc.write(r, 8, "-", f_txt_ctr[z])

        sig_fmt = f_txt_red if sig_kind == "red" else (f_txt_grn if sig_kind == "grn" else (f_txt_cool if sig_kind == "cool" else f_txt_ctr[z]))
        if has_tvl_data:
            ws_oc.write(r, 9, tvl_txt, f_vol[z])
            if tvl7 is not None:
                ws_oc.write_number(r, 10, float(tvl7), pct_fmt(tvl7, z))
            else:
                ws_oc.write(r, 10, "-", f_txt_ctr[z])
            if mcap_tvl is not None:
                mt_txt = f"{mcap_tvl:.1f}x"
                mt_fmt = f_txt_amb if mcap_tvl >= 5.0 else (f_txt_grn if mcap_tvl <= 1.5 else f_txt_ctr[z])
                ws_oc.write(r, 11, mt_txt, mt_fmt)
            else:
                ws_oc.write(r, 11, "-", f_txt_ctr[z])
            ws_oc.write(r, 12, fees_txt, f_vol[z])
            ws_oc.write(r, 13, sig_txt, sig_fmt)
            for ci, txt in ((0, sym), (1, tag), (3, cd_txt), (4, liq_txt), (5, dvol_txt), (6, bs_txt), (9, tvl_txt), (12, fees_txt), (13, sig_txt)):
                oc_lens[ci] = max(oc_lens.get(ci, 0), len(str(txt)))
        else:
            ws_oc.write(r, 9, sig_txt, sig_fmt)
            for ci, txt in ((0, sym), (1, tag), (3, cd_txt), (4, liq_txt), (5, dvol_txt), (6, bs_txt), (9, sig_txt)):
                oc_lens[ci] = max(oc_lens.get(ci, 0), len(str(txt)))

    _apply_adaptive_widths(ws_oc, oc_headers, oc_min_w, oc_lens)
    if enriched:
        ws_oc.autofilter(3, 0, 3 + len(enriched), len(oc_headers) - 1)

    # =====================================================================
    # TAB 3: ERRORS ONLY (STRICT ERROR REPORTING — ZERO EXCESS DATA)
    # =====================================================================
    errors = []
    if sources.get("Run failure"):
        errors.append(("Scan", "Engine", str(sources["Run failure"])))
    if sources.get("CMC refresh"):
        errors.append(("CMC", "Universe", str(sources["CMC refresh"])))
    if "PAUSED" in str(sources.get("Admission decision", "")):
        errors.append(("Admission", "CMC / Baseline", str(sources["Admission decision"])))
    baseline_msg = str(sources.get("06:00 baseline", ""))
    if "MISSING" in baseline_msg or "Fallback" in baseline_msg:
        errors.append(("Baseline", "06:00 IST", baseline_msg))

    for ex in EXCHANGES:
        ex_info = sources.get(ex) or {}
        ex_errs = ex_info.get("errors") or {}
        if ex_errs:
            detail = ", ".join(f"{mkt}={err}" for mkt, err in ex_errs.items())
            if ex == "Binance" and "futures" in ex_errs and "spot" not in ex_errs:
                detail += " (Spot fallback active)"
            errors.append(("Exchange", ex, detail))

    for c in coins:
        st = str(c.get("status") or "OK")
        if st != "OK":
            errors.append(("Coin", c.get("symbol", "?"), st))


    # =====================================================================
    # TAB 4: SQUEEZES (4-STAGE SHORT/LONG SQUEEZE TRACKER + TAKER % + FUND INT)
    # =====================================================================
    sq_data = snapshot.get("squeezes") or {}
    sq_active = sq_data.get("active") or []
    sq_hist = sq_data.get("history") or []
    sq_thr = sq_data.get("thresholds") or {}
    sq_stats = sq_data.get("stats") or {}
    sq_rows = list(sq_active) + list(sq_hist)
    s_short_n = sum(1 for x in sq_active if x.get("type") == "SHORT SQUEEZE")
    s_long_n = sum(1 for x in sq_active if x.get("type") == "LONG SQUEEZE")
    st_s = sq_stats.get("short") or {}
    st_l = sq_stats.get("long") or {}
    avg_parts = []
    if st_s.get("count"):
        avg_parts.append(f"Avg Short Sq: {_fmt_duration(st_s.get('avg_dur_sec'))} ({(st_s.get('avg_move_pct') or 0)*100:+.0f}%)")
    if st_l.get("count"):
        avg_parts.append(f"Avg Long Sq: {_fmt_duration(st_l.get('avg_dur_sec'))} ({(st_l.get('avg_move_pct') or 0)*100:+.0f}%)")
    avg_txt = ("   |   " + " · ".join(avg_parts)) if avg_parts else ""
    thr_txt = (
        f"Short>={sq_thr.get('short_day_pct', 15):+.0f}% / Fund<={sq_thr.get('short_fund_pct', -0.03):+.2f}%"
        f" | Long<={sq_thr.get('long_day_pct', -12):+.0f}% / OI<={sq_thr.get('long_oi_drop_pct', -10):+.0f}%"
    )

    ws_sq = wb.add_worksheet("Squeezes")
    sq_headers = [
        "Coin", "Type", "Phase", "Start (IST)", "End (IST)", "Duration",
        "Start Price", "Peak / Low", "Current", "Move %", "Peak Fund %", "OI Chg %", "Taker Buy %", "Vol x", "Trigger Reason",
    ]
    sq_min_w = [10, 15, 13, 14, 14, 10, 12, 12, 12, 10, 15, 10, 11, 8, 36]
    setup_sheet(
        ws_sq,
        "SHORT & LONG SQUEEZE TRACKER (4-STAGE)",
        f"Time: {sched}   |   Live: {len(sq_active)} (S:{s_short_n}, L:{s_long_n})   |   History: {len(sq_hist)}{avg_txt}   |   {thr_txt}",
        sq_headers,
    )
    sq_lens = {}

    if not sq_rows:
        ws_sq.set_row(4, 22)
        ws_sq.write(4, 0, "-", f_txt_ctr[0])
        ws_sq.write(4, 1, "No active or recent squeezes yet (tracking live every 30m scan).", f_txt_left[0])
    else:
        for idx, ev in enumerate(sq_rows):
            row_i = 4 + idx
            z = idx % 2
            ws_sq.set_row(row_i, 20)
            sym = str(ev.get("symbol") or "?")
            stype = str(ev.get("type") or "SHORT SQUEEZE")
            st = str(ev.get("status") or "ACTIVE")
            s_at = _fmt_ist_short(ev.get("start_at"))
            e_at = _fmt_ist_short(ev.get("end_at")) if st == "ENDED" else "LIVE"
            dur_txt = _fmt_duration(ev.get("duration_sec"))
            mv = ev.get("move_pct")
            ef = ev.get("extreme_fund")
            fi_h = ev.get("fund_interval_h")
            oic = ev.get("oi_chg_pct")
            tb = ev.get("taker_buy_pct")
            vx = ev.get("max_vol_x")
            trig = str(ev.get("trigger") or "-")
            if st == "ENDED" and ev.get("end_reason"):
                trig = f"{trig} | End: {ev['end_reason']}"

            phase_fmt = f_txt_grn if st == "EXHAUSTED" else (f_txt_red if st == "ACTIVE" else (f_txt_amb if st == "PRE-SQUEEZE" else f_txt_cool))
            ws_sq.write(row_i, 0, sym, f_coin[z])
            ws_sq.write(row_i, 1, stype, f_txt_grn if stype == "SHORT SQUEEZE" else f_txt_red)
            ws_sq.write(row_i, 2, st, phase_fmt)
            ws_sq.write(row_i, 3, s_at, f_txt_ctr[z])
            ws_sq.write(row_i, 4, e_at, f_txt_amb if st != "ENDED" else f_txt_ctr[z])
            ws_sq.write(row_i, 5, dur_txt, f_txt_ctr[z])
            write_price(ws_sq, row_i, 6, ev.get("start_price"), z)
            write_price(ws_sq, row_i, 7, ev.get("extreme_price"), z)
            write_price(ws_sq, row_i, 8, ev.get("current_price"), z)

            if mv is not None:
                mv_f = float(mv)
                ws_sq.write_number(row_i, 9, mv_f, f_pct_grn if mv_f >= 0.05 else (f_pct_red if mv_f <= -0.05 else f_pct_neu[z]))
            else:
                ws_sq.write(row_i, 9, "-", f_txt_ctr[z])

            if ef is not None:
                ef_f = float(ef)
                if fi_h and int(fi_h) < 8:
                    fund_txt = f"{ef_f*100:+.3f}% ({int(fi_h)}h)"
                    ws_sq.write(row_i, 10, fund_txt, f_txt_red if int(fi_h) == 1 else f_txt_amb)
                    sq_lens[10] = max(sq_lens.get(10, 0), len(fund_txt))
                else:
                    ws_sq.write_number(row_i, 10, ef_f, fund_fmt(ef_f, z))
            else:
                ws_sq.write(row_i, 10, "-", f_txt_ctr[z])

            if oic is not None:
                oic_f = float(oic)
                ws_sq.write_number(row_i, 11, oic_f, f_pct_grn if oic_f >= 0.10 else (f_pct_red if oic_f <= -0.10 else f_pct_neu[z]))
            else:
                ws_sq.write(row_i, 11, "-", f_txt_ctr[z])

            if tb is not None:
                tb_f = float(tb)
                tb_txt = f"{tb_f*100:.0f}%"
                tb_fmt = f_txt_red if tb_f <= 0.45 else (f_txt_grn if tb_f >= 0.55 else f_txt_ctr[z])
                ws_sq.write(row_i, 12, tb_txt, tb_fmt)
            else:
                ws_sq.write(row_i, 12, "-", f_txt_ctr[z])

            if vx is not None:
                ws_sq.write(row_i, 13, f"{float(vx):.1f}x", f_vol[z])
            else:
                ws_sq.write(row_i, 13, "-", f_txt_ctr[z])

            ws_sq.write(row_i, 14, trig, f_txt_left[z])
            for ci, txt in ((0, sym), (1, stype), (2, st), (3, s_at), (4, e_at), (5, dur_txt), (14, trig)):
                sq_lens[ci] = max(sq_lens.get(ci, 0), len(str(txt)))

    _apply_adaptive_widths(ws_sq, sq_headers, sq_min_w, sq_lens)
    if sq_rows:
        ws_sq.autofilter(3, 0, 3 + len(sq_rows), len(sq_headers) - 1)



    # =====================================================================
    # TAB 5: PAPER TRADES (VIRTUAL ₹10K / $115 ANTI-MAGMA AUTO-LOGGER)
    # =====================================================================
    pp = snapshot.get("paper") or {}
    if pp.get("enabled"):
        ws_pp = wb.add_worksheet("Paper Trades")
        pp_headers = [
            "Coin", "Side", "Status", "Opened (IST)", "Closed (IST)", "Duration",
            "Entry", "Current / Exit", "SL", "TP1 / TP2", "Margin", "Net PnL $", "PnL %", "Shield / Exit Note",
        ]
        pp_min_w = [10, 8, 15, 14, 14, 9, 11, 12, 11, 18, 9, 11, 9, 36]
        pp_eq = float(pp.get("equity") or pp.get("start_capital") or 115.0)
        pp_sc = float(pp.get("start_capital") or 115.0)
        pp_pnl = float(pp.get("total_pnl") or 0.0)
        pp_pnl_pct = float(pp.get("total_pnl_pct") or 0.0) * 100.0
        pp_wr = f"{pp['win_rate']:.1f}%" if pp.get("win_rate") is not None else "-"
        pp_open = pp.get("open_positions") or []
        pp_closed = pp.get("closed_trades") or []
        pp_blocked = pp.get("blocked_signals") or []
        ks_txt = f"LOCKED ({pp.get('kill_switch_reason') or 'Shield'})" if pp.get("kill_switch_active") else "ACTIVE"
        exp_txt = f"${pp['expectancy']:+.2f}/tr" if pp.get("expectancy") is not None else "-"
        dd_txt = f"{float(pp.get('max_drawdown_pct') or 0):.1f}%"
        verd_txt = str(pp.get("deploy_verdict") or "TESTING")
        setup_sheet(
            ws_pp,
            "PAPER TRADES — QUANT SHIELD ENGINE (FREQTRADE + JESSE + OCTOBOT)",
            f"Time: {sched}   |   Equity: ${pp_eq:.2f} / ${pp_sc:.0f} ({pp_pnl:+.2f} / {pp_pnl_pct:+.1f}%)   |   WR: {pp_wr} · Exp: {exp_txt} · MaxDD: {dd_txt}   |   Shield: {ks_txt}   |   Verdict: {verd_txt}",
            pp_headers,
        )
        pp_lens = {}
        row_i = 4
        if not pp_open and not pp_closed and not pp_blocked:
            ws_pp.set_row(row_i, 22)
            ws_pp.write(row_i, 0, "-", f_txt_ctr[0])
            ws_pp.write(row_i, 1, "Waiting for SHORT WATCH signal that passes all 5 Anti-MAGMA filters.", f_txt_left[0])
        else:
            all_pp = [("OPEN", x) for x in pp_open] + [("CLOSED", x) for x in pp_closed] + [("BLOCKED", x) for x in pp_blocked]
            for idx, (kind, item) in enumerate(all_pp):
                r = 4 + idx
                z = idx % 2
                ws_pp.set_row(r, 20)
                sym = str(item.get("symbol") or "?")
                if kind == "BLOCKED":
                    note = str(item.get("reasons") or "-")
                    ws_pp.write(r, 0, sym, f_coin[z])
                    ws_pp.write(r, 1, "SHORT", f_txt_cool)
                    ws_pp.write(r, 2, "SHIELD BLOCKED", f_txt_amb)
                    ws_pp.write(r, 3, "-", f_txt_ctr[z])
                    ws_pp.write(r, 4, "-", f_txt_ctr[z])
                    ws_pp.write(r, 5, "-", f_txt_ctr[z])
                    write_price(ws_pp, r, 6, item.get("price"), z)
                    for ci in range(7, 13):
                        ws_pp.write(r, ci, "-", f_txt_ctr[z])
                    ws_pp.write(r, 13, note, f_txt_left[z])
                    pp_lens[0] = max(pp_lens.get(0, 0), len(sym))
                    pp_lens[13] = max(pp_lens.get(13, 0), len(note))
                    continue

                is_open = kind == "OPEN"
                st = str(item.get("status") or ("OPEN" if is_open else "CLOSED"))
                st_fmt = f_txt_grn if "TP1" in st else (f_txt_amb if is_open else f_txt_cool)
                o_at = _fmt_ist_short(item.get("opened_at"))
                c_at = "LIVE" if is_open else _fmt_ist_short(item.get("closed_at"))
                dur_t = _fmt_duration(item.get("duration_sec"))
                cur_or_exit = item.get("current_price") if is_open else item.get("exit_price")
                tp1, tp2 = item.get("tp1_price"), item.get("tp2_price")
                tp_txt = f"{tp1:.4g} / {tp2:.4g}" if (tp1 and tp2) else "-"
                mrg_txt = f"${float(item.get('initial_margin') or 15):.0f} ({int(item.get('leverage') or 3)}x)"
                pnl_val = float(item.get("unrealized_pnl") or 0.0) + float(item.get("partial_pnl") or 0.0) if is_open else float(item.get("net_pnl") or 0.0)
                pnl_pct = float(item.get("pnl_pct") or 0.0)
                note = str(item.get("entry_note") if is_open else (item.get("close_reason") or "-"))

                ws_pp.write(r, 0, sym, f_coin[z])
                ws_pp.write(r, 1, "SHORT", f_txt_red)
                ws_pp.write(r, 2, st, st_fmt)
                ws_pp.write(r, 3, o_at, f_txt_ctr[z])
                ws_pp.write(r, 4, c_at, f_txt_amb if is_open else f_txt_ctr[z])
                ws_pp.write(r, 5, dur_t, f_txt_ctr[z])
                write_price(ws_pp, r, 6, item.get("entry_price"), z)
                write_price(ws_pp, r, 7, cur_or_exit, z)
                write_price(ws_pp, r, 8, item.get("sl_price"), z)
                ws_pp.write(r, 9, tp_txt, f_txt_ctr[z])
                ws_pp.write(r, 10, mrg_txt, f_txt_ctr[z])
                pnl_str = f"{pnl_val:+.2f}"
                ws_pp.write(r, 11, pnl_str, f_txt_grn if pnl_val > 0.05 else (f_txt_red if pnl_val < -0.05 else f_txt_ctr[z]))
                ws_pp.write_number(r, 12, pnl_pct, f_pct_grn if pnl_pct > 0.005 else (f_pct_red if pnl_pct < -0.005 else f_pct_neu[z]))
                ws_pp.write(r, 13, note, f_txt_left[z])
                for ci, txt in ((0, sym), (2, st), (3, o_at), (4, c_at), (5, dur_t), (9, tp_txt), (10, mrg_txt), (13, note)):
                    pp_lens[ci] = max(pp_lens.get(ci, 0), len(str(txt)))
        _apply_adaptive_widths(ws_pp, pp_headers, pp_min_w, pp_lens)

    ws3 = wb.add_worksheet("Errors")
    e_headers = ["Category", "Source / Coin", "Error Detail"]
    setup_sheet(ws3, "ERROR REPORT", f"Time: {sched}   |   Active Errors: {len(errors)}", e_headers)
    e_lens = {}

    if not errors:
        ws3.set_row(4, 22)
        ws3.write(4, 0, "System", f_txt_grn)
        ws3.write(4, 1, "All Sources", f_ok_row)
        ws3.write(4, 2, "No errors in this scan.", f_ok_row)
    else:
        for idx, (cat, src_name, detail) in enumerate(errors):
            r = 4 + idx
            z = idx % 2
            ws3.set_row(r, 20)
            ws3.write(r, 0, cat, f_err_cat)
            ws3.write(r, 1, src_name, f_coin[z])
            ws3.write(r, 2, detail, f_txt_left[z])
            e_lens[1] = max(e_lens.get(1, 0), len(src_name))
            e_lens[2] = max(e_lens.get(2, 0), len(detail))
    _apply_adaptive_widths(ws3, e_headers, [14, 18, 56], e_lens)

    # Optional command-specific tabs (/weeklycoin, /expand)
    if weekly:
        ws_w = wb.add_worksheet("Weekly")
        wh = ["Coin", "State", "Valid Slots", "Extreme Slots", "Below-70 Slots", "Days", "Peak 1D RSI", "Latest 1D RSI", "Latest 1W RSI"]
        setup_sheet(ws_w, "WEEKLY 7-DAY TRACKER", f"Time: {sched}   |   Coins: {len(weekly)}", wh)
        for idx, row in enumerate(weekly):
            r = 4 + idx
            z = idx % 2
            ws_w.set_row(r, 20)
            for ci, val in enumerate(row[:len(wh)]):
                if ci == 0:
                    ws_w.write(r, ci, val, f_coin[z])
                elif ci == 1:
                    s = str(val)
                    fmt = f_txt_red if "WEAKENING" in s else (f_txt_amb if "HOLDING" in s else f_txt_cool)
                    ws_w.write(r, ci, s, fmt)
                elif isinstance(val, (int, float)) and ci >= 6:
                    ws_w.write_number(r, ci, float(val), heat_fmt(val, z))
                elif isinstance(val, (int, float)):
                    ws_w.write_number(r, ci, val, f_txt_ctr[z])
                else:
                    ws_w.write(r, ci, "-" if val is None else str(val), f_txt_ctr[z])
        _apply_adaptive_widths(ws_w, wh, [12, 20, 12, 13, 14, 8, 12, 13, 13], {})

    if history:
        ws_h = wb.add_worksheet("History")
        hh = ["Time IST", "Coin", "Exchange", "Market", "Price", "Day %",
              "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W", "MFI 1H", "MFI 4H", "MFI 1D", "MFI 1W", "Status"]
        setup_sheet(ws_h, "COIN HISTORY", f"Rows: {len(history)}", hh)
        for idx, row in enumerate(history):
            r = 4 + idx
            z = idx % 2
            ws_h.set_row(r, 19)
            for ci, val in enumerate(row[:len(hh)]):
                if val is None:
                    ws_h.write(r, ci, "-", f_txt_ctr[z])
                elif ci == 5 and isinstance(val, (int, float)):
                    ws_h.write_number(r, ci, float(val), pct_fmt(val, z))
                elif 6 <= ci <= 13 and isinstance(val, (int, float)):
                    ws_h.write_number(r, ci, float(val), heat_fmt(val, z))
                elif isinstance(val, (int, float)):
                    ws_h.write_number(r, ci, float(val), f_price[z])
                else:
                    ws_h.write(r, ci, str(val), f_txt_ctr[z])
        _apply_adaptive_widths(ws_h, hh, [18, 10, 10, 8, 11, 9, 8, 8, 8, 8, 8, 8, 8, 8, 14], {})

    wb.close()
    return file
