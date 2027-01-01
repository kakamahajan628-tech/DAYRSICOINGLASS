import os
"""Time, indicator and watchlist rules. No order execution."""
from datetime import datetime, timedelta, timezone
import math

IST = timezone(timedelta(hours=5, minutes=30), "IST")
# 1970-01-01 was Thursday; crypto weekly candles align to Monday 00:00 UTC (+4 days).
WEEK_OFFSET = 4 * 86400
FRAMES = {"1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
RULE_FRAMES = ("1h", "4h", "1d")
# Wilder RSI14 needs >= 16 closes for (rsi, previous_rsi); mature coins still fetch limit=200.
MIN_BARS = {"1h": 50, "4h": 50, "1d": 30, "1w": 16}
EXCHANGES = ("Binance", "Bybit", "OKX", "Bitget", "Gate", "KuCoin")


def valid_symbol(value):
    return isinstance(value, str) and 1 <= len(value) <= 25 and value.isalnum()


def num(value):
    try:
        result = float(value)
        return result if value not in (None, "") and not isinstance(value, bool) and math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def stamp(epoch=None):
    return datetime.fromtimestamp(epoch, IST).isoformat(timespec="seconds") if epoch is not None else datetime.now(IST).isoformat(timespec="seconds")


def day_start(epoch):
    local = datetime.fromtimestamp(epoch, IST)
    start = local.replace(hour=6, minute=0, second=0, microsecond=0)
    return (start - timedelta(days=1) if local < start else start).timestamp()


def slot_info(epoch):
    scheduled = int(epoch // 1800) * 1800
    start = day_start(scheduled)
    return {"key": str(scheduled), "scheduled": scheduled, "scheduled_ist": stamp(scheduled),
            "day": datetime.fromtimestamp(start, IST).date().isoformat(), "slot": int((scheduled - start) // 1800) + 1}


def bar_boundary(epoch, frame):
    seconds = FRAMES[frame]
    offset = WEEK_OFFSET if frame == "1w" else 0
    return int((epoch - offset) // seconds) * seconds + offset


def valid_rsi(value):
    value = num(value)
    return value is not None and 0 <= value <= 100


def entry_pass(metrics):
    return all(valid_rsi(metrics.get(tf, {}).get("rsi")) and valid_rsi(metrics.get(tf, {}).get("previous_rsi"))
        and 70 <= metrics[tf]["rsi"] <= 100 and metrics[tf]["rsi"] > metrics[tf]["previous_rsi"] for tf in RULE_FRAMES)


def crosses(previous, current):
    return [tf for tf in FRAMES if valid_rsi(previous.get(tf)) and valid_rsi(current.get(tf))
            and previous[tf] >= 70 and current[tf] < 70]


def rsi(closes, length=14):
    if len(closes) <= length:
        return None
    changes = [b - a for a, b in zip(closes, closes[1:])]
    gain = sum(max(c, 0) for c in changes[:length]) / length
    loss = sum(max(-c, 0) for c in changes[:length]) / length
    for change in changes[length:]:
        gain = (gain * (length - 1) + max(change, 0)) / length
        loss = (loss * (length - 1) + max(-change, 0)) / length
    return (100.0 if gain else None) if not loss else 100 - 100 / (1 + gain / loss)


def mfi(candles, length=14):
    if len(candles) <= length:
        return None
    tp = [(r["h"] + r["l"] + r["c"]) / 3 for r in candles]
    positive = negative = 0
    for i in range(len(candles) - length, len(candles)):
        flow = tp[i] * candles[i]["v"]
        if tp[i] > tp[i - 1]:
            positive += flow
        elif tp[i] < tp[i - 1]:
            negative += flow
    return (100.0 if positive else None) if not negative else 100 - 100 / (1 + positive / negative)




def atr_pct(candles, length=14):
    """Wilder 14-period Normalized ATR (ATR / close) inspired by Jesse NATR."""
    if len(candles) <= length:
        return None
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < length:
        return None
    atr = sum(trs[:length]) / length
    for tr in trs[length:]:
        atr = (atr * (length - 1) + tr) / length
    close = candles[-1]["c"]
    return round(atr / close, 5) if close and close > 0 else None

def indicators(candles, frame, now, live=None):
    if live is None:
        live = os.getenv("LIVE_CANDLE_RSI", "true").lower() == "true"
    seconds = FRAMES[frame]
    offset = WEEK_OFFSET if frame == "1w" else 0
    min_bars = MIN_BARS[frame]
    if live:
        rows = sorted({r["t"]: r for r in candles if r["t"] <= now}.values(), key=lambda r: r["t"])
    else:
        rows = sorted({r["t"]: r for r in candles if r["t"] + seconds <= now}.values(), key=lambda r: r["t"])
    if len(rows) < min_bars:
        raise ValueError("INSUFFICIENT_CLOSED_HISTORY")
    boundary = bar_boundary(now, frame)
    expected_closed = boundary - seconds
    if frame == "1w":
        max_age = 2 * seconds if live else seconds
        if not (now - max_age <= rows[-1]["t"] <= now):
            raise ValueError("STALE_OR_MISALIGNED_CANDLE")
    elif live:
        if rows[-1]["t"] not in (boundary, expected_closed):
            raise ValueError("STALE_OR_MISALIGNED_CANDLE")
    elif rows[-1]["t"] != expected_closed:
        raise ValueError("STALE_OR_MISALIGNED_CANDLE")
    gaps = [i for i in range(1, len(rows)) if rows[i]["t"] - rows[i - 1]["t"] != seconds]
    if gaps:
        rows = rows[gaps[-1]:]
    if len(rows) < min_bars:
        raise ValueError("CANDLE_GAP")
    if frame != "1w" and any((r["t"] - offset) % seconds for r in rows):
        raise ValueError("MISALIGNED_CANDLE")
    elif frame == "1w" and any((r["t"] - rows[0]["t"]) % seconds for r in rows):
        raise ValueError("MISALIGNED_CANDLE")
    closes = [r["c"] for r in rows]
    vol_ratio = None
    if len(rows) >= 22:
        elapsed_frac = (now - rows[-1]["t"]) / seconds if live else 1.0
        use_idx = -1 if elapsed_frac >= 0.35 else -2
        ref_slice = rows[use_idx - 20:use_idx] if use_idx == -2 else rows[-21:-1]
        avg_v = sum(r["v"] for r in ref_slice) / len(ref_slice) if ref_slice else 0.0
        if avg_v > 0:
            vol_ratio = round(rows[use_idx]["v"] / avg_v, 2)
    taker_buy_pct = None
    tb_rows = [r for r in rows[-3:] if r.get("tb") is not None and r.get("v", 0) > 0]
    if tb_rows:
        tot_v = sum(r["v"] for r in tb_rows)
        tot_tb = sum(r["tb"] for r in tb_rows)
        if tot_v > 0:
            taker_buy_pct = round(min(1.0, max(0.0, tot_tb / tot_v)), 4)
    return {"rsi": rsi(closes), "previous_rsi": rsi(closes[:-1]), "mfi": mfi(rows),
            "vol_ratio": vol_ratio, "taker_buy_pct": taker_buy_pct, "atr_pct": atr_pct(rows),
            "bar_open": rows[-1]["t"], "bar_close": rows[-1]["t"] + seconds,
            "close": rows[-1]["c"], "high": rows[-1]["h"], "low": rows[-1]["l"],
            "volume_base": rows[-1]["v"], "history_bars": len(rows), "live": live, "candles": rows[-8:]}
