"""
AI Trend Bot — Hyperliquid (BTC / ETH) — BOT A ONLY (Bot B removed) — NO TRADINGVIEW
The bot downloads Hyperliquid candles and calculates the indicators itself.
UptimeRobot opens /manage every 5 minutes: that runs the trailing AND checks
if a new 3h candle has closed (if yes, it runs the strategy).
Telegram messages are sent directly by this app (🅰️).

Strategy: 5 votes (EMA20/50, EMA50/100, MACD, RSI, volume).
TIERED VOLATILITY — the wilder the market, the stronger the signal required:
  BTC: atr% <= 1.6 -> need 3/5 | <= 1.8 -> need 4/5 | <= 2.0 -> need 5/5 | above -> skip
  ETH: atr% <= 1.8 -> need 3/5 | <= 2.1 -> need 4/5 | <= 2.3 -> need 5/5 | above -> skip
Support / resistance (lowest low / highest high of the last 7 days of 3h candles):
  - BLOCK a SHORT too close to support, and a LONG too close to resistance.
  - BLOCK a SHORT when RSI < 38, and a LONG when RSI > 62 (don't chase).
  - BOUNCE: at a STRONG support (touched 2+ times) the bot goes LONG if the
    3h candle tested it and closed in its upper half (buyers stepped in).
    Mirror: SHORT at a strong resistance. Stop-loss just beyond the level.
Size:   $250 collateral (3 votes), $300 (4 votes), $400 (5/5). Bounce $200. 10x isolated.
Exits:  TP +4% | SL -3% | trailing (BTC +1.2%, ETH +1.5%, then give back 0.7%).
Guard:  cooldown 2h + re-entry distance.
Telegram: send /balance to get this wallet's balance + 30-day PnL.
          After deploying, open /setup-telegram once.
"""
import os
import time
import math
import threading
import json
import hashlib
from datetime import datetime
import requests
from flask import Flask, jsonify, request
from eth_account import Account
from hyperliquid.info import Info
from hyperliquid.exchange import Exchange
from hyperliquid.utils import constants

app = Flask(__name__)

# ========================= CONFIG — edit these =========================
INITIAL_CAPITAL = 480.0
LEVERAGE        = 10
TP_PCT          = 0.04            # take profit +4%
SL_PCT          = 0.03            # stop loss  -3%
COINS           = ["BTC", "ETH"]

# TIERED VOLATILITY -> minimum score needed to open.
# Read each list top to bottom: the FIRST band the atr_pct fits into wins.
# Each band is (max_atr_pct, min_score): atr_pct <= max_atr_pct needs that score.
# Above the last band's max -> market too wild, skip entirely (bounce included).
VOL_TIERS = {
    "BTC": [(1.6, 3), (1.8, 4), (2.0, 5)],
    "ETH": [(1.8, 3), (2.1, 4), (2.3, 5)],
}

SCORE_TO_TRADE  = 3              # floor: a trend trade needs at least 3 of 5 votes
SLIPPAGE        = 0.01

SCORE_COLLATERAL = {3: 250.0, 4: 300.0, 5: 400.0}   # 3 votes -> 250, 4 votes -> 300, 5/5 -> 400

TRAIL_ACTIVATE  = {"BTC": 0.012, "ETH": 0.015}   # arm once price moved this much in your favor
TRAIL_GIVEBACK  = 0.007          # close if it gives back 0.7% from the best point

# --- support / resistance ---
SR_LOOKBACK      = 56            # 56 x 3h candles = 7 days
SR_ZONE_ATR      = 1.0           # "too close" = within 1 ATR of the level
SR_TOUCH_ATR     = 0.5           # a low/high within 0.5 ATR of the level = a touch
SR_MIN_TOUCHES   = 2             # strong level = touched at least 2 times
SR_TOUCH_GAP     = 4             # touches at least 4 candles (12h) apart
RSI_NO_SHORT_BELOW = 38
RSI_NO_LONG_ABOVE  = 62
BOUNCE_COLLATERAL  = 200.0
BOUNCE_SL_MIN      = 0.01        # bounce stop-loss: just beyond the level, 1%..3%

COOLDOWN_HOURS   = 2
REENTRY_MIN_PCT  = 0.01
REENTRY_ATR_MULT = 0.75

FILL_WAIT_TRIES   = 12
FILL_WAIT_SECONDS = 0.5
# =======================================================================

WALLET_KEY = os.environ["HL_PRIVATE_KEY"]
MAIN_ADDR  = os.environ["HL_WALLET_ADDR"]
# TELEGRAM_TOKEN and TELEGRAM_CHAT_ID can hold several values separated by commas.
# They are matched in order: 1st token -> 1st chat ID, 2nd token -> 2nd chat ID.
# With only one token, that token is used for every chat ID.
TG_TOKENS  = [t.strip() for t in os.environ.get("TELEGRAM_TOKEN", "").split(",") if t.strip()]
TG_CHATS   = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]

