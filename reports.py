"""Visual, color-highlighted one-view trader XLSX renderer (Coinglass-style heatmap)."""
from datetime import datetime
from pathlib import Path
import xlsxwriter
from domain import IST

WATCHLIST_HEADERS = [
    "Coin", "Signal", "Source", "Price USDT",
    "Day %", "Entry %", "Peak %",
    "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W",
    "MFI 1D", "MFI 1W", "Since IST"
]

GAINER_HEADERS = [
    "#", "Coin", "Source", "Price USDT", "Day %",
    "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W",
    "MFI 1D", "Gainer On"
]


def _pick_best_row(rows):
    def score(r):
        m = r.get("metrics", {})
        has_1w = 1 if m.get("1w", {}).get("rsi") is not None else 0
        has_core = sum(1 for tf in ("1h", "4h", "1d") if m.get(tf, {}).get("rsi") is not None)
        is_futures = 1 if r.get("market") == "futures" else 0
        turnover = r.get("turnover") or 0
        return (has_core, has_1w, is_futures, turnover)
    return max(rows, key=score)


def _dedupe_gainers(gainers):
    grouped = {}
    for r in gainers or []:
        if not r.get("price"):
            continue
        grouped.setdefault(r["coin"], []).append(r)
    deduped = []
    for coin, items in grouped.items():
        best = _pick_best_row(items)
        exchanges = sorted({i.get("exchange", "") for i in items if i.get("exchange")})
        deduped.append((best, ", ".join(exchanges)))
    deduped.sort(key=lambda x: (-(x[0].get("day_gain") or -999), x[0]["coin"]))
    return deduped


def _short_source(exchange, market):
    mkt = "Fut" if market == "futures" else "Spot" if market == "spot" else ""
    return f"{exchange or ''} {mkt}".strip()


