"""Clean, deduplicated trader-grade XLSX renderer (1 row per coin, zero noise)."""
from datetime import datetime
from pathlib import Path
import textwrap
import xlsxwriter
from domain import IST, FRAMES, stamp

WATCHLIST_HEADERS = [
    "Coin", "Signal / Priority", "Exchange", "Market", "Price USDT",
    "Day Gain %", "Since Entry %", "From Peak %",
    "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W",
    "MFI 1D", "MFI 1W", "Tracking Since IST"
]

GAINER_HEADERS = [
    "Rank", "Coin", "Exchange", "Market", "Price USDT", "Day Gain %",
    "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W", "MFI 1D", "Gainer On"
]


def _pick_best_row(rows):
    """Pick the single best exchange row per coin (prefer valid 1W + Futures + highest turnover)."""
    def score(r):
        m = r.get("metrics", {})
        has_1w = 1 if m.get("1w", {}).get("rsi") is not None else 0
        has_core = sum(1 for tf in ("1h", "4h", "1d") if m.get(tf, {}).get("rsi") is not None)
        is_futures = 1 if r.get("market") == "futures" else 0
        turnover = r.get("turnover") or 0
        return (has_core, has_1w, is_futures, turnover)
    return max(rows, key=score)


def _dedupe_gainers(gainers):
    """Collapse duplicate exchange rows into 1 clean row per coin, sorted by Day Gain % desc."""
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