_wallet  = Account.from_key(WALLET_KEY)
info     = Info(constants.MAINNET_API_URL, skip_ws=True)
exchange = Exchange(_wallet, constants.MAINNET_API_URL, account_address=MAIN_ADDR)

LOCK = threading.Lock()
peaks = {}
known_open = {}
last_close = {}
last_results = {}


def tg(text):
    print("[TG]", text)
    if not TG_TOKENS or not TG_CHATS:
        return
    for n, chat in enumerate(TG_CHATS):
        token = TG_TOKENS[0] if len(TG_TOKENS) == 1 else (TG_TOKENS[n] if n < len(TG_TOKENS) else None)
        if not token:
            print(f"[TG] no token for chat {chat}")
            continue
        try:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": "🅰️ BOT A\n" + text}, timeout=10)
        except Exception as e:
            print(f"[TG] failed: {e}")

# ===================== CANDLES + INDICATORS (no TradingView) =====================
# Hyperliquid has no 3h candles, so we download 1h candles and join them 3 by 3
# (00-03, 03-06, ... UTC). Formulas are the same as TradingView's.
HOUR_MS        = 3600 * 1000
CANDLE_MS      = 3 * HOUR_MS
HISTORY_DAYS   = 60           # enough history for EMA100 / ADX to settle
FRESH_MINUTES  = 20           # only act on a candle that closed in the last 20 min
_last_candle   = {}           # coin -> open time of the last 3h candle already checked


def fetch_3h_candles(coin):
    end = int(time.time() * 1000)
    start = end - HISTORY_DAYS * 24 * HOUR_MS
    raw = info.candles_snapshot(coin, "1h", start, end)
    groups = {}
    for c in raw:
        t = int(c["t"])
        groups.setdefault(t - (t % CANDLE_MS), []).append(c)
    out = []
    for g in sorted(groups):
        if g + CANDLE_MS > end - 30000:        # this 3h candle hasn't closed yet
            continue
        cs = sorted(groups[g], key=lambda c: int(c["t"]))
        out.append({"t": g,
                    "o": float(cs[0]["o"]), "c": float(cs[-1]["c"]),
                    "h": max(float(c["h"]) for c in cs), "l": min(float(c["l"]) for c in cs),
                    "v": sum(float(c["v"]) for c in cs)})
    return out


def _smooth(src, n, alpha):
    """EMA / RMA like TradingView: starts with a simple average of the first n values."""
    out, prev, buf = [None] * len(src), None, []
    for i, x in enumerate(src):
        if x is None:
            continue
        if prev is None:
            buf.append(x)
            if len(buf) == n:
                prev = sum(buf) / n
                out[i] = prev
        else:
            prev = alpha * x + (1 - alpha) * prev
            out[i] = prev
    return out


def ind_ema(src, n):
    return _smooth(src, n, 2.0 / (n + 1))


def ind_rma(src, n):
    return _smooth(src, n, 1.0 / n)


def ind_sma(src, n):
    out = [None] * len(src)
    for i in range(n - 1, len(src)):
        w = src[i - n + 1:i + 1]
        if None not in w:
            out[i] = sum(w) / n
    return out


