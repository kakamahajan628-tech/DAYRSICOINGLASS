"""Durable, serialized scan engine. Reports describe observations, not predictions."""
import base64
import json
import os
import re
import time
import zlib
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from domain import EXCHANGES, FRAMES, RULE_FRAMES, bar_boundary, day_start, slot_info, stamp, entry_pass, crosses, indicators, valid_symbol
from reports import make_report
from sources import Browser, markets, fear_and_greed, fetch_onchain_bundle
from memory_guard import container_memory,release_memory
from quality import coverage


def pack(value):
    return {"zlib_base64":base64.b64encode(zlib.compress(json.dumps(value,allow_nan=False,separators=(",",":")).encode(),6)).decode()}


def unpack(value):
    if not value: return None
    if isinstance(value, dict) and "zlib_base64" in value:
        return json.loads(zlib.decompress(base64.b64decode(value["zlib_base64"])))
    return value


def parse_command(text):
    text = text.strip()
    match = re.fullmatch(r"/del\(([^)]+)\)",text,re.I)
    if match: return "del", match[1]
    match = re.fullmatch(r"/expand([^\W_]{1,25})",text,re.I)
    if match: return "expand", match[1]
    parts = text.split(maxsplit=1)
    command = parts[0].split("@")[0].lstrip("/").lower() if parts else "help"
    return command, parts[1].strip() if len(parts)>1 else ""



def sniper_score(coin, btc_regime=None):
    """0-100 conviction score for high-probability Top-Down exhaustion setups (0 extra API calls)."""
    m = coin.get("metrics") or {}
    r1h = (m.get("1h") or {}).get("rsi")
    p1h = (m.get("1h") or {}).get("previous_rsi")
    r4h = (m.get("4h") or {}).get("rsi")
    p4h = (m.get("4h") or {}).get("previous_rsi")
    r1d = (m.get("1d") or {}).get("rsi")
    r1w = (m.get("1w") or {}).get("rsi")
    m1d = (m.get("1d") or {}).get("mfi")
    m1w = (m.get("1w") or {}).get("mfi")
    vol = coin.get("turnover")
    fund = coin.get("funding_rate")
    prem = coin.get("prem_pct")
    oi_chg = coin.get("oi_chg")
    from_peak = coin.get("from_peak")
    vol_x = (m.get("1h") or {}).get("vol_ratio") or (m.get("4h") or {}).get("vol_ratio")

    # Hard disqualifiers: prevent thin-liquidity, squeeze-trap, and late-dump alerts
    if vol is not None and float(vol) < 3_000_000:
        return 0, ["Low Volume (<$3M)"]
    if fund is not None and float(fund) <= -0.0003:
        return 0, ["Short Squeeze Trap (Neg Funding)"]
    if prem is not None and float(prem) <= -0.003:
        return 0, ["Short Squeeze Trap (Neg Prem)"]
    if from_peak is not None and float(from_peak) < -0.25:
        return 0, ["Already Dumped (>25% off Peak)"]
    macro_hot = (r1d is not None and r1d >= 70) or (r1w is not None and r1w >= 70)
    if not macro_hot:
        return 0, []
    short_cool = (r1h is not None and r1h < 70) or (r4h is not None and r4h < 70)
    if not short_cool:
        return 0, []

    score, reasons = 0, []
    # 1. Macro Heat (max 30)
    if (r1d is not None and r1d >= 80) or (r1w is not None and r1w >= 80):
        score += 30; reasons.append("1D/1W Red (80+)")
    else:
        score += 20; reasons.append("1D/1W Hot (70+)")

    # 2. Short-Term Cooling Trigger (max 25)
    both_cool = (r1h is not None and r1h < 70) and (r4h is not None and r4h < 70)
    falling = ((r1h is not None and p1h is not None and r1h < p1h - 0.3)
               or (r4h is not None and p4h is not None and r4h < p4h - 0.3))
    if both_cool:
        score += 20; reasons.append("1H+4H <70")
    else:
        score += 12; reasons.append("1H/4H Cooling")
    if falling:
        score += 5; reasons.append("RSI Falling")

    # 3. MFI Exhaustion (max 15)
    if (m1d is not None and m1d >= 80) or (m1w is not None and m1w >= 80):
        score += 15; reasons.append("MFI 80+")
    elif (m1d is not None and m1d >= 70) or (m1w is not None and m1w >= 70):
        score += 8; reasons.append("MFI 70+")

    # 4. Futures Long Crowding (max 15)
    if fund is not None and float(fund) >= 0.0003:
        score += 10; reasons.append("Crowded Longs (Fund)")
    elif fund is not None and float(fund) > 0:
        score += 5
    if prem is not None and float(prem) >= 0.003:
        score += 5; reasons.append("Perp Prem+")
    elif prem is not None and float(prem) >= 0.001:
        score += 3

    # 5. OI Drain / Vol Exhaustion / BTC Context (max 15)
    if oi_chg is not None and float(oi_chg) <= -0.015:
        score += 7; reasons.append("OI Draining")
    if vol_x is not None and (float(vol_x) <= 0.7 or float(vol_x) >= 3.0):
        score += 5; reasons.append("Vol Exhaustion" if float(vol_x) <= 0.7 else "Vol Climax")
    btc_gain = (btc_regime or {}).get("day_gain")
    if btc_gain is None or float(btc_gain) < 0.015:
        score += 3

    return min(100, score), reasons


def _fmt_compact_usd(v):
    if v is None: return "-"
    v = float(v)
    if v >= 1e9: return f"${v/1e9:.2f}B"
    if v >= 1e6: return f"${v/1e6:.1f}M"
    if v >= 1e3: return f"${v/1e3:.0f}K"
    return f"${v:.0f}"


def format_sniper_alert(coin, score, reasons):
    m = coin.get("metrics") or {}
    def rv(tf):
        v = (m.get(tf) or {}).get("rsi")
        return f"{v:.1f}" if v is not None else "-"
    p = coin.get("price")
    pk = coin.get("peak")
    fp = coin.get("from_peak")
    p_str = f"{p:.6f}" if (p is not None and p < 0.01) else (f"{p:.4f}" if p is not None else "-")
    pk_str = f"{pk:.6f}" if (pk is not None and pk < 0.01) else (f"{pk:.4f}" if pk is not None else "-")
    fp_str = f"{fp:+.1%}" if fp is not None else "-"
    fund = coin.get("funding_rate")
    prem = coin.get("prem_pct")
    oi_s = _fmt_compact_usd(coin.get("oi_usd"))
    if coin.get("oi_chg") is not None:
        oi_s += f" ({coin['oi_chg']:+.1%})"
    lines = [
        f"SNIPER WATCH: {coin.get('symbol')} ({score}/100)",
        f"{coin.get('exchange')} {str(coin.get('market','')).title()} | Price: {p_str} | Peak: {pk_str} ({fp_str})",
        f"RSI  1W: {rv('1w')} | 1D: {rv('1d')} | 4H: {rv('4h')} | 1H: {rv('1h')}",
        f"Vol: {_fmt_compact_usd(coin.get('turnover'))} | OI: {oi_s}"
        + (f" | Fund: {fund:+.3%}" if fund is not None else "")
        + (f" | Prem: {prem:+.2%}" if prem is not None else ""),
        "Why: " + ", ".join(reasons[:6]),
    ]
    return "\n".join(lines)

def grade_sniper_record(rec, final_price):
    entry = float(rec["entry_price"])
    cur = float(final_price)
    mn = min(float(rec.get("min_price") or cur), cur)
    mx = max(float(rec.get("max_price") or cur), cur)
    chg_24h = cur / entry - 1.0
    max_drop = mn / entry - 1.0
    max_up = mx / entry - 1.0
    if max_drop <= -0.05 and max_up < 0.10:
        verdict = "WIN"
    elif chg_24h <= -0.03 and max_up < 0.12:
        verdict = "WIN"
    elif max_up >= 0.10 or chg_24h >= 0.03:
        verdict = "LOSS"
    else:
        verdict = "FLAT"
    return {
        **rec, "checked_24h": True, "final_price": cur,
        "min_price": mn, "max_price": mx,
        "chg_24h": chg_24h, "max_drop": max_drop, "max_up": max_up,
        "verdict": verdict,
    }


def format_scoreboard(records):
    graded = [r for r in records if r.get("checked_24h")]
    wins = sum(1 for r in graded if r.get("verdict") == "WIN")
    losses = sum(1 for r in graded if r.get("verdict") == "LOSS")
    flats = sum(1 for r in graded if r.get("verdict") == "FLAT")
    decided = wins + losses
    wr = f"{wins / decided:.0%}" if decided else "N/A"
    return f"{wins}W / {losses}L / {flats}F (Win Rate: {wr})"


def format_result_card(rec, all_records):
    ep = rec.get("entry_price")
    fp = rec.get("final_price")
    pfmt = (lambda v: f"{v:.6f}" if v < 0.01 else f"{v:.4f}")
    lines = [
        f"24H RESULT CARD: {rec.get('symbol')} — {rec.get('verdict')}",
        f"Alert: {pfmt(ep)} (Score {rec.get('score')}) -> 24h: {pfmt(fp)} ({rec.get('chg_24h', 0):+.1%})",
        f"Best Drop: {rec.get('max_drop', 0):+.1%} | Max Squeeze: {rec.get('max_up', 0):+.1%}",
        f"14-Day Scoreboard: {format_scoreboard(all_records)}",
    ]
    return "\n".join(lines)


