import json
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

CRYPTO_PAIRS = {"BTC/USDT": "BTCUSDT", "ETH/USDT": "ETHUSDT"}
FOREX_PAIRS = {"EUR/USD": "EURUSD=X", "GBP/USD": "GBPUSD=X", "USD/JPY": "JPY=X"}


def calc_ema(values, period):
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = v * k + ema * (1 - k)
    return ema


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


def analyze_candles(candles):
    closes = [c["close"] for c in candles]
    rsi = calc_rsi(closes, 14)
    ema9 = calc_ema(closes, 9)
    ema21 = calc_ema(closes, 21)
    last = candles[-1]
    prev = candles[-2]

    score = 0
    reasons = []

    if ema9 and ema21:
        if ema9 > ema21:
            score += 1
            reasons.append("EMA9 > EMA21 (Uptrend)")
        elif ema9 < ema21:
            score -= 1
            reasons.append("EMA9 < EMA21 (Downtrend)")

    if rsi is not None:
        if rsi < 35:
            score += 1
            reasons.append(f"RSI {rsi} (Oversold / Reversal Up)")
        elif rsi > 65:
            score -= 1
            reasons.append(f"RSI {rsi} (Overbought / Reversal Down)")
        elif 52 <= rsi <= 65:
            score += 1
            reasons.append(f"RSI {rsi} (Bullish Momentum)")
        elif 35 <= rsi <= 48:
            score -= 1
            reasons.append(f"RSI {rsi} (Bearish Momentum)")

    if last["close"] > last["open"] and last["close"] > prev["close"]:
        score += 1
        reasons.append("Strong Green Candle")
    elif last["close"] < last["open"] and last["close"] < prev["close"]:
        score -= 1
        reasons.append("Strong Red Candle")

    if score >= 2:
        signal = "UP"
    elif score <= -2:
        signal = "DOWN"
    else:
        signal = "WAIT"

    return {
        "signal": signal,
        "rsi": rsi if rsi is not None else "--",
        "ema9": round(ema9, 5) if ema9 else "--",
        "ema21": round(ema21, 5) if ema21 else "--",
        "reasons": reasons,
    }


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
                return [{"time": int(x[0]) // 1000, "open": float(x[1]), "high": float(x[2]), "low": float(x[3]), "close": float(x[4])} for x in raw]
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
        candles = []
        for i in range(len(ts)):
            o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
            if None not in (o, h, l, c) and h >= l:
                candles.append({"time": int(ts[i]), "open": round(o, 5), "high": round(h, 5), "low": round(l, 5), "close": round(c, 5)})
        if len(candles) < 25:
            raise RuntimeError("Forex market closed (Weekend). Try BTC/USDT or ETH/USDT.")
        return candles[-100:]
    raise RuntimeError("Unsupported pair.")


HTML_PAGE = """<!DOCTYPE html>
<html lang="bn">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>TradeSense AI — Live Signal Bot</title>
<script src="https://unpkg.com/lightweight-charts@4.2.1/dist/lightweight-charts.standalone.production.js"></script>
<style>
:root{--bg:#0b0f19;--card:#131a2a;--elev:#1b2438;--border:#24304a;--text:#f1f5f9;--muted:#94a3b8;--accent:#3b82f6;--up:#10b981;--down:#ef4444;--wait:#f59e0b;}
*{box-sizing:border-box;margin:0;padding:0;}
body{font-family:sans-serif;background:var(--bg);color:var(--text);padding-bottom:24px;}
.header{display:flex;justify-content:space-between;align-items:center;padding:12px 16px;background:var(--card);border-bottom:1px solid var(--border);}
.brand{font-weight:700;font-size:1.1rem;}.brand span{color:#38bdf8;}
.live-dot{font-size:0.75rem;color:var(--up);font-weight:700;}
.container{max-width:960px;margin:0 auto;padding:12px;display:flex;flex-direction:column;gap:12px;}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px;}
.controls{display:flex;flex-wrap:wrap;gap:10px;}
select{flex:1;background:var(--elev);color:var(--text);border:1px solid var(--border);padding:10px;border-radius:8px;font-weight:700;font-size:0.95rem;}
.tf-row{display:flex;gap:6px;flex:1;}
.tf-btn{flex:1;padding:10px;background:var(--elev);color:var(--muted);border:1px solid var(--border);border-radius:8px;font-weight:700;cursor:pointer;}
.tf-btn.active{background:var(--accent);color:#fff;border-color:var(--accent);}
.sig-box{text-align:center;padding:18px;border-radius:10px;border:2px solid var(--border);transition:0.2s;}
.sig-UP{background:rgba(16,185,129,0.15);border-color:var(--up);color:var(--up);}
.sig-DOWN{background:rgba(239,68,68,0.15);border-color:var(--down);color:var(--down);}
.sig-WAIT{background:rgba(245,158,11,0.15);border-color:var(--wait);color:var(--wait);}
.sig-main{font-size:2rem;font-weight:900;letter-spacing:1px;}
.sig-sub{font-size:0.82rem;color:var(--text);margin-top:6px;}
.ind-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:10px;text-align:center;}
.ind-item{background:var(--elev);padding:8px;border-radius:8px;font-size:0.8rem;}
.ind-item span{display:block;color:var(--muted);font-size:0.7rem;}
.price-bar{display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;font-size:0.9rem;}
.chart-wrap{position:relative;height:280px;background:#0e1422;border-radius:10px;overflow:hidden;}
#chart{width:100%;height:100%;}
.err{color:var(--down);text-align:center;padding:10px;font-size:0.85rem;}
.hidden{display:none!important;}
</style>
</head>
<body>
<header class="header">
  <div class="brand">TradeSense <span>AI</span></div>
  <div class="live-dot" id="liveStatus">● LIVE (3s)</div>
</header>
<main class="container">
  <section class="card controls">
    <select id="pairSelect">
      <option value="BTC/USDT">BTC/USDT (24/7 Live)</option>
      <option value="ETH/USDT">ETH/USDT (24/7 Live)</option>
      <option value="EUR/USD">EUR/USD (Mon-Fri)</option>
      <option value="GBP/USD">GBP/USD (Mon-Fri)</option>
      <option value="USD/JPY">USD/JPY (Mon-Fri)</option>
    </select>
    <div class="tf-row">
      <button class="tf-btn active" data-tf="1m">1m</button>
      <button class="tf-btn" data-tf="5m">5m</button>
      <button class="tf-btn" data-tf="15m">15m</button>
    </div>
  </section>

  <section class="card">
    <div id="sigBox" class="sig-box sig-WAIT">
      <div style="font-size:0.72rem;color:#94a3b8;">LIVE SIGNAL</div>
      <div id="sigText" class="sig-main">WAIT</div>
      <div id="sigReason" class="sig-sub">অ্যানালাইসিস হচ্ছে...</div>
    </div>
    <div class="ind-grid">
      <div class="ind-item"><span>RSI (14)</span><strong id="rsiVal">--</strong></div>
      <div class="ind-item"><span>EMA (9)</span><strong id="ema9Val">--</strong></div>
      <div class="ind-item"><span>EMA (21)</span><strong id="ema21Val">--</strong></div>
    </div>
  </section>

  <section class="card">
    <div class="price-bar">
      <span>Live Price: <strong id="livePrice" style="color:#38bdf8;">--</strong></span>
      <span id="updateTime" style="color:#94a3b8;font-size:0.78rem;">--</span>
    </div>
    <div id="errBox" class="err hidden"></div>
    <div class="chart-wrap"><div id="chart"></div></div>
  </section>
</main>
<script>
let pair="BTC/USDT", tf="1m", chart, series, timer;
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
    document.getElementById("sigText").textContent=a.signal==="UP"?"UP (CALL) ▲":a.signal==="DOWN"?"DOWN (PUT) ▼":"WAIT ⏸";
    document.getElementById("sigReason").textContent=a.reasons.join(" • ")||"মার্কেট নিরপেক্ষ";
    document.getElementById("rsiVal").textContent=a.rsi;
    document.getElementById("ema9Val").textContent=a.ema9;
    document.getElementById("ema21Val").textContent=a.ema21;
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
document.getElementById("pairSelect").addEventListener("change",e=>{pair=e.target.value;startLoop();});
document.querySelectorAll(".tf-btn").forEach(b=>b.addEventListener("click",()=>{
  document.querySelectorAll(".tf-btn").forEach(x=>x.classList.remove("active"));
  b.classList.add("active"); tf=b.dataset.tf; startLoop();
}));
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
                analysis = analyze_candles(candles)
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
    import os
    port = int(os.environ.get("PORT", 8000))
    print(f"TradeSense AI Live Signal Bot running on port {port}")
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()