def compute_signal(coin):
    """Builds the same data TradingView used to send, from Hyperliquid candles."""
    k = fetch_3h_candles(coin)
    if len(k) < 150:
        raise ValueError(f"not enough candles ({len(k)})")
    o = [x["o"] for x in k]; h = [x["h"] for x in k]; l = [x["l"] for x in k]
    c = [x["c"] for x in k]; v = [x["v"] for x in k]
    n = len(c)

    ema20, ema50, ema100 = ind_ema(c, 20), ind_ema(c, 50), ind_ema(c, 100)

    # RSI 14
    ups = [None] + [max(c[i] - c[i - 1], 0.0) for i in range(1, n)]
    dns = [None] + [max(c[i - 1] - c[i], 0.0) for i in range(1, n)]
    ru, rd = ind_rma(ups, 14), ind_rma(dns, 14)
    rsi = 100.0 if rd[-1] == 0 else (0.0 if ru[-1] == 0 else 100 - 100 / (1 + ru[-1] / rd[-1]))

    # MACD 12 26 9
    e12, e26 = ind_ema(c, 12), ind_ema(c, 26)
    macd = [a - b if a is not None and b is not None else None for a, b in zip(e12, e26)]
    sig = ind_ema(macd, 9)
    hist = macd[-1] - sig[-1]

    def cross_up(i):
        return macd[i] > sig[i] and macd[i - 1] <= sig[i - 1]

    def cross_dn(i):
        return macd[i] < sig[i] and macd[i - 1] >= sig[i - 1]

    # ATR 14 + ADX 14
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, n)]
    atr = ind_rma(tr, 14)
    pdm, mdm = [None], [None]
    for i in range(1, n):
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm.append(up if (up > dn and up > 0) else 0.0)
        mdm.append(dn if (dn > up and dn > 0) else 0.0)
    trr = ind_rma([None] + tr[1:], 14)
    pr, mr = ind_rma(pdm, 14), ind_rma(mdm, 14)
    dx = []
    for i in range(n):
        if trr[i] is None or pr[i] is None or mr[i] is None or trr[i] == 0:
            dx.append(None)
            continue
        p, m = 100 * pr[i] / trr[i], 100 * mr[i] / trr[i]
        s = p + m
        dx.append(abs(p - m) / (s if s != 0 else 1))
    adx = 100 * ind_rma(dx, 14)[-1]

    vavg = ind_sma(v, 20)[-1]

    # support / resistance from the previous 7 days (the candle that just closed is not included)
    a = atr[-1]
    w0, w1 = max(0, n - 1 - SR_LOOKBACK), n - 1
    support = min(l[w0:w1])
    resistance = max(h[w0:w1])

    def touches(level, arr, low_side):
        idx, last = 0, -999
        for i in range(w0, w1):
            nb = arr[max(w0, i - 2):min(w1, i + 3)]
            swing = arr[i] == (min(nb) if low_side else max(nb))
            near = (arr[i] <= level + SR_TOUCH_ATR * a) if low_side else (arr[i] >= level - SR_TOUCH_ATR * a)
            if swing and near and i - last >= SR_TOUCH_GAP:
                idx += 1
                last = i
        return idx

    return {
        "symbol": coin, "candle_time": k[-1]["t"],
        "price": c[-1], "open": o[-1], "high": h[-1], "low": l[-1],
        "support": support, "resistance": resistance,
        "sup_touches": touches(support, l, True), "res_touches": touches(resistance, h, False),
        "ema20": ema20[-1], "ema50": ema50[-1], "ema100": ema100[-1],
        "rsi": rsi, "macd_hist": hist,
        "macd_up2": cross_up(n - 1) or cross_up(n - 2),
        "macd_dn2": cross_dn(n - 1) or cross_dn(n - 2),
        "adx": adx, "atr": atr[-1], "atr_pct": atr[-1] / c[-1] * 100,
        "vol_ratio": (v[-1] / vavg) if vavg else 0.0,
    }


def candle_clock(handler):
    """Called every 5 min: if a new 3h candle closed, run the strategy on it."""
    results = {}
    now = int(time.time() * 1000)
    for coin in COINS:
        try:
            s = compute_signal(coin)
        except Exception as e:
            results[coin] = f"candle error: {e}"
            continue
        ct = s["candle_time"]
        if _last_candle.get(coin) is not None and ct <= _last_candle[coin]:
            results[coin] = "waiting for the next 3h candle"
            continue
        _last_candle[coin] = ct
        if now - (ct + CANDLE_MS) > FRESH_MINUTES * 60 * 1000:
            results[coin] = "candle too old, waiting for the next one"
            continue
        try:
            results[coin] = handler(s)
        except Exception as e:
            results[coin] = f"error: {e}"
    return results
# ================================================================================


# --------------------------- helpers ---------------------------

def min_score_for_vol(coin, atr_pct):
    """Tiered volatility: the minimum vote-score needed to open at this volatility.
    Returns an int (3/4/5), or None when the market is too wild (above the top band)."""
    for max_atr, min_score in VOL_TIERS.get(coin, []):
        if atr_pct <= max_atr:
            return min_score
    return None


def get_equity_and_positions():
    s = info.user_state(MAIN_ADDR)
    equity = float(s["marginSummary"]["accountValue"])
    open_coins = {}
    for p in s.get("assetPositions", []):
        pos = p.get("position", {})
        szi = float(pos.get("szi", 0) or 0)
        if szi != 0:
            open_coins[pos.get("coin")] = szi
    return equity, open_coins


def last_close_result(coin):
    """Result of the most recent close on this coin: (pnl after fees, exit price) or (None, None)."""
    try:
        fills = sorted(info.user_fills(MAIN_ADDR), key=lambda f: int(f["time"]))
    except Exception as e:
        print(f"[fills] {e}")
        return None, None
    fills = [f for f in fills if f.get("coin") == coin]
    pnl, exit_px, found = 0.0, None, False
    for f in reversed(fills):                       # walk back over the closing fills
        if "Close" not in str(f.get("dir", "")):
            if found:
                break
            continue
        found = True
        pnl += float(f.get("closedPnl", 0) or 0) - float(f.get("fee", 0) or 0)
        if exit_px is None:
            exit_px = float(f.get("px", 0) or 0)
    return (pnl, exit_px) if found else (None, None)


