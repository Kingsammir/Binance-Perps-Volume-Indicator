"""
Confluence Scanner Bot
======================
24/7 scanner for Binance + MEXC perpetual futures.
Sends Telegram alerts for coins scoring >= 70% confluence.

Indicators:
  - Volume Z-Score (3-day rolling, 2h bars)
  - EMA 9/21 crossover (1h)
  - RSI 14 (15m)
  - Bollinger Band Squeeze (15m)
  - CVD Divergence (15m)
  - Open Interest Change (1h)
"""

import asyncio
import logging
import time
import os
from datetime import datetime
from typing import Optional

import httpx
import numpy as np
import pandas as pd
from telegram import Bot
from telegram.constants import ParseMode

# ── Config ────────────────────────────────────────────────────────────────────
TELEGRAM_TOKEN   = os.getenv("TELEGRAM_TOKEN", "YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "YOUR_CHAT_ID_HERE")
MIN_SCORE        = int(os.getenv("MIN_SCORE", "70"))       # alert threshold
SCAN_INTERVAL    = int(os.getenv("SCAN_INTERVAL", "900"))  # seconds (15 min)
TOP_N_PAIRS      = int(os.getenv("TOP_N_PAIRS", "60"))     # pairs per exchange
COOLDOWN_HOURS   = int(os.getenv("COOLDOWN_HOURS", "4"))   # re-alert cooldown

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("scanner.log"),
    ],
)
log = logging.getLogger(__name__)

# ── Exchange clients ───────────────────────────────────────────────────────────
BINANCE_BASE = "https://fapi.binance.com"
MEXC_BASE    = "https://contract.mexc.com"

alerted: dict[str, float] = {}  # symbol -> last alert timestamp


# ── Data fetching ─────────────────────────────────────────────────────────────

async def get_binance_top_pairs(client: httpx.AsyncClient, n: int) -> list[str]:
    """Fetch top N Binance perp pairs by 24h quote volume."""
    try:
        r = await client.get(f"{BINANCE_BASE}/fapi/v1/ticker/24hr", timeout=10)
        r.raise_for_status()
        tickers = r.json()
        usdt = [t for t in tickers if t["symbol"].endswith("USDT")]
        usdt.sort(key=lambda x: float(x["quoteVolume"]), reverse=True)
        return [t["symbol"] for t in usdt[:n]]
    except Exception as e:
        log.error(f"Binance top pairs error: {e}")
        return []


async def get_mexc_top_pairs(client: httpx.AsyncClient, n: int) -> list[str]:
    """Fetch top N MEXC perp pairs by 24h volume."""
    try:
        r = await client.get(f"{MEXC_BASE}/api/v1/contract/ticker", timeout=10)
        r.raise_for_status()
        data = r.json().get("data", [])
        usdt = [d for d in data if d.get("symbol", "").endswith("_USDT")]
        usdt.sort(key=lambda x: float(x.get("volume24", 0)), reverse=True)
        # Normalize MEXC format BTC_USDT -> BTCUSDT
        return [d["symbol"].replace("_", "") for d in usdt[:n]]
    except Exception as e:
        log.error(f"MEXC top pairs error: {e}")
        return []


async def fetch_binance_klines(
    client: httpx.AsyncClient, symbol: str, interval: str, limit: int
) -> Optional[pd.DataFrame]:
    """Fetch Binance futures klines and return OHLCV DataFrame."""
    try:
        r = await client.get(
            f"{BINANCE_BASE}/fapi/v1/klines",
            params={"symbol": symbol, "interval": interval, "limit": limit},
            timeout=10,
        )
        r.raise_for_status()
        raw = r.json()
        df = pd.DataFrame(raw, columns=[
            "ts","open","high","low","close","volume",
            "close_ts","quote_vol","trades","taker_buy_vol",
            "taker_buy_quote_vol","ignore"
        ])
        for col in ["open","high","low","close","volume","taker_buy_vol"]:
            df[col] = df[col].astype(float)
        df["ts"] = pd.to_datetime(df["ts"], unit="ms")
        return df
    except Exception as e:
        log.debug(f"Binance klines {symbol} {interval}: {e}")
        return None


