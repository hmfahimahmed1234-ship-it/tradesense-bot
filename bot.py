import json
import math
import time
from datetime import datetime, timezone
import os
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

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
    "XAU/USD (Gold)": "GC=F",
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


def calc_ema_series(values, period):
    if len(values) < period:
        return []
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    series = [ema]
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
        series.append(ema)
    return series


def calc_rsi(closes, period=14):
    if len(closes) <= period:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 2)


def calc_macd(closes):
    if len(closes) < 35:
        return None, None, None
    ema12 = calc_ema_series(closes, 12)
    ema26 = calc_ema_series(closes, 26)
    offset = len(ema12) - len(ema26)
    macd_line = [ema12[i + offset] - ema26[i] for i in range(len(ema26))]
    signal_line = calc_ema_series(macd_line, 9)
    if not signal_line:
        return None, None, None
    m_val = macd_line[-1]
    s_val = signal_line[-1]
    return m_val, s_val, m_val - s_val


def calc_bollinger(closes, period=20, mult=2.0):
    if len(closes) < period:
        return None, None, None
    window = closes[-period:]
    mid = sum(window) / period
    variance = sum((x - mid) ** 2 for x in window) / period
    std = math.sqrt(variance)
    return mid + mult * std, mid, mid - mult * std


def calc_support_resistance(candles, lookback=60):
    recent = candles[-lookback:] if len(candles) >= lookback else candles
    swing_highs = []
    swing_lows = []
    for i in range(2, len(recent) - 2):
        h = recent[i]["high"]
        l = recent[i]["low"]
        if h > recent[i-1]["high"] and h > recent[i-2]["high"] and h > recent[i+1]["high"] and h > recent[i+2]["high"]:
            swing_highs.append(h)
        if l < recent[i-1]["low"] and l < recent[i-2]["low"] and l < recent[i+1]["low"] and l < recent[i+2]["low"]:
            swing_lows.append(l)
    resistance = max(swing_highs[-3:]) if swing_highs else max(c["high"] for c in recent)
    support = min(swing_lows[-3:]) if swing_lows else min(c["low"] for c in recent)
    return round(support, 5), round(resistance, 5)


def get_htf_trend(pair, interval):
    htf_map = {"1m": "5m", "5m": "15m", "15m": "1h"}
    htf = htf_map.get(interval, "5m")
    try:
        htf_candles = get_candles(pair, htf)
        closes = [c["close"] for c in htf_candles]
        ema9 = calc_ema_series(closes, 9)
        ema21 = calc_ema_series(closes, 21)
        if ema9 and ema21:
            if ema9[-1] > ema21[-1]:
                return "UP"
            elif ema9[-1] < ema21[-1]:
                return "DOWN"
    except Exception:
        pass
    return "NEUTRAL"