def update_close_tracking(open_coins, already_told=()):
    """Notices trades that closed (TP / SL on Hyperliquid) and sends a Telegram message."""
    global known_open
    mids = None
    for coin in COINS:
        if coin in known_open and coin not in open_coins:
            try:
                mids = mids if mids is not None else info.all_mids()
                px = float(mids.get(coin, 0) or 0)
            except Exception:
                px = 0.0
            last_close[coin] = {"price": px, "time": datetime.utcnow(), "side": known_open[coin]}
            if coin not in already_told:            # trailing closes already sent their own message
                time.sleep(1)
                pnl, exit_px = last_close_result(coin)
                if pnl is None:
                    tg(f"🔔 {coin} {known_open[coin]} CLOSED on Hyperliquid (TP or SL).\nPrice now: {px}")
                else:
                    if exit_px:
                        last_close[coin]["price"] = exit_px
                    icon, why = ("✅", "Take Profit") if pnl > 0 else ("❌", "Stop Loss")
                    tg(f"{icon} {coin} {known_open[coin]} CLOSED ({why})\n"
                       f"Exit {exit_px}\nResult: {'+' if pnl >= 0 else '-'}${abs(pnl):.2f}")
    known_open = {c: ("LONG" if szi > 0 else "SHORT") for c, szi in open_coins.items()}


def blocked_by_cooldown_or_price(coin, price, atr_pct):
    lc = last_close.get(coin)
    if not lc or lc["price"] <= 0:
        return None
    hours_since = (datetime.utcnow() - lc["time"]).total_seconds() / 3600.0
    if hours_since < COOLDOWN_HOURS:
        return f"cooldown active ({hours_since:.2f}h < {COOLDOWN_HOURS}h since last close)"
    atr_abs = (atr_pct / 100.0) * price
    required_move = max(REENTRY_MIN_PCT * price, REENTRY_ATR_MULT * atr_abs)
    moved = abs(price - lc["price"])
    if moved < required_move:
        return f"price hasn't moved enough since last close ({moved:.2f} < {required_move:.2f})"
    return None


def sz_decimals(coin):
    for a in info.meta()["universe"]:
        if a["name"] == coin:
            return int(a["szDecimals"])
    return 2


def round_px(coin, px):
    if px <= 0:
        return px
    sig = 5 - int(math.floor(math.log10(abs(px)))) - 1
    max_dec = 6 - sz_decimals(coin)
    return round(px, max(0, min(sig, max_dec)))


def bounce_setup(d):
    """LONG at a strong support / SHORT at a strong resistance, if the candle shows a rejection."""
    a, px, rng = d["atr"], d["price"], d["high"] - d["low"]
    if rng <= 0:
        return None
    sup, res = d["support"], d["resistance"]
    if (d["sup_touches"] >= SR_MIN_TOUCHES and d["low"] <= sup + SR_TOUCH_ATR * a and px >= sup
            and (px - d["low"]) >= 0.5 * rng and d["rsi"] < 50):
        sl_pct = min(max((px - (sup - 0.5 * a)) / px, BOUNCE_SL_MIN), SL_PCT)
        return ("LONG", "bounce", "bounce", sl_pct,
                f"bounce LONG at support {sup:,.0f} (touched {d['sup_touches']}x)")
    if (d["res_touches"] >= SR_MIN_TOUCHES and d["high"] >= res - SR_TOUCH_ATR * a and px <= res
            and (d["high"] - px) >= 0.5 * rng and d["rsi"] > 50):
        sl_pct = min(max(((res + 0.5 * a) - px) / px, BOUNCE_SL_MIN), SL_PCT)
        return ("SHORT", "bounce", "bounce", sl_pct,
                f"bounce SHORT at resistance {res:,.0f} (touched {d['res_touches']}x)")
    return None