async def fetch_mexc_klines(
    client: httpx.AsyncClient, symbol: str, interval: str, limit: int
) -> Optional[pd.DataFrame]:
    """Fetch MEXC futures klines. MEXC uses underscore format internally."""
    mexc_sym = symbol[:-4] + "_USDT" if symbol.endswith("USDT") else symbol
    interval_map = {"1h": "Hour1", "15m": "Min15", "2h": "Hour2"}
    mexc_interval = interval_map.get(interval, interval)
    try:
        r = await client.get(
            f"{MEXC_BASE}/api/v1/contract/kline/{mexc_sym}",
            params={"interval": mexc_interval, "limit": limit},
            timeout=10,
        )
        r.raise_for_status()
        data = r.json().get("data", {})
        if not data:
            return None
        df = pd.DataFrame({
            "ts":     pd.to_datetime(data.get("time", []), unit="s"),
            "open":   [float(x) for x in data.get("open", [])],
            "high":   [float(x) for x in data.get("high", [])],
            "low":    [float(x) for x in data.get("low", [])],
            "close":  [float(x) for x in data.get("close", [])],
            "volume": [float(x) for x in data.get("vol", [])],
        })
        df["taker_buy_vol"] = df["volume"] * 0.5  # approximation for MEXC
        return df
    except Exception as e:
        log.debug(f"MEXC klines {symbol} {interval}: {e}")
        return None


async def fetch_binance_oi(
    client: httpx.AsyncClient, symbol: str
) -> Optional[float]:
    """Fetch Binance open interest change % over last 1h."""
    try:
        r = await client.get(
            f"{BINANCE_BASE}/futures/data/openInterestHist",
            params={"symbol": symbol, "period": "1h", "limit": 2},
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()
        if len(data) < 2:
            return None
        old = float(data[0]["sumOpenInterest"])
        new = float(data[1]["sumOpenInterest"])
        return ((new - old) / old) * 100 if old > 0 else 0.0
    except Exception as e:
        log.debug(f"Binance OI {symbol}: {e}")
        return None


# ── Indicators ────────────────────────────────────────────────────────────────

def calc_rsi(series: pd.Series, period: int = 14) -> float:
    """Calculate RSI for the last value in series."""
    delta = series.diff().dropna()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.rolling(period).mean().iloc[-1]
    avg_loss = loss.rolling(period).mean().iloc[-1]
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 2)


def calc_ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()


def calc_bb_squeeze(df: pd.DataFrame, period: int = 20) -> float:
    """
    Returns squeeze intensity 0-1.
    1 = fully squeezed (band width at minimum relative to rolling avg).
    """
    close = df["close"]
    std = close.rolling(period).std()
    upper = close.rolling(period).mean() + 2 * std
    lower = close.rolling(period).mean() - 2 * std
    bw = (upper - lower) / close.rolling(period).mean()
    bw_mean = bw.rolling(period).mean()
    squeeze = 1 - (bw.iloc[-1] / bw_mean.iloc[-1]) if bw_mean.iloc[-1] > 0 else 0
    return float(np.clip(squeeze, 0, 1))


def calc_vol_zscore(df_2h: pd.DataFrame, lookback: int = 36) -> float:
    """
    Z-score of latest volume vs rolling mean/std over lookback 2h bars (= 3 days).
    """
    vols = df_2h["volume"].tail(lookback + 1)
    if len(vols) < 10:
        return 0.0
    rolling = vols.iloc[:-1]
    mean = rolling.mean()
    std  = rolling.std()
    if std == 0:
        return 0.0
    return float((vols.iloc[-1] - mean) / std)


def calc_cvd_signal(df_15m: pd.DataFrame, lookback: int = 20) -> int:
    """
    CVD approximation using taker buy volume.
    Returns: 1 (bullish divergence), -1 (bearish divergence), 0 (neutral)
    """
    df = df_15m.tail(lookback).copy()
    df["sell_vol"] = df["volume"] - df["taker_buy_vol"]
    df["cvd"] = (df["taker_buy_vol"] - df["sell_vol"]).cumsum()

    price_trend = df["close"].iloc[-1] - df["close"].iloc[0]
    cvd_trend   = df["cvd"].iloc[-1] - df["cvd"].iloc[0]

    if price_trend < 0 and cvd_trend > 0:
        return 1   # price down, buyers accumulating = bullish divergence
    if price_trend > 0 and cvd_trend < 0:
        return -1  # price up, sellers distributing = bearish divergence
    if cvd_trend > 0:
        return 1
    if cvd_trend < 0:
        return -1
    return 0