def make_report(file, snapshot, schedule=None, history=None, weekly=None, bars=None, research=None):
    file = Path(file)
    file.parent.mkdir(parents=True, exist_ok=True)
    wb = xlsxwriter.Workbook(file, {"strings_to_formulas": False, "strings_to_urls": False})

    # Base typography & clean modern palette (Dark Slate header + soft borders)
    border_props = {"border": 1, "border_color": "#E2E8F0"}
    title_fmt = wb.add_format({"font_name": "Arial", "font_size": 14, "bold": True, "font_color": "#FFFFFF", "bg_color": "#0F172A", "valign": "vcenter", "indent": 1})
    kpi_fmt = wb.add_format({"font_name": "Arial", "font_size": 10, "bold": True, "font_color": "#1E293B", "bg_color": "#E2E8F0", "valign": "vcenter", "indent": 1})
    header_fmt = wb.add_format({"font_name": "Arial", "font_size": 10, "bold": True, "text_wrap": True, "valign": "vcenter", "align": "center", "font_color": "#FFFFFF", "bg_color": "#1E3A5F", "border": 1, "border_color": "#334155"})

    body = wb.add_format({"font_name": "Arial", "font_size": 10, "valign": "vcenter", "font_color": "#0F172A", **border_props})
    center = wb.add_format({"font_name": "Arial", "font_size": 10, "valign": "vcenter", "align": "center", "font_color": "#334155", **border_props})
    bold_coin = wb.add_format({"font_name": "Arial", "font_size": 10, "bold": True, "valign": "vcenter", "font_color": "#0F172A", "bg_color": "#F8FAFC", **border_props})
    decimal = wb.add_format({"font_name": "Arial", "font_size": 10, "num_format": "0.0", "valign": "vcenter", "align": "center", "font_color": "#0F172A", **border_props})
    price = wb.add_format({"font_name": "Arial", "font_size": 10, "num_format": "0.######", "valign": "vcenter", "align": "right", "font_color": "#0F172A", **border_props})
    scientific = wb.add_format({"num_format": "0.00E+00"})
    volume = wb.add_format({"font_name": "Arial", "font_size": 10, "num_format": "#,##0.00", "valign": "vcenter", "align": "right", **border_props})
    percent = wb.add_format({"font_name": "Arial", "font_size": 10, "num_format": "+0.0%;-0.0%;0.0%", "valign": "vcenter", "align": "right", "bold": True, **border_props})
    date = wb.add_format({"font_name": "Arial", "font_size": 9, "num_format": "dd-mmm hh:mm", "valign": "vcenter", "align": "center", "font_color": "#475569", **border_props})
    wrap = wb.add_format({"font_name": "Arial", "font_size": 9, "text_wrap": True, "valign": "vcenter", **border_props})

    # Heatmap conditional formats (Coinglass-style instant glance colors)
    rsi_extreme = wb.add_format({"bg_color": "#FCA5A5", "font_color": "#7F1D1D", "bold": True})   # >= 80 (Extreme Overbought)
    rsi_high = wb.add_format({"bg_color": "#FDE68A", "font_color": "#78350F", "bold": True})      # 70..79.9 (Overbought)
    rsi_low = wb.add_format({"bg_color": "#BBF7D0", "font_color": "#14532D", "bold": True})       # < 40 (Oversold)

    pct_strong_pos = wb.add_format({"bg_color": "#BBF7D0", "font_color": "#14532D", "bold": True}) # >= +10%
    pct_pos = wb.add_format({"bg_color": "#DCFCE7", "font_color": "#166534"})                      # 0..+10%
    pct_neg = wb.add_format({"bg_color": "#FEE2E2", "font_color": "#991B1B"})                      # < 0%

    sig_new = wb.add_format({"bg_color": "#FCA5A5", "font_color": "#7F1D1D", "bold": True})        # NEW BELOW 70
    sig_below = wb.add_format({"bg_color": "#FEE2E2", "font_color": "#991B1B", "bold": True})      # BELOW 70 / EXTREME_WEAKENING
    sig_track = wb.add_format({"bg_color": "#DBEAFE", "font_color": "#1E40AF", "bold": True})      # TRACKING
    sig_hold = wb.add_format({"bg_color": "#FDE68A", "font_color": "#78350F", "bold": True})       # EXTREME_HOLDING

    def apply_rsi_heatmap(ws, first_row, last_row, first_col, last_col):
        ws.conditional_format(first_row, first_col, last_row, last_col, {"type": "cell", "criteria": ">=", "value": 80, "format": rsi_extreme})
        ws.conditional_format(first_row, first_col, last_row, last_col, {"type": "cell", "criteria": "between", "minimum": 70, "maximum": 79.999, "format": rsi_high})
        ws.conditional_format(first_row, first_col, last_row, last_col, {"type": "cell", "criteria": "between", "minimum": 0.001, "maximum": 39.999, "format": rsi_low})

    def apply_pct_heatmap(ws, first_row, last_row, first_col, last_col):
        ws.conditional_format(first_row, first_col, last_row, last_col, {"type": "cell", "criteria": ">=", "value": 0.10, "format": pct_strong_pos})
        ws.conditional_format(first_row, first_col, last_row, last_col, {"type": "cell", "criteria": "between", "minimum": 0.0001, "maximum": 0.0999, "format": pct_pos})
        ws.conditional_format(first_row, first_col, last_row, last_col, {"type": "cell", "criteria": "<", "value": 0, "format": pct_neg})

    def sheet(name, heading, kpi_line, headers, rows, formats=None, widths=None):
        ws = wb.add_worksheet(name)
        ws.hide_gridlines(2)
        ws.set_landscape()
        ws.fit_to_pages(1, 0)
        ws.set_default_row(23)
        last_col = len(headers) - 1
        ws.merge_range(0, 0, 0, last_col, heading, title_fmt)
        ws.merge_range(1, 0, 1, last_col, kpi_line, kpi_fmt)
        ws.set_row(0, 28)
        ws.set_row(1, 22)
        ws.set_row(2, 8)
        ws.freeze_panes(4, 1)

        columns = [{"header": label, "header_format": header_fmt, **({"format": formats[i]} if formats and formats[i] else {})} for i, label in enumerate(headers)]
        if formats:
            for row in rows:
                for i, value in enumerate(row):
                    if formats[i] is date and isinstance(value, str):
                        try:
                            row[i] = datetime.fromisoformat(value).astimezone(IST).replace(tzinfo=None)
                        except ValueError:
                            pass
        ws.add_table(3, 0, 3 + max(1, len(rows)), last_col, {
            "name": "T_" + name.replace(" ", "_"),
            "columns": columns,
            "data": rows if rows else [[None] * len(headers)],
            "style": "Table Style Light 1",
            "banded_rows": False
        })
        ws.set_row(3, 28)
        if formats:
            for i, fmt in enumerate(formats):
                if fmt is price:
                    ws.conditional_format(4, i, 3 + max(1, len(rows)), i, {"type": "cell", "criteria": "between", "minimum": 1e-300, "maximum": 1e-5, "format": scientific})
        if widths:
            for col_idx, w in widths.items():
                ws.set_column(col_idx, col_idx, w, formats[col_idx] if formats and col_idx < len(formats) else body)
        else:
            ws.set_column(0, last_col, 13, body)
        return ws

    sources = snapshot.get("sources", {})
    timing = sources.get("Scan timing", {}) if isinstance(sources.get("Scan timing"), dict) else {}
    sched = str(snapshot.get("scheduled_ist", "on demand"))[:16].replace("T", " ")

    # 1. TAB 1: WATCHLIST (One-View Color Heatmap)
    watch_rows = []
    below_cnt = ob_cnt = 0
    for coin in snapshot.get("coins", []):
        m = coin.get("metrics", {})
        sig = coin.get("priority") or "TRACKING"
        if "BELOW 70" in sig: below_cnt += 1
        if any((m.get(tf, {}).get("rsi") or 0) >= 70 for tf in ("1d", "1w")): ob_cnt += 1
        watch_rows.append([
            coin["symbol"], sig, _short_source(coin.get("exchange"), coin.get("market")),
            coin.get("price"), coin.get("day_gain"), coin.get("since_entry"), coin.get("from_peak"),
            m.get("1h", {}).get("rsi"), m.get("4h", {}).get("rsi"), m.get("1d", {}).get("rsi"), m.get("1w", {}).get("rsi"),
            m.get("1d", {}).get("mfi"), m.get("1w", {}).get("mfi"), coin.get("entered_at")
        ])
    watch_kpi = f"Time: {sched} IST   |   Coins: {len(watch_rows)}   |   Below-70 Weakening: {below_cnt}   |   1D/1W Overbought (>=70): {ob_cnt}   |   Colors: Red >=80  •  Yellow 70-80  •  Green <40"
    watch_formats = [bold_coin, wrap, center, price, percent, percent, percent, decimal, decimal, decimal, decimal, decimal, decimal, date]
    ws_w = sheet("Watchlist", "RSI WATCHLIST — LIVE ONE-VIEW HEATMAP", watch_kpi, WATCHLIST_HEADERS, watch_rows, watch_formats,
                 widths={0: 10, 1: 23, 2: 12, 3: 12, 4: 9, 5: 9, 6: 9, 7: 8.5, 8: 8.5, 9: 8.5, 10: 8.5, 11: 8.5, 12: 8.5, 13: 13})
    last_w = max(4, 3 + len(watch_rows))
    apply_pct_heatmap(ws_w, 4, last_w, 4, 6)
    apply_rsi_heatmap(ws_w, 4, last_w, 7, 12)
    ws_w.conditional_format(4, 1, last_w, 1, {"type": "text", "criteria": "containing", "value": "NEW BELOW 70", "format": sig_new})
    ws_w.conditional_format(4, 1, last_w, 1, {"type": "text", "criteria": "containing", "value": "BELOW 70", "format": sig_below})
    ws_w.conditional_format(4, 1, last_w, 1, {"type": "text", "criteria": "containing", "value": "TRACKING", "format": sig_track})

    # 2. TAB 2: TOP GAINERS (Deduplicated 1 Row/Coin + Full Color Heatmap)
    deduped = _dedupe_gainers(snapshot.get("gainers", []))
    gainer_rows = []
    for idx, (r, ex_list) in enumerate(deduped, 1):
        m = r.get("metrics", {})
        gainer_rows.append([
            idx, r["coin"], _short_source(r.get("exchange"), r.get("market")), r.get("price"), r.get("day_gain"),
            m.get("1h", {}).get("rsi"), m.get("4h", {}).get("rsi"), m.get("1d", {}).get("rsi"), m.get("1w", {}).get("rsi"),
            m.get("1d", {}).get("mfi"), ex_list
        ])
    gainer_kpi = f"Time: {sched} IST   |   Unique Gainers: {len(gainer_rows)} (Deduplicated)   |   Colors: Red >=80  •  Yellow 70-80  •  Green <40  •  Bright Green >=+10% Gain"
    gainer_formats = [center, bold_coin, center, price, percent, decimal, decimal, decimal, decimal, decimal, wrap]
    ws_g = sheet("Top Gainers", "DAILY TOP GAINERS — DEDUPLICATED HEATMAP", gainer_kpi, GAINER_HEADERS, gainer_rows, gainer_formats,
                 widths={0: 5, 1: 10, 2: 12, 3: 12, 4: 9.5, 5: 8.5, 6: 8.5, 7: 8.5, 8: 8.5, 9: 8.5, 10: 32})
    last_g = max(4, 3 + len(gainer_rows))
    apply_pct_heatmap(ws_g, 4, last_g, 4, 4)
    apply_rsi_heatmap(ws_g, 4, last_g, 5, 9)

    # 3. OPTIONAL TABS (/weeklycoin, /expand, /research)
    if weekly is not None:
        weekly_headers = ["Coin", "Weekly Stage", "RSI 1W", "7D Peak 1D", "Latest 1D", "Extreme >=70", "Weak <70", "Slots", "Cov %", "Gainer Days"]
        weekly_formats = [bold_coin, center, decimal, decimal, decimal, center, center, center, percent, center]
        wk_kpi = f"Time: {sched} IST   |   Tracked: {len(weekly)}   |   Red = EXTREME_WEAKENING (Reversal Watch)   |   Yellow = EXTREME_HOLDING"
        ws_wk = sheet("Weekly Coverage", "WEEKLY EXTREME-TO-WEAKENING TRACKER", wk_kpi, weekly_headers, weekly, weekly_formats,
                      widths={0: 10, 1: 21, 2: 9, 3: 11, 4: 10, 5: 12, 6: 10, 7: 8, 8: 9, 9: 11})
        last_wk = max(4, 3 + len(weekly))
        apply_rsi_heatmap(ws_wk, 4, last_wk, 2, 4)
        ws_wk.conditional_format(4, 1, last_wk, 1, {"type": "text", "criteria": "containing", "value": "EXTREME_WEAKENING", "format": sig_below})
        ws_wk.conditional_format(4, 1, last_wk, 1, {"type": "text", "criteria": "containing", "value": "EXTREME_HOLDING", "format": sig_hold})

    if history is not None:
        sheet("Coin History", "STORED COIN OBSERVATIONS", f"Time: {sched} IST",
            ["Captured IST", "Coin", "Exchange", "Market", "Price USDT", "Day %", "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W", "MFI 1H", "MFI 4H", "MFI 1D", "MFI 1W", "Status"],
            history, [date, bold_coin, center, center, price, percent, *[decimal] * 8, center])

    if bars is not None:
        sheet("Observed OHLCV", "OBSERVED CANDLES", f"Time: {sched} IST",
            ["Open IST", "Exchange", "Market", "Instrument", "TF", "Open", "High", "Low", "Close", "Volume"],
            bars, [date, center, center, body, center, *[price] * 4, volume])

    if research is not None:
        cols = ["variant", "horizon", "entries", "observed", "not_mature", "missing", "mean_return", "median_return", "weekly_unknown_evaluations", "entry_sample_missing"]
        sheet("Research Summary", "PROSPECTIVE VARIANT COMPARISON", f"Window: {research.get('window_days', 21)} days",
            ["Variant", "Horizon", "Entries", "Observed", "Not mature", "Missing", "Mean %", "Median %", "Weekly unknown", "Missing entry"],
            [[row.get(c) for c in cols] for row in research["summary"]], [wrap, center, *[center] * 4, percent, percent, center, center])

    # 4. COMPACT SUMMARY TAB
    delivered = sum(1 for r in (schedule or []) if len(r) > 3 and r[3] == "DELIVERED")
    missed = sum(1 for r in (schedule or []) if len(r) > 2 and r[2] == "MISSED")
    ex_summary = []
    for ex_name in ("Binance", "Bybit", "OKX", "Bitget", "Gate", "KuCoin"):
        info = sources.get(ex_name, {})
        if isinstance(info, dict):
            errs = info.get("errors") or {}
            if errs and (info.get("spot", 0) or info.get("futures", 0)):
                ex_summary.append(f"{ex_name} (Spot)")
            elif errs:
                ex_summary.append(f"{ex_name} (Geo-blocked)")
            else:
                ex_summary.append(f"{ex_name} (OK)")
    summary_rows = [
        ["Scheduled IST", sched],
        ["Scan Duration", f"{timing.get('duration_seconds', '?')}s ({timing.get('candle_requests', '?')} requests)"],
        ["Status", snapshot.get("status", "UNKNOWN")],
        ["06:00 Baseline", str(sources.get("06:00 baseline", "Unavailable"))],
        ["Active Watchlist", f"{len(watch_rows)} coins ({below_cnt} Below-70, {ob_cnt} Overbought 1D/1W)"],
        ["Unique Top Gainers", f"{len(gainer_rows)} coins (deduplicated)"],
        ["Exchanges", "  |  ".join(ex_summary) or "Unavailable"],
        ["Today's Slots", f"Delivered: {delivered}  |  Missed: {missed}" if schedule is not None else "On demand"],
    ]
    sheet("Summary", "SCAN SUMMARY", f"Status: {snapshot.get('status', 'UNKNOWN')}   |   Prices in USDT (IST)",
          ["Metric", "Value"], summary_rows, [bold_coin, wrap], widths={0: 22, 1: 86})

    wb.close()
    return file