def decide(d):
    """Returns (side, score, kind, stop-loss %, explanation). side = LONG / SHORT / NOTHING."""
    coin = d["symbol"]
    # Tiered volatility: the wilder the market, the higher the score required.
    needed = min_score_for_vol(coin, d["atr_pct"])
    if needed is None:
        return "NOTHING", 0, None, None, f"market too wild (volatility {d['atr_pct']:.2f} above top limit)"
    b = bounce_setup(d)
    if b:
        return b
    side, score = trend_votes(d)
    if side == "NOTHING":
        return "NOTHING", 0, None, None, "not enough signals"
    # require a stronger signal when volatility is higher
    if score < needed:
        return ("NOTHING", 0, None, None,
                f"{side} {score}/5 blocked: volatility {d['atr_pct']:.2f} needs at least {needed}/5")
    a, px = d["atr"], d["price"]
    label = f"{side} {score}/5"
    if side == "SHORT" and d["rsi"] < RSI_NO_SHORT_BELOW:
        return "NOTHING", 0, None, None, f"{label} blocked: RSI {d['rsi']:.0f} too low (bounce risk)"
    if side == "LONG" and d["rsi"] > RSI_NO_LONG_ABOVE:
        return "NOTHING", 0, None, None, f"{label} blocked: RSI {d['rsi']:.0f} too high (drop risk)"
    if side == "SHORT" and d["support"] - 0.5 * a <= px <= d["support"] + SR_ZONE_ATR * a:
        return "NOTHING", 0, None, None, f"{label} blocked: too close to support {d['support']:,.0f}"
    if side == "LONG" and d["resistance"] - SR_ZONE_ATR * a <= px <= d["resistance"] + 0.5 * a:
        return "NOTHING", 0, None, None, f"{label} blocked: too close to resistance {d['resistance']:,.0f}"
    return side, score, "trend", SL_PCT, label


def trend_votes(d):
    bull = sum([
        d["ema20"] > d["ema50"], d["ema50"] > d["ema100"], d["macd_hist"] > 0,
        45 <= d["rsi"] <= 68, d["vol_ratio"] > 1.1,
    ])
    bear = sum([
        d["ema20"] < d["ema50"], d["ema50"] < d["ema100"], d["macd_hist"] < 0,
        32 <= d["rsi"] <= 55, d["vol_ratio"] > 1.1,
    ])
    if bull >= SCORE_TO_TRADE and bull > bear:
        return "LONG", int(bull)
    if bear >= SCORE_TO_TRADE and bear > bull:
        return "SHORT", int(bear)
    return "NOTHING", 0


def collateral_for(equity, score):
    base = BOUNCE_COLLATERAL if score == "bounce" else SCORE_COLLATERAL.get(score, 150.0)
    return round(min(base, equity * 0.95), 2)


def cancel_coin_orders(coin):
    try:
        for o in info.open_orders(MAIN_ADDR):
            if o.get("coin") == coin:
                exchange.cancel(coin, o["oid"])
    except Exception as e:
        print(f"[cancel] {coin}: {e}")


def close_position(coin):
    exchange.market_close(coin)
    cancel_coin_orders(coin)


def entry_price(coin):
    try:
        for p in info.user_state(MAIN_ADDR).get("assetPositions", []):
            q = p.get("position", {})
            if q.get("coin") == coin and float(q.get("szi", 0) or 0) != 0:
                return float(q.get("entryPx", 0) or 0)
    except Exception as e:
        print(f"[entry] {e}")
    return 0.0


def wait_for_fill(coin, side):
    want_long = side == "LONG"
    for _ in range(FILL_WAIT_TRIES):
        time.sleep(FILL_WAIT_SECONDS)
        _, oc = get_equity_and_positions()
        if coin in oc:
            szi = oc[coin]
            if (szi > 0) == want_long and abs(szi) > 0:
                return abs(szi)
    return 0.0

# --------------------------- strategy ---------------------------