# ── Scoring engine ─────────────────────────────────────────────────────────────

def score_coin(
    df_15m: pd.DataFrame,
    df_1h:  pd.DataFrame,
    df_2h:  pd.DataFrame,
    oi_change: Optional[float],
) -> dict:
    """
    Run all 6 indicators and return score, setup type, and level annotations.
    Max score = 100. Threshold for alert = 70.
    """
    result = {
        "score": 0,
        "setup": "WAIT",
        "signals": [],
        "rsi": 0,
        "vol_z": 0,
        "bb_squeeze": 0,
        "oi_change": oi_change or 0,
        "ema_signal": 0,
        "cvd_signal": 0,
        "entry": 0,
        "sl": 0,
        "tp1": 0,
        "tp2": 0,
        "rr": 0,
    }

    if df_15m is None or df_1h is None or df_2h is None:
        return result
    if len(df_15m) < 30 or len(df_1h) < 30 or len(df_2h) < 10:
        return result

    score = 0
    signals = []

    # 1. Volume Z-Score (3-day, 2h bars) — weight 20
    vol_z = calc_vol_zscore(df_2h)
    result["vol_z"] = round(vol_z, 2)
    if vol_z >= 2.5:
        score += 20; signals.append(f"Vol spike {vol_z:.1f}σ")
    elif vol_z >= 1.5:
        score += 12; signals.append(f"Vol elevated {vol_z:.1f}σ")

    # 2. EMA 9/21 on 1h — weight 15
    ema9  = calc_ema(df_1h["close"], 9)
    ema21 = calc_ema(df_1h["close"], 21)
    ema_cross = 1 if ema9.iloc[-1] > ema21.iloc[-1] else -1
    ema_prev  = 1 if ema9.iloc[-2] > ema21.iloc[-2] else -1
    result["ema_signal"] = ema_cross
    if ema_cross == 1:
        score += 15 if ema_prev == -1 else 8   # fresh cross vs sustained
        signals.append("EMA bullish" + (" cross" if ema_prev == -1 else ""))
    else:
        score += 15 if ema_prev == 1 else 8
        signals.append("EMA bearish" + (" cross" if ema_prev == 1 else ""))

    # 3. RSI 14 on 15m — weight 15
    rsi = calc_rsi(df_15m["close"])
    result["rsi"] = rsi
    if 28 <= rsi <= 45:
        score += 15; signals.append(f"RSI {rsi:.0f} (oversold zone)")
    elif 55 <= rsi <= 72:
        score += 15; signals.append(f"RSI {rsi:.0f} (overbought zone)")
    elif rsi < 28:
        score += 10; signals.append(f"RSI {rsi:.0f} (extreme OS)")
    elif rsi > 72:
        score += 10; signals.append(f"RSI {rsi:.0f} (extreme OB)")

    # 4. Bollinger Band Squeeze on 15m — weight 15
    bb = calc_bb_squeeze(df_15m)
    result["bb_squeeze"] = round(bb, 2)
    if bb >= 0.7:
        score += 15; signals.append(f"BB squeeze {bb*100:.0f}%")
    elif bb >= 0.5:
        score += 8;  signals.append(f"BB tightening {bb*100:.0f}%")

    # 5. CVD Divergence on 15m — weight 20
    cvd = calc_cvd_signal(df_15m)
    result["cvd_signal"] = cvd
    if cvd == 1:
        score += 20; signals.append("CVD bullish divergence")
    elif cvd == -1:
        score += 20; signals.append("CVD bearish divergence")

    # 6. Open Interest Change — weight 15
    if oi_change is not None:
        result["oi_change"] = round(oi_change, 2)
        if oi_change >= 8:
            score += 15; signals.append(f"OI +{oi_change:.1f}% rising")
        elif oi_change <= -8:
            score += 15; signals.append(f"OI {oi_change:.1f}% falling")
        elif abs(oi_change) >= 4:
            score += 7

    result["score"] = min(score, 100)
    result["signals"] = signals

    # Determine setup type
    long_signals  = sum(1 for s in signals if any(w in s for w in ["bullish","oversold","OI +","Vol"]))
    short_signals = sum(1 for s in signals if any(w in s for w in ["bearish","overbought","OI -"]))
    bb_squeeze_active = bb >= 0.5

    if bb_squeeze_active and long_signals >= 2 and short_signals <= 1:
        result["setup"] = "BREAKOUT"
    elif long_signals > short_signals:
        result["setup"] = "LONG"
    elif short_signals > long_signals:
        result["setup"] = "SHORT"
    else:
        result["setup"] = "WAIT"

    # Entry / SL / TP levels
    px  = float(df_15m["close"].iloc[-1])
    atr = float((df_15m["high"] - df_15m["low"]).tail(14).mean())
    result["entry"] = px
    if result["setup"] in ("LONG", "BREAKOUT"):
        result["sl"]  = px - atr * 1.5
        result["tp1"] = px + atr * 2.0
        result["tp2"] = px + atr * 4.0
    else:
        result["sl"]  = px + atr * 1.5
        result["tp1"] = px - atr * 2.0
        result["tp2"] = px - atr * 4.0
    risk   = abs(px - result["sl"])
    reward = abs(result["tp1"] - px)
    result["rr"] = round(reward / risk, 2) if risk > 0 else 0

    return result