def analyze_candles(candles, htf_trend="NEUTRAL"):
    closes = [c["close"] for c in candles]
    last = candles[-1]
    prev = candles[-2]
    price = last["close"]

    ema9_s = calc_ema_series(closes, 9)
    ema21_s = calc_ema_series(closes, 21)
    ema50_s = calc_ema_series(closes, 50)
    ema9 = ema9_s[-1] if ema9_s else None
    ema21 = ema21_s[-1] if ema21_s else None
    ema50 = ema50_s[-1] if ema50_s else None

    rsi = calc_rsi(closes, 14)
    macd_val, macd_sig, macd_hist = calc_macd(closes)
    bb_up, bb_mid, bb_low = calc_bollinger(closes, 20, 2.0)
    support, resistance = calc_support_resistance(candles, 60)

    up_score = 0
    down_score = 0
    reasons = []

    # 1. EMA Trend (20 pts)
    if ema9 and ema21 and ema50:
        if ema9 > ema21 > ema50:
            up_score += 20
            reasons.append("Strong Uptrend (EMA 9>21>50)")
        elif ema9 < ema21 < ema50:
            down_score += 20
            reasons.append("Strong Downtrend (EMA 9<21<50)")
        elif ema9 > ema21:
            up_score += 12
            reasons.append("Mild Uptrend (EMA 9>21)")
        elif ema9 < ema21:
            down_score += 12
            reasons.append("Mild Downtrend (EMA 9<21)")

    # 2. Support & Resistance Zone (20 pts)
    rng = resistance - support
    if rng > 0:
        pos = (price - support) / rng
        if pos <= 0.18:
            up_score += 20
            reasons.append(f"At Support Zone ({support})")
        elif pos >= 0.82:
            down_score += 20
            reasons.append(f"At Resistance Zone ({resistance})")
        elif 0.50 < pos < 0.82:
            up_score += 8
        elif 0.18 < pos < 0.50:
            down_score += 8

    # 3. RSI 14 (20 pts)
    if rsi is not None:
        if rsi <= 32:
            up_score += 20
            reasons.append(f"RSI {rsi} (Oversold Bounce)")
        elif rsi >= 68:
            down_score += 20
            reasons.append(f"RSI {rsi} (Overbought Drop)")
        elif 52 <= rsi < 68:
            up_score += 14
            reasons.append(f"RSI {rsi} (Bullish Power)")
        elif 32 < rsi <= 48:
            down_score += 14
            reasons.append(f"RSI {rsi} (Bearish Power)")

    # 4. Bollinger Bands (15 pts)
    if bb_up and bb_mid and bb_low:
        if price <= bb_low:
            up_score += 15
            reasons.append("Touched Lower BB (Reversal Up)")
        elif price >= bb_up:
            down_score += 15
            reasons.append("Touched Upper BB (Reversal Down)")
        elif price > bb_mid:
            up_score += 10
        elif price < bb_mid:
            down_score += 10

    # 5. MACD (15 pts)
    if macd_hist is not None:
        if macd_val > macd_sig and macd_hist > 0:
            up_score += 15
            reasons.append("MACD Bullish Cross")
        elif macd_val < macd_sig and macd_hist < 0:
            down_score += 15
            reasons.append("MACD Bearish Cross")

    # 6. Advanced Price Action, Pullback & Breakout (Step 2)
    body = abs(last["close"] - last["open"])
    prev_body = abs(prev["close"] - prev["open"])
    c_range = last["high"] - last["low"]
    upper_wick = last["high"] - max(last["open"], last["close"])
    lower_wick = min(last["open"], last["close"]) - last["low"]

    # 6a. Candlestick Patterns (Pin Bar, Hammer, Shooting Star, Doji, Engulfing)
    if c_range > 0:
        if body <= c_range * 0.15:
            up_score = max(0, up_score - 10)
            down_score = max(0, down_score - 10)
            reasons.append("Doji Candle (Wait)")
        elif lower_wick >= body * 2.0 and upper_wick <= body * 0.6:
            up_score += 15
            reasons.append("Hammer / Bullish Pin Bar ▲")
        elif upper_wick >= body * 2.0 and lower_wick <= body * 0.6:
            down_score += 15
            reasons.append("Shooting Star / Bearish Pin ▼")
        elif last["close"] > last["open"]:
            if prev["close"] < prev["open"] and body > prev_body:
                up_score += 12
                reasons.append("Bullish Engulfing ▲")
            elif last["close"] > prev["close"]:
                up_score += 6
        elif last["close"] < last["open"]:
            if prev["close"] > prev["open"] and body > prev_body:
                down_score += 12
                reasons.append("Bearish Engulfing ▼")
            elif last["close"] < prev["close"]:
                down_score += 6

    # 6b. Zone Breakout vs Bounce Check (Last 24 candles)
    if len(candles) >= 26 and c_range > 0:
        prev_res = max(c["high"] for c in candles[-25:-1])
        prev_sup = min(c["low"] for c in candles[-25:-1])
        if last["close"] > prev_res and body >= c_range * 0.55:
            up_score += 15
            down_score = max(0, down_score - 15)
            reasons.append("Resistance Breakout ▲")
        elif last["close"] < prev_sup and body >= c_range * 0.55:
            down_score += 15
            up_score = max(0, up_score - 15)
            reasons.append("Support Breakout ▼")

    # 6c. Pullback / Exhaustion Filter (4 consecutive same-color candles)
    if len(candles) >= 4:
        last4 = candles[-4:]
        if all(c["close"] > c["open"] for c in last4):
            up_score = max(0, up_score - 15)
            reasons.append("4 Green Candles (Pullback Risk)")
        elif all(c["close"] < c["open"] for c in last4):
            down_score = max(0, down_score - 15)
            reasons.append("4 Red Candles (Pullback Risk)")
    # 6d. Volume Confirmation Filter (Step 3)
    if len(candles) >= 12:
        prev_vols = [c.get("volume", 0.0) for c in candles[-11:-1]]
        avg_vol = sum(prev_vols) / len(prev_vols)
        curr_vol = last.get("volume", 0.0)
        if avg_vol > 0:
            if curr_vol >= avg_vol * 1.3:
                if last["close"] > last["open"]:
                    up_score += 10
                    reasons.append("High Buy Volume ▲")
                elif last["close"] < last["open"]:
                    down_score += 10
                    reasons.append("High Sell Volume ▼")
            elif curr_vol < avg_vol * 0.5:
                up_score = max(0, up_score - 8)
                down_score = max(0, down_score - 8)
                reasons.append("Low Volume (Weak Move)")
    # 6e. SMC Break of Structure (BOS) (Step 4)
    if len(candles) >= 20:
        recent_sw_h = []
        recent_sw_l = []
        for i in range(len(candles) - 18, len(candles) - 3):
            if candles[i]["high"] > candles[i-1]["high"] and candles[i]["high"] > candles[i+1]["high"]:
                recent_sw_h.append(candles[i]["high"])
            if candles[i]["low"] < candles[i-1]["low"] and candles[i]["low"] < candles[i+1]["low"]:
                recent_sw_l.append(candles[i]["low"])
        if recent_sw_h and last["close"] > recent_sw_h[-1] and prev["close"] <= recent_sw_h[-1]:
            up_score += 12
            reasons.append("SMC Bullish BOS ▲")
        elif recent_sw_l and last["close"] < recent_sw_l[-1] and prev["close"] >= recent_sw_l[-1]:
            down_score += 12
            reasons.append("SMC Bearish BOS ▼")            
    # 7. Multi-Timeframe (MTF) Trend Filter
    # 7. Multi-Timeframe (MTF) Smart Confirmation Filter
    if up_score > down_score and up_score >= 60:
        if htf_trend == "UP":
            up_score += 5
            reasons.append("5m Supports UP ✓")
        elif htf_trend == "DOWN":
            up_score = max(0, up_score - 10)
            reasons.append("5m Opposes UP (Caution)")
    elif down_score > up_score and down_score >= 60:
        if htf_trend == "DOWN":
            down_score += 5
            reasons.append("5m Supports DOWN ✓")
        elif htf_trend == "UP":
            down_score = max(0, down_score - 10)
            reasons.append("5m Opposes DOWN (Caution)")
    up_score = min(up_score, 100)
    down_score = min(down_score, 100)

    if up_score >= 80 and up_score > down_score:
        signal = "UP"
        confidence = up_score
    elif down_score >= 80 and down_score > up_score:
        signal = "DOWN"
        confidence = down_score
    else:
        signal = "WAIT"
        confidence = max(up_score, down_score)

    return {
        "signal": signal,
        "confidence": confidence,
        "up_score": up_score,
        "down_score": down_score,
        "rsi": rsi if rsi is not None else "--",
        "support": support,
        "resistance": resistance,
        "macd": "Bullish" if (macd_hist and macd_hist > 0) else "Bearish" if (macd_hist and macd_hist < 0) else "Neutral",
        "reasons": reasons[:6],
    }