def _consensus_price(symbol, exchanges, fallback=None):
    """Median price across all 6 exchanges (futures + spot) to reject single-exchange outliers."""
    prices = []
    for ex_name in EXCHANGES:
        ex_obj = exchanges.get(ex_name)
        if not ex_obj:
            continue
        for mkt in ("futures", "spot"):
            r = ex_obj.catalog.get(mkt, {}).get(symbol)
            if r and r.get("status") == "OK":
                pr = r.get("price")
                if pr is not None and pr > 0:
                    prices.append(float(pr))
    if len(prices) >= 3:
        prices.sort()
        return prices[len(prices) // 2]
    return fallback


def _guarded_prem_pct(fut_p, spot_prices):
    """Compute Perp-vs-Spot premium only when prices are within +-20% (prevents symbol-mismatch spikes)."""
    if not fut_p or fut_p <= 0:
        return None
    valid = [float(sp) for sp in spot_prices if sp is not None and float(sp) > 0 and abs(float(fut_p) - float(sp)) / float(sp) <= 0.20]
    if not valid:
        return None
    best_sp = min(valid, key=lambda sp: abs(float(fut_p) - sp))
    return float(fut_p) / best_sp - 1.0


def consolidate_market_stats(symbol, ref_price, exchanges):
    spot_vol = fut_vol = total_oi = 0.0
    spot_n = fut_n = oi_n = 0
    for ex_name in EXCHANGES:
        ex_obj = exchanges.get(ex_name)
        if not ex_obj:
            continue
        for mkt in ("futures", "spot"):
            r = ex_obj.catalog.get(mkt, {}).get(symbol)
            if not r or r.get("status") != "OK":
                continue
            p = r.get("price")
            if ref_price and ref_price > 0 and p and p > 0:
                if abs(p - ref_price) / ref_price > 0.25:
                    continue
            t = r.get("turnover")
            if t is not None and t > 0:
                if mkt == "futures":
                    fut_vol += t
                    fut_n += 1
                else:
                    spot_vol += t
                    spot_n += 1
            if mkt == "futures":
                oi = r.get("oi_usd")
                if oi is not None and oi > 0:
                    total_oi += oi
                    oi_n += 1
    total_vol = (spot_vol + fut_vol) if (spot_n or fut_n) else None
    return {
        "total_vol": total_vol,
        "spot_vol": spot_vol if spot_n else None,
        "fut_vol": fut_vol if fut_n else None,
        "oi_usd": total_oi if oi_n else None,
    }



def _env_float(name, default):
    try:
        return float(os.getenv(name, str(default)))
    except Exception:
        return float(default)


def _squeeze_thresholds():
    return {
        "short_day_pct": _env_float("SQUEEZE_SHORT_DAY_PCT", 15.0) / 100.0,
        "short_vol_x": _env_float("SQUEEZE_SHORT_VOL_X", 2.5),
        "short_fund": _env_float("SQUEEZE_SHORT_FUND_PCT", -0.03) / 100.0,
        "short_prem": _env_float("SQUEEZE_SHORT_PREM_PCT", -0.30) / 100.0,
        "pre_short_fund": _env_float("SQUEEZE_PRE_SHORT_FUND_PCT", -0.05) / 100.0,
        "pre_oi_rise": _env_float("SQUEEZE_PRE_OI_RISE_PCT", 5.0) / 100.0,
        "fut_spot_ratio": _env_float("SQUEEZE_FUT_SPOT_RATIO", 5.0),
        "short_end_drop": _env_float("SQUEEZE_SHORT_END_DROP_PCT", 12.0) / 100.0,
        "long_day_pct": _env_float("SQUEEZE_LONG_DAY_PCT", -12.0) / 100.0,
        "long_peak_drop": _env_float("SQUEEZE_LONG_PEAK_DROP_PCT", -15.0) / 100.0,
        "long_vol_x": _env_float("SQUEEZE_LONG_VOL_X", 2.0),
        "long_fund": _env_float("SQUEEZE_LONG_FUND_PCT", 0.02) / 100.0,
        "pre_long_fund": _env_float("SQUEEZE_PRE_LONG_FUND_PCT", 0.05) / 100.0,
        "long_oi_drop": _env_float("SQUEEZE_LONG_OI_DROP_PCT", -10.0) / 100.0,
        "long_end_bounce": _env_float("SQUEEZE_LONG_END_BOUNCE_PCT", 8.0) / 100.0,
        "stale_sec": _env_float("SQUEEZE_STALE_HOURS", 6.0) * 3600.0,
        "history_sec": _env_float("SQUEEZE_HISTORY_DAYS", 14.0) * 86400.0,
    }


def _squeeze_stats(active_list, history_list):
    all_ev = [x for x in (list(active_list) + list(history_list)) if x.get("status") != "PRE-SQUEEZE"]
    def agg(kind):
        rows = [x for x in all_ev if x.get("type") == kind and x.get("duration_sec") is not None]
        if not rows:
            return {"count": 0, "avg_dur_sec": None, "avg_move_pct": None}
        durs = [float(x["duration_sec"]) for x in rows if float(x.get("duration_sec") or 0) > 0]
        mvs = [float(x["move_pct"]) for x in rows if x.get("move_pct") is not None]
        return {
            "count": len(rows),
            "avg_dur_sec": int(sum(durs) / len(durs)) if durs else 0,
            "avg_move_pct": round(sum(mvs) / len(mvs), 4) if mvs else None,
        }
    return {"short": agg("SHORT SQUEEZE"), "long": agg("LONG SQUEEZE")}


def update_squeeze_tracker(store, snapshot, now):
    """Track 4-stage Short & Long Squeezes (PRE-SQUEEZE -> ACTIVE -> EXHAUSTED -> ENDED) with Taker % & Fund Interval."""
    cfg = _squeeze_thresholds()
    state = store.get("meta", "squeeze_tracker")
    if not isinstance(state, dict):
        state = {"active": {}, "history": []}
    active = dict(state.get("active") or {})
    history = list(state.get("history") or [])

    venue_fund = {}
    for er in (snapshot.get("exchange_rows") or []):
        if er.get("market") != "futures":
            continue
        esym = str(er.get("symbol") or er.get("coin") or "").upper()
        efr = er.get("funding_rate")
        if esym and efr is not None and esym not in venue_fund:
            venue_fund[esym] = float(efr)

    live = {}
    for g in (snapshot.get("gainers") or []):
        sym = str(g.get("coin") or g.get("symbol") or "").upper()
        p = g.get("price")
        if not sym or not p or float(p) <= 0:
            continue
        prev = live.get(sym)
        if not prev or (g.get("turnover") or 0) > (prev.get("turnover") or 0):
            live[sym] = {
                "symbol": sym, "price": float(p), "day_gain": g.get("day_gain"),
                "from_peak": None, "funding_rate": g.get("funding_rate") if g.get("funding_rate") is not None else venue_fund.get(sym),
                "funding_interval_h": g.get("funding_interval_h"),
                "prem_pct": g.get("prem_pct"), "oi_usd": g.get("oi_usd"),
                "oi_chg": None, "spot_vol": None, "fut_vol": None,
                "vol_x": None, "taker_buy_pct": None, "turnover": g.get("turnover") or 0,
            }
    for c in (snapshot.get("coins") or []):
        sym = str(c.get("symbol") or "").upper()
        p = c.get("price")
        if not sym or not p or float(p) <= 0:
            continue
        m = c.get("metrics") or {}
        vx = (m.get("1h") or {}).get("vol_ratio")
        if vx is None:
            vx = (m.get("4h") or {}).get("vol_ratio")
        tb = (m.get("1h") or {}).get("taker_buy_pct")
        if tb is None:
            tb = (m.get("4h") or {}).get("taker_buy_pct")
        live[sym] = {
            "symbol": sym, "price": float(p), "day_gain": c.get("day_gain"),
            "from_peak": c.get("from_peak"), "funding_rate": c.get("funding_rate") if c.get("funding_rate") is not None else venue_fund.get(sym),
            "funding_interval_h": c.get("funding_interval_h"),
            "prem_pct": c.get("prem_pct"), "oi_usd": c.get("oi_usd"),
            "oi_chg": c.get("oi_chg"), "spot_vol": c.get("spot_vol"),
            "fut_vol": c.get("fut_vol"), "vol_x": vx, "taker_buy_pct": tb,
            "turnover": c.get("turnover") or 0,
        }

    # 1. Update existing active/pre-squeeze/exhausted events
    to_end = []
    for k, ev in active.items():
        sym = ev.get("symbol", "")
        stype = ev.get("type", "SHORT SQUEEZE")
        st = ev.get("status", "ACTIVE")
        c = live.get(sym)
        start_ep = float(ev.get("start_epoch") or now)
        last_ext = float(ev.get("last_extreme_epoch") or start_ep)
        last_seen = float(ev.get("last_seen_epoch") or start_ep)
        ev["duration_sec"] = max(0, int(now - start_ep))

        if c is None:
            if (now - last_seen) >= cfg["stale_sec"] * (1 if st == "PRE-SQUEEZE" else 2):
                to_end.append((k, "Off radar", st == "PRE-SQUEEZE"))
            continue

        p = c["price"]
        dg = c.get("day_gain")
        fund = c.get("funding_rate")
        fi_h = c.get("funding_interval_h")
        oi = c.get("oi_usd")
        oi_chg = c.get("oi_chg")
        vx = c.get("vol_x")
        tb = c.get("taker_buy_pct")
        ev["current_price"] = p
        ev["current_fund"] = fund
        if fi_h:
            ev["fund_interval_h"] = int(fi_h)
        if tb is not None:
            ev["taker_buy_pct"] = float(tb)
        ev["last_seen_epoch"] = now
        if vx is not None and (ev.get("max_vol_x") is None or float(vx) > float(ev["max_vol_x"])):
            ev["max_vol_x"] = round(float(vx), 2)
        if oi and oi > 0:
            ev["current_oi"] = oi
            if ev.get("peak_oi") is None or float(oi) > float(ev["peak_oi"]):
                ev["peak_oi"] = float(oi)
            if ev.get("start_oi") and float(ev["start_oi"]) > 0:
                ev["oi_chg_pct"] = (float(oi) / float(ev["start_oi"])) - 1.0
        elif oi_chg is not None:
            ev["oi_chg_pct"] = float(oi_chg)

        sp = float(ev.get("start_price") or p)
        ext_p = float(ev.get("extreme_price") or p)

        if stype == "SHORT SQUEEZE":
            if p > ext_p:
                ext_p = p
                ev["extreme_price"] = p
                ev["last_extreme_epoch"] = now
                last_ext = now
            if fund is not None and (ev.get("extreme_fund") is None or float(fund) < float(ev["extreme_fund"])):
                ev["extreme_fund"] = float(fund)
            ev["move_pct"] = (ext_p / sp - 1.0) if sp > 0 else 0.0
            pullback = (p / ext_p - 1.0) if ext_p > 0 else 0.0
            oi_from_peak = ((float(oi) / float(ev["peak_oi"])) - 1.0) if (oi and ev.get("peak_oi") and float(ev["peak_oi"]) > 0) else None
            fund_norm = (fund is None) or (float(fund) > -0.0001)

            if st == "PRE-SQUEEZE":
                if (dg is not None and float(dg) >= cfg["short_day_pct"]) or ev["move_pct"] >= cfg["short_day_pct"] * 0.8:
                    ev["status"] = "ACTIVE"
                    ev["trigger"] = (ev.get("trigger") or "") + " -> Breakout!"
                elif (fund is not None and float(fund) > -0.0001) or (now - start_ep) >= cfg["stale_sec"] * 2:
                    to_end.append((k, "Pre-squeeze faded", True))
                continue

            # Exhaustion check (Short Ready signal before full end!)
            oi_unwinding = (oi_from_peak is not None and oi_from_peak <= -0.06) or (oi_chg is not None and float(oi_chg) <= -0.04)
            taker_selling = (tb is not None and float(tb) <= 0.45)
            if ev["move_pct"] >= 0.10 and ((oi_unwinding and (fund_norm or taker_selling)) or (pullback <= -0.05 and taker_selling)):
                ev["status"] = "EXHAUSTED"
            elif p >= ext_p and not taker_selling:
                ev["status"] = "ACTIVE"

            if (pullback <= -cfg["short_end_drop"] and (fund_norm or (now - last_ext) >= cfg["stale_sec"])) or ((now - last_ext) >= cfg["stale_sec"] * 2):
                to_end.append((k, f"Pullback {pullback*100:.1f}%", False))
        else:
            if p < ext_p:
                ext_p = p
                ev["extreme_price"] = p
                ev["last_extreme_epoch"] = now
                last_ext = now
            if fund is not None and (ev.get("extreme_fund") is None or float(fund) > float(ev["extreme_fund"])):
                ev["extreme_fund"] = float(fund)
            ev["move_pct"] = (ext_p / sp - 1.0) if sp > 0 else 0.0
            bounce = (p / ext_p - 1.0) if ext_p > 0 else 0.0
            oi_calm = (oi_chg is None) or (float(oi_chg) > -0.02)
            taker_buying = (tb is not None and float(tb) >= 0.55)

            if st == "PRE-SQUEEZE":
                if (dg is not None and float(dg) <= cfg["long_day_pct"]) or ev["move_pct"] <= cfg["long_day_pct"] * 0.8:
                    ev["status"] = "ACTIVE"
                    ev["trigger"] = (ev.get("trigger") or "") + " -> Flush!"
                elif (fund is not None and float(fund) < 0.0001) or (now - start_ep) >= cfg["stale_sec"] * 2:
                    to_end.append((k, "Pre-squeeze faded", True))
                continue

            if ev["move_pct"] <= -0.10 and ((oi_calm and taker_buying) or (bounce >= 0.04 and taker_buying)):
                ev["status"] = "EXHAUSTED"
            elif p <= ext_p and not taker_buying:
                ev["status"] = "ACTIVE"

            # Prune stale legacy LONG SQUEEZE false positives (old COOLED coins not actually dumping today)
            if dg is not None and float(dg) > -0.03 and oi_calm and ev["move_pct"] > -0.08:
                to_end.append((k, "Stale dump cleared", True))
            elif (bounce >= cfg["long_end_bounce"] and (oi_calm or (now - last_ext) >= cfg["stale_sec"])) or ((now - last_ext) >= cfg["stale_sec"] * 2):
                to_end.append((k, f"Bounce +{bounce*100:.1f}%", False))

    for k, end_reason, drop_only in to_end:
        ev = active.pop(k, None)
        if not ev or drop_only:
            continue
        ev["status"] = "ENDED"
        ev["end_epoch"] = now
        ev["end_at"] = stamp(now)
        ev["end_reason"] = end_reason
        ev["duration_sec"] = max(0, int(now - float(ev.get("start_epoch") or now)))
        history.append(ev)

    # 2. Detect newly starting PRE-SQUEEZE & ACTIVE squeezes
    for sym, c in live.items():
        p = c["price"]
        dg = c.get("day_gain")
        fp = c.get("from_peak")
        fund = c.get("funding_rate")
        fi_h = c.get("funding_interval_h")
        prem = c.get("prem_pct")
        oi = c.get("oi_usd")
        oi_chg = c.get("oi_chg")
        vx = c.get("vol_x")
        tb = c.get("taker_buy_pct")
        sv = c.get("spot_vol")
        fv = c.get("fut_vol")
        fs_ratio = (float(fv) / float(sv)) if (fv and sv and float(sv) > 0) else None

        # Short Squeeze (ACTIVE or PRE-SQUEEZE)
        sk = f"{sym}:SHORT"
        if sk not in active:
            pump_ok = (dg is not None and float(dg) >= cfg["short_day_pct"]) or (
                dg is not None and float(dg) >= cfg["short_day_pct"] * 0.6 and vx is not None and float(vx) >= cfg["short_vol_x"]
            )
            fuel = []
            if fund is not None and float(fund) <= cfg["short_fund"]:
                fi_s = f" ({int(fi_h)}h)" if fi_h and int(fi_h) < 8 else ""
                fuel.append(f"Fund {float(fund)*100:+.3f}%{fi_s}")
            if prem is not None and float(prem) <= cfg["short_prem"]:
                fuel.append(f"Prem {float(prem)*100:+.2f}%")
            if fs_ratio is not None and fs_ratio >= cfg["fut_spot_ratio"]:
                fuel.append(f"Fut/Spot {fs_ratio:.1f}x")

            if pump_ok and fuel:
                reasons = []
                if dg is not None: reasons.append(f"Day {float(dg)*100:+.1f}%")
                if vx is not None and float(vx) >= cfg["short_vol_x"]: reasons.append(f"Vol {float(vx):.1f}x")
                active[sk] = {
                    "symbol": sym, "type": "SHORT SQUEEZE", "status": "ACTIVE",
                    "start_epoch": now, "start_at": stamp(now), "end_epoch": None, "end_at": None,
                    "last_extreme_epoch": now, "last_seen_epoch": now, "duration_sec": 0,
                    "start_price": p, "extreme_price": p, "current_price": p,
                    "move_pct": 0.0,
                    "start_fund": fund, "extreme_fund": fund, "current_fund": fund,
                    "fund_interval_h": int(fi_h) if fi_h else None,
                    "start_oi": oi, "peak_oi": oi, "current_oi": oi,
                    "oi_chg_pct": float(oi_chg) if oi_chg is not None else None,
                    "taker_buy_pct": float(tb) if tb is not None else None,
                    "max_vol_x": round(float(vx), 2) if vx is not None else None,
                    "trigger": ", ".join(reasons + fuel),
                }
            elif (fund is not None and float(fund) <= cfg["pre_short_fund"]
                  and oi_chg is not None and float(oi_chg) >= cfg["pre_oi_rise"]
                  and (dg is None or float(dg) >= -0.05)):
                fi_s = f" ({int(fi_h)}h)" if fi_h and int(fi_h) < 8 else ""
                active[sk] = {
                    "symbol": sym, "type": "SHORT SQUEEZE", "status": "PRE-SQUEEZE",
                    "start_epoch": now, "start_at": stamp(now), "end_epoch": None, "end_at": None,
                    "last_extreme_epoch": now, "last_seen_epoch": now, "duration_sec": 0,
                    "start_price": p, "extreme_price": p, "current_price": p,
                    "move_pct": 0.0,
                    "start_fund": fund, "extreme_fund": fund, "current_fund": fund,
                    "fund_interval_h": int(fi_h) if fi_h else None,
                    "start_oi": oi, "peak_oi": oi, "current_oi": oi,
                    "oi_chg_pct": float(oi_chg),
                    "taker_buy_pct": float(tb) if tb is not None else None,
                    "max_vol_x": round(float(vx), 2) if vx is not None else None,
                    "trigger": f"Crowded Shorts: Fund {float(fund)*100:+.3f}%{fi_s}, OI {float(oi_chg)*100:+.1f}%",
                }

        # Long Squeeze (ACTIVE or PRE-SQUEEZE)
        lk = f"{sym}:LONG"
        if lk not in active:
            dump_ok = (dg is not None and float(dg) <= cfg["long_day_pct"]) or (
                dg is not None and float(dg) <= -0.07 and fp is not None and float(fp) <= cfg["long_peak_drop"] and vx is not None and float(vx) >= cfg["long_vol_x"]
            )
            fuel = []
            if oi_chg is not None and float(oi_chg) <= cfg["long_oi_drop"]:
                fuel.append(f"OI {float(oi_chg)*100:+.1f}%")
            if fund is not None and float(fund) >= cfg["long_fund"]:
                fi_s = f" ({int(fi_h)}h)" if fi_h and int(fi_h) < 8 else ""
                fuel.append(f"Fund {float(fund)*100:+.3f}%{fi_s}")
            if fs_ratio is not None and fs_ratio >= cfg["fut_spot_ratio"]:
                fuel.append(f"Fut/Spot {fs_ratio:.1f}x")

            if dump_ok and fuel:
                reasons = []
                if dg is not None and float(dg) <= cfg["long_day_pct"]: reasons.append(f"Day {float(dg)*100:+.1f}%")
                elif fp is not None: reasons.append(f"Peak {float(fp)*100:+.1f}%")
                if vx is not None and float(vx) >= cfg["long_vol_x"]: reasons.append(f"Vol {float(vx):.1f}x")
                active[lk] = {
                    "symbol": sym, "type": "LONG SQUEEZE", "status": "ACTIVE",
                    "start_epoch": now, "start_at": stamp(now), "end_epoch": None, "end_at": None,
                    "last_extreme_epoch": now, "last_seen_epoch": now, "duration_sec": 0,
                    "start_price": p, "extreme_price": p, "current_price": p,
                    "move_pct": 0.0,
                    "start_fund": fund, "extreme_fund": fund, "current_fund": fund,
                    "fund_interval_h": int(fi_h) if fi_h else None,
                    "start_oi": oi, "peak_oi": oi, "current_oi": oi,
                    "oi_chg_pct": float(oi_chg) if oi_chg is not None else None,
                    "taker_buy_pct": float(tb) if tb is not None else None,
                    "max_vol_x": round(float(vx), 2) if vx is not None else None,
                    "trigger": ", ".join(reasons + fuel),
                }
            elif (fund is not None and float(fund) >= cfg["pre_long_fund"]
                  and oi_chg is not None and float(oi_chg) >= cfg["pre_oi_rise"] * 1.5
                  and (dg is None or float(dg) <= 0.10)):
                fi_s = f" ({int(fi_h)}h)" if fi_h and int(fi_h) < 8 else ""
                active[lk] = {
                    "symbol": sym, "type": "LONG SQUEEZE", "status": "PRE-SQUEEZE",
                    "start_epoch": now, "start_at": stamp(now), "end_epoch": None, "end_at": None,
                    "last_extreme_epoch": now, "last_seen_epoch": now, "duration_sec": 0,
                    "start_price": p, "extreme_price": p, "current_price": p,
                    "move_pct": 0.0,
                    "start_fund": fund, "extreme_fund": fund, "current_fund": fund,
                    "fund_interval_h": int(fi_h) if fi_h else None,
                    "start_oi": oi, "peak_oi": oi, "current_oi": oi,
                    "oi_chg_pct": float(oi_chg),
                    "taker_buy_pct": float(tb) if tb is not None else None,
                    "max_vol_x": round(float(vx), 2) if vx is not None else None,
                    "trigger": f"Crowded Longs: Fund {float(fund)*100:+.3f}%{fi_s}, OI {float(oi_chg)*100:+.1f}%",
                }

    cutoff = now - cfg["history_sec"]
    history = [h for h in history if float(h.get("end_epoch") or h.get("start_epoch") or 0) >= cutoff]
    history.sort(key=lambda x: float(x.get("end_epoch") or x.get("start_epoch") or 0), reverse=True)
    history = history[:200]

    new_state = {"active": active, "history": history}
    store.put("meta", "squeeze_tracker", new_state)

    phase_ord = {"EXHAUSTED": 0, "ACTIVE": 1, "PRE-SQUEEZE": 2}
    active_list = sorted(
        active.values(),
        key=lambda x: (phase_ord.get(x.get("status"), 3), 0 if x.get("type") == "SHORT SQUEEZE" else 1, -abs(float(x.get("move_pct") or 0)), x.get("symbol", "")),
    )
    return {
        "active": active_list,
        "history": history[:80],
        "stats": _squeeze_stats(active_list, history),
        "thresholds": {
            "short_day_pct": round(cfg["short_day_pct"] * 100, 1),
            "short_fund_pct": round(cfg["short_fund"] * 100, 3),
            "long_day_pct": round(cfg["long_day_pct"] * 100, 1),
            "long_oi_drop_pct": round(cfg["long_oi_drop"] * 100, 1),
        },
    }
def update_rolling_rates(record, now, spot_vol, fut_vol, oi_usd):
    """Maintain compact hourly 24h history on watch record to compute real % change rates."""
    hist = [h for h in (record.get("hist_24h") or []) if isinstance(h, list) and len(h) == 4 and now - h[0] <= 28 * 3600]
    # Find baseline sample closest to 24h ago (fallback to oldest sample >= 20m ago for new coins)
    candidates = [h for h in hist if now - h[0] >= 1200]
    base = None
    if candidates:
        base = min(candidates, key=lambda h: abs((now - h[0]) - 86400))
    def pct_chg(cur, old):
        if cur is not None and old is not None and old > 0:
            return cur / old - 1.0
        return None
    spot_chg = pct_chg(spot_vol, base[1]) if base else None
    fut_chg = pct_chg(fut_vol, base[2]) if base else None
    oi_chg = pct_chg(oi_usd, base[3]) if base else None
    if not hist or (now - hist[-1][0] >= 3500):
        hist.append([int(now), round(spot_vol, 2) if spot_vol else None, round(fut_vol, 2) if fut_vol else None, round(oi_usd, 2) if oi_usd else None])
    record["hist_24h"] = hist[-26:]
    return spot_chg, fut_chg, oi_chg




def _paper_config():
    def _f(name, default):
        try:
            return float(os.getenv(name, str(default)))
        except Exception:
            return float(default)
    return {
        "enabled": os.getenv("PAPER_ENABLED", "true").lower() == "true",
        "start_capital": _f("PAPER_START_CAPITAL", 115.0),     # ~₹10,000
        "margin_usd": _f("PAPER_MARGIN_USD", 15.0),            # max margin per trade (~₹1,300)
        "leverage": _f("PAPER_LEVERAGE", 3.0),                 # 3x Isolated ($45 max notional)
        "risk_usd": _f("PAPER_RISK_USD", 2.70),                # Jesse fixed-$ max risk/trade (~2.35%)
        "max_open": int(_f("PAPER_MAX_OPEN", 2)),              # max 2 concurrent shorts
        "sl_pct": _f("PAPER_SL_PCT", 0.06),                    # fallback SL if ATR missing
        "sl_min_pct": _f("PAPER_SL_MIN_PCT", 0.045),           # Jesse ATR SL floor (4.5%)
        "sl_max_pct": _f("PAPER_SL_MAX_PCT", 0.09),            # Jesse ATR SL cap (9.0%)
        "atr_mult": _f("PAPER_ATR_MULT", 2.2),                 # 2.2x 1H ATR
        "tp1_pct": _f("PAPER_TP1_PCT", 0.08),                  # -8% TP1 (close 50% + SL -> BE)
        "trail_trigger_pct": _f("PAPER_TRAIL_TRIG", 0.12),     # OctoBot: at -12% lock +6% profit SL
        "trail_lock_pct": _f("PAPER_TRAIL_LOCK", 0.06),
        "tp2_pct": _f("PAPER_TP2_PCT", 0.16),                  # -16% TP2 (full close)
        "roi_24h_pct": _f("PAPER_ROI_24H", 0.03),              # Freqtrade time-decay ROI: 24h -> +3%
        "roi_48h_pct": _f("PAPER_ROI_48H", 0.005),             # Freqtrade time-decay ROI: 48h -> +0.5%
        "fee_pct": _f("PAPER_FEE_PCT", 0.0005),                # 0.05% taker fee per side
        "daily_max_sl": int(_f("PAPER_DAILY_MAX_SL", 2)),      # Freqtrade StoplossGuard: 2 SL/day -> 24h lock
        "max_dd_lock": _f("PAPER_MAX_DD_LOCK", 0.12),          # Freqtrade MaxDrawdownProtection: 12% DD -> 48h lock
        "pair_max_losses": int(_f("PAPER_PAIR_MAX_LOSS", 2)),  # Freqtrade LowProfitPairs: 2 losses -> 72h blacklist
        "cooldown_sec": int(_f("PAPER_COOLDOWN_HOURS", 12) * 3600),
        "min_fut_vol": _f("PAPER_MIN_FUT_VOL", 5000000.0),     # $5M min futures volume
        "max_btc_pump": _f("PAPER_MAX_BTC_PUMP", 0.03),        # pause shorts if BTC 24h >= +3%
    }


def _ist_date_str(epoch):
    from datetime import datetime, timezone, timedelta
    return datetime.fromtimestamp(float(epoch), tz=timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")


def update_paper_trader(store, snapshot, now):
    """Virtual ₹10K ($115) Quant Paper Engine: Anti-MAGMA + Freqtrade Protections + Jesse ATR/Metrics + OctoBot Trailing."""
    import math
    cfg = _paper_config()
    if not cfg["enabled"]:
        return {"enabled": False}

    state = store.get("meta", "paper_trader")
    if not isinstance(state, dict) or state.get("version") not in (1, 2):
        state = {
            "version": 2,
            "started_at": stamp(now),
            "start_capital": cfg["start_capital"],
            "free_balance": cfg["start_capital"],
            "peak_equity": cfg["start_capital"],
            "max_drawdown_pct": 0.0,
            "realized_pnl": 0.0,
            "open": {},
            "closed": [],
            "cooldown": {},
            "pair_blacklist": {},
            "daily_sl": {},
            "kill_switch_until": 0.0,
            "kill_switch_reason": None,
        }
    state["version"] = 2

    open_pos = dict(state.get("open") or {})
    closed = list(state.get("closed") or [])
    cooldown = dict(state.get("cooldown") or {})
    pair_bl = dict(state.get("pair_blacklist") or {})
    daily_sl = dict(state.get("daily_sl") or {})
    free_bal = float(state.get("free_balance", cfg["start_capital"]))
    realized = float(state.get("realized_pnl", 0.0))
    start_cap = float(state.get("start_capital", cfg["start_capital"]))
    peak_eq = float(state.get("peak_equity", start_cap))
    max_dd = float(state.get("max_drawdown_pct", 0.0))
    ks_until = float(state.get("kill_switch_until") or 0.0)
    ks_reason = state.get("kill_switch_reason")
    today_ist = _ist_date_str(now)

    # Build live price & coin maps
    coin_map = {}
    price_map = {}
    for c in (snapshot.get("coins") or []):
        sym = str(c.get("symbol") or "").upper()
        if sym:
            coin_map[sym] = c
            if c.get("price") and float(c["price"]) > 0:
                price_map[sym] = float(c["price"])
    for g in (snapshot.get("gainers") or []):
        sym = str(g.get("coin") or g.get("symbol") or "").upper()
        if sym and sym not in price_map and g.get("price") and float(g["price"]) > 0:
            price_map[sym] = float(g["price"])

    sq_active_short = set()
    for ev in ((snapshot.get("squeezes") or {}).get("active") or []):
        if ev.get("type") == "SHORT SQUEEZE" and ev.get("status") in ("ACTIVE", "PRE-SQUEEZE"):
            sq_active_short.add(str(ev.get("symbol") or "").upper())

    btc_chg = None
    macro = (snapshot.get("sources") or {}).get("Macro") or {}
    if isinstance(macro, dict) and macro.get("btc_chg") is not None:
        try:
            btc_chg = float(macro["btc_chg"])
        except Exception:
            btc_chg = None

    # 1. Update open positions (Hard SL -> TP2 -> OctoBot Trail Lock -> TP1 BE -> Freqtrade Time-Decay ROI)
    to_close = []
    for sym, pos in list(open_pos.items()):
        cur_p = price_map.get(sym)
        if not cur_p or cur_p <= 0:
            continue
        pos["current_price"] = cur_p
        dur_sec = max(0, int(now - float(pos.get("open_epoch") or now)))
        pos["duration_sec"] = dur_sec
        entry = float(pos["entry_price"])
        sl = float(pos["sl_price"])
        tp1 = float(pos["tp1_price"])
        tp2 = float(pos["tp2_price"])
        rem_notional = float(pos["remaining_notional"])
        rem_margin = float(pos["remaining_margin"])
        tp1_hit = bool(pos.get("tp1_hit"))
        trail_locked = bool(pos.get("trail_locked"))
        short_move = (entry - cur_p) / entry  # positive when price drops

        # A. Stop-Loss check (Hard SL / Breakeven SL / OctoBot Trail Lock SL)
        if cur_p >= sl:
            exit_p = sl
            gross = rem_notional * ((entry - exit_p) / entry)
            fee = rem_notional * cfg["fee_pct"]
            net = gross - fee
            realized += net
            free_bal += max(0.0, rem_margin + net)
            if trail_locked:
                reason = f"TRAIL LOCK (+{cfg['trail_lock_pct']*100:.0f}%)"
            elif tp1_hit:
                reason = "BREAKEVEN SL"
            else:
                sl_p_show = float(pos.get("sl_pct") or cfg["sl_pct"]) * 100
                reason = f"HARD SL (+{sl_p_show:.1f}%)"
            total_net = float(pos.get("partial_pnl") or 0.0) + net
            to_close.append((sym, exit_p, reason, total_net, (not tp1_hit and not trail_locked)))
            continue

        # B. TP2 full target
        if cur_p <= tp2:
            exit_p = tp2
            gross = rem_notional * ((entry - exit_p) / entry)
            fee = rem_notional * cfg["fee_pct"]
            net = gross - fee
            realized += net
            free_bal += max(0.0, rem_margin + net)
            total_net = float(pos.get("partial_pnl") or 0.0) + net
            to_close.append((sym, exit_p, f"TP2 HIT (-{cfg['tp2_pct']*100:.0f}%)", total_net, False))
            continue

        # C. TP1 partial close (50%) + move SL to Breakeven
        if (not tp1_hit) and cur_p <= tp1:
            half_notional = rem_notional * 0.5
            half_margin = rem_margin * 0.5
            gross = half_notional * ((entry - tp1) / entry)
            fee = half_notional * cfg["fee_pct"]
            net = gross - fee
            realized += net
            free_bal += max(0.0, half_margin + net)
            pos["remaining_notional"] = rem_notional - half_notional
            pos["remaining_margin"] = rem_margin - half_margin
            pos["partial_pnl"] = float(pos.get("partial_pnl") or 0.0) + net
            pos["tp1_hit"] = True
            tp1_hit = True
            pos["sl_price"] = entry
            pos["status"] = "TP1 HIT · BE"
            rem_notional = pos["remaining_notional"]
            rem_margin = pos["remaining_margin"]

        # D. OctoBot Stepped Profit-Locking Trail: at -12% drop, lock +6% profit SL on runner
        if tp1_hit and (not trail_locked) and short_move >= cfg["trail_trigger_pct"]:
            pos["trail_locked"] = True
            pos["sl_price"] = entry * (1.0 - cfg["trail_lock_pct"])
            pos["status"] = f"TRAIL LOCK +{cfg['trail_lock_pct']*100:.0f}%"

        # E. Freqtrade Time-Decay Minimal ROI (avoid stagnant multi-day shorts)
        if (not tp1_hit) and ((dur_sec >= 48 * 3600 and short_move >= cfg["roi_48h_pct"]) or (dur_sec >= 24 * 3600 and short_move >= cfg["roi_24h_pct"])):
            gross = rem_notional * short_move
            fee = rem_notional * cfg["fee_pct"]
            net = gross - fee
            realized += net
            free_bal += max(0.0, rem_margin + net)
            total_net = float(pos.get("partial_pnl") or 0.0) + net
            tag_h = "48h" if dur_sec >= 48 * 3600 else "24h"
            to_close.append((sym, cur_p, f"TIME ROI {tag_h} (+{short_move*100:.1f}%)", total_net, False))
            continue

        unrl = float(pos["remaining_notional"]) * short_move - (float(pos["remaining_notional"]) * cfg["fee_pct"])
        pos["unrealized_pnl"] = round(unrl, 3)
        pos["pnl_pct"] = round(((float(pos.get("partial_pnl") or 0.0) + unrl) / float(pos["initial_margin"])), 4)

    for sym, exit_p, reason, total_net, is_hard_sl in to_close:
        pos = open_pos.pop(sym, None)
        if not pos:
            continue
        pos["status"] = "CLOSED"
        pos["exit_price"] = exit_p
        pos["close_epoch"] = now
        pos["closed_at"] = stamp(now)
        pos["close_reason"] = reason
        pos["net_pnl"] = round(total_net, 3)
        pos["pnl_pct"] = round(total_net / float(pos["initial_margin"]), 4)
        pos["duration_sec"] = max(0, int(now - float(pos.get("open_epoch") or now)))
        closed.append(pos)
        cooldown[sym] = now + cfg["cooldown_sec"]

        if is_hard_sl:
            daily_sl[today_ist] = int(daily_sl.get(today_ist) or 0) + 1
            if daily_sl[today_ist] >= cfg["daily_max_sl"]:
                ks_until = max(ks_until, now + 86400)
                ks_reason = f"StoplossGuard ({daily_sl[today_ist]} SLs today)"

        # Freqtrade LowProfitPairs: blacklist coin for 72h if >= 2 losses in last 72h
        recent_losses = sum(1 for t in closed if t.get("symbol") == sym and float(t.get("net_pnl") or 0) < -0.05 and (now - float(t.get("close_epoch") or 0)) <= 72 * 3600)
        if recent_losses >= cfg["pair_max_losses"]:
            pair_bl[sym] = now + 72 * 3600

    # Check Freqtrade MaxDrawdownProtection BEFORE opening new trades
    locked_m = sum(float(p["remaining_margin"]) for p in open_pos.values())
    unrl_tot = sum(float(p.get("unrealized_pnl") or 0.0) for p in open_pos.values())
    cur_equity = free_bal + locked_m + unrl_tot
    if cur_equity > peak_eq:
        peak_eq = cur_equity
    cur_dd = ((peak_eq - cur_equity) / peak_eq) if peak_eq > 0 else 0.0
    if cur_dd > max_dd:
        max_dd = cur_dd
    if cur_dd >= cfg["max_dd_lock"] and now >= ks_until:
        ks_until = now + 48 * 3600
        ks_reason = f"MaxDrawdown ({cur_dd*100:.1f}% >= {cfg['max_dd_lock']*100:.0f}%)"

    # 2. Evaluate new SHORT WATCH candidates through 5 Anti-MAGMA + Freqtrade + Jesse ATR shields
    blocked = []
    ks_active = now < ks_until
    if not ks_active:
        ks_reason = None

    for c in (snapshot.get("coins") or []):
        sym = str(c.get("symbol") or "").upper()
        if not sym or sym in open_pos:
            continue
        m = c.get("metrics") or {}
        r1h = (m.get("1h") or {}).get("rsi")
        r1d = (m.get("1d") or {}).get("rsi")
        r1w = (m.get("1w") or {}).get("rsi")
        m1d = (m.get("1d") or {}).get("mfi")
        m1w = (m.get("1w") or {}).get("mfi")
        is_sw = bool((r1d is not None and float(r1d) >= 70) or (r1w is not None and float(r1w) >= 70) or (m1d is not None and float(m1d) >= 75) or (m1w is not None and float(m1w) >= 75))
        if not is_sw:
            continue
        p = c.get("price")
        if not p or float(p) <= 0:
            continue
        p = float(p)

        reasons = []
        if ks_active:
            reasons.append(f"Kill-Switch: {ks_reason or 'Active'}")
        if pair_bl.get(sym, 0) > now:
            reasons.append("LowProfitPair Blacklisted (72h)")
        if btc_chg is not None and btc_chg >= cfg["max_btc_pump"]:
            reasons.append(f"BTC pumping ({btc_chg*100:+.1f}%)")
        if sym in sq_active_short:
            reasons.append("Active Short Squeeze (Anti-MAGMA)")
        fund = c.get("funding_rate")
        if fund is not None and float(fund) <= -0.0005:
            reasons.append(f"Neg Funding ({float(fund)*100:+.3f}%)")
        prem = c.get("prem_pct")
        if prem is not None and float(prem) <= -0.005:
            reasons.append(f"Neg Premium ({float(prem)*100:+.2f}%)")
        oi_usd, mcap = c.get("oi_usd"), c.get("mcap")
        if oi_usd and mcap and float(mcap) > 0 and (float(oi_usd) / float(mcap)) > 0.45:
            reasons.append(f"High OI/MCap ({float(oi_usd)/float(mcap)*100:.0f}%)")
        if r1h is not None and float(r1h) >= 68:
            reasons.append(f"1H RSI still hot ({float(r1h):.1f})")
        fp = c.get("from_peak")
        if fp is None or float(fp) > -0.03:
            reasons.append(f"At peak ({(float(fp)*100 if fp is not None else 0):+.1f}%, no exhaustion)")
        elif float(fp) < -0.15:
            reasons.append(f"Already dumped ({float(fp)*100:.1f}% from peak)")
        t10 = c.get("top10_pct")
        if t10 is not None and float(t10) >= 0.70:
            reasons.append(f"Whale Top10 ({float(t10)*100:.0f}%)")
        fvol = c.get("fut_vol")
        if not fvol or float(fvol) < cfg["min_fut_vol"]:
            reasons.append("No/thin Futures Vol (<$5M)")
        if cooldown.get(sym, 0) > now:
            reasons.append("12h Cooldown active")
        if len(open_pos) >= cfg["max_open"]:
            reasons.append(f"Max {cfg['max_open']} open trades reached")

        # Jesse Volatility-Adaptive ATR SL + Fixed-$ Risk Sizing
        atr1h = (m.get("1h") or {}).get("atr_pct")
        if atr1h is not None and float(atr1h) > 0:
            sl_pct = max(cfg["sl_min_pct"], min(cfg["sl_max_pct"], float(atr1h) * cfg["atr_mult"]))
            sl_src = f"ATR {sl_pct*100:.1f}%"
        else:
            sl_pct = cfg["sl_pct"]
            sl_src = f"Fixed {sl_pct*100:.1f}%"
        max_notional = cfg["margin_usd"] * cfg["leverage"]
        notional = min(max_notional, cfg["risk_usd"] / sl_pct)
        margin = round(notional / cfg["leverage"], 2)
        notional = round(margin * cfg["leverage"], 2)

        if free_bal < margin:
            reasons.append("Insufficient free virtual margin")

        if reasons:
            blocked.append({"symbol": sym, "price": p, "reasons": " · ".join(reasons[:2])})
            continue

        open_fee = notional * cfg["fee_pct"]
        free_bal -= margin
        realized -= open_fee
        open_pos[sym] = {
            "symbol": sym,
            "side": "SHORT",
            "status": "OPEN",
            "open_epoch": now,
            "opened_at": stamp(now),
            "duration_sec": 0,
            "entry_price": p,
            "current_price": p,
            "sl_price": p * (1.0 + sl_pct),
            "sl_pct": round(sl_pct, 4),
            "tp1_price": p * (1.0 - cfg["tp1_pct"]),
            "tp2_price": p * (1.0 - cfg["tp2_pct"]),
            "initial_margin": margin,
            "remaining_margin": margin,
            "initial_notional": notional,
            "remaining_notional": notional,
            "leverage": cfg["leverage"],
            "tp1_hit": False,
            "trail_locked": False,
            "partial_pnl": -open_fee,
            "unrealized_pnl": 0.0,
            "pnl_pct": round(-open_fee / margin, 4),
            "entry_note": f"{sl_src} SL · RSI1H {r1h:.0f} · Peak {fp*100:.1f}%" if (r1h is not None and fp is not None) else f"{sl_src} SL",
        }

    cooldown = {k: v for k, v in cooldown.items() if v > now}
    pair_bl = {k: v for k, v in pair_bl.items() if v > now}
    daily_sl = {k: v for k, v in daily_sl.items() if k >= today_ist}
    closed.sort(key=lambda x: float(x.get("close_epoch") or 0), reverse=True)
    closed = closed[:100]

    locked_margin = sum(float(p["remaining_margin"]) for p in open_pos.values())
    unrealized = sum(float(p.get("unrealized_pnl") or 0.0) for p in open_pos.values())
    equity = free_bal + locked_margin + unrealized
    if equity > peak_eq:
        peak_eq = equity
    tot_pnl = equity - start_cap

    # Jesse Institutional Quant Metrics
    wins = [t for t in closed if float(t.get("net_pnl") or 0) > 0.05]
    losses = [t for t in closed if float(t.get("net_pnl") or 0) < -0.05]
    bes = [t for t in closed if -0.05 <= float(t.get("net_pnl") or 0) <= 0.05]
    gross_win = sum(float(t["net_pnl"]) for t in wins)
    gross_loss = abs(sum(float(t["net_pnl"]) for t in losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (round(gross_win, 2) if gross_win > 0 else None)
    wr = round(len(wins) / len(closed) * 100, 1) if closed else None
    avg_win = round(gross_win / len(wins), 2) if wins else 0.0
    avg_loss = round(gross_loss / len(losses), 2) if losses else 0.0
    expectancy = round(((len(wins) / len(closed)) * avg_win) - ((len(losses) / len(closed)) * avg_loss), 2) if closed else None

    # Trade-level Sharpe (per-trade return mean / std * sqrt(N))
    sharpe = None
    if len(closed) >= 3:
        rets = [float(t.get("net_pnl") or 0) / start_cap for t in closed]
        mean_r = sum(rets) / len(rets)
        var_r = sum((r - mean_r) ** 2 for r in rets) / max(1, len(rets) - 1)
        std_r = math.sqrt(var_r)
        if std_r > 0:
            sharpe = round((mean_r / std_r) * math.sqrt(len(rets)), 2)

    # 1-Week Go-Live Readiness Verdict
    if len(closed) < 10:
        verdict = f"TESTING ({len(closed)}/10 trades)"
    elif tot_pnl > 0 and (wr is not None and wr >= 45.0) and (max_dd < 0.10) and (expectancy is not None and expectancy > 0):
        verdict = "READY TO DEPLOY ₹10K"
    else:
        verdict = "DO NOT DEPLOY — TUNE FIRST"

    new_state = {
        "version": 2,
        "started_at": state.get("started_at") or stamp(now),
        "start_capital": start_cap,
        "free_balance": round(free_bal, 4),
        "peak_equity": round(peak_eq, 4),
        "max_drawdown_pct": round(max_dd, 4),
        "realized_pnl": round(realized, 4),
        "open": open_pos,
        "closed": closed,
        "cooldown": cooldown,
        "pair_blacklist": pair_bl,
        "daily_sl": daily_sl,
        "kill_switch_until": ks_until,
        "kill_switch_reason": ks_reason,
    }
    store.put("meta", "paper_trader", new_state)

    return {
        "enabled": True,
        "started_at": new_state["started_at"],
        "start_capital": start_cap,
        "equity": round(equity, 2),
        "peak_equity": round(peak_eq, 2),
        "free_balance": round(free_bal, 2),
        "realized_pnl": round(realized, 2),
        "unrealized_pnl": round(unrealized, 2),
        "total_pnl": round(tot_pnl, 2),
        "total_pnl_pct": round(tot_pnl / start_cap, 4) if start_cap > 0 else 0.0,
        "win_rate": wr,
        "wins": len(wins),
        "losses": len(losses),
        "breakevens": len(bes),
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "expectancy": expectancy,
        "sharpe": sharpe,
        "max_drawdown_pct": round(max_dd * 100, 2),
        "profit_factor": pf,
        "deploy_verdict": verdict,
        "blacklisted_coins": sorted(pair_bl.keys()),
        "kill_switch_active": now < ks_until,
        "kill_switch_reason": ks_reason,
        "kill_switch_until": stamp(ks_until) if now < ks_until else None,
        "daily_sl_count": int(daily_sl.get(today_ist) or 0),
        "config": cfg,
        "open_positions": list(open_pos.values()),
        "closed_trades": closed,
        "blocked_signals": blocked[:25],
    }

class Engine:
    def __init__(self, store, telegram=None, browser=None, market_loader=markets):
        self.store,self.telegram = store,telegram
        self.browser = browser or Browser()
        self.market_loader = market_loader
        self.top_n = int(os.getenv("TOP_N","15"))
        self.output = Path(os.getenv("DATA_DIR","/tmp/coinglass-data"))
        self.output.mkdir(parents=True,exist_ok=True)
        self.budget = int(os.getenv("SCAN_BUDGET_SECONDS","900"))
        self.deadline = 0
        self.calls = 0
        self.call_lock=threading.Lock()
        self._baseline_cache = {}
        self._universe_cache = None
        self._onchain_cache = None

    def status(self):
        latest = self.store.get("meta","latest")
        watches = [w for _,w in self.store.list("watch") if w.get("active")]
        return {"watchlist_count":len(watches),"latest":latest,"timezone":"Asia/Kolkata",
            "memory":container_memory(),"last_browser_resources":getattr(self.browser,"diagnostics",{}),
            "rule_rsi":"Exchange completed candles, Wilder14; Coinglass separate live columns",
            "delivery":"48 scheduled slots/day; free host interruptions can cause gaps",
            "scanner_heartbeat":self.store.get("meta","scanner_heartbeat"),"commands_heartbeat":self.store.get("meta","commands_heartbeat"),
            "active_incidents":{k:v.get("message") for k,v in self.store.list("incident") if v.get("active")},
            "backup":self.store.get("meta","backup")}

    def active(self):
        return {k:v for k,v in self.store.list("watch") if v.get("active")}

    def save_snapshot(self, key, snapshot):
        self.store.put("snapshot",key,pack(snapshot))
        self.store.put_latest({"key":key,"captured_at":snapshot["captured_at"],"status":snapshot["status"],"scheduled_ist":snapshot["scheduled_ist"]})

    def snapshot(self, key=None):
        key = key or (self.store.get("meta","latest") or {}).get("key")
        return unpack(self.store.get("snapshot",key)) if key else None

    def metrics(self, exchange, row, now, cache_map=None, pending_indicators=None, pending_bars=None):
        result, errors = {}, []
        live_rsi = os.getenv("LIVE_CANDLE_RSI", "true").lower() == "true"
        slot_bucket = int(now // 1800) * 1800
        for frame, duration in FRAMES.items():
            key = "|".join((exchange.name, row["market"], row["symbol"], frame))
            cache = cache_map.get(key) if cache_map is not None else self.store.get("indicator", key)
            expected = bar_boundary(now, frame)
            cache_hit = (cache and cache.get("live_slot") == slot_bucket) if live_rsi else (cache and cache.get("bar_close") == expected)
            if cache_hit:
                if cache.get("rsi") is not None and cache.get("previous_rsi") is not None: result[frame] = cache
                else: errors.append(frame + ":UNDEFINED_RSI")
                continue
            if time.monotonic() >= self.deadline:
                errors.append(frame + ":SCAN_BUDGET_EXCEEDED")
                continue
            try:
                with self.call_lock: self.calls += 1
                values = indicators(exchange.candles(row, frame, now), frame, now, live=live_rsi)
                if values.get("rsi") is None or values.get("previous_rsi") is None: raise ValueError("UNDEFINED_RSI")
                candles_tail = values.pop("candles", [])
                if live_rsi: values["live_slot"] = slot_bucket
                if not live_rsi:
                    if pending_indicators is not None: pending_indicators.append((key, values))
                    else: self.store.put("indicator", key, values)
                result[frame] = values
                if os.getenv("STORE_BARS", "false").lower() == "true" and candles_tail:
                    bar_items = [(key + "|" + str(bar["t"]), {"coin": row["coin"], "exchange": exchange.name,
                        "market": row["market"], "symbol": row["symbol"], "frame": frame, **bar}) for bar in candles_tail[-2:]]
                    if pending_bars is not None: pending_bars.extend(bar_items)
                    else: self.store.put_many("bar", bar_items)
                time.sleep(0.05)
            except Exception as error:
                errors.append(frame + ":" + (str(error)[:90] if isinstance(error, ValueError) else type(error).__name__))
        return result, errors

    def scan(self, schedule=None):
        start = time.time()
        info = schedule or slot_info(start)
        key = info["key"]
        if not self.store.lease("scan",120): return "BUSY"
        if self.store.get("run",key):
            self.store.release("scan")
            return "ALREADY_RECORDED"
        lease_stop=threading.Event()
        def renew_lease():
            while not lease_stop.wait(20):
                try: self.store.renew("scan",120)
                except Exception: pass
        lease_thread=threading.Thread(target=renew_lease,daemon=True)
        run = {"scheduled_ist":info["scheduled_ist"],"scheduled":info["scheduled"],"day":info["day"],
            "state":"FETCHING","delivery":"PENDING","started_at":stamp(start)}
        self.store.put("run",key,run)
        self.deadline = time.monotonic()+self.budget
        self.calls = 0
        snapshot = {"scheduled_ist":info["scheduled_ist"],"scan_started_at":stamp(start),"captured_at":stamp(start),"epoch":start,"coins":[],
            "exchange_rows":[],"sources":{},"status":"PARTIAL"}
        try:
            lease_thread.start()
            # Prices first: slow browser refresh must not postpone the 06:00 capture.
            exchanges = self.market_loader()
            if not self.store.renew("scan",120): raise ValueError("SCAN_LEASE_LOST")
            for exchange in exchanges.values(): exchange.deadline=self.deadline
            baseline = self._baseline_cache.get(info["day"])
            if baseline is None:
                raw_base = self.store.get("baseline",info["day"])
                baseline = unpack(raw_base) if raw_base else None
                if baseline: self._baseline_cache = {info["day"]: baseline}
            if baseline is None:
                is_exact_open = info["slot"] == 1 and start-info["scheduled"] <= 300
                prices = {}
                for name,exchange in exchanges.items():
                    for market,catalog in exchange.catalog.items():
                        for row in catalog.values():
                            observed = exchange.observed.get(market,0)
                            if row.get("price") and (not is_exact_open or 0 <= observed-info["scheduled"] <= 360):
                                prices["|".join((name,market,row["symbol"]))] = {"price":row["price"],"observed_at":row["captured_at"]}
                if prices:
                    policy = ("First public ticker response in 06:00-06:05 IST; actual source timestamp retained"
                        if is_exact_open else "Fallback baseline captured at "+stamp(start)+" IST (06:00 window missed); gains measured from this anchor")
                    baseline = {"prices":prices,"captured_at":stamp(start),"scheduled_ist":info["scheduled_ist"],
                        "fallback":not is_exact_open,"policy":policy}
                    self.store.put("baseline",info["day"],pack(baseline))
                    self._baseline_cache = {info["day"]: baseline}
            snapshot["sources"]["06:00 baseline"] = baseline.get("policy") if baseline else "MISSING: no exchange ticker prices available for baseline"
            if self._universe_cache and start - self._universe_cache[0] < 21600 and info["slot"] != 1:
                universe = self._universe_cache[1]
                refresh_state = {}
            else:
                universe = self.store.get("meta","universe")
                refresh_state=self.store.get("meta","cmc_refresh",{})
                if universe and not refresh_state.get("failed"):
                    self._universe_cache = (start, universe)
            if universe is None or start-universe["epoch"] >= 86400 or info["slot"] == 1 or refresh_state.get("failed"):
                try:
                    universe = self.browser.universe()
                    self.store.put("meta","universe",universe)
                    self._universe_cache = (start, universe)
                    self.store.put("meta","cmc_refresh",{"failed":False,"attempted_at":stamp(start)})
                except Exception as error:
                    snapshot["sources"]["CMC refresh"] = type(error).__name__+": "+str(error)[:150]
                    self.store.put("meta","cmc_refresh",{"failed":True,"attempted_at":stamp(start),"error":type(error).__name__})
            valid_universe = universe is not None and start-universe["epoch"] < 30*3600
            snapshot["sources"]["CMC universe"] = (str(len(universe["coins"]))+" rows; source "+universe["captured_at"]) if universe else "UNAVAILABLE"
            snapshot["sources"]["CMC admission"] = "AVAILABLE" if valid_universe else "PAUSED: no verified complete universe under 30h old"
            if valid_universe: snapshot["sources"]["CMC verification"] = universe.get("verification",{})
            snapshot["sources"]["Admission decision"] = ("PAUSED_CMC_UNAVAILABLE" if not valid_universe else
                "PAUSED_BASELINE_MISSING" if not baseline else "EVALUATING_VERIFIED_UNIVERSE")
            # Tickers are captured before 06:00 baseline work, then compacted
            # before Chromium starts. Retained coins outside today's500 stay.
            needed={c["symbol"] for c in universe["coins"]} if valid_universe else set()
            needed.update(self.active()); needed.add("BTC")
            research_tracks={k:v for k,v in self.store.iter_records("research_track",after=start-8*86400)}
            needed.update(v["coin"] for v in research_tracks.values())
            baseline_keys=set()
            for name,exchange in exchanges.items():
                exchange.catalog_counts={market:len(rows) for market,rows in exchange.catalog.items()}
                for market,rows in exchange.catalog.items():
                    exchange.catalog[market]={symbol:row for symbol,row in rows.items() if symbol in needed}
                    baseline_keys.update("|".join((name,market,row["symbol"])) for row in exchange.catalog[market].values())
            if baseline:
                baseline={**baseline,"prices":{k:v for k,v in baseline["prices"].items() if k in baseline_keys}}
            btc_price = btc_gain = None
            for ex_name in ("OKX", "Gate", "Bitget", "Binance", "KuCoin", "Bybit"):
                ex_obj = exchanges.get(ex_name)
                if not ex_obj: continue
                b_row = ex_obj.catalog["futures"].get("BTC") or ex_obj.catalog["spot"].get("BTC")
                if b_row and b_row.get("price"):
                    btc_price = b_row["price"]
                    bk = "|".join((ex_name, b_row["market"], b_row["symbol"]))
                    b_base = (baseline or {}).get("prices", {}).get(bk)
                    if b_base and b_base.get("price"):
                        btc_gain = btc_price / b_base["price"] - 1
                    break
            if btc_price is not None:
                snapshot["sources"]["BTC regime"] = {"price": btc_price, "day_gain": btc_gain}
            fng = fear_and_greed()
            if fng:
                snapshot["sources"]["Fear & Greed"] = fng
            release_memory()
            try:
                if os.getenv("COINGLASS_ENABLED","false").lower()!="true":
                    raise ValueError("DISABLED_OPTIONAL_DISPLAY_SOURCE")
                cg,xhr = self.browser.coinglass()
                snapshot["sources"]["Coinglass"] = str(len(cg))+" displayed RSI rows; live, separate from rule RSI"
                self.store.put("meta","coinglass_xhr",pack(xhr))
                snapshot["sources"]["Coinglass XHR"] = {k:v for k,v in xhr.items() if k != "payload"}
            except Exception as error:
                cg = {}
                snapshot["sources"]["Coinglass"] = "DISABLED: optional display source (COINGLASS_ENABLED=false)" if str(error)=="DISABLED_OPTIONAL_DISPLAY_SOURCE" else "UNAVAILABLE: "+type(error).__name__+" "+str(error)[:120]
                self.browser.close()
            snapshot["sources"]["Browser resources"] = getattr(self.browser,"diagnostics",{})
            eligible = {c["symbol"]:c for c in universe["coins"] if c["symbol"] not in universe.get("ambiguous_symbols",[])} if valid_universe else {}
            if not self.store.renew("scan",120): raise ValueError("SCAN_LEASE_LOST")
            watch = self.active()
            selected, ranks = {}, {}
            all_symbols = set(eligible) | set(watch) | {v["coin"] for v in research_tracks.values()}
            for name,exchange in exchanges.items():
                snapshot["sources"][name] = {"errors":exchange.errors,**exchange.catalog_counts,
                    "retained_target_instruments":sum(len(rows) for rows in exchange.catalog.values())}
                gainers = []
                for symbol in sorted(all_symbols):
                    row = dict(exchange.select(symbol))
                    row.update(coin=symbol,exchange=name)
                    base_key = "|".join((name,row.get("market",""),row.get("symbol","")))
                    base = (baseline or {}).get("prices",{}).get(base_key)
                    row["day_gain"] = row["price"]/base["price"]-1 if base and row.get("price") else None
                    row["baseline_at"] = base.get("observed_at") if base else None
                    if row["status"] == "OK" and not base: row["status"] = "BASELINE_MISSING"
                    selected[(symbol,name)] = row
                    if symbol in eligible and row.get("day_gain",0) is not None and row.get("day_gain",0)>0:
                        gainers.append((symbol,row["day_gain"]))
                gainers.sort(key=lambda x:(-x[1],x[0]))
                for rank,(symbol,_) in enumerate(gainers,1):
                    selected[(symbol,name)]["rank"] = rank
                    if rank <= self.top_n: ranks.setdefault(symbol,[]).append(name)
            computed = {}
            # At most three independent venues fetch candles concurrently; each
            # venue stays sequential. Commands run in a different process.
            tasks={name:[] for name in exchanges}
            seen=set()
            retained=sorted(watch)
            offset=int(info["scheduled"]//1800)%max(1,len(retained))
            retained=retained[offset:]+retained[:offset]
            for symbol in retained:
                record=watch[symbol]; name=record["exchange"]
                if record.get("market") == "spot" and name in exchanges:
                    fut_row = exchanges[name].catalog["futures"].get(symbol)
                    if fut_row and fut_row.get("price"):
                        record["market"], record["instrument"] = "futures", fut_row["symbol"]
                        self.store.put_watch(symbol, record)
                row=exchanges[name].select(symbol,(record["market"],record["instrument"]))
                if row.get("price"):
                    target=(symbol,name,row["market"],row["symbol"])
                    tasks[name].append((target,dict(row,coin=symbol))); seen.add(target)
            for symbol in retained+sorted(set(ranks)-set(watch)):
                for name in EXCHANGES:
                    row=selected[(symbol,name)]
                    if row.get("price") and (symbol in watch or name in ranks.get(symbol,[])):
                        target=(symbol,name,row["market"],row["symbol"])
                        if target not in seen: tasks[name].append((target,row)); seen.add(target)
            live_rsi = os.getenv("LIVE_CANDLE_RSI", "true").lower() == "true"
            all_ind_keys = ["|".join((name, row["market"], row["symbol"], tf))
                for name, items in tasks.items() for _, row in items for tf in FRAMES]
            ind_cache = {} if live_rsi else self.store.get_many("indicator", all_ind_keys)
            pending_indicators, pending_bars = [], []
            def fetch_venue(name):
                local_ind, local_bars = [], []
                out = [(target, self.metrics(exchanges[name], row, start, ind_cache, local_ind, local_bars)) for target, row in tasks[name]]
                return out, local_ind, local_bars
            with ThreadPoolExecutor(max_workers=5, thread_name_prefix="candles") as pool:
                venue_order = [n for n in tasks if tasks[n]]
                if venue_order:
                    offset = int(info["scheduled"] // 1800) % len(venue_order)
                    for batch, l_ind, l_bars in pool.map(fetch_venue, venue_order[offset:] + venue_order[:offset]):
                        computed.update(batch)
                        pending_indicators.extend(l_ind)
                        pending_bars.extend(l_bars)
            if pending_indicators: self.store.put_many("indicator", pending_indicators)
            if pending_bars: self.store.put_many("bar", pending_bars)
            entry_attempts=retained_attempts=0
            # Existing coins are measured before new admissions, even outside today's top500.
            for symbol in sorted(set(watch)|set(ranks),key=lambda s:(s not in watch,s)):
                record = watch.get(symbol)
                if record:
                    names = [record["exchange"]]
                else:
                    names = ranks.get(symbol,[])
                    if (self.store.get("watch",symbol) or {}).get("suppressed"): continue
                for name in names:
                    row = selected[(symbol,name)]
                    if record:
                        pinned = exchanges[name].select(symbol,(record["market"],record["instrument"]))
                        row = dict(pinned,coin=symbol,exchange=name,day_gain=None)
                    if row.get("price") is None: continue
                    if record: retained_attempts+=1
                    else: entry_attempts+=1
                    metric,errors = computed.get((symbol,name,row["market"],row["symbol"]),({},["NOT_REQUESTED"]))
                    computed[(symbol,name,row["market"],row["symbol"])] = (metric,errors)
                    if not record and entry_pass(metric):
                        record = {"symbol":symbol,"name":eligible[symbol]["name"],"cmc_id":eligible[symbol]["id"],"active":True,
                            "suppressed":False,"exchange":name,"market":row["market"],"instrument":row["symbol"],
                            "entered_at":stamp(start),"entry_price":row["price"],"peak":row["price"],"previous_rsi":{}}
                        if (self.store.get("watch",symbol) or {}).get("suppressed"): continue
                        if not self.store.put_watch(symbol,record): continue
                        watch[symbol] = record
                        break
            if "Binance" in exchanges and hasattr(exchanges["Binance"], "fill_binance_oi"):
                exchanges["Binance"].fill_binance_oi(set(watch) | set(ranks))
            latest_watch_db = self.store.get_many("watch", list(watch))
            watch_updates = []
            for symbol, record in sorted(watch.items()):
                if (latest_watch_db.get(symbol) or {}).get("suppressed"): continue
                name = record["exchange"]
                use_market, use_inst = record["market"], record["instrument"]
                row = dict(exchanges[name].select(symbol, (use_market, use_inst)))
                metric, errors = computed.get((symbol, name, use_market, use_inst), ({}, ["RULE_SOURCE_UNAVAILABLE"]))
                cons_price = _consensus_price(symbol, exchanges, row.get("price"))
                price_outlier = (
                    row.get("price") is not None and cons_price is not None and cons_price > 0
                    and abs(float(row["price"]) - float(cons_price)) / float(cons_price) > 0.25
                )
                # Auto venue-fallback when pinned exchange is down/geo-blocked OR has a >25% outlier price (0 extra API calls).
                if row.get("price") is None or price_outlier or not all(tf in metric for tf in RULE_FRAMES):
                    for fb_name in ("Binance", "Bybit", "OKX", "Gate", "Bitget", "KuCoin"):
                        if fb_name == name or fb_name not in exchanges:
                            continue
                        fb_row = selected.get((symbol, fb_name)) or dict(exchanges[fb_name].select(symbol))
                        fb_p = fb_row.get("price")
                        if not fb_p:
                            continue
                        if cons_price and cons_price > 0 and abs(float(fb_p) - float(cons_price)) / float(cons_price) > 0.25:
                            continue
                        fb_m, fb_e = computed.get((symbol, fb_name, fb_row["market"], fb_row["symbol"]), ({}, ["RULE_SOURCE_UNAVAILABLE"]))
                        if all(tf in fb_m for tf in RULE_FRAMES):
                            name, use_market, use_inst = fb_name, fb_row["market"], fb_row["symbol"]
                            row, metric, errors = dict(fb_row), fb_m, fb_e
                            break
                baseline_row = selected.get((symbol, name), {})
                base_key = "|".join((name, use_market, use_inst))
                base = (baseline or {}).get("prices", {}).get(base_key)
                row["day_gain"] = row["price"] / base["price"] - 1 if base and row.get("price") else row.get("day_gain")
                if row.get("symbol") == baseline_row.get("symbol") and row.get("market") == baseline_row.get("market"):
                    row["rank"] = baseline_row.get("rank")
                price = row.get("price")
                if price: record["peak"] = max(record["peak"], price)
                current = {tf: metric.get(tf, {}).get("rsi") for tf in FRAMES}
                breaks = crosses(record.get("previous_rsi", {}), current)
                if breaks: record["below70_since"] = stamp(start)
                for tf, value in current.items():
                    if value is not None: record.setdefault("previous_rsi", {})[tf] = value
                below = [tf for tf, value in current.items() if value is not None and value < 70]
                stale_below = [tf for tf, value in current.items() if value is None and record.get("previous_rsi", {}).get(tf, 100) < 70]
                priority = ("BELOW 70: " + ",".join(below)) if below else "TRACKING"
                if stale_below:
                    priority = (priority if below else "BELOW 70") + " (last valid: " + ",".join(stale_below) + ")"
                if breaks: priority = "NEW " + priority
                ref_p = cons_price or price
                fut_p = row.get("price") if row.get("market") == "futures" else next((exchanges[e].catalog["futures"].get(symbol, {}).get("price") for e in EXCHANGES if exchanges[e].catalog["futures"].get(symbol, {}).get("price")), None)
                spot_candidates = [exchanges[name].catalog["spot"].get(symbol, {}).get("price")] + [
                    exchanges[e].catalog["spot"].get(symbol, {}).get("price") for e in EXCHANGES if e != name
                ]
                prem_pct = _guarded_prem_pct(fut_p, spot_candidates)
                stats = consolidate_market_stats(symbol, ref_p, exchanges)
                cum_vol, spot_vol, fut_vol = stats["total_vol"], stats["spot_vol"], stats["fut_vol"]
                oi_usd = stats["oi_usd"] if stats["oi_usd"] is not None else row.get("oi_usd")
                spot_vol_chg, fut_vol_chg, oi_chg = update_rolling_rates(record, start, spot_vol, fut_vol, oi_usd)
                if oi_chg is None:
                    prev_oi = record.get("last_oi") if record.get("oi_mode") == "cum6_full" else None
                    oi_chg = (oi_usd / prev_oi - 1) if (oi_usd and prev_oi and prev_oi > 0) else None
                if oi_usd:
                    record["last_oi"] = oi_usd
                    record["oi_mode"] = "cum6_full"
                u_row = eligible.get(symbol)
                if u_row and any(u_row.get(k) is not None for k in ("mcap", "fdv", "circ_supply", "max_supply")):
                    record["cmc_meta"] = {k: u_row.get(k) for k in ("mcap", "fdv", "circ_supply", "max_supply")}
                cm = record.get("cmc_meta") or {}
                circ_s, max_s = cm.get("circ_supply"), cm.get("max_supply")
                mcap = (circ_s * ref_p) if (circ_s and circ_s > 0 and ref_p and ref_p > 0) else cm.get("mcap")
                fdv = (max_s * ref_p) if (max_s and max_s > 0 and ref_p and ref_p > 0) else cm.get("fdv")
                oi_mcap = (oi_usd / mcap) if (oi_usd and mcap and mcap > 0) else None
                coin = {**{k: v for k, v in record.items() if k != "hist_24h"},
                    "exchange": name, "market": use_market, "instrument": use_inst, "price": price, "day_gain": row.get("day_gain"),
                    "turnover": cum_vol if cum_vol is not None else row.get("turnover"),
                    "spot_vol": spot_vol, "spot_vol_chg": spot_vol_chg, "fut_vol": fut_vol, "fut_vol_chg": fut_vol_chg,
                    "mcap": mcap, "fdv": fdv, "oi_mcap": oi_mcap,
                    "circ_supply": cm.get("circ_supply"), "max_supply": cm.get("max_supply"),
                    "funding_rate": row.get("funding_rate"), "funding_interval_h": row.get("funding_interval_h"), "oi_usd": oi_usd, "oi_chg": oi_chg, "prem_pct": prem_pct,
                    "metrics": metric, "coinglass": cg.get(symbol, {}),
                    "since_entry": price / record["entry_price"] - 1 if price else None, "from_peak": price / record["peak"] - 1 if price else None,
                    "updated_at": row.get("captured_at"), "priority": priority, "gainer_exchanges": ranks.get(symbol, []),
                    "status": "OK" if all(tf in metric for tf in RULE_FRAMES) and not [e for e in errors if not e.startswith("1w:")] and price else "PARTIAL: " + ";".join([e for e in errors if not e.startswith("1w:")] or [row.get("status", "MISSING")])}
                watch_updates.append((symbol, record))
                snapshot["coins"].append(coin)
            self.store.put_many("watch", watch_updates)
            for symbol in sorted(set(watch) | set(ranks)):
                for exchange_name in EXCHANGES:
                    detail = dict(selected[(symbol, exchange_name)])
                    cons_d = _consensus_price(symbol, exchanges, detail.get("price"))
                    st_d = consolidate_market_stats(symbol, cons_d, exchanges)
                    if st_d["total_vol"] is not None: detail["turnover"] = st_d["total_vol"]
                    if st_d["oi_usd"] is not None: detail["oi_usd"] = st_d["oi_usd"]
                    detail["coinglass"] = cg.get(symbol, {})
                    if detail.get("market") == "futures" and detail.get("price"):
                        sp_cands = [exchanges[exchange_name].catalog["spot"].get(symbol, {}).get("price")] + [
                            exchanges[e].catalog["spot"].get(symbol, {}).get("price") for e in EXCHANGES if e != exchange_name
                        ]
                        gp = _guarded_prem_pct(detail["price"], sp_cands)
                        if gp is not None: detail["prem_pct"] = gp
                    if detail.get("price") and (symbol in watch or exchange_name in ranks.get(symbol, [])):
                        values, detail_errors = computed.get((symbol, exchange_name, detail["market"], detail["symbol"]), (None, None))
                        if values is None: values, detail_errors = {}, ["NOT_REQUESTED"]
                        detail["metrics"] = values
                        if detail_errors: detail["error"] = ";".join(detail_errors)
                        core_errors = [e for e in (detail_errors or []) if not e.startswith("1w:")]
                        detail["indicator_status"] = "VALID" if all(tf in values for tf in RULE_FRAMES) and not core_errors else "INCOMPLETE"
                    else:
                        detail["indicator_status"] = ("NOT_REQUESTED_RANK_GT_15" if detail.get("rank", 0) > self.top_n else
                            "NOT_REQUESTED_BASELINE_MISSING" if detail.get("day_gain") is None else "NOT_REQUESTED_NOT_POSITIVE_GAINER") if detail.get("price") else detail.get("status", "MISSING")
                    snapshot["exchange_rows"].append(detail)
            obs_batch = []
            for coin in snapshot["coins"]:
                coin["coverage"] = coverage([r for r in snapshot["exchange_rows"] if r["coin"] == coin["symbol"]])
                obs_batch.append((key + "|" + coin["symbol"], pack({**coin, "epoch": start, "slot": key, "scheduled": info["scheduled"], "day": info["day"]})))
            self.store.put_many("observation", obs_batch)
            cand_batch, track_batch = [], []
            for detail in snapshot["exchange_rows"]:
                if detail.get("rank", 999999) <= self.top_n and detail.get("price"):
                    cand_batch.append((key + "|" + detail["coin"] + "|" + detail["exchange"],
                        pack({**{k: detail.get(k) for k in ("coin", "exchange", "market", "symbol", "price", "rank", "captured_at", "error")},
                            "metrics": {tf: {k: m.get(k) for k in ("rsi", "previous_rsi")} for tf, m in detail.get("metrics", {}).items()},
                            "epoch": start, "evaluated_at": stamp(), "scheduled": info["scheduled"], "day": info["day"]})))
                    identity = "|".join((detail["coin"], detail["exchange"], detail["market"], detail["symbol"]))
                    track = {k: detail[k] for k in ("coin", "exchange", "market", "symbol")}
                    track_batch.append((identity, track))
                    research_tracks[identity] = track
            self.store.put_many("candidate", cand_batch)
            self.store.put_many("research_track", track_batch)
            from datetime import datetime
            rday_keys = [identity + "|" + info["day"] for identity in research_tracks]
            existing_rday = self.store.get_many("research_day", rday_keys)
            rday_batch = []
            for identity, track in research_tracks.items():
                row = exchanges[track["exchange"]].select(track["coin"], (track["market"], track["symbol"]))
                if row.get("price"):
                    source_epoch = datetime.fromisoformat(row["captured_at"]).timestamp()
                    daily_key = identity + "|" + info["day"]
                    previous = unpack(existing_rday.get(daily_key)) or {**track, "samples": {}}
                    previous["samples"][key] = [source_epoch, row["price"]]
                    rday_batch.append((daily_key, pack(previous)))
            self.store.put_many("research_day", rday_batch)
            snapshot["gainers"] = [r for r in snapshot["exchange_rows"] if r.get("rank",999999)<=self.top_n]
            snapshot["sources"]["Candidate evaluation"] = {"verified_universe_coins":len(eligible),"positive_top_gainer_coins":len(ranks),
                "entry_rule_attempts":entry_attempts,"retained_rule_attempts":retained_attempts,
                "active_watchlist_coins":len(watch),"candle_requests":self.calls}
            snapshot["coins"].sort(key=lambda x:("BELOW 70" not in x["priority"],x["symbol"]))
            ignore_geo = os.getenv("IGNORE_GEO_BLOCKED", "true").lower() == "true"
            def real_exchange_error(ex):
                for mkt, err in ex.errors.items():
                    if ignore_geo and str(err) in ("HTTP_451", "HTTP_403"):
                        continue
                    return True
                return False
            def real_row_error(r):
                err = r.get("error")
                if not err: return False
                if ignore_geo and str(err) in ("HTTP_451", "HTTP_403", "FUTURES_HTTP_451", "FUTURES_HTTP_403"): return False
                if all(part.startswith("1w:") for part in str(err).split(";")): return False
                return True
            failures = (not valid_universe or not baseline or any(real_exchange_error(e) for e in exchanges.values())
                or any(c["status"] != "OK" for c in snapshot["coins"]) or any(real_row_error(r) for r in snapshot["exchange_rows"]))
            snapshot["status"] = "PARTIAL" if failures else "COMPLETE"
            snapshot["sources"]["Rule calculation"] = "RSI Wilder14 / MFI14 on completed UTC exchange candles (1H/4H/1D + 1W weekly, request limit 200; min warm-up 50/50/30/16). No Coinglass values used for admission."
            snapshot["sources"]["Scan timing"] = {"lag_seconds":round(start-info["scheduled"]),"duration_seconds":round(time.time()-start),"candle_requests":self.calls}
            snapshot["sources"]["Weekly gainers definition"] = "Rolling 7-day extreme-to-weakening tracker (tracks 1W RSI, peak 1D RSI, extreme >=70 hits, and <70 weakening transitions without dropping coins on minor host gaps)"
            # Optional free on-chain enrichment (DeFiLlama + DexScreener + Mempool.space), 2h cache, fail-soft.
            if os.getenv("ONCHAIN_ENABLED", "true").lower() == "true":
                try:
                    oc_ttl = int(os.getenv("ONCHAIN_CACHE_SECONDS", "10800"))
                    oc_data = self._onchain_cache or self.store.get("meta", "onchain_cache")
                    watch_prices = {c["symbol"]: _consensus_price(c["symbol"], exchanges, c.get("price")) for c in snapshot["coins"] if c.get("symbol")}
                    watch_mcaps = {c["symbol"]: c.get("mcap") for c in snapshot["coins"] if c.get("symbol") and c.get("mcap")}
                    cached_coins = (oc_data or {}).get("coins") or {}
                    missing_n = sum(1 for s in watch_prices if s not in cached_coins)
                    needs_holders = bool(cached_coins) and not any("top10_pct" in v for v in cached_coins.values())
                    stale = (not oc_data) or (start - float(oc_data.get("epoch") or 0) >= oc_ttl) or (missing_n > 5) or needs_holders
                    if stale and time.monotonic() < self.deadline - 15:
                        fresh_oc = fetch_onchain_bundle(list(watch_prices), watch_prices, mcap_map=watch_mcaps, _deadline=self.deadline - 10)
                        if fresh_oc and (fresh_oc.get("macro") or fresh_oc.get("coins")):
                            oc_data = fresh_oc
                            self._onchain_cache = oc_data
                            self.store.put("meta", "onchain_cache", oc_data)
                    if oc_data:
                        snapshot["onchain"] = oc_data
                        oc_map = oc_data.get("coins") or {}
                        for c in snapshot["coins"]:
                            t10 = (oc_map.get(c.get("symbol", "")) or {}).get("top10_pct")
                            if t10 is not None:
                                c["top10_pct"] = t10
                except Exception:
                    pass
            try:
                snapshot["squeezes"] = update_squeeze_tracker(self.store, snapshot, start)
            except Exception:
                pass
            try:
                snapshot["paper"] = update_paper_trader(self.store, snapshot, start)
            except Exception:
                pass
            snapshot["scan_finished_at"]=snapshot["captured_at"]=stamp()
            snapshot["sources"]["Capture timing"]="Ticker source times are per row; scan start and finish are separate. This is not a simultaneous market snapshot."
            self.save_snapshot(key,snapshot)
            run.update(state=snapshot["status"],finished_at=stamp())
            self.store.put("run",key,run)
            if not self.store.renew("scan",120): raise ValueError("SCAN_LEASE_LOST")
            self.deliver(key,snapshot,run)
            self.send_sniper_alerts(snapshot)
            return snapshot["status"]
        except Exception as error:
            # Preserve diagnosis without connection URLs or Telegram tokens.
            run.update(state="FAILED",delivery="NOT_SENT",error=type(error).__name__,finished_at=stamp())
            self.store.put("run",key,run)
            snapshot["sources"]["Run failure"] = type(error).__name__
            snapshot["status"] = "FAILED"
            self.save_snapshot(key,snapshot)
            return "FAILED"
        finally:
            lease_stop.set(); lease_thread.join(timeout=2)
            self.browser.close()
            self.store.release("scan")
            release_memory()

    def schedule_rows(self, epoch,as_of=None):
        start = int(day_start(epoch))
        as_of=epoch if as_of is None else as_of
        rows = []
        for i in range(48):
            key = str(start+i*1800)
            run = self.store.get("run",key,{})
            due=start+i*1800
            state = run.get("state","NOT_DUE" if due>as_of else "MISSED" if due<as_of-1800 else "DUE")
            rows.append([i+1,stamp(due),state,run.get("delivery", "NOT_DUE" if due>as_of else "NOT_SENT")])
        return rows

    def deliver(self, key, snapshot, run):
        file = self.output/("RSI_"+key+".xlsx")
        try:
            make_report(file,snapshot,schedule=self.schedule_rows(snapshot["epoch"],as_of=time.time()))
            run["delivery"] = "RENDERED"
            self.store.put("run",key,run)
            if self.telegram:
                # Never blindly resend a request whose Telegram acceptance is unknown.
                run["delivery"] = "SENDING"
                self.store.put("run",key,run)
                sent = self.telegram.document(file,"RSI watchlist | "+snapshot["scheduled_ist"]+" | "+snapshot["status"])
                run.update(delivery="DELIVERED",telegram_file_id=sent["document"]["file_id"])
                self.store.put("run",key,run)
        except Exception as error:
            run["delivery"] = "UNCERTAIN" if run.get("delivery")=="SENDING" else "FAILED"
            run["delivery_error"] = type(error).__name__
            self.store.put("run",key,run)
        finally:
            if file.exists(): file.unlink()

    def send_sniper_alerts(self, snapshot):
        if os.getenv("SNIPER_ALERTS_ENABLED", "true").lower() != "true":
            return
        min_score = int(os.getenv("SNIPER_MIN_SCORE", "80"))
        cooldown_s = int(float(os.getenv("SNIPER_COOLDOWN_HOURS", "6")) * 3600)
        now = time.time()
        btc_regime = (snapshot.get("sources") or {}).get("BTC regime")
        scored = []
        for coin in snapshot.get("coins") or []:
            sc, reasons = sniper_score(coin, btc_regime)
            if sc >= min_score:
                scored.append((sc, reasons, coin))
        scored.sort(key=lambda x: (-x[0], x[2].get("symbol", "")))
        for sc, reasons, coin in scored[:3]:
            sym = coin.get("symbol")
            if not sym:
                continue
            rec = self.store.get("watch", sym) or {}
            if now - float(rec.get("last_sniper_at") or 0) < cooldown_s:
                continue
            try:
                self.telegram.text(format_sniper_alert(coin, sc, reasons))
                rec["last_sniper_at"] = now
                self.store.put("watch", sym, rec)
                if coin.get("price"):
                    log_key = f"{int(now)}|{sym}"
                    self.store.put("sniper_log", log_key, {
                        "symbol": sym, "score": sc, "exchange": coin.get("exchange"),
                        "market": coin.get("market"), "entry_price": float(coin["price"]),
                        "peak_ref": coin.get("peak"), "alerted_at": now, "alerted_ist": stamp(now),
                        "reasons": reasons[:4], "checked_24h": False,
                        "min_price": float(coin["price"]), "max_price": float(coin["price"]),
                    })
            except Exception:
                pass
        self.update_sniper_results(snapshot)

    def update_sniper_results(self, snapshot):
        now = time.time()
        price_map = {}
        for c in snapshot.get("coins") or []:
            if c.get("symbol") and c.get("price"):
                price_map[c["symbol"]] = float(c["price"])
        for er in snapshot.get("exchange_rows") or []:
            if er.get("coin") and er.get("price") and er["coin"] not in price_map:
                price_map[er["coin"]] = float(er["price"])
        recent = list(self.store.iter_records("sniper_log", after=now - 14 * 86400))
        if not recent:
            return
        all_recs = [v for _, v in recent if isinstance(v, dict)]
        for k, rec in recent:
            if not isinstance(rec, dict) or rec.get("checked_24h"):
                continue
            sym = rec.get("symbol")
            cur = price_map.get(sym)
            if cur is None:
                continue
            rec["min_price"] = min(float(rec.get("min_price") or cur), cur)
            rec["max_price"] = max(float(rec.get("max_price") or cur), cur)
            age_s = now - float(rec.get("alerted_at") or now)
            if age_s >= 86400:
                graded = grade_sniper_record(rec, cur)
                self.store.put("sniper_log", k, graded)
                all_recs = [graded if r is rec else r for r in all_recs]
                try:
                    self.telegram.text(format_result_card(graded, all_recs))
                except Exception:
                    pass
            else:
                self.store.put("sniper_log", k, rec)

    def observations(self, symbol=None, after=0):
        rows = []
        for key,value in self.store.iter_records("observation",after=after,key_suffix="|"+symbol if symbol else None):
            row = unpack(value)
            if row["epoch"] >= after: rows.append(row)
        return sorted(rows,key=lambda r:r["epoch"])

    def weekly(self, now):
        # Rolling 7-day (336 half-hour slots) extreme-to-weakening weekly tracker.
        window_start = int(now) - 7 * 86400
        summary = {}
        def ensure(symbol):
            return summary.setdefault(symbol, {
                "valid": set(), "extreme": set(), "below": set(), "days": set(),
                "peak_1d": None, "latest_1d": None, "latest_1w": None,
                "latest_epoch": -1, "latest_below": False, "hit_extreme": False, "weakened_after_extreme": False
            })
        for symbol in self.active():
            ensure(symbol)
        # Stream compressed observations in chronological order.
        rows = []
        for key, value in self.store.iter_records("observation", after=window_start):
            symbol = key.split("|", 1)[-1]
            row = unpack(value)
            if not row or row.get("epoch", 0) < window_start: continue
            rows.append((row.get("epoch", 0), symbol, row))
        rows.sort(key=lambda x: x[0])
        for epoch, symbol, row in rows:
            metrics = row.get("metrics", {})
            rule_vals = [metrics.get(tf, {}).get("rsi") for tf in RULE_FRAMES]
            if any(v is None for v in rule_vals): continue
            state = ensure(symbol)
            slot = row.get("scheduled") or int(epoch // 1800) * 1800
            state["valid"].add(slot)
            rsi_1d = metrics.get("1d", {}).get("rsi")
            rsi_1w = metrics.get("1w", {}).get("rsi")
            if rsi_1d is not None:
                state["peak_1d"] = rsi_1d if state["peak_1d"] is None else max(state["peak_1d"], rsi_1d)
            is_extreme = any(v >= 70 for v in rule_vals) or (rsi_1w is not None and rsi_1w >= 70)
            is_below = any(v < 70 for v in rule_vals) or (rsi_1w is not None and rsi_1w < 70)
            if is_extreme:
                state["extreme"].add(slot)
                state["hit_extreme"] = True
            if is_below:
                state["below"].add(slot)
                if state["hit_extreme"]:
                    state["weakened_after_extreme"] = True
            if row.get("gainer_exchanges"):
                state["days"].add(row.get("day"))
            if epoch >= state["latest_epoch"]:
                state["latest_epoch"] = epoch
                state["latest_1d"] = rsi_1d
                state["latest_1w"] = rsi_1w
                state["latest_below"] = is_below
        stage_order = {"EXTREME_WEAKENING": 0, "EXTREME_HOLDING": 1, "WEAK_NO_EXTREME": 2, "LOW_COVERAGE": 3}
        result = []
        for symbol, state in summary.items():
            valid = len(state["valid"])
            extreme = len(state["extreme"])
            below = len(state["below"])
            days = len(state["days"])
            if valid == 0:
                stage = "LOW_COVERAGE"
            elif state["hit_extreme"] and (state["latest_below"] or state["weakened_after_extreme"]):
                stage = "EXTREME_WEAKENING"
            elif state["hit_extreme"]:
                stage = "EXTREME_HOLDING"
            elif valid < 6:
                stage = "LOW_COVERAGE"
            else:
                stage = "WEAK_NO_EXTREME"
            result.append([symbol, stage, state["latest_1w"], state["peak_1d"], state["latest_1d"],
                extreme, below, valid, valid / 336.0, days])
        result.sort(key=lambda r: (stage_order.get(r[1], 9), -(r[3] or 0), r[0]))
        return result

    def delete(self, symbols=None):
        symbols = symbols or list(self.active())
        count = 0
        for symbol in symbols:
            record = self.store.get("watch",symbol) or {"symbol":symbol}
            if record.get("active"): count += 1
            record.update(active=False,suppressed=True,removed_at=stamp())
            self.store.put("watch",symbol,record)
        return count

    def command(self,text):
        command,arg = parse_command(text)
        if command in ("help","start"):
            return self.telegram.text("/daily Excel\n/weeklycoin seven-day coverage\n/expand BTC consolidated history\n/coin BTC price and RSI chart\n/top current gainers\n/below70 priority list\n/research prospective returns\n/health delivery summary\n/status system status\n/del BTC,ETH or /delall remove coins\n/allow BTC,ETH permits admission again\n30-minute reports; IST and USDT. System-health alerts only.",buttons=True)
        if command=="health":
            from health import daily_health
            return self.telegram.text(json.dumps(daily_health(self.store),indent=2))
        if command == "sniper":
            latest = self.snapshot() or {}
            btc_regime = (latest.get("sources") or {}).get("BTC regime")
            ranked = []
            for c in latest.get("coins") or []:
                sc, reasons = sniper_score(c, btc_regime)
                if sc >= 50:
                    ranked.append((sc, reasons, c))
            ranked.sort(key=lambda x: (-x[0], x[2].get("symbol", "")))
            if not ranked:
                return self.telegram.text("SNIPER WATCH\nAbhi koi high-conviction setup (50+/100) nahi hai.")
            blocks = [format_sniper_alert(c, sc, r) for sc, r, c in ranked[:5]]
            return self.telegram.text("\n\n".join(blocks), buttons=True)
        if command == "results":
            now = time.time()
            recent = [v for _, v in self.store.iter_records("sniper_log", after=now - 14 * 86400) if isinstance(v, dict)]
            recent.sort(key=lambda r: -float(r.get("alerted_at") or 0))
            if not recent:
                return self.telegram.text("24H REPORT CARD\nAbhi tak koi Sniper Alert record nahi hua hai.")
            graded = [r for r in recent if r.get("checked_24h")]
            open_cnt = len(recent) - len(graded)
            lines = [f"14-DAY BOT REPORT CARD", f"Scoreboard: {format_scoreboard(recent)} | Open (<24h): {open_cnt}"]
            if graded:
                avg_drop = sum(r.get("max_drop", 0) for r in graded) / len(graded)
                avg_up = sum(r.get("max_up", 0) for r in graded) / len(graded)
                lines.append(f"Avg Best Drop: {avg_drop:+.1%} | Avg Squeeze: {avg_up:+.1%}")
            lines.append("")
            for r in recent[:10]:
                if r.get("checked_24h"):
                    lines.append(f"{r['symbol']} ({r['score']}) -> {r['verdict']} | 24h {r['chg_24h']:+.1%} (Drop {r['max_drop']:+.1%} / Up {r['max_up']:+.1%})")
                else:
                    hrs = int((now - float(r.get("alerted_at") or now)) // 3600)
                    ep = float(r["entry_price"])
                    cur_drop = (float(r.get("min_price") or ep) / ep - 1)
                    lines.append(f"{r['symbol']} ({r['score']}) -> OPEN ({hrs}h) | Best Drop so far {cur_drop:+.1%}")
            return self.telegram.text("\n".join(lines), buttons=True)
        if command in ("top","below70"):
            latest=self.snapshot() or {}
            if command=="top":
                rows=sorted(latest.get("gainers",[]),key=lambda r:(r["exchange"],r["rank"]))
                lines=[f"{r['exchange']} #{r['rank']} {r['coin']} {r['day_gain']:+.2%}" for r in rows]
            else:
                lines=[f"{c['symbol']} {c['priority']} | {c.get('price')} USDT" for c in latest.get("coins",[]) if "BELOW 70" in c.get("priority","")]
            text=("TOP GAINERS" if command=="top" else "BELOW 70")+"\nSnapshot: "+latest.get("scheduled_ist","none")+"\n"+("\n".join(lines) or "No matching stored observations")
            for i in range(0,len(text),3800): self.telegram.text(text[i:i+3800],buttons=i==0)
            return
        if command=="coin":
            symbol=arg.upper()
            if not valid_symbol(symbol): return self.telegram.text("Use /coin BTC")
            rows=self.observations(symbol,after=time.time()-7*86400)
            if not rows: return self.telegram.text("No stored observations for "+symbol)
            from charts import coin_chart
            chart_rows=[]
            for row in rows:
                if chart_rows and (row["epoch"]-chart_rows[-1]["epoch"]>2100 or any(row.get(k)!=chart_rows[-1].get(k) for k in ("exchange","market","instrument"))):
                    chart_rows.append({"epoch":row["epoch"]-1})
                chart_rows.append(row)
            file=self.output/("chart_"+symbol+".png")
            try:
                coin_chart(chart_rows,symbol,file)
                return self.telegram.photo(file,symbol+" | last seven observed days | IST | USDT | gaps stay blank")
            finally: file.unlink(missing_ok=True)
        if command=="research":
            from research import build
            latest=self.snapshot() or {"coins":[],"sources":{}}
            file=self.output/("Research_"+str(time.time_ns())+".xlsx")
            try:
                make_report(file,latest,research=build(self.store))
                return self.telegram.document(file,"Prospective research; missing and immature outcomes remain explicit")
            finally: file.unlink(missing_ok=True)
        if command == "status":
            state=self.status(); latest=state.get("latest") or {}
            lines=["WATCHLIST SYSTEM (IST)","Retained coins: "+str(state["watchlist_count"]),
                "Latest slot: "+latest.get("scheduled_ist","none"),"Data: "+latest.get("status","not scanned")]
            for role in ("scanner","commands"):
                hb=state.get(role+"_heartbeat") or {}
                lines.append(role.capitalize()+" heartbeat: "+(str(max(0,int(time.time()-hb["epoch"])))+"s ago" if hb.get("epoch") else "not recorded"))
            lines.append("Coinglass: "+("optional enabled" if os.getenv("COINGLASS_ENABLED","false").lower()=="true" else "optional disabled"))
            lines.append("External backup: "+(stamp(state["backup"]["epoch"]) if state.get("backup") else "not recorded"))
            lines.append("System issues:")
            lines.extend(state["active_incidents"].values() or ["No active incidents recorded"])
            text="\n".join(lines)
            for i in range(0,len(text),3800): self.telegram.text(text[i:i+3800],buttons=i==0)
            return
        if command in ("del","delall","allow"):
            symbols = [s.upper() for s in re.split(r"[,\s]+",arg) if valid_symbol(s)]
            if command != "delall" and not symbols: return self.telegram.text("Use /"+command+" BTC,ETH")
            if command == "allow":
                for symbol in symbols:
                    record = self.store.get("watch",symbol) or {"symbol":symbol,"active":False}
                    record["suppressed"] = False
                    self.store.put("watch",symbol,record)
                return self.telegram.text("Admission suppression removed: "+",".join(symbols)+". Normal entry rules still apply.")
            count = self.delete(None if command == "delall" else symbols)
            return self.telegram.text(str(count)+" active coins removed; history retained. Removed coins stay suppressed until /allow.")
        latest = self.snapshot()
        if not latest: return self.telegram.text("No stored snapshot yet. First scan is queued; check /status after a few minutes.")
        if command == "daily":
            key = self.store.get("meta","latest")["key"]
            run = self.store.get("run",key,{})
            if run.get("telegram_file_id"):
                return self.telegram.call("sendDocument",{"chat_id":self.telegram.chat,"document":run["telegram_file_id"],"disable_notification":"true"})
        history = weekly = bars = None
        if command == "weeklycoin":
            weekly = self.weekly(time.time())
            highlighted = {r[0] for r in weekly if r[1] in ("EXTREME_WEAKENING", "EXTREME_HOLDING")}
            selected_coins = [c for c in latest["coins"] if c["symbol"] in highlighted] if highlighted else list(latest["coins"])
            selected_syms = {c["symbol"] for c in selected_coins}
            latest = dict(latest, coins=selected_coins,
                exchange_rows=[r for r in latest["exchange_rows"] if r["coin"] in selected_syms], gainers=[])
        elif command == "expand":
            symbol = arg.upper()
            if not valid_symbol(symbol): return self.telegram.text("Use /expand BTC")
            observations = self.observations(symbol,after=time.time()-30*86400)
            if not observations: return self.telegram.text("No stored history for "+symbol)
            latest = dict(latest,coins=[observations[-1]],exchange_rows=[r for r in latest["exchange_rows"] if r["coin"]==symbol])
            history = [[r.get("updated_at"),symbol,r.get("exchange"),r.get("market"),r.get("price"),r.get("day_gain"),
                *[r.get("metrics",{}).get(tf,{}).get("rsi") for tf in FRAMES],
                *[r.get("metrics",{}).get(tf,{}).get("mfi") for tf in FRAMES],r.get("status")] for r in observations]
            bars = [[stamp(b["t"]),b["exchange"],b["market"],b["symbol"],b["frame"],b["o"],b["h"],b["l"],b["c"],b["v"]]
                for _,b in self.store.iter_records("bar",coin=symbol,after=time.time()-30*86400,limit=20000)]
            bars.sort(key=lambda b:(b[0],b[1],b[4]))
        elif command != "daily": return self.telegram.text("Unknown command. Use /help")
        file = self.output/("Command_"+str(time.time_ns())+".xlsx")
        try:
            make_report(file,latest,schedule=self.schedule_rows(latest.get("epoch",time.time()),as_of=time.time()),history=history,weekly=weekly,bars=bars)
            return self.telegram.document(file,"Stored report | "+command+" | "+stamp())
        finally:
            if file.exists(): file.unlink()