# ── Formatting ────────────────────────────────────────────────────────────────

def fmt_price(p: float) -> str:
    if abs(p) >= 1000: return f"{p:,.2f}"
    if abs(p) >= 1:    return f"{p:.4f}"
    if abs(p) >= 0.01: return f"{p:.6f}"
    return f"{p:.8f}"


def build_telegram_message(symbol: str, exchange: str, res: dict) -> str:
    setup_emoji = {"LONG": "🟢", "SHORT": "🔴", "BREAKOUT": "🔵", "WAIT": "⚪"}.get(res["setup"], "⚪")
    score_bar = "█" * (res["score"] // 10) + "░" * (10 - res["score"] // 10)

    signals_text = "\n".join(f"  ✦ {s}" for s in res["signals"])

    msg = f"""
{setup_emoji} *{symbol}* — {exchange} Perp
━━━━━━━━━━━━━━━━━━━━
🎯 *Setup:* `{res['setup']}`
📊 *Confidence:* `{res['score']}%`  `{score_bar}`

📈 *Indicators aligned:*
{signals_text}

💰 *Trade levels:*
  Entry:  `{fmt_price(res['entry'])}`
  Stop:   `{fmt_price(res['sl'])}`
  TP1:    `{fmt_price(res['tp1'])}`
  TP2:    `{fmt_price(res['tp2'])}`
  R/R:    `{res['rr']}:1`

📉 *Data snapshot:*
  RSI(14):     `{res['rsi']:.1f}`
  Vol Z-score: `{res['vol_z']:.2f}σ`
  BB Squeeze:  `{res['bb_squeeze']*100:.0f}%`
  OI Change:   `{res['oi_change']:+.1f}%`

🕐 `{datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}`
━━━━━━━━━━━━━━━━━━━━
_Min confidence threshold: {MIN_SCORE}%_
""".strip()
    return msg


# ── Main scan loop ─────────────────────────────────────────────────────────────

async def scan_pair(
    client: httpx.AsyncClient,
    symbol: str,
    exchange: str,
) -> Optional[dict]:
    """Fetch all data for one pair and score it."""
    fetch_fn_klines = fetch_binance_klines if exchange == "BINANCE" else fetch_mexc_klines

    df_15m, df_1h, df_2h = await asyncio.gather(
        fetch_fn_klines(client, symbol, "15m", 100),
        fetch_fn_klines(client, symbol, "1h",  100),
        fetch_fn_klines(client, symbol, "2h",  40),
    )

    oi_change = None
    if exchange == "BINANCE":
        oi_change = await fetch_binance_oi(client, symbol)

    res = score_coin(df_15m, df_1h, df_2h, oi_change)
    res["symbol"]   = symbol
    res["exchange"] = exchange
    return res


async def run_scan(bot: Bot):
    """One full scan cycle across all pairs."""
    log.info("Starting scan cycle...")
    async with httpx.AsyncClient() as client:
        binance_pairs, mexc_pairs = await asyncio.gather(
            get_binance_top_pairs(client, TOP_N_PAIRS),
            get_mexc_top_pairs(client, TOP_N_PAIRS),
        )

    log.info(f"Scanning {len(binance_pairs)} Binance + {len(mexc_pairs)} MEXC pairs")

    all_pairs = [(s, "BINANCE") for s in binance_pairs] + [(s, "MEXC") for s in mexc_pairs]
    alerts_sent = 0

    # Scan in batches to avoid rate limits
    batch_size = 10
    async with httpx.AsyncClient() as client:
        for i in range(0, len(all_pairs), batch_size):
            batch = all_pairs[i:i + batch_size]
            tasks = [scan_pair(client, sym, exch) for sym, exch in batch]
            results = await asyncio.gather(*tasks, return_exceptions=True)

            for res in results:
                if isinstance(res, Exception) or res is None:
                    continue
                sym  = res["symbol"]
                exch = res["exchange"]
                score = res["score"]

                if score < MIN_SCORE:
                    continue

                # Cooldown check
                key = f"{exch}:{sym}"
                last = alerted.get(key, 0)
                if time.time() - last < COOLDOWN_HOURS * 3600:
                    log.debug(f"Skipping {key} — cooldown active")
                    continue

                # Send alert
                msg = build_telegram_message(sym, exch, res)
                try:
                    await bot.send_message(
                        chat_id=TELEGRAM_CHAT_ID,
                        text=msg,
                        parse_mode=ParseMode.MARKDOWN,
                    )
                    alerted[key] = time.time()
                    alerts_sent += 1
                    log.info(f"Alert sent: {exch} {sym} score={score}% setup={res['setup']}")
                except Exception as e:
                    log.error(f"Telegram send error: {e}")

            await asyncio.sleep(0.5)  # gentle rate limit pause

    log.info(f"Scan complete — {alerts_sent} alerts sent")

    # Send summary if no alerts
    if alerts_sent == 0:
        try:
            await bot.send_message(
                chat_id=TELEGRAM_CHAT_ID,
                text=f"🔍 Scan complete — no setups ≥{MIN_SCORE}% found\n_{datetime.utcnow().strftime('%H:%M UTC')}_",
                parse_mode=ParseMode.MARKDOWN,
            )
        except Exception:
            pass


async def main():
    log.info("Confluence Scanner Bot starting...")
    log.info(f"Min score: {MIN_SCORE}% | Interval: {SCAN_INTERVAL}s | Top pairs: {TOP_N_PAIRS}")

    bot = Bot(token=TELEGRAM_TOKEN)

    # Send startup message
    try:
        await bot.send_message(
            chat_id=TELEGRAM_CHAT_ID,
            text=f"🤖 *Confluence Scanner Bot started*\n\nScanning every {SCAN_INTERVAL//60} minutes\nMin confidence: {MIN_SCORE}%\nPairs: Top {TOP_N_PAIRS} Binance + {TOP_N_PAIRS} MEXC perps",
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception as e:
        log.error(f"Startup message failed: {e}")

    while True:
        try:
            await run_scan(bot)
        except Exception as e:
            log.error(f"Scan cycle error: {e}")
            try:
                await bot.send_message(
                    chat_id=TELEGRAM_CHAT_ID,
                    text=f"⚠️ Scanner error: `{str(e)[:200]}`",
                    parse_mode=ParseMode.MARKDOWN,
                )
            except Exception:
                pass

        log.info(f"Sleeping {SCAN_INTERVAL}s until next scan...")
        await asyncio.sleep(SCAN_INTERVAL)


if __name__ == "__main__":
    asyncio.run(main())