def handle_signal(sig):
    coin = sig["symbol"]
    side, score, kind, sl_pct, why = decide(sig)
    if side == "NOTHING":
        return {"status": "no_trade", "coin": coin, "reason": why}

    equity, open_coins = get_equity_and_positions()
    update_close_tracking(open_coins)

    if coin in open_coins:
        current_side = "LONG" if open_coins[coin] > 0 else "SHORT"
        return {"status": "skipped", "coin": coin, "reason": f"already {current_side} on this coin"}

    guard = blocked_by_cooldown_or_price(coin, sig["price"], sig["atr_pct"])
    if guard:
        return {"status": "skipped", "coin": coin, "reason": guard}

    price      = sig["price"]
    collateral = collateral_for(equity, score)
    notional   = collateral * LEVERAGE
    size       = round(notional / price, sz_decimals(coin))
    if size <= 0:
        return {"status": "error", "reason": "size rounded to 0"}

    is_buy = side == "LONG"

    try:
        cancel_coin_orders(coin)
        exchange.update_leverage(LEVERAGE, coin, is_cross=False)
        exchange.market_open(coin, is_buy, size, None, SLIPPAGE)
        filled = wait_for_fill(coin, side)
        if filled <= 0:
            tg(f"❗ {coin} {side}: entry not confirmed filled, no TP/SL attached. Check Hyperliquid.")
            return {"status": "error", "coin": coin, "reason": "entry not confirmed filled"}
        price = entry_price(coin) or price          # TP / SL from the REAL entry price
        if is_buy:
            tp, sl = round_px(coin, price * (1 + TP_PCT)), round_px(coin, price * (1 - sl_pct))
        else:
            tp, sl = round_px(coin, price * (1 - TP_PCT)), round_px(coin, price * (1 + sl_pct))
        exchange.order(coin, not is_buy, filled, tp,
                       {"trigger": {"triggerPx": tp, "isMarket": False, "tpsl": "tp"}}, reduce_only=True)
        exchange.order(coin, not is_buy, filled, sl,
                       {"trigger": {"triggerPx": sl, "isMarket": True, "tpsl": "sl"}}, reduce_only=True)
    except Exception as e:
        tg(f"❗ {coin} {side}: error while opening: {e}")
        return {"status": "error", "coin": coin, "reason": str(e)}

    peaks.pop(coin, None)
    known_open[coin] = side
    kind_txt = "🔄 BOUNCE trade" if kind == "bounce" else f"📈 Trend trade, score {score}/5"
    tg(f"🚀 {coin} {side} opened @ {price}\n"
       f"{kind_txt}\n{why}\n"
       f"Collateral ${collateral} ({LEVERAGE}x)\n"
       f"TP {tp} (+{TP_PCT * 100:.1f}%) | SL {sl} (-{sl_pct * 100:.2f}%)")
    return {"status": "executed", "coin": coin, "side": side, "score": score, "kind": kind,
            "entry_price": price, "collateral_usd": collateral, "tp": tp, "sl": sl}

# --------------------------- check history ---------------------------
from datetime import timedelta
CHINA = timedelta(hours=8)
check_history = []                      # one line per coin per 3h candle (last 3 days)


def handle_and_log(sig):
    """Runs the strategy on a closed 3h candle and writes it in the history."""
    side, score = trend_votes(sig)                  # the raw 5 signals, before filters
    try:
        r = handle_signal(sig)
    except Exception as e:
        r = {"status": "error", "reason": str(e)}
    close_t = datetime.utcfromtimestamp(sig["candle_time"] / 1000) + timedelta(hours=3) + CHINA
    if r.get("status") == "executed":
        what = (f"OPENED {r.get('side')} {'BOUNCE ' if r.get('kind') == 'bounce' else ''}"
                f"(${r.get('collateral_usd')})")
    else:
        what = f"{r.get('status')}: {r.get('reason', '')}"
    check_history.append({
        "candle_close": close_t.strftime("%d %b %H:%M"),
        "checked": (datetime.utcnow() + CHINA).strftime("%d %b %H:%M"),
        "coin": sig["symbol"], "signals": f"{side} {score}/5" if side != "NOTHING" else "NOTHING",
        "result": what})
    del check_history[:-48]
    return r


def history_tg_text(max_candles=8):
    """Short version for Telegram: the last few candles, grouped, newest first."""
    if not check_history:
        return ("📜 HISTORY — 🅰️ Bot A\n\nNo candle checked yet since the bot started.\n"
                "Candles close at 02 05 08 11 14 17 20 23 (China time).")
    groups = []
    for h in reversed(check_history):
        if not groups or groups[-1][0] != h["candle_close"]:
            groups.append((h["candle_close"], h["checked"], []))
        groups[-1][2].append(h)
    lines = ["📜 HISTORY — 🅰️ Bot A (China time)"]
    for close, checked, items in groups[:max_candles]:
        lines.append(f"\n🕒 {close} (checked {checked.split(' ')[-1]})")
        for h in items:
            icon = "🚀" if h["result"].startswith("OPENED") else ("❗" if h["result"].startswith("error") else "▫️")
            lines.append(f"{icon} {h['coin']} {h['signals']} → {h['result']}")
    return "\n".join(lines)[:4000]


@app.route("/history", methods=["GET"])
def history():
    """Every 3h candle the bot checked (China time), newest first."""
    lines = ["BOT A - CHECK HISTORY (China time, newest first)", ""]
    if not check_history:
        lines.append("No candle checked yet since the bot started. Candles close at "
                     "02:00 05:00 08:00 11:00 14:00 17:00 20:00 23:00.")
    for h in reversed(check_history):
        lines.append(f"{h['candle_close']} candle | checked {h['checked']} | {h['coin']} | "
                     f"{h['signals']} | {h['result']}")
    return "\n".join(lines), 200, {"Content-Type": "text/plain; charset=utf-8"}

# --------------------------- routes ---------------------------