NEWS_CACHE = {"ts": 0, "data": []}

def check_high_impact_news(pair):
    now = time.time()
    if now - NEWS_CACHE["ts"] > 3600:
        try:
            NEWS_CACHE["data"] = fetch_json("https://nfs.faireconomy.media/ff_calendar_thisweek.json")
            NEWS_CACHE["ts"] = now
        except Exception:
            return None
    currencies = []
    for cur in ("USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF"):
        if cur in pair:
            currencies.append(cur)
    if "USDT" in pair or "XAU" in pair:
        if "USD" not in currencies:
            currencies.append("USD")
    now_dt = datetime.now(timezone.utc)
    for ev in NEWS_CACHE["data"]:
        if ev.get("impact") == "High" and ev.get("country") in currencies:
            try:
                ev_dt = datetime.fromisoformat(ev["date"]).astimezone(timezone.utc)
                if abs((now_dt - ev_dt).total_seconds()) <= 900:
                    return f"{ev.get('country')} - {ev.get('title', 'News')}"
            except Exception:
                continue
    return None
def fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_candles(pair, interval):
    if pair in CRYPTO_PAIRS:
        sym = CRYPTO_PAIRS[pair]
        for base in ("https://api.binance.com", "https://data-api.binance.vision"):
            try:
                raw = fetch_json(f"{base}/api/v3/klines?symbol={sym}&interval={interval}&limit=100")
                return [
                    {
                        "time": int(x[0]) // 1000,
                        "open": float(x[1]),
                        "high": float(x[2]),
                        "low": float(x[3]),
                        "close": float(x[4]),
                        "volume": float(x[5]),
                    }
                    for x in raw
                ]
            except Exception:
                continue
        raise RuntimeError("Binance Spot data unavailable.")
    elif pair in FOREX_PAIRS:
        ticker = FOREX_PAIRS[pair]
        rng = "1d" if interval == "1m" else "5d"
        data = fetch_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval={interval}&range={rng}")
        res = data["chart"]["result"][0]
        ts = res.get("timestamp", [])
        q = res["indicators"]["quote"][0]
        vols = q.get("volume", [])
        candles = []
        for i in range(len(ts)):
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
            v = float(vols[i]) if i < len(vols) and vols[i] is not None else 0.0
            if None not in (o, h, l, c) and h >= l:
                candles.append(
                    {
                        "time": int(ts[i]),
                        "open": round(o, 5),
                        "high": round(h, 5),
                        "low": round(l, 5),
                        "close": round(c, 5),
                        "volume": v,
                    }
        )
        if len(candles) < 35:
            raise RuntimeError("Forex market closed (Weekend). Try BTC/USDT or ETH/USDT.")
        return candles[-100:]
    raise RuntimeError("Unsupported pair.")


