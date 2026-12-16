import json
import math
import os
import sqlite3
import time
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# ==============================================================================
# CONFIGURATION & DATA SOURCES
# ==============================================================================
CRYPTO_PAIRS = {
    "BTC/USDT": "BTCUSDT",
    "ETH/USDT": "ETHUSDT",
    "BNB/USDT": "BNBUSDT",
    "SOL/USDT": "SOLUSDT",
    "XRP/USDT": "XRPUSDT",
    "DOGE/USDT": "DOGEUSDT",
    "LTC/USDT": "LTCUSDT",
    "TRX/USDT": "TRXUSDT",
}

FOREX_PAIRS = {
    "GC=F (Gold Futures)": "GC=F",
    "EUR/USD": "EURUSD=X",
    "GBP/USD": "GBPUSD=X",
    "USD/JPY": "JPY=X",
    "AUD/USD": "AUDUSD=X",
    "USD/CAD": "CAD=X",
    "EUR/GBP": "EURGBP=X",
    "EUR/JPY": "EURJPY=X",
    "GBP/JPY": "GBPJPY=X",
    "USD/CHF": "CHF=X",
}

VALID_TIMEFRAMES = {"1m": 60, "5m": 300, "15m": 900}
VALID_EXPIRIES = {"1m": 1, "2m": 2, "3m": 3, "5m": 5}
MTF_MAP = {
    "1m": ("1m", "5m", "15m"),
    "5m": ("5m", "15m", "1h"),
    "15m": ("15m", "1h", "4h"),
}