@app.route("/manage", methods=["GET"])
def manage():
    """Every 5 min (UptimeRobot): trailing + check for a new 3h candle."""
    with LOCK:
        closes = []
        try:
            s = info.user_state(MAIN_ADDR)
            mids = info.all_mids()
            open_now, open_coins_now = set(), {}
            for p in s.get("assetPositions", []):
                pos = p.get("position", {})
                szi = float(pos.get("szi", 0) or 0)
                if szi == 0:
                    continue
                coin = pos.get("coin")
                open_now.add(coin)
                open_coins_now[coin] = szi
                entry = float(pos.get("entryPx", 0) or 0)
                mark = float(mids.get(coin, 0) or 0)
                if entry <= 0 or mark <= 0:
                    continue
                profit = (mark - entry) / entry if szi > 0 else (entry - mark) / entry
                peak = max(peaks.get(coin, profit), profit)
                peaks[coin] = peak
                if peak >= TRAIL_ACTIVATE.get(coin, 0.015) and (peak - profit) >= TRAIL_GIVEBACK:
                    try:
                        close_position(coin)
                        peaks.pop(coin, None)
                        closes.append(coin)
                        tg(f"✅ {coin} closed by trailing at {profit * 100:+.2f}% "
                           f"(best was {peak * 100:+.2f}%)")
                    except Exception as e:
                        tg(f"❗ {coin}: trailing close failed: {e}")
            for c in closes:
                open_now.discard(c)
                open_coins_now.pop(c, None)
            update_close_tracking(open_coins_now, already_told=closes)
            for c in list(peaks.keys()):
                if c not in open_now:
                    peaks.pop(c, None)
        except Exception as e:
            print(f"[manage] trailing error: {e}")

        results = candle_clock(handle_and_log)
        last_results.update({c: {"result": r, "checked": datetime.utcnow().isoformat()}
                             for c, r in results.items()})
        return jsonify({"status": "managed", "trailing_closes": closes, "candles": results}), 200


@app.route("/signals", methods=["GET"])
def signals():
    """See what the bot calculates right now (no trading)."""
    out = {}
    for coin in COINS:
        try:
            s = compute_signal(coin)
            side, score, kind, sl_pct, why = decide(s)
            needed = min_score_for_vol(coin, s["atr_pct"])
            s["candle_time"] = datetime.utcfromtimestamp(s["candle_time"] / 1000).strftime("%Y-%m-%d %H:%M UTC")
            out[coin] = {"decision": side, "score": score, "type": kind, "why": why,
                         "min_score_needed_now": needed,
                         **{k: (round(v, 4) if isinstance(v, float) else v) for k, v in s.items()}}
        except Exception as e:
            out[coin] = {"error": str(e)}
    return jsonify(out)


@app.route("/status", methods=["GET"])
def status():
    try:
        equity, open_coins = get_equity_and_positions()
        return jsonify({
            "status": "running", "bot": "A (current strategy, no TradingView)", "coins": COINS,
            "leverage": f"{LEVERAGE}x isolated", "initial_capital": INITIAL_CAPITAL,
            "score_collateral": SCORE_COLLATERAL, "vol_tiers": VOL_TIERS,
            "account_equity": round(equity, 2),
            "open_positions": open_coins, "last_checks": last_results,
            "last_close": {c: {"price": v["price"], "side": v["side"], "time": v["time"].isoformat()}
                           for c, v in last_close.items()},
        })
    except Exception as e:
        return jsonify({"status": "error", "reason": str(e)}), 200


@app.route("/test", methods=["GET"])
def test_telegram():
    """Sends a test message to Telegram, and shows which wallet this bot uses."""
    try:
        equity = float(info.user_state(MAIN_ADDR)["marginSummary"]["accountValue"])
    except Exception:
        equity = -1
    tg(f"👋 Test message. I'm Bot A (current strategy).\n"
       f"Wallet: {MAIN_ADDR[:6]}...{MAIN_ADDR[-4:]}\nBalance: ${equity:.2f}")
    return jsonify({"status": "test sent", "wallet": MAIN_ADDR, "equity": round(equity, 2)})


# --------------------------- Telegram /balance ---------------------------
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")


def _tg_secret(token):
    return hashlib.sha256(token.encode()).hexdigest()[:32]


def _tg_reply(n, chat, text):
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKENS[n]}/sendMessage",
                      json={"chat_id": chat, "text": text}, timeout=10)
    except Exception as e:
        print(f"[TG reply] {e}")