HTML_PAGE = """<!DOCTYPE html>
<html lang="bn">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>TradeSense AI Pro — 80%+ Signal Bot</title>
<script src="https://unpkg.com/lightweight-charts@4.2.1/dist/lightweight-charts.standalone.production.js"></script>
<style>
:root{--bg:#0b0f19;--card:#131a2a;--elev:#1b2438;--border:#24304a;--text:#f1f5f9;--muted:#94a3b8;--accent:#3b82f6;--up:#10b981;--down:#ef4444;--wait:#f59e0b;}
*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:sans-serif;background:var(--bg);color:var(--text);padding-bottom:20px;}
.header{display:flex;justify-content:space-between;align-items:center;padding:10px 14px;background:var(--card);border-bottom:1px solid var(--border);}
.brand{font-weight:700;font-size:1.05rem;}.brand span{color:#38bdf8;}
.live-dot{font-size:0.75rem;color:var(--up);font-weight:700;}
.container{max-width:960px;margin:0 auto;padding:10px;display:flex;flex-direction:column;gap:10px;}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:12px;}
.controls{display:flex;flex-wrap:wrap;gap:8px;}
select{flex:1;background:var(--elev);color:var(--text);border:1px solid var(--border);padding:9px;border-radius:8px;font-weight:700;font-size:0.9rem;}
.tf-row{display:flex;gap:6px;flex:1;}
.tf-btn{flex:1;padding:9px;background:var(--elev);color:var(--muted);border:1px solid var(--border);border-radius:8px;font-weight:700;cursor:pointer;}
.tf-btn.active{background:var(--accent);color:#fff;border-color:var(--accent);}
.sig-box{text-align:center;padding:14px;border-radius:10px;border:2px solid var(--border);}
.sig-UP{background:rgba(16,185,129,0.16);border-color:var(--up);color:var(--up);}
.sig-DOWN{background:rgba(239,68,68,0.16);border-color:var(--down);color:var(--down);}
.sig-WAIT{background:rgba(245,158,11,0.14);border-color:var(--wait);color:var(--wait);}
.sig-main{font-size:1.8rem;font-weight:900;letter-spacing:0.5px;}
.conf-row{display:flex;justify-content:center;gap:14px;margin-top:6px;font-size:0.82rem;font-weight:700;}
.sig-sub{font-size:0.78rem;color:var(--text);margin-top:6px;line-height:1.4;}
.ind-grid{display:grid;grid-template-columns:repeat(2,1fr);gap:8px;margin-top:10px;text-align:center;}
.ind-item{background:var(--elev);padding:8px;border-radius:8px;font-size:0.82rem;}
.ind-item span{display:block;color:var(--muted);font-size:0.7rem;margin-bottom:2px;}
.price-bar{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;font-size:0.88rem;}
.chart-wrap{position:relative;height:240px;background:#0e1422;border-radius:10px;overflow:hidden;}
#chart{width:100%;height:100%;}
.err{color:var(--down);text-align:center;padding:8px;font-size:0.82rem;}
.hidden{display:none!important;}
</style>
</head>
<body>
<header class="header">
  <div class="brand">TradeSense <span>AI Pro</span></div>
  <div style="display:flex;align-items:center;gap:8px;">
    <button id="sndBtn" style="background:#1b2438;color:#94a3b8;border:1px solid #24304a;padding:4px 8px;border-radius:6px;font-size:0.75rem;font-weight:700;cursor:pointer;">🔇 OFF</button>
    <div class="live-dot">● LIVE</div>
  </div>
</header>
<main class="container">
  <section class="card controls">
    <select id="pairSelect">
      <option value="BTC/USDT">BTC/USDT (24/7 Live)</option>
      <option value="ETH/USDT">ETH/USDT (24/7 Live)</option>
      <option value="BNB/USDT">BNB/USDT (24/7 Live)</option>
      <option value="SOL/USDT">SOL/USDT (24/7 Live)</option>
      <option value="XRP/USDT">XRP/USDT (24/7 Live)</option>
      <option value="DOGE/USDT">DOGE/USDT (24/7 Live)</option>
      <option value="LTC/USDT">LTC/USDT (24/7 Live)</option>
      <option value="TRX/USDT">TRX/USDT (24/7 Live)</option>
      <option value="XAU/USD (Gold)">XAU/USD — Gold (Mon-Fri)</option>
      <option value="EUR/USD">EUR/USD (Mon-Fri)</option>
      <option value="GBP/USD">GBP/USD (Mon-Fri)</option>
      <option value="USD/JPY">USD/JPY (Mon-Fri)</option>
      <option value="AUD/USD">AUD/USD (Mon-Fri)</option>
      <option value="USD/CAD">USD/CAD (Mon-Fri)</option>
      <option value="EUR/GBP">EUR/GBP (Mon-Fri)</option>
      <option value="EUR/JPY">EUR/JPY (Mon-Fri)</option>
      <option value="GBP/JPY">GBP/JPY (Mon-Fri)</option>
      <option value="USD/CHF">USD/CHF (Mon-Fri)</option>
    </select>
    <div class="tf-row">
      <button class="tf-btn active" data-tf="1m">1m</button>
      <button class="tf-btn" data-tf="5m">5m</button>
      <button class="tf-btn" data-tf="15m">15m</button>
      <button id="refBtn" class="tf-btn" style="background:#10b981;color:#fff;border-color:#10b981;">🔄</button>
    </div>
  </section>

  <section class="card">
    <div id="sigBox" class="sig-box sig-WAIT">
      <div style="font-size:0.7rem;color:#94a3b8;">80%+ CONFIRMATION ENGINE</div>
      <div id="sigText" class="sig-main">WAIT ⏸</div>
      <div class="conf-row">
        <span style="color:#10b981;">UP: <span id="upPct">0</span>%</span>
        <span style="color:#ef4444;">DOWN: <span id="dnPct">0</span>%</span>
      </div>
      <div id="sigReason" class="sig-sub">অ্যানালাইসিস হচ্ছে...</div>
    </div>
    <div class="ind-grid">
      <div class="ind-item"><span>Support Zone</span><strong id="supVal" style="color:#10b981;">--</strong></div>
      <div class="ind-item"><span>Resistance Zone</span><strong id="resVal" style="color:#ef4444;">--</strong></div>
      <div class="ind-item"><span>RSI (14)</span><strong id="rsiVal">--</strong></div>
      <div class="ind-item"><span>MACD Trend</span><strong id="macdVal">--</strong></div>
    </div>
  </section>

  <section class="card">
    <div class="price-bar">
      <span>Live Price: <strong id="livePrice" style="color:#38bdf8;">--</strong></span>
      <span id="updateTime" style="color:#94a3b8;font-size:0.75rem;">--</span>
    </div>
    <div id="errBox" class="err hidden"></div>
    <div class="chart-wrap"><div id="chart"></div></div>
  </section>
</main>
<script>
let pair=localStorage.getItem("ts_pair")||"BTC/USDT", tf=localStorage.getItem("ts_tf")||"1m", chart, series, timer;
let soundOn=false, lastAlertKey="", audioCtx=null;
function playBeep(type){
  try{
    if(!audioCtx) audioCtx=new (window.AudioContext||window.webkitAudioContext)();
    const osc=audioCtx.createOscillator(), gain=audioCtx.createGain();
    osc.type="sine"; osc.frequency.value=type==="UP"?880:440;
    gain.gain.setValueAtTime(0.25, audioCtx.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime+0.4);
    osc.connect(gain); gain.connect(audioCtx.destination);
    osc.start(); osc.stop(audioCtx.currentTime+0.4);
  }catch(e){}
}
document.getElementById("sndBtn").addEventListener("click",()=>{
  soundOn=!soundOn;
  const b=document.getElementById("sndBtn");
  b.textContent=soundOn?"🔊 ON":"🔇 OFF";
  b.style.color=soundOn?"#10b981":"#94a3b8";
  if(soundOn) playBeep("UP");
});
function initChart(){
  if(chart) return;
  const el=document.getElementById("chart");
  chart=LightweightCharts.createChart(el,{layout:{background:{color:"#0e1422"},textColor:"#94a3b8"},grid:{vertLines:{color:"rgba(36,48,74,0.35)"},horzLines:{color:"rgba(36,48,74,0.35)"}},timeScale:{timeVisible:true},width:el.clientWidth,height:el.clientHeight});
  series=chart.addCandlestickSeries({upColor:"#10b981",downColor:"#ef4444",borderUpColor:"#10b981",borderDownColor:"#ef4444",wickUpColor:"#10b981",wickDownColor:"#ef4444"});
  new ResizeObserver(()=>chart.applyOptions({width:el.clientWidth,height:el.clientHeight})).observe(el);
}
async function loadData(){
  try{
    const res=await fetch(`/api/market-data?pair=${encodeURIComponent(pair)}&interval=${encodeURIComponent(tf)}`);
    const data=await res.json();
    if(!res.ok) throw new Error(data.error||"Data error");
    document.getElementById("errBox").classList.add("hidden");
    initChart();
    series.setData(data.candles);
    const last=data.candles[data.candles.length-1];
    document.getElementById("livePrice").textContent=last.close;
    document.getElementById("updateTime").textContent=new Date().toLocaleTimeString();

    const a=data.analysis;
    const box=document.getElementById("sigBox");
    box.className="sig-box sig-"+a.signal;
    document.getElementById("sigText").textContent=a.signal==="UP"?"UP (CALL) ▲ "+a.confidence+"%":a.signal==="DOWN"?"DOWN (PUT) ▼ "+a.confidence+"%":"WAIT ⏸";
    document.getElementById("upPct").textContent=a.up_score;
    document.getElementById("dnPct").textContent=a.down_score;
    document.getElementById("sigReason").textContent=a.reasons.join(" • ")||"৮০% কনফার্মেশনের জন্য অপেক্ষা করুন";
    document.getElementById("supVal").textContent=a.support;
    document.getElementById("resVal").textContent=a.resistance;
    document.getElementById("rsiVal").textContent=a.rsi;
    document.getElementById("macdVal").textContent=a.macd;
    if(soundOn && (a.signal==="UP" || a.signal==="DOWN")){
      const alertKey=pair+"_"+tf+"_"+last.time+"_"+a.signal;
      if(alertKey!==lastAlertKey){ lastAlertKey=alertKey; playBeep(a.signal); }
    }
  }catch(e){
    document.getElementById("errBox").textContent=e.message;
    document.getElementById("errBox").classList.remove("hidden");
  }
}
function startLoop(){
  clearInterval(timer);
  loadData();
  timer=setInterval(loadData, 3000);
}
const pairEl=document.getElementById("pairSelect");
pairEl.value=pair;
pairEl.addEventListener("change",e=>{pair=e.target.value;localStorage.setItem("ts_pair",pair);startLoop();});
document.querySelectorAll(".tf-btn[data-tf]").forEach(b=>{
  if(b.dataset.tf===tf){document.querySelectorAll(".tf-btn[data-tf]").forEach(x=>x.classList.remove("active"));b.classList.add("active");}
  b.addEventListener("click",()=>{
    document.querySelectorAll(".tf-btn[data-tf]").forEach(x=>x.classList.remove("active"));
    b.classList.add("active"); tf=b.dataset.tf; localStorage.setItem("ts_tf",tf); startLoop();
  });
});
document.getElementById("refBtn").addEventListener("click",async()=>{
  const btn=document.getElementById("refBtn");
  btn.textContent="⏳"; await loadData(); btn.textContent="🔄";
});
startLoop();
</script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML_PAGE.encode("utf-8"))
        elif parsed.path == "/api/market-data":
            qs = parse_qs(parsed.query)
            pair = qs.get("pair", ["BTC/USDT"])[0]
            interval = qs.get("interval", ["1m"])[0]
            try:
                candles = get_candles(pair, interval)
                htf_trend = get_htf_trend(pair, interval)
                analysis = analyze_candles(candles, htf_trend)
                news_alert = check_high_impact_news(pair)
                if news_alert:
                    analysis["signal"] = "WAIT"
                    analysis["reasons"].insert(0, f"⚠️ High Impact News: {news_alert}")
                body = json.dumps({"pair": pair, "interval": interval, "candles": candles, "analysis": analysis}).encode("utf-8")
                self.send_response(200)
            except Exception as e:
                body = json.dumps({"error": str(e)}).encode("utf-8")
                self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    print(f"TradeSense AI Pro running on port {port}")
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()
