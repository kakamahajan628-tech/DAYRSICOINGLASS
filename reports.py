"""Clean, one-view Pro Trader Excel report generator (single-green heatmap + error-only Tab 3)."""
from datetime import datetime
from zoneinfo import ZoneInfo
import xlsxwriter
from domain import EXCHANGES, FRAMES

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
        # Borrow best non-null turnover & funding_rate across venues for the same coin.
        if best.get("turnover") is None:
            best["turnover"] = max((r.get("turnover") for r in rows if r.get("turnover") is not None), default=None)
        if best.get("funding_rate") is None:
            best["funding_rate"] = next((r.get("funding_rate") for r in rows if r.get("funding_rate") is not None), None)
        out.append(best)
    out.sort(key=lambda r: (-(r.get("max_gain") if r.get("max_gain") is not None else -999), r.get("coin", "")))
    return out


def _fmt_vol(val):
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
    fmt_hdr = wb.add_format({"font_name": FONT, "font_size": 10, "bold": True, "font_color": "#FFFFFF", "bg_color": SLATE, "align": "center", "valign": "vcenter", "border": 1, "border_color": "#334155"})

    # Neutral & Zebra base formats
    def pair(extra):
        opts = {"font_color": TEXT_DARK, **extra}
        return (F(bg_color="#FFFFFF", **opts), F(bg_color=ZEBRA, **opts))

    f_coin = pair({"bold": True, "align": "left"})
    f_src = pair({"align": "center", "font_color": TEXT_MUTED, "font_size": 9.5})
    f_price = pair({"align": "right", "num_format": "#,##0.0000"})
    f_price_sm = pair({"align": "right", "num_format": "0.000000"})
    f_pct_neu = pair({"align": "right", "num_format": "+0.0%;-0.0%;0.0%"})
    f_num_neu = pair({"align": "center", "num_format": "0.0"})
    f_txt_ctr = pair({"align": "center"})
    f_txt_left = pair({"align": "left", "font_size": 9.5})
    f_vol = pair({"align": "right", "font_size": 9.5})
    f_fund_neu = pair({"align": "right", "num_format": "+0.000%;-0.000%;0.000%", "font_size": 9.5})

    # Highlighted semantic formats (1 Red, 1 Amber, 1 Green, 1 Grey)
    f_heat_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="center", num_format="0.0")
    f_heat_amb = F(bg_color=AMB_BG, font_color=AMB_FG, bold=True, align="center", num_format="0.0")
    f_heat_grn = F(bg_color=GRN_BG, font_color=GRN_FG, bold=True, align="center", num_format="0.0")

    f_txt_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="center")
    f_txt_amb = F(bg_color=AMB_BG, font_color=AMB_FG, bold=True, align="center")
    f_txt_grn = F(bg_color=GRN_BG, font_color=GRN_FG, bold=True, align="center")
    f_txt_cool = F(bg_color=COOL_BG, font_color=COOL_FG, bold=True, align="center", font_size=9.5)

    f_pct_grn = F(bg_color=GRN_BG, font_color=GRN_FG, bold=True, align="right", num_format="+0.0%;-0.0%;0.0%")
    f_pct_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="right", num_format="+0.0%;-0.0%;0.0%")

    f_fund_red = F(bg_color=RED_BG, font_color=RED_FG, bold=True, align="right", num_format="+0.000%;-0.000%;0.000%", font_size=9.5)
    f_fund_amb = F(bg_color=AMB_BG, font_color=AMB_FG, bold=True, align="right", num_format="+0.000%;-0.000%;0.000%", font_size=9.5)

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
        if val <= -0.0003:   # <= -0.03% -> Short squeeze trap warning!
            return f_fund_red
        if val >= 0.0003:    # >= +0.03% -> Crowded longs!
            return f_fund_amb
        return f_fund_neu[z]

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

    def setup_sheet(ws, title, kpi, headers, widths):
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
        for i, (h, w) in enumerate(zip(headers, widths)):
            ws.write(3, i, h, fmt_hdr)
            ws.set_column(i, i, w)
        ws.freeze_panes(4, 2)

    sched = str(snapshot.get("scheduled_ist", "")).replace("T", " ")[:16] + " IST"
    now_epoch = snapshot.get("epoch")

    # Cross-venue lookup maps for Volume & Funding Rate (0 extra API calls!)
    venue_vol, venue_fund = {}, {}
    for er in snapshot.get("exchange_rows") or []:
        sym = er.get("coin")
        if not sym:
            continue
        if er.get("turnover") is not None:
            venue_vol[sym] = max(venue_vol.get(sym, 0.0), float(er["turnover"]))
        if er.get("funding_rate") is not None and sym not in venue_fund:
            venue_fund[sym] = float(er["funding_rate"])

    # =====================================================================
    # TAB 1: WATCHLIST (AUTO-SORTED TOP-DOWN ONE-VIEW HEATMAP)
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
        "Coin", "Setup", "Source", "Price", "Peak", "Day %", "Peak %",
        "Vol 24h", "Fund %", "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W",
        "MFI 1D", "MFI 1W", "Age",
    ]
    w_widths = [11, 14, 13, 11, 11, 8.5, 8.5, 9.5, 9.5, 9.5, 9.5, 8.5, 8.5, 8.5, 8.5, 6.5]
    ws1 = wb.add_worksheet("Watchlist")
    setup_sheet(
        ws1,
        "RSI WATCHLIST — TOP-DOWN ONE-VIEW",
        f"Time: {sched}   |   Coins: {len(enriched)}   |   SHORT WATCH: {short_watch_n}   |   HEAT: {peak_heat_n}   |   Red >=80 / Squeeze  •  Yellow 70-80  •  Green <40 / +%",
        w_headers,
        w_widths,
    )

    for idx, (_, _, _, _, tag, c) in enumerate(enriched):
        r = 4 + idx
        z = idx % 2
        ws1.set_row(r, 20)
        sym = c.get("symbol", "")
        m = c.get("metrics") or {}
        vol = c.get("turnover") if c.get("turnover") is not None else venue_vol.get(sym)
        fund = c.get("funding_rate") if c.get("funding_rate") is not None else venue_fund.get(sym)

        ws1.write(r, 0, sym, f_coin[z])
        ws1.write(r, 1, tag, setup_fmt(tag))
        ws1.write(r, 2, _short_source(c.get("exchange"), c.get("market")), f_src[z])
        write_price(ws1, r, 3, c.get("price"), z)
        write_price(ws1, r, 4, c.get("peak"), z)

        if c.get("day_gain") is not None:
            ws1.write_number(r, 5, float(c["day_gain"]), pct_fmt(c["day_gain"], z))
        else:
            ws1.write(r, 5, "-", f_txt_ctr[z])

        if c.get("from_peak") is not None:
            ws1.write_number(r, 6, float(c["from_peak"]), pct_fmt(c["from_peak"], z))
        else:
            ws1.write(r, 6, "-", f_txt_ctr[z])

        ws1.write(r, 7, _fmt_vol(vol), f_vol[z])

        if fund is not None:
            ws1.write_number(r, 8, float(fund), fund_fmt(fund, z))
        else:
            ws1.write(r, 8, "-", f_txt_ctr[z])

        # RSI 1H & 4H with direction arrows (↑ / ↓)
        s1h, v1h = _rsi_arrow_str(m.get("1h"))
        s4h, v4h = _rsi_arrow_str(m.get("4h"))
        ws1.write(r, 9, s1h if s1h is not None else "-", arrow_heat_fmt(v1h, z))
        ws1.write(r, 10, s4h if s4h is not None else "-", arrow_heat_fmt(v4h, z))

        # RSI 1D, 1W & MFI 1D, 1W
        for ci, (tf, key) in enumerate((("1d", "rsi"), ("1w", "rsi"), ("1d", "mfi"), ("1w", "mfi")), 11):
            v = (m.get(tf) or {}).get(key)
            if v is not None:
                ws1.write_number(r, ci, float(v), heat_fmt(v, z))
            else:
                ws1.write(r, ci, "-", f_txt_ctr[z])

        ws1.write(r, 15, _fmt_age(c.get("entered_at"), now_epoch), f_src[z])

    if enriched:
        ws1.autofilter(3, 0, 3 + len(enriched), len(w_headers) - 1)

    # =====================================================================
    # TAB 2: TOP GAINERS (DEDUPLICATED ONE-VIEW)
    # =====================================================================
    gainers = _dedupe_gainers(snapshot.get("gainers") or [])
    g_headers = [
        "#", "Coin", "Source", "Price", "Day %", "Vol 24h", "Fund %",
        "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W", "MFI 1D", "Gainer On",
    ]
    g_widths = [5, 11, 13, 11, 8.5, 9.5, 9.5, 9.5, 9.5, 8.5, 8.5, 8.5, 28]
    ws2 = wb.add_worksheet("Top Gainers")
    setup_sheet(
        ws2,
        "DAILY TOP GAINERS — DEDUPLICATED",
        f"Time: {sched}   |   Unique Gainers: {len(gainers)}   |   Red >=80 / Squeeze  •  Yellow 70-80  •  Green <40 / +%",
        g_headers,
        g_widths,
    )

    for idx, g in enumerate(gainers):
        r = 4 + idx
        z = idx % 2
        ws2.set_row(r, 20)
        sym = g.get("coin", "")
        m = g.get("metrics") or {}
        vol = g.get("turnover") if g.get("turnover") is not None else venue_vol.get(sym)
        fund = g.get("funding_rate") if g.get("funding_rate") is not None else venue_fund.get(sym)

        ws2.write_number(r, 0, idx + 1, f_txt_ctr[z])
        ws2.write(r, 1, sym, f_coin[z])
        ws2.write(r, 2, _short_source(g.get("exchange"), g.get("market")), f_src[z])
        write_price(ws2, r, 3, g.get("price"), z)

        dg = g.get("max_gain")
        if dg is not None:
            ws2.write_number(r, 4, float(dg), pct_fmt(dg, z))
        else:
            ws2.write(r, 4, "-", f_txt_ctr[z])

        ws2.write(r, 5, _fmt_vol(vol), f_vol[z])

        if fund is not None:
            ws2.write_number(r, 6, float(fund), fund_fmt(fund, z))
        else:
            ws2.write(r, 6, "-", f_txt_ctr[z])

        s1h, v1h = _rsi_arrow_str(m.get("1h"))
        s4h, v4h = _rsi_arrow_str(m.get("4h"))
        ws2.write(r, 7, s1h if s1h is not None else "-", arrow_heat_fmt(v1h, z))
        ws2.write(r, 8, s4h if s4h is not None else "-", arrow_heat_fmt(v4h, z))

        for ci, (tf, key) in enumerate((("1d", "rsi"), ("1w", "rsi"), ("1d", "mfi")), 9):
            v = (m.get(tf) or {}).get(key)
            if v is not None:
                ws2.write_number(r, ci, float(v), heat_fmt(v, z))
            else:
                ws2.write(r, ci, "-", f_txt_ctr[z])

        ws2.write(r, 12, ", ".join(g.get("gainer_exchanges") or []), f_txt_left[z])

    if gainers:
        ws2.autofilter(3, 0, 3 + len(gainers), len(g_headers) - 1)

    # =====================================================================
    # TAB 3: ERRORS ONLY (STRICT ERROR REPORTING — ZERO EXCESS DATA)
    # =====================================================================
    sources = snapshot.get("sources") or {}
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

    ws3 = wb.add_worksheet("Errors")
    e_headers = ["Category", "Source / Coin", "Error Detail"]
    e_widths = [14, 18, 72]
    setup_sheet(
        ws3,
        "ERROR REPORT",
        f"Time: {sched}   |   Active Errors: {len(errors)}",
        e_headers,
        e_widths,
    )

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

    # Optional command-specific tabs (/weeklycoin, /expand)
    if weekly:
        ws_w = wb.add_worksheet("Weekly")
        wh = ["Coin", "State", "Valid Slots", "Extreme Slots", "Below-70 Slots", "Days", "Peak 1D RSI", "Latest 1D RSI", "Latest 1W RSI"]
        ww = [12, 20, 12, 13, 14, 8, 12, 13, 13]
        setup_sheet(ws_w, "WEEKLY 7-DAY TRACKER", f"Time: {sched}   |   Coins: {len(weekly)}", wh, ww)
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

    if history:
        ws_h = wb.add_worksheet("History")
        hh = ["Time IST", "Coin", "Exchange", "Market", "Price", "Day %",
              "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W", "MFI 1H", "MFI 4H", "MFI 1D", "MFI 1W", "Status"]
        hw = [18, 10, 10, 8, 11, 9, 8, 8, 8, 8, 8, 8, 8, 8, 14]
        setup_sheet(ws_h, "COIN HISTORY", f"Rows: {len(history)}", hh, hw)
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

    wb.close()
    return file