def wallet_snapshot(addr):
    """Balance + open positions (read-only)."""
    s = info.user_state(addr)
    equity = float(s["marginSummary"]["accountValue"])
    positions = []
    for p in s.get("assetPositions", []):
        q = p.get("position", {})
        szi = float(q.get("szi", 0) or 0)
        if szi != 0:
            positions.append({"coin": q.get("coin"), "side": "LONG" if szi > 0 else "SHORT",
                              "entry": float(q.get("entryPx", 0) or 0),
                              "upnl": float(q.get("unrealizedPnl", 0) or 0)})
    if equity <= 0:                      # unified account: money is in the spot balance
        try:
            for b in info.spot_user_state(addr).get("balances", []):
                if b.get("coin") == "USDC":
                    equity = float(b.get("total", 0) or 0) + sum(x["upnl"] for x in positions)
        except Exception as e:
            print(f"[balance] spot: {e}")
    return equity, positions


def pnl_30d(addr):
    """PnL of the last 30 days, the same number Hyperliquid shows as 30D PNL."""
    try:
        data = info.post("/info", {"type": "portfolio", "user": addr})
        for name, d in data:
            if name == "month":
                h = d.get("pnlHistory", [])
                return (float(h[-1][1]) - float(h[0][1])) if h else 0.0
    except Exception as e:
        print(f"[balance] portfolio: {e}")
    try:
        start = int(time.time() * 1000) - 30 * 24 * 3600 * 1000
        fills = info.user_fills_by_time(addr, start)
        return sum(float(f.get("closedPnl", 0) or 0) - float(f.get("fee", 0) or 0) for f in fills)
    except Exception as e:
        print(f"[balance] fills: {e}")
        return None


def balance_text():
    lines = ["📊 BALANCE — 🅰️ Bot A"]
    try:
        eq, positions = wallet_snapshot(MAIN_ADDR)
        pnl = pnl_30d(MAIN_ADDR)
        lines.append(f"\nBalance: ${eq:,.2f}")
        if pnl is None:
            lines.append("PnL 30 days: not available")
        else:
            start = eq - pnl
            pct = f" ({pnl / start * 100:+.2f}%)" if start > 0 else ""
            lines.append(f"PnL 30 days: {'+' if pnl >= 0 else '-'}${abs(pnl):,.2f}{pct}")
        if positions:
            for p in positions:
                lines.append(f"Open: {p['coin']} {p['side']} @ {p['entry']} "
                             f"(now {'+' if p['upnl'] >= 0 else '-'}${abs(p['upnl']):,.2f})")
        else:
            lines.append("Open: none")
    except Exception as e:
        lines.append(f"\nError reading wallet: {e}")
    return "\n".join(lines)


@app.route("/telegram/<int:n>", methods=["POST"])
def telegram_update(n):
    if n >= len(TG_TOKENS):
        return "ok"
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != _tg_secret(TG_TOKENS[n]):
        return "ok"
    msg = (request.get_json(silent=True) or {}).get("message") or {}
    chat = str(msg.get("chat", {}).get("id", ""))
    text = (msg.get("text") or "").strip().lower()
    if chat not in TG_CHATS:              # only answer your own chat IDs
        return "ok"
    if text.startswith("/balance"):
        _tg_reply(n, chat, balance_text())
    elif text.startswith("/history"):
        _tg_reply(n, chat, history_tg_text())
    elif text.startswith("/start") or text.startswith("/help"):
        _tg_reply(n, chat, "Hi! Send /balance to see Bot A's balance and the PnL of the last 30 days.\n"
                           "Send /history to see what the bot decided at the last 3h candles.")
    return "ok"


def setup_telegram():
    """Points every Telegram bot to this app, and adds /balance to the menu."""
    results = []
    if not PUBLIC_URL:
        return ["PUBLIC_URL / RENDER_EXTERNAL_URL not set"]
    for n, token in enumerate(TG_TOKENS):
        try:
            r = requests.get(f"https://api.telegram.org/bot{token}/setWebhook", timeout=10,
                             params={"url": f"{PUBLIC_URL}/telegram/{n}", "secret_token": _tg_secret(token),
                                     "allowed_updates": json.dumps(["message"])}).json()
            requests.post(f"https://api.telegram.org/bot{token}/setMyCommands", timeout=10,
                          json={"commands": [{"command": "balance",
                                              "description": "Balance and PnL of the last 30 days"},
                                             {"command": "history",
                                              "description": "What the bot decided at the last 3h candles"}]})
            results.append(f"bot {n + 1}: {'OK' if r.get('ok') else r.get('description')}")
        except Exception as e:
            results.append(f"bot {n + 1}: {e}")
    print("[telegram setup]", results)
    return results


@app.route("/setup-telegram", methods=["GET"])
def setup_telegram_route():
    return jsonify({"telegram_bots": setup_telegram()})


@app.route("/", methods=["GET"])
def home():
    return jsonify({"ok": True, "service": "trend-bot-A"})


threading.Thread(target=setup_telegram, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