CANDLE_CACHE = {}
NEWS_CACHE = {"ts": 0, "data": [], "ok": False, "error": "Not fetched yet"}
DB_PATH = "signals.db"

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS signal_history (
            id TEXT PRIMARY KEY,
            asset TEXT,
            direction TEXT,
            signal_time INTEGER,
            candle_close_time INTEGER,
            timeframe TEXT,
            expiry TEXT,
            expiry_target_ts INTEGER,
            entry_price REAL,
            exit_price REAL,
            score INTEGER,
            source TEXT,
            outcome TEXT
        )
    """)
    conn.commit()
    conn.close()

init_db()


# ==============================================================================
# HTTP FETCHING WITH RETRY & TIMEOUT
# ==============================================================================
def fetch_json(url, timeout=8, retries=2):
    last_err = None
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    for _ in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last_err = e
            if "429" in str(e):
                break
            time.sleep(0.4)
    raise RuntimeError(f"API fetch failed: {last_err}")
                


def get_candles(pair, interval, limit=160):
    now = time.time()
    now_int = int(now)
    tf_sec = VALID_TIMEFRAMES.get(interval, 3600 if interval == "1h" else 14400)
    if pair in FOREX_PAIRS:
        cache_ttl = 25 if interval == "1m" else 60 if interval == "5m" else 180
    else:
        cache_ttl = 6 if interval == "1m" else 20 if interval == "5m" else 60
    cache_key = f"{pair}_{interval}_{limit}"
    cached = CANDLE_CACHE.get(cache_key)
    if cached and (now - cached["ts"] < cache_ttl):
        return cached["candles"], cached["meta"]

    if pair in CRYPTO_PAIRS:
        sym = CRYPTO_PAIRS[pair]
        for base in ("https://api.binance.com", "https://data-api.binance.vision"):
            try:
                raw = fetch_json(f"{base}/api/v3/klines?symbol={sym}&interval={interval}&limit={limit}")
                candles = []
                for x in raw:
                    o, h, l, c, v = float(x[1]), float(x[2]), float(x[3]), float(x[4]), float(x[5])
                    if h >= l and h >= max(o, c) and l <= min(o, c):
                        open_t = int(x[0]) // 1000
                        close_t = int(x[6]) // 1000
                        candles.append({
                            "time": open_t,
                            "open_time": open_t,
                            "close_time": close_t,
                            "is_closed": close_t <= now_int,
                            "open": o,
                            "high": h,
                            "low": l,
                            "close": c,
                            "volume": v,
                        })
                if not candles:
                    continue
                age = max(0, now_int - candles[-1]["open_time"])
                meta = {
                    "source": "Binance Spot API",
                    "has_real_volume": True,
                    "asset_type": "Crypto Spot",
                    "is_delayed": False,
                    "data_age_sec": age,
                    "is_stale": age > (tf_sec * 2 + 30),
                }
                CANDLE_CACHE[cache_key] = {"ts": now, "candles": candles, "meta": meta}
                return candles, meta
            except Exception:
                continue
        raise RuntimeError("Binance Spot API unavailable.")

    if pair in FOREX_PAIRS:
        ticker = FOREX_PAIRS[pair]
        yh_int = "60m" if interval in ("1h", "4h") else interval
        rng = "1d" if yh_int == "1m" else "5d" if yh_int in ("5m", "15m") else "1mo"
        data = fetch_json(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval={yh_int}&range={rng}"
        )
        result = data.get("chart", {}).get("result")
        if not result:
            raise RuntimeError("Yahoo Finance returned empty market data.")
        res = result[0]
        ts = res.get("timestamp", [])
        q = res.get("indicators", {}).get("quote", [{}])[0]
        vols = q.get("volume", [])
        raw_candles = []
        base_sec = 3600 if yh_int == "60m" else tf_sec
        for i in range(len(ts)):
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
            v = float(vols[i]) if i < len(vols) and vols[i] is not None else 0.0
            if None not in (o, h, l, c):
                o, h, l, c = round(float(o), 5), round(float(h), 5), round(float(l), 5), round(float(c), 5)
                if h >= l and h >= max(o, c) and l <= min(o, c):
                    open_t = int(ts[i])
                    close_t = open_t + base_sec - 1
                    raw_candles.append({
                        "time": open_t,
                        "open_time": open_t,
                        "close_time": close_t,
                        "is_closed": close_t <= now_int,
                        "open": o,
                        "high": h,
                        "low": l,
                        "close": c,
                        "volume": v,
                    })

        # Align 4H candles strictly to UTC 4-hour boundaries (00, 04, 08, 12, 16, 20)
        if interval == "4h":
            buckets = {}
            for rc in raw_candles:
                b_start = (rc["open_time"] // 14400) * 14400
                buckets.setdefault(b_start, []).append(rc)
            agg = []
            for b_start in sorted(buckets.keys()):
                chunk = buckets[b_start]
                b_close = b_start + 14400 - 1
                if len(chunk) == 4 or b_close <= now_int:
                    agg.append({
                        "time": b_start,
                        "open_time": b_start,
                        "close_time": b_close,
                        "is_closed": b_close <= now_int,
                        "open": chunk[0]["open"],
                        "high": max(x["high"] for x in chunk),
                        "low": min(x["low"] for x in chunk),
                        "close": chunk[-1]["close"],
                        "volume": sum(x["volume"] for x in chunk),
                    })
            raw_candles = agg

        if len(raw_candles) < 35:
            raise RuntimeError("Insufficient Forex/Gold candles (Market may be closed).")
        is_gold = ticker == "GC=F"
        age = max(0, now_int - raw_candles[-1]["open_time"])
        meta = {
            "source": "Yahoo Finance (Gold Futures GC=F — Potentially Delayed)"
            if is_gold
            else "Yahoo Finance (Indicative Forex — Potentially Delayed)",
            "has_real_volume": is_gold and any(c["volume"] > 0 for c in raw_candles[-10:]),
            "asset_type": "Futures" if is_gold else "Forex",
            "is_delayed": True,
            "data_age_sec": age,
            "is_stale": age > (tf_sec * 3 + 120),
        }
        candles = raw_candles[-limit:]
        CANDLE_CACHE[cache_key] = {"ts": now, "candles": candles, "meta": meta}
        return candles, meta

    raise RuntimeError("Unsupported trading pair.")


# ==============================================================================
# TECHNICAL INDICATORS (VALIDATED IMPLEMENTATIONS)
# ==============================================================================
def calc_ema_series(values, period):
    if len(values) < period:
        return []
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    series = [ema]
    for v in values[period:]:
        ema = v * k + ema * (1.0 - k)
        series.append(ema)
    return series



def calc_rsi_series(closes, period=14):
    if len(closes) <= period:
        return []
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0.0))
        losses.append(max(-d, 0.0))
    avg_g = sum(gains[:period]) / period
    avg_l = sum(losses[:period]) / period

    def _rsi_val(g, l):
        if g == 0 and l == 0:
            return 50.0
        if l == 0:
            return 100.0
        return round(100.0 - (100.0 / (1.0 + g / l)), 2)

    out = [_rsi_val(avg_g, avg_l)]
    for i in range(period, len(gains)):
        avg_g = (avg_g * (period - 1) + gains[i]) / period
        avg_l = (avg_l * (period - 1) + losses[i]) / period
        out.append(_rsi_val(avg_g, avg_l))
    return out


def calc_stoch_rsi(closes, period=14):
    rsi_s = calc_rsi_series(closes, period)
    if len(rsi_s) < period:
        return None
    window = rsi_s[-period:]
    lo, hi = min(window), max(window)
    if hi == lo:
        return 50.0
    return round(((rsi_s[-1] - lo) / (hi - lo)) * 100.0, 2)


def calc_macd(closes):
    if len(closes) < 35:
        return None, None, None
    e12 = calc_ema_series(closes, 12)
    e26 = calc_ema_series(closes, 26)
    off = len(e12) - len(e26)
    macd_line = [e12[i + off] - e26[i] for i in range(len(e26))]
    sig_line = calc_ema_series(macd_line, 9)
    if not sig_line:
        return None, None, None
    return macd_line[-1], sig_line[-1], macd_line[-1] - sig_line[-1]


def calc_bollinger(closes, period=20, mult=2.0):
    if len(closes) < period:
        return None, None, None
    w = closes[-period:]
    mid = sum(w) / period
    std = math.sqrt(sum((x - mid) ** 2 for x in w) / period)
    return mid + mult * std, mid, mid - mult * std


def calc_atr_series(candles, period=14):
    if len(candles) <= period:
        return []
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    atr = sum(trs[:period]) / period
    out = [atr]
    for tr in trs[period:]:
        atr = (atr * (period - 1) + tr) / period
        out.append(atr)
    return out


def calc_adx(candles, period=14):
    if len(candles) < period * 2 + 2:
        return None
    plus_dm, minus_dm, trs = [], [], []
    for i in range(1, len(candles)):
        up = candles[i]["high"] - candles[i - 1]["high"]
        dn = candles[i - 1]["low"] - candles[i]["low"]
        plus_dm.append(up if up > dn and up > 0 else 0.0)
        minus_dm.append(dn if dn > up and dn > 0 else 0.0)
        h, l, pc = candles[i]["high"], candles[i]["low"], candles[i - 1]["close"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    tr14 = sum(trs[:period])
    p14 = sum(plus_dm[:period])
    m14 = sum(minus_dm[:period])
    dxs = []
    for i in range(period, len(trs)):
        tr14 = tr14 - (tr14 / period) + trs[i]
        p14 = p14 - (p14 / period) + plus_dm[i]
        m14 = m14 - (m14 / period) + minus_dm[i]
        if tr14 == 0:
            continue
        pdi = 100.0 * (p14 / tr14)
        mdi = 100.0 * (m14 / tr14)
        if pdi + mdi > 0:
            dxs.append(100.0 * abs(pdi - mdi) / (pdi + mdi))
    if len(dxs) < period:
        return None
    adx = sum(dxs[:period]) / period
    for dx in dxs[period:]:
        adx = (adx * (period - 1) + dx) / period
    return round(adx, 2)


def calc_vwap(candles, lookback=30):
    recent = candles[-lookback:]
    pv = sum(((c["high"] + c["low"] + c["close"]) / 3.0) * c.get("volume", 0.0) for c in recent)
    v = sum(c.get("volume", 0.0) for c in recent)
    return round(pv / v, 5) if v > 0 else None


# ==============================================================================
# MARKET STRUCTURE & SMC (HH/HL, LH/LL, BOS, CHoCH, OB, FVG, LIQUIDITY SWEEP)
# ==============================================================================
def analyze_market_structure(candles):
    recent = candles[-60:] if len(candles) >= 60 else candles
    sw_highs, sw_lows = [], []
    for i in range(2, len(recent) - 2):
        h, l = recent[i]["high"], recent[i]["low"]
        if h > recent[i - 1]["high"] and h > recent[i - 2]["high"] and h > recent[i + 1]["high"] and h > recent[i + 2]["high"]:
            sw_highs.append((i, h))
        if l < recent[i - 1]["low"] and l < recent[i - 2]["low"] and l < recent[i + 1]["low"] and l < recent[i + 2]["low"]:
            sw_lows.append((i, l))

    resistance = max(x[1] for x in sw_highs[-3:]) if sw_highs else max(c["high"] for c in recent)
    support = min(x[1] for x in sw_lows[-3:]) if sw_lows else min(c["low"] for c in recent)

    structure = "RANGING"
    if len(sw_highs) >= 2 and len(sw_lows) >= 2:
        hh = sw_highs[-1][1] > sw_highs[-2][1]
        hl = sw_lows[-1][1] > sw_lows[-2][1]
        lh = sw_highs[-1][1] < sw_highs[-2][1]
        ll = sw_lows[-1][1] < sw_lows[-2][1]
        if hh and hl:
            structure = "UPTREND (HH/HL)"
        elif lh and ll:
            structure = "DOWNTREND (LH/LL)"

    last, prev = recent[-1], recent[-2]
    bos, choch, sweep, fvg, ob = None, None, None, None, None

    if sw_highs:
        last_sh = sw_highs[-1][1]
        if last["close"] > last_sh and prev["close"] <= last_sh:
            if structure.startswith("DOWN"):
                choch = "BULLISH_CHOCH"
            else:
                bos = "BULLISH_BOS"
        elif last["high"] > last_sh and last["close"] < last_sh:
            sweep = "BEARISH_LIQUIDITY_SWEEP"

    if sw_lows:
        last_sl = sw_lows[-1][1]
        if last["close"] < last_sl and prev["close"] >= last_sl:
            if structure.startswith("UP"):
                choch = "BEARISH_CHOCH"
            else:
                bos = "BEARISH_BOS"
        elif last["low"] < last_sl and last["close"] > last_sl:
            sweep = "BULLISH_LIQUIDITY_SWEEP"

    # Fair Value Gap (FVG) on last 3 closed candles
    if len(recent) >= 3:
        c1, c3 = recent[-3], recent[-1]
        if c1["high"] < c3["low"]:
            fvg = "BULLISH_FVG"
        elif c1["low"] > c3["high"]:
            fvg = "BEARISH_FVG"

    # Order Block (OB): last opposite candle before strong BOS
    if bos == "BULLISH_BOS" or choch == "BULLISH_CHOCH":
        for c in reversed(recent[-6:-1]):
            if c["close"] < c["open"]:
                ob = f"Bullish OB ({round(c['low'], 5)})"
                break
    elif bos == "BEARISH_BOS" or choch == "BEARISH_CHOCH":
        for c in reversed(recent[-6:-1]):
            if c["close"] > c["open"]:
                ob = f"Bearish OB ({round(c['high'], 5)})"
                break

    return {
        "support": round(support, 5),
        "resistance": round(resistance, 5),
        "structure": structure,
        "bos": bos,
        "choch": choch,
        "sweep": sweep,
        "fvg": fvg,
        "ob": ob,
    }


# ==============================================================================
# NEWS FILTER (FOREX FACTORY WITH EXPLICIT WARNING ON FAILURE)
# ==============================================================================

def check_news_risk(pair, blackout_mins=15):
    now = time.time()
    fail_cooldown = 300  # 5 min retry cooldown on failure
    last_try = NEWS_CACHE.get("last_try", 0)

    if (now - NEWS_CACHE["ts"] > 1800) and (now - last_try > fail_cooldown):
        NEWS_CACHE["last_try"] = now
        try:
            NEWS_CACHE["data"] = fetch_json("https://nfs.faireconomy.media/ff_calendar_thisweek.json", timeout=6, retries=1)
            NEWS_CACHE["ts"] = now
            NEWS_CACHE["ok"] = True
            NEWS_CACHE["error"] = None
        except Exception:
            NEWS_CACHE["ok"] = False
            NEWS_CACHE["error"] = "News feed unavailable — verify economic calendar manually."

    if not NEWS_CACHE["ok"]:
        return {"blocked": False, "warning": NEWS_CACHE["error"], "event": None, "stale": True}

    is_news_stale = (now - NEWS_CACHE["ts"]) > 7200
    currencies = [c for c in ("USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF") if c in pair]
    if "USDT" in pair or "GC=F" in pair or "Gold" in pair:
        if "USD" not in currencies:
            currencies.append("USD")

    now_dt = datetime.now(timezone.utc)
    sec_window = blackout_mins * 60
    for ev in NEWS_CACHE["data"]:
        if ev.get("impact") == "High" and ev.get("country") in currencies:
            try:
                raw_date = str(ev.get("date", "")).replace("Z", "+00:00")
                ev_dt = datetime.fromisoformat(raw_date)
                if ev_dt.tzinfo is None:
                    ev_dt = ev_dt.replace(tzinfo=timezone.utc)
                else:
                    ev_dt = ev_dt.astimezone(timezone.utc)
                if abs((ev_dt - now_dt).total_seconds()) <= sec_window:
                    return {
                        "blocked": True,
                        "warning": f"High Impact News ({ev.get('country')}): {ev.get('title')} at {ev_dt.strftime('%H:%M UTC')}",
                        "event": ev.get("title"),
                        "stale": is_news_stale,
                    }
            except Exception:
                continue

    warn = "News cache is older than 2 hours." if is_news_stale else None
    return {"blocked": False, "warning": warn, "event": None, "stale": is_news_stale}

# ==============================================================================
# CORE ANALYSIS ENGINE (CLOSED-CANDLE ONLY, MULTI-SCORE, NO FAKE WIN PROBABILITY)
# ==============================================================================
def get_tf_trend_direction(candles):
    if len(candles) < 52:
        return "NEUTRAL"
    closes = [c["close"] for c in candles]
    e9 = calc_ema_series(closes, 9)[-1]
    e21 = calc_ema_series(closes, 21)[-1]
    e50 = calc_ema_series(closes, 50)[-1]
    if e9 > e21 > e50:
        return "UP"
    if e9 < e21 < e50:
        return "DOWN"
    return "NEUTRAL"

def check_trader_market_filters(closed_candles, meta):
    tr_blockers = []
    if len(closed_candles) < 12:
        return tr_blockers

    last = closed_candles[-1]
    price = last["close"]

    # 1. Good vs Bad Market: Count Doji / Weak candles in last 10
    bad_cnt = 0
    for c in closed_candles[-10:]:
        rng = c["high"] - c["low"]
        bdy = abs(c["close"] - c["open"])
        if rng == 0 or (bdy / rng) <= 0.25:
            bad_cnt += 1
    if bad_cnt >= 3:
        tr_blockers.append(f"Bad Market ({bad_cnt}/10 Doji/Weak Candles)")

    # 2. Abnormal Candle Trap (3x+ average body of previous 10 candles)
    prev10 = closed_candles[-11:-1]
    avg_body = sum(abs(c["close"] - c["open"]) for c in prev10) / len(prev10)
    curr_body = abs(last["close"] - last["open"])
    if avg_body > 0 and curr_body >= avg_body * 3.0:
        tr_blockers.append(f"Abnormal Candle Trap ({round(curr_body / avg_body, 1)}x Avg Body)")

    # 3. Round Number SNR Filter
    atype = meta.get("asset_type", "")
    if atype == "Forex":
        step, tol = (0.5, 0.015) if price >= 50 else (0.005, 0.0002)
    elif atype == "Futures":
        step, tol = 10.0, 0.5
    else:
        if price >= 1000:
            step, tol = 100.0, price * 0.0004
        elif price >= 10:
            step, tol = 1.0, price * 0.0005
        else:
            step, tol = 0.05, price * 0.0008

    nearest_rn = round(price / step) * step
    if abs(price - nearest_rn) <= tol:
        tr_blockers.append(f"Round Number SNR ({round(nearest_rn, 4)}) — Blocked")

    return tr_blockers
def analyze_candle_strength_and_momentum(closed_candles, smc):
    pts = 0
    tr_reasons = []
    tr_blockers = []
    if len(closed_candles) < 4:
        return pts, tr_reasons, tr_blockers

    last = closed_candles[-1]
    rng = last["high"] - last["low"]
    body = abs(last["close"] - last["open"])

    # 1. Candle Strength Grading (80%+ Marubozu, 66%+ Strong)
    if rng > 0:
        ratio = body / rng
        if ratio >= 0.80:
            if last["close"] > last["open"]:
                pts += 8
                tr_reasons.append("Super Strong Bullish Marubozu (80%+)")
            elif last["close"] < last["open"]:
                pts -= 8
                tr_reasons.append("Super Strong Bearish Marubozu (80%+)")
        elif ratio >= 0.66:
            if last["close"] > last["open"]:
                pts += 5
                tr_reasons.append("Strong Bullish Candle (66%+)")
            elif last["close"] < last["open"]:
                pts -= 5
                tr_reasons.append("Strong Bearish Candle (66%+)")

    # 2. Growing vs Losing Momentum (Last 3 same-color candles)
    c1, c2, c3 = closed_candles[-3], closed_candles[-2], closed_candles[-1]
    b1 = abs(c1["close"] - c1["open"])
    b2 = abs(c2["close"] - c2["open"])
    b3 = abs(c3["close"] - c3["open"])

    if c1["close"] > c1["open"] and c2["close"] > c2["open"] and c3["close"] > c3["open"]:
        if b1 < b2 < b3:
            pts += 8
            tr_reasons.append("Growing Bullish Momentum")
        elif b1 > b2 > b3:
            tr_blockers.append("Losing Bullish Momentum — Blocked")
    elif c1["close"] < c1["open"] and c2["close"] < c2["open"] and c3["close"] < c3["open"]:
        if b1 < b2 < b3:
            pts -= 8
            tr_reasons.append("Growing Bearish Momentum")
        elif b1 > b2 > b3:
            tr_blockers.append("Losing Bearish Momentum — Blocked")

    # 3. Real Breakout Validation (At least 30% body outside S/R level)
    if body > 0:
        res_lvl = smc.get("resistance", 0)
        sup_lvl = smc.get("support", 0)
        if last["close"] > res_lvl and last["open"] < res_lvl:
            if (last["close"] - res_lvl) / body < 0.30:
                tr_blockers.append("Weak Breakout (<30% Body Above Resistance)")
        elif last["close"] < sup_lvl and last["open"] > sup_lvl:
            if (sup_lvl - last["close"]) / body < 0.30:
                tr_blockers.append("Weak Breakdown (<30% Body Below Support)")

    return pts, tr_reasons, tr_blockers
def analyze_advanced_patterns(closed_candles):
    pts = 0
    pat_reasons = []
    if len(closed_candles) < 3:
        return pts, pat_reasons

    c1, c2, c3 = closed_candles[-3], closed_candles[-2], closed_candles[-1]
    b1 = abs(c1["close"] - c1["open"])
    b2 = abs(c2["close"] - c2["open"])
    b3 = abs(c3["close"] - c3["open"])

    # 1. Outside Bar (50% Level Rule — stronger than standard Engulfing)
    if c3["close"] > c3["open"] and c2["close"] < c2["open"] and b3 > b2:
        c3_mid = (c3["open"] + c3["close"]) / 2.0
        if c3["open"] <= c2["close"] and c3["close"] >= c2["open"] and c2["open"] <= c3_mid:
            pts += 6
            pat_reasons.append("Bullish Outside Bar (50% Rule)")
    elif c3["close"] < c3["open"] and c2["close"] > c2["open"] and b3 > b2:
        c3_mid = (c3["open"] + c3["close"]) / 2.0
        if c3["open"] >= c2["close"] and c3["close"] <= c2["open"] and c2["open"] >= c3_mid:
            pts -= 6
            pat_reasons.append("Bearish Outside Bar (50% Rule)")

    # 2. Valid Morning Star (Red -> Small Green -> Green breaking c1 upper body)
    if (
        c1["close"] < c1["open"]
        and c2["close"] > c2["open"]
        and c3["close"] > c3["open"]
        and b2 < b1 * 0.5
        and c3["close"] > c1["open"]
    ):
        pts += 12
        pat_reasons.append("Valid Morning Star ▲")

    # 3. Valid Evening Star (Green -> Small Red -> Red breaking c1 lower body)
    elif (
        c1["close"] > c1["open"]
        and c2["close"] < c2["open"]
        and c3["close"] < c3["open"]
        and b2 < b1 * 0.5
        and c3["close"] < c1["open"]
    ):
        pts -= 12
        pat_reasons.append("Valid Evening Star ▼")

    return pts, pat_reasons
def evaluate_closed_candles(closed_candles, meta, expiry="1m", mtf_trends=None, news_info=None):
    if len(closed_candles) < 55:
        return {
            "signal": "WAIT",
            "technical_score": 0,
            "direction_bias": "NEUTRAL",
            "sub_scores": {},
            "reasons": ["Insufficient historical candles for reliable analysis."],
            "warnings": ["Minimum 55 closed candles required."],
            "market_condition": "Unavailable",
            "volatility_status": "Unknown",
        }

    closes = [c["close"] for c in closed_candles]
    last, prev = closed_candles[-1], closed_candles[-2]
    price = last["close"]

    e9 = calc_ema_series(closes, 9)[-1]
    e21 = calc_ema_series(closes, 21)[-1]
    e50 = calc_ema_series(closes, 50)[-1]
    rsi_s = calc_rsi_series(closes, 14)
    rsi = rsi_s[-1] if rsi_s else 50.0
    stoch_rsi = calc_stoch_rsi(closes, 14)
    macd_v, macd_s, macd_h = calc_macd(closes)
    bb_up, bb_mid, bb_low = calc_bollinger(closes, 20, 2.0)
    adx = calc_adx(closed_candles, 14) or 0.0
    atr_s = calc_atr_series(closed_candles, 14)
    atr = atr_s[-1] if atr_s else 0.0
    avg_atr = sum(atr_s[-20:]) / len(atr_s[-20:]) if len(atr_s) >= 20 else atr
    vwap = calc_vwap(closed_candles) if meta.get("has_real_volume") else None
    smc = analyze_market_structure(closed_candles)

    reasons = []
    warnings = []
    blockers = []

    # 1. Trend Score (-25 to +25)
    trend_pts = 0
    if e9 > e21 > e50:
        trend_pts += 15
        reasons.append("Bullish EMA Alignment (9>21>50)")
    elif e9 < e21 < e50:
        trend_pts -= 15
        reasons.append("Bearish EMA Alignment (9<21<50)")
    if smc["structure"] == "UPTREND (HH/HL)":
        trend_pts += 10
    elif smc["structure"] == "DOWNTREND (LH/LL)":
        trend_pts -= 10
    if vwap is not None:
        if price > vwap:
            trend_pts += 5
        elif price < vwap:
            trend_pts -= 5
    trend_pts = max(-25, min(25, trend_pts))

    # 2. Momentum Score (-25 to +25) — Context-aware RSI/MACD/StochRSI
    mom_pts = 0
    if macd_h is not None:
        if macd_v > macd_s and macd_h > 0:
            mom_pts += 10
            reasons.append("MACD Bullish")
        elif macd_v < macd_s and macd_h < 0:
            mom_pts -= 10
            reasons.append("MACD Bearish")

    # Context-aware RSI: do NOT blindly reverse strong trends
    if trend_pts >= 10:
        if 45 <= rsi <= 68:
            mom_pts += 10
        elif rsi > 75:
            warnings.append(f"RSI Overextended ({rsi}) — Late Entry Risk")
            mom_pts -= 5
    elif trend_pts <= -10:
        if 32 <= rsi <= 55:
            mom_pts -= 10
        elif rsi < 25:
            warnings.append(f"RSI Overextended ({rsi}) — Late Entry Risk")
            mom_pts += 5
    else:
        if rsi <= 30 and stoch_rsi is not None and stoch_rsi <= 20:
            mom_pts += 12
            reasons.append("Range Oversold (RSI+StochRSI)")
        elif rsi >= 70 and stoch_rsi is not None and stoch_rsi >= 80:
            mom_pts -= 12
            reasons.append("Range Overbought (RSI+StochRSI)")
    mom_pts = max(-25, min(25, mom_pts))

    # 3. Price Action & SMC Score (-25 to +25)
    pa_pts = 0
    body = abs(last["close"] - last["open"])
    prev_body = abs(prev["close"] - prev["open"])
    c_range = last["high"] - last["low"]
    up_wick = last["high"] - max(last["open"], last["close"])
    lo_wick = min(last["open"], last["close"]) - last["low"]

    if c_range > 0:
        if body <= c_range * 0.15:
            blockers.append("Doji / Indecision Candle")
        elif lo_wick >= body * 2.0 and up_wick <= body * 0.6:
            pa_pts += 12
            reasons.append("Bullish Pin Bar / Hammer")
        elif up_wick >= body * 2.0 and lo_wick <= body * 0.6:
            pa_pts -= 12
            reasons.append("Bearish Pin Bar / Shooting Star")
        elif last["close"] > last["open"] and prev["close"] < prev["open"] and last["open"] <= prev["close"] and last["close"] >= prev["open"] and body > prev_body:
            pa_pts += 10
            reasons.append("Bullish Engulfing")
        elif last["close"] < last["open"] and prev["close"] > prev["open"] and last["open"] >= prev["close"] and last["close"] <= prev["open"] and body > prev_body:
            pa_pts -= 10
            reasons.append("Bearish Engulfing")

    if smc["bos"] == "BULLISH_BOS" or smc["choch"] == "BULLISH_CHOCH":
        pa_pts += 10
        reasons.append(smc["bos"] or smc["choch"])
    elif smc["bos"] == "BEARISH_BOS" or smc["choch"] == "BEARISH_CHOCH":
        pa_pts -= 10
        reasons.append(smc["bos"] or smc["choch"])

    if smc["sweep"] == "BULLISH_LIQUIDITY_SWEEP":
        pa_pts += 8
        reasons.append("Bullish Liquidity Sweep")
    elif smc["sweep"] == "BEARISH_LIQUIDITY_SWEEP":
        pa_pts -= 8
        reasons.append("Bearish Liquidity Sweep")

    if smc["fvg"] == "BULLISH_FVG":
        pa_pts += 5
    elif smc["fvg"] == "BEARISH_FVG":
        pa_pts -= 5
    # Trader Experience (Step B: Candle Strength, Momentum & 30%+ Breakout)
    tr_pts, tr_reasons, tr_b_blocks = analyze_candle_strength_and_momentum(closed_candles, smc)
    pa_pts += tr_pts
    reasons.extend(tr_reasons)
    blockers.extend(tr_b_blocks)
    # Trader Experience (Step C: Outside Bar & Valid Morning/Evening Star)
    adv_pts, adv_reasons = analyze_advanced_patterns(closed_candles)
    pa_pts += adv_pts
    reasons.extend(adv_reasons)
    pa_pts = max(-25, min(25, pa_pts))

    # 4. Volatility & Market Condition Score (0 to 100)
    vol_ratio = (atr / avg_atr) if avg_atr > 0 else 1.0
    if adx < 18:
        market_condition = "Sideways / Choppy"
        blockers.append(f"Sideways Market (ADX {adx} < 18)")
    elif adx >= 25:
        market_condition = "Strong Trend"
    else:
        market_condition = "Developing Trend"

    if vol_ratio < 0.55:
        volatility_status = "Low Volatility"
        vol_score = 35
        blockers.append("Low Volatility — Unsuitable for Binary Expiry")
    elif vol_ratio > 2.2:
        volatility_status = "Extreme Spike"
        vol_score = 30
        blockers.append("Sudden Volatility Spike — High Risk")
    else:
        volatility_status = "Normal / Healthy"
        vol_score = 85

    # Exhaustion check (4 consecutive same-color candles)
    last4 = closed_candles[-4:]
    if all(c["close"] > c["open"] for c in last4):
        warnings.append("4 Consecutive Green Candles (Pullback Risk)")
        if expiry == "1m":
            blockers.append("1m Late Entry After 4 Green Candles")
    elif all(c["close"] < c["open"] for c in last4):
        warnings.append("4 Consecutive Red Candles (Pullback Risk)")
        if expiry == "1m":
            blockers.append("1m Late Entry After 4 Red Candles")

    # S/R Proximity Filter (Do not buy right into resistance or sell right into support)
    sr_range = smc["resistance"] - smc["support"]
    net_raw = trend_pts + mom_pts + pa_pts
    if sr_range > 0:
        pos = (price - smc["support"]) / sr_range
        if net_raw > 0 and pos >= 0.90 and smc["bos"] != "BULLISH_BOS":
            blockers.append("Price Too Close to Resistance (No Breakout)")
        elif net_raw < 0 and pos <= 0.10 and smc["bos"] != "BEARISH_BOS":
            blockers.append("Price Too Close to Support (No Breakout)")
               # Trader Experience Filters (Step A: Bad Market, Abnormal Trap, Round Number)
        blockers.extend(check_trader_market_filters(closed_candles, meta))

    # 5. Multi-Timeframe (MTF) Score
    mtf_score = 50
    mtf_agreement = "Neutral"
    if mtf_trends:
        t_list = [mtf_trends.get("short"), mtf_trends.get("medium"), mtf_trends.get("higher")]
        up_cnt = t_list.count("UP")
        dn_cnt = t_list.count("DOWN")
        if net_raw > 0:
            if up_cnt == 3:
                mtf_score, mtf_agreement = 100, "Full Bullish Agreement (3/3)"
            elif up_cnt == 2 and dn_cnt == 0:
                mtf_score, mtf_agreement = 75, "Partial Bullish Agreement"
            elif dn_cnt >= 2:
                mtf_score, mtf_agreement = 20, "MTF Conflict (Higher TFs Bearish)"
                blockers.append("Multi-Timeframe Conflict")
        elif net_raw < 0:
            if dn_cnt == 3:
                mtf_score, mtf_agreement = 100, "Full Bearish Agreement (3/3)"
            elif dn_cnt == 2 and up_cnt == 0:
                mtf_score, mtf_agreement = 75, "Partial Bearish Agreement"
            elif up_cnt >= 2:
                mtf_score, mtf_agreement = 20, "MTF Conflict (Higher TFs Bullish)"
                blockers.append("Multi-Timeframe Conflict")

    # 6. Data Quality & Volume Score (Affects Signal Eligibility)
    dq_score = 90 if meta.get("has_real_volume") else 70
    if not meta.get("has_real_volume"):
        warnings.append("Real volume unavailable for this asset (VWAP/Volume disabled).")
    if meta.get("is_delayed"):
        dq_score -= 10
    if meta.get("is_stale"):
        dq_score = min(dq_score, 30)
        blockers.append(f"Stale Market Data ({meta.get('data_age_sec', 0)}s old) — Signal Blocked")

    if news_info:
        if news_info.get("blocked"):
            blockers.append(news_info["warning"])
        elif news_info.get("warning"):
            warnings.append(news_info["warning"])
            dq_score = max(35, dq_score - 15)

    if dq_score < 50 and not any("Stale" in b for b in blockers):
        blockers.append(f"Low Data Quality ({dq_score}/100) — Signal Blocked")

    # Expiry-specific threshold (5m requires stronger MTF/Trend; 1m requires sharper momentum)
    min_tech_threshold = 72 if expiry in ("1m", "2m") else 75
    abs_raw = abs(net_raw)  # max 75
    technical_score = int(round((abs_raw / 75.0) * 70 + (mtf_score / 100.0) * 20 + (vol_score / 100.0) * 10))
    technical_score = max(0, min(100, technical_score))

    if blockers:
        signal = "WAIT"
        direction_bias = "UP" if net_raw > 0 else "DOWN" if net_raw < 0 else "NEUTRAL"
    elif net_raw > 0 and technical_score >= min_tech_threshold:
        signal = "UP"
        direction_bias = "UP"
    elif net_raw < 0 and technical_score >= min_tech_threshold:
        signal = "DOWN"
        direction_bias = "DOWN"
    else:
        signal = "WAIT"
        direction_bias = "UP" if net_raw > 0 else "DOWN" if net_raw < 0 else "NEUTRAL"
        if not blockers:
            reasons.append(f"Technical Score ({technical_score}) below {expiry} threshold ({min_tech_threshold})")

    return {
        "signal": signal,
        "direction_bias": direction_bias,
        "technical_score": technical_score,
        "sub_scores": {
            "trend": int(((trend_pts + 25) / 50.0) * 100),
            "momentum": int(((mom_pts + 25) / 50.0) * 100),
            "price_action": int(((pa_pts + 25) / 50.0) * 100),
            "volatility": vol_score,
            "mtf": mtf_score,
            "data_quality": dq_score,
        },
        "indicators": {
            "rsi": rsi,
            "stoch_rsi": stoch_rsi if stoch_rsi is not None else "--",
            "adx": adx,
            "atr": round(atr, 5),
            "macd": "Bullish" if (macd_h and macd_h > 0) else "Bearish" if (macd_h and macd_h < 0) else "Neutral",
            "vwap": vwap if vwap is not None else "N/A",
            "support": smc["support"],
            "resistance": smc["resistance"],
            "structure": smc["structure"],
            "ob": smc["ob"] or "None",
            "fvg": smc["fvg"] or "None",
        },
        "market_condition": market_condition,
        "volatility_status": volatility_status,
        "mtf_agreement": mtf_agreement,
        "reasons": (blockers[:2] + reasons)[:5],
        "warnings": warnings[:4],
        "closed_candle_open_time": closed_candles[-1].get("open_time", closed_candles[-1]["time"]),
        "closed_candle_time": closed_candles[-1].get("close_time", closed_candles[-1]["time"]),
        "closed_candle_price": price,
    }


# ==============================================================================
# SIGNAL HISTORY & AUTO-EVALUATION (APPEND-ONLY, NEVER MODIFIES EVALUATED)
# ==============================================================================
def get_recent_history(limit=20):
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM signal_history ORDER BY signal_time DESC LIMIT ?", (limit,)
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def record_and_evaluate_history(pair, interval, expiry, analysis, closed_candles, meta, live_price=None):
    now_ts = int(time.time())
    exp_secs = VALID_EXPIRIES.get(expiry, 1) * 60
    candle_ts = analysis["closed_candle_time"]
    entry_ref = live_price if live_price is not None else analysis["closed_candle_price"]

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    # 1. Insert new directional signal (no duplicates)
    if analysis["signal"] in ("UP", "DOWN"):
        sig_id = f"{pair}_{interval}_{expiry}_{candle_ts}"
        conn.execute(
            """INSERT OR IGNORE INTO signal_history
            (id, asset, direction, signal_time, candle_close_time, timeframe, expiry,
             expiry_target_ts, entry_price, exit_price, score, source, outcome)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, 'PENDING')""",
            (
                sig_id, pair, analysis["signal"], now_ts, candle_ts, interval, expiry,
                now_ts + exp_secs, entry_ref, analysis["technical_score"], meta["source"],
            ),
        )

    # 2. Evaluate PENDING signals for this asset (never modifies finalized rows)
    pending = conn.execute(
        "SELECT * FROM signal_history WHERE outcome = 'PENDING' AND asset = ?", (pair,)
    ).fetchall()

    eval_candles = closed_candles
    if pending and interval != "1m":
        try:
            c1m, _ = get_candles(pair, "1m", limit=120)
            eval_candles = [c for c in c1m if c.get("is_closed")] or c1m[:-1]
        except Exception:
            eval_candles = closed_candles

    for row in pending:
        target_ts = row["expiry_target_ts"]
        if now_ts < target_ts + 15:
            continue
        # Find candle whose close_time is aligned with expiry target (within 65s)
        match = next(
            (c for c in eval_candles if abs(c.get("close_time", c["time"]) - target_ts) <= 65),
            None,
        )
        if match:
            exit_p = match["close"]
            if exit_p == row["entry_price"]:
                outcome = "TIE"
            elif (row["direction"] == "UP" and exit_p > row["entry_price"]) or (
                row["direction"] == "DOWN" and exit_p < row["entry_price"]
            ):
                outcome = "WIN"
            else:
                outcome = "LOSS"
            conn.execute(
                "UPDATE signal_history SET exit_price = ?, outcome = ? WHERE id = ? AND outcome = 'PENDING'",
                (exit_p, outcome, row["id"]),
            )
        elif now_ts > target_ts + 300:
            conn.execute(
                "UPDATE signal_history SET outcome = 'UNVERIFIABLE' WHERE id = ? AND outcome = 'PENDING'",
                (row["id"],),
            )

    conn.commit()
    conn.close()


# ==============================================================================
# WALK-FORWARD HISTORICAL BACKTESTING ENGINE (NO LOOK-AHEAD BIAS)
# ==============================================================================
def run_backtest(pair, interval, expiry, payout_pct=82.0):
    candles, meta = get_candles(pair, interval, limit=360)
    closed = [c for c in candles if c.get("is_closed")] or candles[:-1]
    if len(closed) < 120:
        raise RuntimeError("Not enough historical candles for valid backtesting (need >= 120).")

    exp_secs = VALID_EXPIRIES[expiry] * 60

    # Independent 1m price data for accurate expiry resolution (e.g. 5m chart + 1m expiry)
    if interval == "1m":
        eval_candles = closed
    else:
        try:
            c1m, _ = get_candles(pair, "1m", limit=1000)
            eval_candles = [c for c in c1m if c.get("is_closed")] or c1m[:-1]
        except Exception:
            eval_candles = []

    def find_aligned_candle(target_ts):
        best = None
        best_diff = 999999
        for ec in eval_candles:
            ct = ec.get("close_time", ec["time"])
            diff = abs(ct - target_ts)
            if diff <= 65 and diff < best_diff:
                best = ec
                best_diff = diff
        return best

    n = len(closed)
    idx1 = 60 + int((n - 60) * 0.50)  # 50% Training
    idx2 = 60 + int((n - 60) * 0.75)  # 25% Validation, 25% Out-of-Sample Test

    def eval_range(start_i, end_i):
        total_bars = 0
        wins = losses = ties = waits = unverifiable = 0
        up_w = up_t = dn_w = dn_t = 0
        cur_loss_streak = max_loss_streak = 0

        for i in range(start_i, end_i):
            total_bars += 1
            hist_slice = closed[: i + 1]  # Strict chronological slice — NO future leakage
            res = evaluate_closed_candles(hist_slice, meta, expiry=expiry, mtf_trends=None, news_info=None)
            sig = res["signal"]
            if sig == "WAIT":
                waits += 1
                continue

            sig_close_ts = closed[i].get("close_time", closed[i]["time"])
            entry_p = closed[i]["close"]
            target_ts = sig_close_ts + exp_secs

            match = find_aligned_candle(target_ts)
            if not match:
                unverifiable += 1
                continue

            exit_p = match["close"]
            if exit_p == entry_p:
                ties += 1
                continue

            is_win = (sig == "UP" and exit_p > entry_p) or (sig == "DOWN" and exit_p < entry_p)
            if sig == "UP":
                up_t += 1
                if is_win:
                    up_w += 1
            else:
                dn_t += 1
                if is_win:
                    dn_w += 1

            if is_win:
                wins += 1
                cur_loss_streak = 0
            else:
                losses += 1
                cur_loss_streak += 1
                max_loss_streak = max(max_loss_streak, cur_loss_streak)

        decided = wins + losses
        win_rate = round((wins / decided) * 100.0, 2) if decided > 0 else 0.0
        uncertainty = "High (Small Sample < 30)" if decided < 30 else "Moderate" if decided < 100 else "Lower"
        return {
            "bars_tested": total_bars,
            "total_signals": wins + losses + ties + unverifiable,
            "wins": wins,
            "losses": losses,
            "ties": ties,
            "unverifiable": unverifiable,
            "waits": waits,
            "wait_pct": round((waits / total_bars) * 100.0, 1) if total_bars > 0 else 0.0,
            "win_rate": win_rate,
            "up_accuracy": round((up_w / up_t) * 100.0, 1) if up_t > 0 else 0.0,
            "down_accuracy": round((dn_w / dn_t) * 100.0, 1) if dn_t > 0 else 0.0,
            "max_losing_streak": max_loss_streak,
            "uncertainty": uncertainty,
        }

    train_res = eval_range(60, idx1)
    val_res = eval_range(idx1, idx2)
    oos_res = eval_range(idx2, n)
    break_even = round((1.0 / (1.0 + (payout_pct / 100.0))) * 100.0, 2)

    return {
        "pair": pair,
        "timeframe": interval,
        "expiry": expiry,
        "source": meta["source"],
        "payout_assumption": payout_pct,
        "break_even_win_rate": break_even,
        "train": train_res,
        "validation": val_res,
        "out_of_sample": oos_res,
        "note": "Chronological Walk-Forward simulation (uses 1m resolution for expiry evaluation; excludes live news & broker spread). Past performance does not guarantee future results.",
            }           


# ==============================================================================
# WEB UI (PROFESSIONAL DARK DASHBOARD)
# ==============================================================================
HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>TradeSense AI Pro — Binary Analysis Assistant</title>
<script src="https://unpkg.com/lightweight-charts@4.2.1/dist/lightweight-charts.standalone.production.js"></script>
<style>
:root{--bg:#0b0f19;--card:#131a2a;--elev:#1b2438;--border:#24304a;--text:#f1f5f9;--muted:#94a3b8;--accent:#3b82f6;--up:#10b981;--down:#ef4444;--wait:#f59e0b;--gray:#64748b;}
*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--text);padding-bottom:28px;}
.header{display:flex;justify-content:space-between;align-items:center;padding:10px 14px;background:var(--card);border-bottom:1px solid var(--border);}
.brand{font-weight:800;font-size:1.05rem;}.brand span{color:#38bdf8;}
.status-pill{font-size:0.72rem;font-weight:700;padding:4px 8px;border-radius:6px;background:var(--elev);}
.st-live{color:var(--up);}.st-err{color:var(--gray);}
.container{max-width:980px;margin:0 auto;padding:10px;display:flex;flex-direction:column;gap:10px;}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:12px;}
.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;}
select,button{background:var(--elev);color:var(--text);border:1px solid var(--border);padding:8px 10px;border-radius:8px;font-weight:700;font-size:0.85rem;cursor:pointer;}
select{flex:1;min-width:160px;}
.btn-active{background:var(--accent);color:#fff;border-color:var(--accent);}
.btn-green{background:var(--up);color:#fff;border-color:var(--up);}
.sig-box{text-align:center;padding:14px;border-radius:10px;border:2px solid var(--border);}
.sig-UP{background:rgba(16,185,129,0.14);border-color:var(--up);color:var(--up);}
.sig-DOWN{background:rgba(239,68,68,0.14);border-color:var(--down);color:var(--down);}
.sig-WAIT{background:rgba(245,158,11,0.12);border-color:var(--wait);color:var(--wait);}
.sig-UNAVAILABLE{background:rgba(100,116,139,0.15);border-color:var(--gray);color:var(--gray);}
.sig-main{font-size:1.75rem;font-weight:900;margin:4px 0;}
.meta-line{font-size:0.74rem;color:var(--muted);margin-top:4px;}
.warn-box{background:rgba(245,158,11,0.12);border:1px solid var(--wait);color:#fde68a;padding:8px 10px;border-radius:8px;font-size:0.78rem;margin-top:8px;}
.grid-2{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-top:8px;}
.grid-3{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:8px;}
.box{background:var(--elev);padding:8px;border-radius:8px;font-size:0.8rem;text-align:center;}
.box span{display:block;color:var(--muted);font-size:0.68rem;margin-bottom:2px;}
.chart-wrap{height:240px;background:#0e1422;border-radius:10px;overflow:hidden;margin-top:8px;}
#chart{width:100%;height:100%;}
table{width:100%;border-collapse:collapse;font-size:0.75rem;margin-top:8px;}
th,td{padding:6px;border-bottom:1px solid var(--border);text-align:left;}
th{color:var(--muted);}
.hidden{display:none!important;}
</style>
</head>
<body>
<header class="header">
  <div class="brand">TradeSense <span>AI Pro</span></div>
  <div class="row" style="gap:6px;">
    <button id="sndBtn" style="padding:4px 8px;font-size:0.74rem;">🔇 OFF</button>
    <div id="liveBadge" class="status-pill st-err">● CONNECTING</div>
  </div>
</header>

<main class="container">
  <section class="card">
    <div class="row">
      <select id="pairSelect">
        <option value="BTC/USDT">BTC/USDT (Binance Spot 24/7)</option>
        <option value="ETH/USDT">ETH/USDT (Binance Spot 24/7)</option>
        <option value="BNB/USDT">BNB/USDT (Binance Spot 24/7)</option>
        <option value="SOL/USDT">SOL/USDT (Binance Spot 24/7)</option>
        <option value="XRP/USDT">XRP/USDT (Binance Spot 24/7)</option>
        <option value="DOGE/USDT">DOGE/USDT (Binance Spot 24/7)</option>
        <option value="LTC/USDT">LTC/USDT (Binance Spot 24/7)</option>
        <option value="TRX/USDT">TRX/USDT (Binance Spot 24/7)</option>
        <option value="GC=F (Gold Futures)">GC=F — Gold Futures (Not Spot XAU)</option>
        <option value="EUR/USD">EUR/USD (Forex Mon-Fri)</option>
        <option value="GBP/USD">GBP/USD (Forex Mon-Fri)</option>
        <option value="USD/JPY">USD/JPY (Forex Mon-Fri)</option>
        <option value="AUD/USD">AUD/USD (Forex Mon-Fri)</option>
        <option value="USD/CAD">USD/CAD (Forex Mon-Fri)</option>
        <option value="EUR/GBP">EUR/GBP (Forex Mon-Fri)</option>
        <option value="EUR/JPY">EUR/JPY (Forex Mon-Fri)</option>
        <option value="GBP/JPY">GBP/JPY (Forex Mon-Fri)</option>
        <option value="USD/CHF">USD/CHF (Forex Mon-Fri)</option>
      </select>
      <button id="refBtn" class="btn-green">🔄</button>
    </div>
    <div class="row" style="margin-top:8px;">
      <span style="font-size:0.75rem;color:#94a3b8;">Chart TF:</span>
      <button class="tf-btn btn-active" data-tf="1m">1m</button>
      <button class="tf-btn" data-tf="5m">5m</button>
      <button class="tf-btn" data-tf="15m">15m</button>
      <span style="font-size:0.75rem;color:#94a3b8;margin-left:6px;">Expiry:</span>
      <button class="exp-btn btn-active" data-exp="1m">1m</button>
      <button class="exp-btn" data-exp="2m">2m</button>
      <button class="exp-btn" data-exp="3m">3m</button>
      <button class="exp-btn" data-exp="5m">5m</button>
    </div>
    <div class="meta-line" id="sourceLine">Data Source: -- • Last Update: --</div>
  </section>

  <section class="card">
    <div id="sigBox" class="sig-box sig-WAIT">
      <div style="font-size:0.72rem;color:#94a3b8;">CLOSED-CANDLE SIGNAL (NOT GUARANTEED WIN PROBABILITY)</div>
      <div id="sigText" class="sig-main">WAIT ⏸</div>
      <div style="font-size:0.84rem;font-weight:700;">Technical Score: <span id="techScore">0</span>/100 • Bias: <span id="biasText">NEUTRAL</span></div>
      <div id="sigReasons" class="meta-line" style="color:#f1f5f9;margin-top:6px;">Loading analysis...</div>
      <div id="closedMeta" class="meta-line">Closed Candle Ref: --</div>
    </div>
    <div id="warnBox" class="warn-box hidden"></div>

    <div class="grid-3">
      <div class="box"><span>Trend Score</span><strong id="scTrend">--</strong></div>
      <div class="box"><span>Momentum</span><strong id="scMom">--</strong></div>
      <div class="box"><span>Price Action</span><strong id="scPa">--</strong></div>
      <div class="box"><span>Volatility</span><strong id="scVol">--</strong></div>
      <div class="box"><span>MTF Score</span><strong id="scMtf">--</strong></div>
      <div class="box"><span>Data Quality</span><strong id="scDq">--</strong></div>
    </div>

    <div class="grid-2">
      <div class="box"><span>Market Condition</span><strong id="mktCond">--</strong></div>
      <div class="box"><span>Volatility Status</span><strong id="volStat">--</strong></div>
      <div class="box"><span>MTF (Short / Med / High)</span><strong id="mtfStr">--</strong></div>
      <div class="box"><span>MTF Agreement</span><strong id="mtfAgr">--</strong></div>
    </div>
  </section>

  <section class="card">
    <div class="row" style="justify-content:space-between;font-size:0.84rem;">
      <span>Live Forming Price: <strong id="livePrice" style="color:#38bdf8;">--</strong></span>
      <span>Closed Signal Price: <strong id="closedPrice" style="color:#10b981;">--</strong></span>
    </div>
    <div class="chart-wrap"><div id="chart"></div></div>
    <div class="grid-3">
      <div class="box"><span>Support</span><strong id="supVal" style="color:#10b981;">--</strong></div>
      <div class="box"><span>Resistance</span><strong id="resVal" style="color:#ef4444;">--</strong></div>
      <div class="box"><span>Structure</span><strong id="strVal">--</strong></div>
      <div class="box"><span>RSI / StochRSI</span><strong id="rsiVal">--</strong></div>
      <div class="box"><span>ADX / ATR</span><strong id="adxVal">--</strong></div>
      <div class="box"><span>VWAP / MACD</span><strong id="vwapVal">--</strong></div>
    </div>
  </section>

  <section class="card">
    <div class="row" style="justify-content:space-between;">
      <strong style="font-size:0.9rem;">Historical Walk-Forward Backtest</strong>
      <button id="btBtn" class="btn-active">Run Backtest</button>
    </div>
    <div id="btOut" class="meta-line" style="margin-top:8px;">Click "Run Backtest" to evaluate chronological In-Sample & Out-of-Sample accuracy for current asset/TF/expiry.</div>
  </section>

  <section class="card">
    <strong style="font-size:0.9rem;">Recent Signal History (Auto-Evaluated)</strong>
    <div style="overflow-x:auto;">
      <table>
        <thead><tr><th>Asset</th><th>Dir</th><th>TF/Exp</th><th>Entry</th><th>Exit</th><th>Score</th><th>Result</th></tr></thead>
        <tbody id="histBody"><tr><td colspan="7" style="color:#94a3b8;">No directional signals recorded yet.</td></tr></tbody>
      </table>
    </div>
  </section>
</main>

<script>
let pair=localStorage.getItem("ts_pair")||"BTC/USDT";
let tf=localStorage.getItem("ts_tf")||"1m";
let exp=localStorage.getItem("ts_exp")||"1m";
let chart, series, timer, soundOn=false, lastAlertKey="", audioCtx=null;

function playBeep(type){
  try{
    if(!audioCtx) audioCtx=new (window.AudioContext||window.webkitAudioContext)();
    const osc=audioCtx.createOscillator(), g=audioCtx.createGain();
    osc.type="sine"; osc.frequency.value=type==="UP"?880:440;
    g.gain.setValueAtTime(0.25, audioCtx.currentTime);
    g.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime+0.35);
    osc.connect(g); g.connect(audioCtx.destination);
    osc.start(); osc.stop(audioCtx.currentTime+0.35);
  }catch(e){}
}

function initChart(){
  if(chart) return;
  const el=document.getElementById("chart");
  chart=LightweightCharts.createChart(el,{
    layout:{background:{color:"#0e1422"},textColor:"#94a3b8"},
    grid:{vertLines:{color:"rgba(36,48,74,0.35)"},horzLines:{color:"rgba(36,48,74,0.35)"}},
    timeScale:{timeVisible:true},width:el.clientWidth,height:el.clientHeight
  });
  series=chart.addCandlestickSeries({upColor:"#10b981",downColor:"#ef4444",borderUpColor:"#10b981",borderDownColor:"#ef4444",wickUpColor:"#10b981",wickDownColor:"#ef4444"});
  new ResizeObserver(()=>chart.applyOptions({width:el.clientWidth,height:el.clientHeight})).observe(el);
}

async function loadData(){
  try{
    const res=await fetch(`/api/market-data?pair=${encodeURIComponent(pair)}&interval=${encodeURIComponent(tf)}&expiry=${encodeURIComponent(exp)}`);
    const data=await res.json();
    if(!res.ok) throw new Error(data.error||"Data unavailable");

    const badge=document.getElementById("liveBadge");
    badge.textContent="● LIVE DATA"; badge.className="status-pill st-live";
    document.getElementById("sourceLine").textContent=`Source: ${data.meta.source} • Age: ${data.meta.data_age_sec ?? 0}s • Updated: ${new Date().toLocaleTimeString()}`;

    initChart();
    series.setData(data.candles);
    document.getElementById("livePrice").textContent=data.live_price;
    document.getElementById("closedPrice").textContent=data.analysis.closed_candle_price;

    const a=data.analysis;
    const box=document.getElementById("sigBox");
    box.className="sig-box sig-"+a.signal;
    document.getElementById("sigText").textContent=a.signal==="UP"?"UP (CALL) ▲":a.signal==="DOWN"?"DOWN (PUT) ▼":"WAIT (NO TRADE) ⏸";
    document.getElementById("techScore").textContent=a.technical_score;
    document.getElementById("biasText").textContent=a.direction_bias;
    document.getElementById("sigReasons").textContent=a.reasons.join(" • ");
    document.getElementById("closedMeta").textContent=`Closed Candle: ${new Date(a.closed_candle_time*1000).toLocaleTimeString()} • Horizon: ${exp} Expiry`;

    const wb=document.getElementById("warnBox");
    if(a.warnings && a.warnings.length){
      wb.textContent="⚠️ "+a.warnings.join(" | "); wb.classList.remove("hidden");
    }else{ wb.classList.add("hidden"); }

    const s=a.sub_scores;
    document.getElementById("scTrend").textContent=s.trend+"/100";
    document.getElementById("scMom").textContent=s.momentum+"/100";
    document.getElementById("scPa").textContent=s.price_action+"/100";
    document.getElementById("scVol").textContent=s.volatility+"/100";
    document.getElementById("scMtf").textContent=s.mtf+"/100";
    document.getElementById("scDq").textContent=s.data_quality+"/100";

    document.getElementById("mktCond").textContent=a.market_condition;
    document.getElementById("volStat").textContent=a.volatility_status;
    document.getElementById("mtfStr").textContent=`${data.mtf.short} / ${data.mtf.medium} / ${data.mtf.higher}`;
    document.getElementById("mtfAgr").textContent=a.mtf_agreement;

    const ind=a.indicators;
    document.getElementById("supVal").textContent=ind.support;
    document.getElementById("resVal").textContent=ind.resistance;
    document.getElementById("strVal").textContent=ind.structure;
    document.getElementById("rsiVal").textContent=`${ind.rsi} / ${ind.stoch_rsi}`;
    document.getElementById("adxVal").textContent=`${ind.adx} / ${ind.atr}`;
    document.getElementById("vwapVal").textContent=`${ind.vwap} / ${ind.macd}`;

    if(soundOn && (a.signal==="UP" || a.signal==="DOWN")){
      const k=`${pair}_${tf}_${exp}_${a.closed_candle_time}_${a.signal}`;
      if(k!==lastAlertKey){ lastAlertKey=k; playBeep(a.signal); }
    }
    renderHistory(data.history||[]);
  }catch(e){
    const badge=document.getElementById("liveBadge");
    badge.textContent="● UNAVAILABLE"; badge.className="status-pill st-err";
    const box=document.getElementById("sigBox");
    box.className="sig-box sig-UNAVAILABLE";
    document.getElementById("sigText").textContent="DATA UNAVAILABLE";
    document.getElementById("sigReasons").textContent=e.message;
  }
}

function renderHistory(list){
  const tb=document.getElementById("histBody");
  if(!list.length){ tb.innerHTML='<tr><td colspan="7" style="color:#94a3b8;">No directional signals recorded yet.</td></tr>'; return; }
  tb.innerHTML=list.slice(0,15).map(h=>{
    const col=h.outcome==="WIN"?"#10b981":h.outcome==="LOSS"?"#ef4444":"#f59e0b";
    return `<tr><td>${h.asset}</td><td>${h.direction}</td><td>${h.timeframe}/${h.expiry}</td><td>${h.entry_price}</td><td>${h.exit_price??"--"}</td><td>${h.score}</td><td style="color:${col};font-weight:700;">${h.outcome}</td></tr>`;
  }).join("");
}

document.getElementById("btBtn").addEventListener("click",async()=>{
  const out=document.getElementById("btOut");
  out.textContent="Running 3-Fold Walk-Forward backtest (with 1m expiry resolution)...";
  try{
    const res=await fetch(`/api/backtest?pair=${encodeURIComponent(pair)}&interval=${encodeURIComponent(tf)}&expiry=${encodeURIComponent(exp)}`);
    const d=await res.json();
    if(!res.ok) throw new Error(d.error||"Backtest failed");
    const tr=d.train, va=d.validation, oos=d.out_of_sample;
    out.innerHTML=`
      <div class="grid-3" style="margin-bottom:6px;">
        <div class="box"><span>Train (50%)</span><strong>${tr.win_rate}% (${tr.wins}W/${tr.losses}L)</strong></div>
        <div class="box"><span>Validation (25%)</span><strong>${va.win_rate}% (${va.wins}W/${va.losses}L)</strong></div>
        <div class="box"><span>Out-of-Sample (25%)</span><strong>${oos.win_rate}% (${oos.wins}W/${oos.losses}L)</strong></div>
      </div>
      <div class="grid-2" style="margin-bottom:6px;">
        <div class="box"><span>Break-even (${d.payout_assumption}% Payout)</span><strong>${d.break_even_win_rate}%</strong></div>
        <div class="box"><span>OOS UP / DOWN Accuracy</span><strong>${oos.up_accuracy}% / ${oos.down_accuracy}%</strong></div>
        <div class="box"><span>OOS WAIT / Unverifiable</span><strong>${oos.wait_pct}% / ${oos.unverifiable}</strong></div>
        <div class="box"><span>OOS Max Loss Streak / Uncertainty</span><strong>${oos.max_losing_streak} / ${oos.uncertainty}</strong></div>
      </div>
      <div style="color:#fde68a;font-size:0.72rem;">⚠️ ${d.note}</div>`;
  }catch(e){ out.textContent="Error: "+e.message; }
});

  out.textContent="Running chronological walk-forward backtest...";
  try{
    const res=await fetch(`/api/backtest?pair=${encodeURIComponent(pair)}&interval=${encodeURIComponent(tf)}&expiry=${encodeURIComponent(exp)}`);
    const d=await res.json();
    if(!res.ok) throw new Error(d.error||"Backtest failed");
    const oos=d.out_of_sample, ins=d.in_sample;
    out.innerHTML=`
      <div class="grid-2" style="margin-bottom:6px;">
        <div class="box"><span>Out-of-Sample Win Rate (${oos.total_signals} sigs)</span><strong>${oos.win_rate}% (Break-even: ${d.break_even_win_rate}%)</strong></div>
        <div class="box"><span>In-Sample Win Rate (${ins.total_signals} sigs)</span><strong>${ins.win_rate}%</strong></div>
        <div class="box"><span>OOS UP / DOWN Accuracy</span><strong>${oos.up_accuracy}% / ${oos.down_accuracy}%</strong></div>
        <div class="box"><span>OOS WAIT % / Max Loss Streak</span><strong>${oos.wait_pct}% / ${oos.max_losing_streak}</strong></div>
      </div>
      <div style="color:#fde68a;font-size:0.72rem;">⚠️ ${d.note}</div>`;
  }catch(e){ out.textContent="Error: "+e.message; }
});

document.getElementById("sndBtn").addEventListener("click",()=>{
  soundOn=!soundOn;
  const b=document.getElementById("sndBtn");
  b.textContent=soundOn?"🔊 ON":"🔇 OFF";
  b.style.color=soundOn?"#10b981":"#94a3b8";
  if(soundOn) playBeep("UP");
});

const pairEl=document.getElementById("pairSelect");
if([...pairEl.options].some(o=>o.value===pair)) pairEl.value=pair; else pair=pairEl.value;
pairEl.addEventListener("change",e=>{pair=e.target.value;localStorage.setItem("ts_pair",pair);startLoop();});

document.querySelectorAll(".tf-btn").forEach(b=>{
  if(b.dataset.tf===tf){document.querySelectorAll(".tf-btn").forEach(x=>x.classList.remove("btn-active"));b.classList.add("btn-active");}
  b.addEventListener("click",()=>{
    document.querySelectorAll(".tf-btn").forEach(x=>x.classList.remove("btn-active"));
    b.classList.add("btn-active"); tf=b.dataset.tf; localStorage.setItem("ts_tf",tf); startLoop();
  });
});

document.querySelectorAll(".exp-btn").forEach(b=>{
  if(b.dataset.exp===exp){document.querySelectorAll(".exp-btn").forEach(x=>x.classList.remove("btn-active"));b.classList.add("btn-active");}
  b.addEventListener("click",()=>{
    document.querySelectorAll(".exp-btn").forEach(x=>x.classList.remove("btn-active"));
    b.classList.add("btn-active"); exp=b.dataset.exp; localStorage.setItem("ts_exp",exp); startLoop();
  });
});

document.getElementById("refBtn").addEventListener("click",async()=>{
  const b=document.getElementById("refBtn"); b.textContent="⏳"; await loadData(); b.textContent="🔄";
});

function startLoop(){ clearInterval(timer); loadData(); timer=setInterval(loadData, 10000); }
startLoop();
</script>
</body>
</html>"""