def make_report(file, snapshot, schedule=None, history=None, weekly=None, bars=None, research=None):
    file = Path(file)
    file.parent.mkdir(parents=True, exist_ok=True)
    workbook = xlsxwriter.Workbook(file, {"strings_to_formulas": False, "strings_to_urls": False})

    title = workbook.add_format({"font_name": "Arial", "font_size": 15, "bold": True, "font_color": "#18354F"})
    subtitle = workbook.add_format({"font_name": "Arial", "font_size": 10, "font_color": "#4A6075"})
    body = workbook.add_format({"font_name": "Arial", "font_size": 10, "valign": "vcenter"})
    bold_coin = workbook.add_format({"font_name": "Arial", "font_size": 10, "bold": True, "valign": "vcenter"})
    decimal = workbook.add_format({"font_name": "Arial", "font_size": 10, "num_format": "0.0", "valign": "vcenter", "align": "right"})
    price = workbook.add_format({"font_name": "Arial", "font_size": 10, "num_format": "0.########", "valign": "vcenter", "align": "right"})
    scientific = workbook.add_format({"num_format": "0.000000E+00"})
    volume = workbook.add_format({"font_name": "Arial", "font_size": 10, "num_format": "#,##0.00", "valign": "vcenter", "align": "right"})
    percent = workbook.add_format({"font_name": "Arial", "font_size": 10, "num_format": "+0.00%;[Red]-0.00%;0.00%", "valign": "vcenter", "align": "right"})
    date = workbook.add_format({"font_name": "Arial", "font_size": 10, "num_format": "dd-mmm hh:mm", "valign": "vcenter"})
    header = workbook.add_format({"font_name": "Arial", "font_size": 10, "bold": True, "text_wrap": True, "valign": "vcenter", "align": "center", "font_color": "#FFFFFF", "bg_color": "#1B3B5A"})
    wrap = workbook.add_format({"font_name": "Arial", "font_size": 10, "text_wrap": True, "valign": "vcenter"})
    overbought = workbook.add_format({"bg_color": "#FFF0C2", "font_color": "#704B00", "bold": True})
    weakening = workbook.add_format({"bg_color": "#FCE3E3", "font_color": "#9F2020", "bold": True})

    def sheet(name, heading, headers, rows, formats=None, widths=None):
        ws = workbook.add_worksheet(name)
        ws.hide_gridlines(2)
        ws.set_default_row(22)
        ws.set_column(0, len(headers) - 1, 14, body)
        ws.write(0, 0, heading, title)
        ws.write(1, 0, f"Scheduled: {snapshot.get('scheduled_ist', 'on demand')}   |   Status: {snapshot.get('status', 'UNKNOWN')}   |   Prices in USDT (IST)", subtitle)
        ws.freeze_panes(4, 1)
        columns = [{"header": label, "header_format": header, **({"format": formats[i]} if formats and formats[i] else {})} for i, label in enumerate(headers)]
        if formats:
            for row in rows:
                for i, value in enumerate(row):
                    if formats[i] is date and isinstance(value, str):
                        try:
                            row[i] = datetime.fromisoformat(value).astimezone(IST).replace(tzinfo=None)
                        except ValueError:
                            pass
        ws.add_table(3, 0, 3 + max(1, len(rows)), len(headers) - 1, {
            "name": "T_" + name.replace(" ", "_"),
            "columns": columns,
            "data": rows if rows else [[None] * len(headers)],
            "style": "Table Style Medium 2"
        })
        ws.set_row(3, 30, body)
        if formats:
            for i, fmt in enumerate(formats):
                if fmt is date: ws.set_column(i, i, 18, body)
                elif fmt is price: ws.set_column(i, i, 16, body)
                elif fmt is wrap: ws.set_column(i, i, (widths or {}).get(i, 28), body)
                if fmt is price:
                    ws.conditional_format(4, i, 3 + max(1, len(rows)), i, {"type": "cell", "criteria": "between", "minimum": 1e-300, "maximum": 1e-7, "format": scientific})
        if widths:
            for col_idx, w in widths.items():
                ws.set_column(col_idx, col_idx, w, formats[col_idx] if formats and col_idx < len(formats) else body)
        return ws

    # 1. TAB 1: WATCHLIST (1 clean row per active tracked coin, BELOW 70 at top)
    watch_rows = []
    for coin in snapshot.get("coins", []):
        m = coin.get("metrics", {})
        watch_rows.append([
            coin["symbol"], coin.get("priority"), coin.get("exchange"), coin.get("market"),
            coin.get("price"), coin.get("day_gain"), coin.get("since_entry"), coin.get("from_peak"),
            m.get("1h", {}).get("rsi"), m.get("4h", {}).get("rsi"), m.get("1d", {}).get("rsi"), m.get("1w", {}).get("rsi"),
            m.get("1d", {}).get("mfi"), m.get("1w", {}).get("mfi"), coin.get("entered_at")
        ])
    watch_formats = [bold_coin, wrap, body, body, price, percent, percent, percent, decimal, decimal, decimal, decimal, decimal, decimal, date]
    ws_watch = sheet("Watchlist", "Active RSI Watchlist (1 Row / Coin — Weakening at Top)", WATCHLIST_HEADERS, watch_rows, watch_formats,
                     widths={0: 12, 1: 28, 2: 12, 3: 10, 4: 15, 5: 13, 6: 14, 7: 13, 8: 10, 9: 10, 10: 10, 11: 10, 12: 10, 13: 10, 14: 18})
    last_w = max(4, 3 + len(watch_rows))
    ws_watch.conditional_format(4, 8, last_w, 11, {"type": "cell", "criteria": "between", "minimum": 70, "maximum": 100, "format": overbought})
    ws_watch.conditional_format(4, 1, last_w, 1, {"type": "text", "criteria": "containing", "value": "BELOW 70", "format": weakening})

    # 2. TAB 2: TOP GAINERS (Deduplicated: 1 single best-exchange row per coin!)
    deduped = _dedupe_gainers(snapshot.get("gainers", []))
    gainer_rows = []
    for idx, (r, ex_list) in enumerate(deduped, 1):
        m = r.get("metrics", {})
        gainer_rows.append([
            idx, r["coin"], r.get("exchange"), r.get("market"), r.get("price"), r.get("day_gain"),
            m.get("1h", {}).get("rsi"), m.get("4h", {}).get("rsi"), m.get("1d", {}).get("rsi"), m.get("1w", {}).get("rsi"),
            m.get("1d", {}).get("mfi"), ex_list
        ])
    gainer_formats = [body, bold_coin, body, body, price, percent, decimal, decimal, decimal, decimal, decimal, wrap]
    ws_gain = sheet("Top Gainers", "Daily Top Gainers (Deduplicated — 1 Row / Coin)", GAINER_HEADERS, gainer_rows, gainer_formats,
                    widths={0: 8, 1: 12, 2: 12, 3: 10, 4: 15, 5: 13, 6: 10, 7: 10, 8: 10, 9: 10, 10: 10, 11: 34})
    last_g = max(4, 3 + len(gainer_rows))
    ws_gain.conditional_format(4, 6, last_g, 9, {"type": "cell", "criteria": "between", "minimum": 70, "maximum": 100, "format": overbought})

    # 3. OPTIONAL TABS (only when /weeklycoin, /expand, or /research is explicitly requested)
    if weekly is not None:
        weekly_headers = ["Coin", "Weekly Stage", "Latest RSI 1W", "7D Peak RSI 1D", "Latest RSI 1D",
            "Extreme (>=70) slots", "Weakening (<70) slots", "Observed slots", "Coverage %", "Gainer days / 7"]
        weekly_formats = [bold_coin, body, decimal, decimal, decimal, body, body, body, percent, body]
        ws_week = sheet("Weekly Coverage", "7-Day Extreme-to-Weakening Weekly Tracker", weekly_headers, weekly, weekly_formats,
                        widths={0: 12, 1: 22, 2: 14, 3: 15, 4: 14, 5: 18, 6: 20, 7: 15, 8: 13, 9: 15})
        last_wk = max(4, 3 + len(weekly))
        ws_week.conditional_format(4, 1, last_wk, 1, {"type": "text", "criteria": "containing", "value": "EXTREME_WEAKENING", "format": weakening})
        ws_week.conditional_format(4, 1, last_wk, 1, {"type": "text", "criteria": "containing", "value": "EXTREME_HOLDING", "format": overbought})

    if history is not None:
        sheet("Coin History", "Stored coin observations",
            ["Captured IST", "Coin", "Exchange", "Market", "Price USDT", "Day gain %",
             "RSI 1H", "RSI 4H", "RSI 1D", "RSI 1W", "MFI 1H", "MFI 4H", "MFI 1D", "MFI 1W", "Status"],
            history, [date, bold_coin, body, body, price, percent, *[decimal] * 8, body])

    if bars is not None:
        sheet("Observed OHLCV", "Observed completed candles",
            ["Candle open IST", "Exchange", "Market", "Instrument", "Timeframe", "Open USDT", "High USDT", "Low USDT", "Close USDT", "Volume"],
            bars, [date, body, body, body, body, *[price] * 4, volume])

    if research is not None:
        cols = ["variant", "horizon", "entries", "observed", "not_mature", "missing", "mean_return", "median_return", "weekly_unknown_evaluations", "entry_sample_missing"]
        sheet("Research Summary", "Prospective variant comparison",
            ["Variant", "Horizon", "Entries", "Observed", "Not mature", "Missing", "Mean return %", "Median return %", "Weekly unknown", "Missing entry"],
            [[row.get(c) for c in cols] for row in research["summary"]], [wrap, body, *[body] * 4, percent, percent, body, body])
        outcomes = []
        for entry in research["entries"]:
            for horizon, item in entry["outcomes"].items():
                outcomes.append([entry["variant"], entry["coin"], entry["exchange"], entry["market"], entry["instrument"], entry["signal_at"], entry["entered_at"], entry["price"], horizon,
                    item["state"], item["return"], item["observed_at"], item["lag_seconds"], item["mae"], item["mfe"], item["max_drawdown"], item.get("path_complete")])
        sheet("Research Outcomes", "Source-matched forward returns",
            ["Variant", "Coin", "Exchange", "Market", "Instrument", "Rule evaluated IST", "Entry IST", "Entry price USDT", "Horizon", "Outcome", "Return %", "Outcome IST", "Lag sec", "MAE %", "MFE %", "Max DD %", "Path complete"],
            outcomes, [wrap, *[body] * 4, date, date, price, body, wrap, percent, date, body, percent, percent, percent, body])

    # 4. COMPACT SUMMARY TAB (replaces 55-row Data Status + 48 Slots noise!)
    sources = snapshot.get("sources", {})
    timing = sources.get("Scan timing", {}) if isinstance(sources.get("Scan timing"), dict) else {}
    delivered = sum(1 for r in (schedule or []) if len(r) > 3 and r[3] == "DELIVERED")
    missed = sum(1 for r in (schedule or []) if len(r) > 2 and r[2] == "MISSED")
    ex_summary = []
    for ex_name in ("Binance", "Bybit", "OKX", "Bitget", "Gate", "KuCoin"):
        info = sources.get(ex_name, {})
        if isinstance(info, dict):
            errs = info.get("errors") or {}
            if errs and (info.get("spot", 0) or info.get("futures", 0)):
                ex_summary.append(f"{ex_name} (Spot fallback)")
            elif errs:
                ex_summary.append(f"{ex_name} (Blocked: {','.join(errs.values())})")
            else:
                ex_summary.append(f"{ex_name} (OK)")
    summary_rows = [
        ["Scheduled IST", snapshot.get("scheduled_ist", "on demand")],
        ["Scan Start → Finish", f"{snapshot.get('scan_started_at', '')} → {snapshot.get('scan_finished_at', '')} ({timing.get('duration_seconds', '?')}s)"],
        ["Status", snapshot.get("status", "UNKNOWN")],
        ["06:00 Baseline", str(sources.get("06:00 baseline", "Unavailable"))],
        ["Active Watchlist Coins", len(watch_rows)],
        ["Unique Daily Top Gainers", len(gainer_rows)],
        ["Exchanges", " | ".join(ex_summary) or "Unavailable"],
        ["Today's Slots", f"Delivered: {delivered} | Missed: {missed}" if schedule is not None else "On demand"],
    ]
    sheet("Summary", "Scan Summary", ["Metric", "Value"], summary_rows, [bold_coin, wrap], widths={0: 26, 1: 90})

    workbook.close()
    return file