# ==============================================================================
# HTTP SERVER HANDLER
# ==============================================================================
RATE_LIMIT = {}

def is_rate_limited(ip, max_req=60, window=60):
    now = time.time()
    hits = [t for t in RATE_LIMIT.get(ip, []) if now - t < window]
    if len(hits) >= max_req:
        RATE_LIMIT[ip] = hits
        return True
    hits.append(now)
    RATE_LIMIT[ip] = hits
    return False
class Handler(BaseHTTPRequestHandler):
    def send_json(self, code, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path.startswith("/api/"):
            client_ip = self.headers.get("X-Forwarded-For", self.client_address[0]).split(",")[0].strip()
            if is_rate_limited(client_ip):
                return self.send_json(429, {"error": "Rate limit exceeded. Please wait a moment."})

        if parsed.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML_PAGE.encode("utf-8"))
            return

        if parsed.path == "/api/market-data":
            pair = qs.get("pair", ["BTC/USDT"])[0]
            interval = qs.get("interval", ["1m"])[0]
            expiry = qs.get("expiry", ["1m"])[0]
            if pair not in CRYPTO_PAIRS and pair not in FOREX_PAIRS:
                return self.send_json(400, {"error": "Invalid trading pair."})
            if interval not in VALID_TIMEFRAMES or expiry not in VALID_EXPIRIES:
                return self.send_json(400, {"error": "Invalid timeframe or expiry."})
            try:
                candles, meta = get_candles(pair, interval, limit=120)
                live_price = candles[-1]["close"]
                closed = [c for c in candles if c.get("is_closed")] or candles[:-1]

                # Multi-Timeframe (Completed candles only)
                tf_s, tf_m, tf_h = MTF_MAP[interval]
                mtf_trends = {"short": get_tf_trend_direction(closed), "medium": "NEUTRAL", "higher": "NEUTRAL"}
                try:
                    c_m, _ = get_candles(pair, tf_m, limit=80)
                    mtf_trends["medium"] = get_tf_trend_direction(c_m[:-1])
                except Exception:
                    pass
                try:
                    c_h, _ = get_candles(pair, tf_h, limit=80)
                    mtf_trends["higher"] = get_tf_trend_direction(c_h[:-1])
                except Exception:
                    pass

                news_info = check_news_risk(pair, blackout_mins=15)
                analysis = evaluate_closed_candles(closed, meta, expiry=expiry, mtf_trends=mtf_trends, news_info=news_info)
                record_and_evaluate_history(pair, interval, expiry, analysis, closed, meta, live_price=live_price)

                return self.send_json(
                    200,
                    {
                        "pair": pair,
                        "interval": interval,
                        "expiry": expiry,
                        "meta": meta,
                        "live_price": live_price,
                        "candles": candles[-90:],
                        "mtf": mtf_trends,
                        "analysis": analysis,
                        "history": get_recent_history(20),
                    },
                )
            except Exception as e:
                return self.send_json(503, {"error": str(e)})

        if parsed.path == "/api/backtest":
            pair = qs.get("pair", ["BTC/USDT"])[0]
            interval = qs.get("interval", ["1m"])[0]
            expiry = qs.get("expiry", ["1m"])[0]
            if pair not in CRYPTO_PAIRS and pair not in FOREX_PAIRS:
                return self.send_json(400, {"error": "Invalid trading pair."})
            if interval not in VALID_TIMEFRAMES or expiry not in VALID_EXPIRIES:
                return self.send_json(400, {"error": "Invalid timeframe or expiry."})
            try:
                result = run_backtest(pair, interval, expiry, payout_pct=82.0)
                return self.send_json(200, result)
            except Exception as e:
                return self.send_json(503, {"error": str(e)})

        self.send_response(404)
        self.end_headers()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"TradeSense AI Pro v2 running on port {port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
