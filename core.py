"""
GoldScalper X V2 PRO — Python/MT5 Edition
==========================================
Converted from Pine Script indicator "GoldScalper X V2 PRO — Text Signals".

Strategy filters (all must pass for a signal):
  1. Session filter     — optional; configurable time windows
  2. ATR volatility     — ATR in ticks must be >= minAtrTicks
  3. Dual trend filter  — M1 price vs M1 EMA50 AND M5 price vs M5 EMA50
  4. Pullback filter    — lowest(low, 6) touched EMA21, then close reclaimed EMA9 (buy)
                          highest(high, 6) touched EMA21, then close fell below EMA9 (sell)
  5. Min gap filter     — distance from last signal price >= minGapTicks
  6. EMA crossover      — EMA9 crosses above EMA21 (buy) / below (sell)
  7. RSI filter         — RSI >= 50 for buy, RSI <= 50 for sell
  8. Candle color       — bullish candle for buy, bearish candle for sell

Requirements:
    pip install MetaTrader5 pandas numpy ta schedule
"""

import time
import logging
import schedule
from datetime import datetime, time as dtime

import MetaTrader5 as mt5
import pandas as pd
import numpy as np
import ta

# ─────────────────────────────────────────────
#  CONFIGURATION  (mirrors Pine Script inputs)
# ─────────────────────────────────────────────
MT5_LOGIN    = 24849348
MT5_PASSWORD = "x2TGQ^&x"
MT5_SERVER   = "VantageInternational-Demo"

SYMBOLS           = [
    "XAUUSD+",   # Gold
    # "EURUSD+",   # Euro / US Dollar
    # "GBPUSD+",   # British Pound / US Dollar
    # "USDJPY+",   # US Dollar / Japanese Yen
    # "USDCHF+",   # US Dollar / Swiss Franc
    # "AUDUSD+",   # Australian Dollar / US Dollar
    # "USDCAD+",   # US Dollar / Canadian Dollar
    # "NZDUSD+",   # New Zealand Dollar / US Dollar
    # "GBPJPY+",   # British Pound / Japanese Yen
    # "EURJPY+",   # Euro / Japanese Yen
]
ALLOW_DYNAMIC_LOT = True     # True = scale lot by balance; False = use fixed LOT_SIZE
LOT_SIZE          = 0.01     # fixed lot used when ALLOW_DYNAMIC_LOT = False
LOT_SIZE_PER_100  = 0.01     # 0.01 lot for every $100 of balance (dynamic mode)
MIN_LOT           = 0.01     # broker minimum
MAX_LOT           = 0.10     # safety cap
MAGIC_NUMBER      = 20260408
SCAN_INTERVAL_SEC = 30

# EMA / RSI
FAST_EMA_LEN  = 9
SLOW_EMA_LEN  = 21
RSI_LEN       = 14
RSI_BUY_MIN   = 50.0
RSI_SELL_MAX  = 50.0

# ATR
ATR_LEN              = 14
MIN_ATR_TICKS        = 100   # XAUUSD — gold moves in large tick ranges
FOREX_MIN_ATR_TICKS  = 15    # forex pairs — smaller tick ranges; 6-10 is typical M1 ATR

# Candle color requirement
REQUIRE_CANDLE_COLOR = True

# Dual trend filter
USE_DUAL_TREND   = True
TREND_EMA_M1_LEN = 50
TREND_EMA_M5_LEN = 50
ADX_THRESHOLD   = 20        # minimum ADX value for dual trend filter to be active; lower = more signals, higher = stronger trend requirement

# Pullback filter
USE_PULLBACK      = True
PULLBACK_LOOKBACK = 6
PULLBACK_EMA_LEN  = 21
RECLAIM_EMA_LEN   = 9

# Session filter (UTC times)
USE_SESSION_FILTER = False
SESSION_MORNING = (dtime(0, 30), dtime(2, 30))   # 06:00–08:00 IST
SESSION_1 = (dtime(7, 0),  dtime(11, 0))   # 07:00-11:00 UTC
SESSION_2 = (dtime(13, 0), dtime(17, 0))   # 13:00-17:00 UTC

# Min gap filter
USE_MIN_GAP    = True
MIN_GAP_TICKS  = 120

# ATR-based SL/TP
ATR_SL_MULT        = 1.0   # XAUUSD
ATR_TP_MULT        = 1.2   # XAUUSD
FOREX_ATR_SL_MULT  = 5   # forex pairs — wider SL to avoid noise-triggered stops
FOREX_ATR_TP_MULT  = 7.5   # forex pairs — maintains ~1:1.5 RR
XAUUSD_BASE        = "XAUUSD"  # prefix check; handles XAUUSD+

# ─────────────────────────────────────────────
#  LOGGING
# ─────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  [%(levelname)s]  %(message)s",
    handlers=[
        logging.FileHandler("goldscalper_x_v2.log", encoding="utf-8"),
        logging.StreamHandler(stream=open(1, "w", encoding="utf-8", closefd=False)),
    ],
)
log = logging.getLogger(__name__)

# ─────────────────────────────────────────────
#  PER-SYMBOL STATE  (mirrors Pine var variables)
# ─────────────────────────────────────────────
last_buy_price:  dict[str, float] = {}
last_sell_price: dict[str, float] = {}


# ─────────────────────────────────────────────
#  MT5 HELPERS
# ─────────────────────────────────────────────
def connect() -> bool:
    if not mt5.initialize(login=MT5_LOGIN, password=MT5_PASSWORD, server=MT5_SERVER):
        log.error("MT5 init failed: %s", mt5.last_error())
        return False
    info = mt5.account_info()
    log.info("Connected: %s | Balance: %.2f %s", info.name, info.balance, info.currency)
    return True


def calc_lot_size(symbol: str) -> float:
    """Return lot size: dynamic (balance-scaled) or fixed, based on ALLOW_DYNAMIC_LOT."""
    if not ALLOW_DYNAMIC_LOT:
        return LOT_SIZE

    account = mt5.account_info()
    info    = mt5.symbol_info(symbol)
    if account is None or info is None:
        return MIN_LOT

    raw_lot = (account.balance / 100.0) * LOT_SIZE_PER_100
    step    = info.volume_step if info.volume_step > 0 else 0.01
    lot     = max(MIN_LOT, min(MAX_LOT, round(raw_lot // step * step, 2)))
    log.info("💰  Balance=%.2f → Lot=%.2f (step=%.2f)", account.balance, lot, step)
    return lot


def get_bars(symbol: str, timeframe: int, count: int = 200) -> pd.DataFrame | None:
    rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, count)
    if rates is None or len(rates) < 50:
        return None
    df = pd.DataFrame(rates)
    df["time"] = pd.to_datetime(df["time"], unit="s")
    return df


def mintick(symbol: str) -> float:
    info = mt5.symbol_info(symbol)
    return info.point if info else 0.00001


def position_exists(symbol: str, direction: str) -> bool:
    positions = mt5.positions_get(symbol=symbol)
    if not positions:
        return False
    order_type = mt5.ORDER_TYPE_BUY if direction == "long" else mt5.ORDER_TYPE_SELL
    return any(p.type == order_type and p.magic == MAGIC_NUMBER for p in positions)


def send_order(symbol: str, direction: str, sl: float, tp: float) -> bool:
    tick = mt5.symbol_info_tick(symbol)
    info = mt5.symbol_info(symbol)
    if tick is None or info is None:
        return False

    if not info.trade_mode == mt5.SYMBOL_TRADE_MODE_FULL:
        log.warning("❌  %s not tradable (trade_mode=%s)", symbol, info.trade_mode)
        return False

    price      = tick.ask if direction == "long" else tick.bid
    order_type = mt5.ORDER_TYPE_BUY if direction == "long" else mt5.ORDER_TYPE_SELL
    digits     = info.digits

    # Enforce broker minimum stop distance (trade_stops_level in points)
    min_dist = (info.trade_stops_level + 5) * info.point  # +5 points buffer
    if direction == "long":
        sl = min(sl, round(price - min_dist, digits))
        tp = max(tp, round(price + min_dist, digits))
    else:
        sl = max(sl, round(price + min_dist, digits))
        tp = min(tp, round(price - min_dist, digits))

    # Resolve filling mode from broker bitmask
    if info.filling_mode & 1:
        filling_mode = mt5.ORDER_FILLING_FOK
    elif info.filling_mode & 2:
        filling_mode = mt5.ORDER_FILLING_IOC
    else:
        filling_mode = mt5.ORDER_FILLING_RETURN

    request = {
        "action":       mt5.TRADE_ACTION_DEAL,
        "symbol":       symbol,
        "volume":       calc_lot_size(symbol),
        "type":         order_type,
        "price":        round(price, digits),
        "sl":           round(sl, digits),
        "tp":           round(tp, digits),
        "deviation":    10,
        "magic":        MAGIC_NUMBER,
        "comment":      "GoldScalper_X_V2",
        "type_time":    mt5.ORDER_TIME_GTC,
        "type_filling": filling_mode,
    }

    result = mt5.order_send(request)
    if result.retcode == mt5.TRADE_RETCODE_DONE:
        log.info("✅  %s %s OPEN | Price=%.5f  SL=%.5f  TP=%.5f",
                 symbol, direction.upper(), price, sl, tp)
        return True
    else:
        log.warning("❌  Order failed %s %s | retcode=%s comment=%s",
                    symbol, direction, result.retcode, result.comment)
        return False


# ─────────────────────────────────────────────
#  INDICATOR HELPERS
# ─────────────────────────────────────────────
def ema(series: pd.Series, length: int) -> pd.Series:
    return series.ewm(span=length, adjust=False).mean()


def rsi(series: pd.Series, length: int) -> pd.Series:
    return ta.momentum.RSIIndicator(series, window=length).rsi()


def atr(df: pd.DataFrame, length: int) -> pd.Series:
    return ta.volatility.AverageTrueRange(df["high"], df["low"], df["close"],
                                          window=length).average_true_range()


def adx(df: pd.DataFrame, length: int = 14) -> pd.Series:
    """Return the ADX line (0–100). Higher = stronger trend, lower = weak/ranging."""
    indicator = ta.trend.ADXIndicator(df["high"], df["low"], df["close"], window=length)
    return indicator.adx()


# ─────────────────────────────────────────────
#  SESSION FILTER
# ─────────────────────────────────────────────
def in_session(now_utc: dtime) -> bool:
    if not USE_SESSION_FILTER:
        return True
    in_s1 = SESSION_1[0] <= now_utc <= SESSION_1[1]
    in_s2 = SESSION_2[0] <= now_utc <= SESSION_2[1]
    in_s3 = SESSION_MORNING[0] <= now_utc <= SESSION_MORNING[1]
    return in_s1 or in_s2 or in_s3


# ─────────────────────────────────────────────
#  CORE STRATEGY
# ─────────────────────────────────────────────
def analyze_symbol(symbol: str) -> None:
    log.info("── Scanning %s ──────────────────────────────", symbol)
    mt_symbol = symbol

    # ── Fetch bars ──────────────────────────────────────────────────────────
    m1 = get_bars(mt_symbol, mt5.TIMEFRAME_M1, 300)
    m5 = get_bars(mt_symbol, mt5.TIMEFRAME_M5, 300)

    if m1 is None:
        log.warning("No M1 data for %s", symbol)
        return
    if m5 is None:
        log.warning("No M5 data for %s", symbol)
        return

    tick_size = mintick(mt_symbol)

    # ── Indicators on M1 (current timeframe) ────────────────────────────────
    close = m1["close"]
    high  = m1["high"]
    low   = m1["low"]

    fast_ema  = ema(close, FAST_EMA_LEN)
    slow_ema  = ema(close, SLOW_EMA_LEN)
    rsi_v     = rsi(close, RSI_LEN)
    atr_v     = atr(m1, ATR_LEN)
    adx_v     = adx(m1, 14)

    # Latest (last confirmed) bar = iloc[-2] to avoid look-ahead on forming bar
    idx = -2

    atr_ticks     = atr_v.iloc[idx] / tick_size if tick_size > 0 else 0
    is_xauusd_atr = symbol.upper().startswith(XAUUSD_BASE)
    min_atr       = MIN_ATR_TICKS if is_xauusd_atr else FOREX_MIN_ATR_TICKS
    atr_ok        = atr_ticks >= min_atr

    bull = close.iloc[idx] > m1["open"].iloc[idx]
    bear = close.iloc[idx] < m1["open"].iloc[idx]

    # EMA crossover: fast crossed above/below slow on confirmed bar
    cross_up   = fast_ema.iloc[idx] > slow_ema.iloc[idx]  #and fast_ema.iloc[idx - 1] <= slow_ema.iloc[idx - 1]
    cross_down = fast_ema.iloc[idx] < slow_ema.iloc[idx] #and fast_ema.iloc[idx - 1] >= slow_ema.iloc[idx - 1]

    # ── Session filter ──────────────────────────────────────────────────────
    bar_time    = m1["time"].iloc[idx].to_pydatetime()
    session_ok  = in_session(bar_time.time())

    # ── Dual trend filter ────────────────────────────────────────────────────
    ema_m1      = ema(close, TREND_EMA_M1_LEN)
    m5_close    = m5["close"]
    ema_m5      = ema(m5_close, TREND_EMA_M5_LEN)

    trend_buy_ok  = (not USE_DUAL_TREND) or (close.iloc[idx] >= ema_m1.iloc[idx] and m5_close.iloc[-2] >= ema_m5.iloc[-2])
    trend_sell_ok = (not USE_DUAL_TREND) or (close.iloc[idx] <= ema_m1.iloc[idx] and m5_close.iloc[-2] <= ema_m5.iloc[-2])

    # ── Pullback filter ──────────────────────────────────────────────────────
    ema_pb  = ema(close, PULLBACK_EMA_LEN)
    ema_rec = ema(close, RECLAIM_EMA_LEN)

    lookback_slice = slice(idx - PULLBACK_LOOKBACK, idx)
    touched_buy  = low.iloc[lookback_slice].min() < ema_pb.iloc[idx]
    touched_sell = high.iloc[lookback_slice].max() > ema_pb.iloc[idx]

    pullback_buy_ok  = (not USE_PULLBACK) or (touched_buy  and (close.iloc[idx] > ema_rec.iloc[idx] and low.iloc[idx] < ema_rec.iloc[idx]))
    pullback_sell_ok = (not USE_PULLBACK) or (touched_sell and (close.iloc[idx] < ema_rec.iloc[idx] and high.iloc[idx] > ema_rec.iloc[idx]))

    # ── Min gap filter ───────────────────────────────────────────────────────
    cur_price  = close.iloc[idx]
    min_gap    = MIN_GAP_TICKS * tick_size

    last_buy  = last_buy_price.get(symbol)
    last_sell = last_sell_price.get(symbol)

    gap_ok_buy  = (not USE_MIN_GAP) or (last_buy  is None) or (abs(cur_price - last_buy)  >= min_gap)
    gap_ok_sell = (not USE_MIN_GAP) or (last_sell is None) or (abs(cur_price - last_sell) >= min_gap)

    # ── RSI ──────────────────────────────────────────────────────────────────
    rsi_val = rsi_v.iloc[idx]

    # ── ADX ──────────────────────────────────────────────────────────────────
    adx_val = adx_v.iloc[idx]
    adx_ok  = adx_val >= ADX_THRESHOLD

    # ── Signal logic ─────────────────────────────────────────────────────────
    buy_signal = (
        session_ok and atr_ok and adx_ok and trend_buy_ok and pullback_buy_ok
        and gap_ok_buy and cross_up
        and rsi_val >= RSI_BUY_MIN
        and (not REQUIRE_CANDLE_COLOR or bull)
    )

    sell_signal = (
        session_ok and atr_ok and adx_ok and trend_sell_ok and pullback_sell_ok
        and gap_ok_sell and cross_down
        and rsi_val <= RSI_SELL_MAX
        and (not REQUIRE_CANDLE_COLOR or bear)
    )

    # ── Debug dashboard ───────────────────────────────────────────────────────
    log.info(
        "[%s] ATR=%.6f | ATR_TICKS=%.1f | ADX=%.1f | GapB=%s GapS=%s | RSI=%.1f | TrendB=%s TrendS=%s | PBB=%s PBS=%s | CrossU=%s CrossD=%s",
        symbol, atr_v.iloc[idx], atr_ticks, adx_v.iloc[idx],
        "OK" if gap_ok_buy  else "NO",
        "OK" if gap_ok_sell else "NO",
        rsi_val,
        "OK" if trend_buy_ok  else "NO",
        "OK" if trend_sell_ok else "NO",
        "OK" if pullback_buy_ok  else "NO",
        "OK" if pullback_sell_ok else "NO",
        cross_up, cross_down,
    )

    # ── Execute ───────────────────────────────────────────────────────────────
    is_xauusd  = symbol.upper().startswith(XAUUSD_BASE)
    sl_mult    = ATR_SL_MULT       if is_xauusd else FOREX_ATR_SL_MULT
    tp_mult    = ATR_TP_MULT       if is_xauusd else FOREX_ATR_TP_MULT

    if buy_signal and not position_exists(mt_symbol, "long"):
        sl = cur_price - sl_mult * atr_v.iloc[idx]
        tp = cur_price + tp_mult * atr_v.iloc[idx]
        if send_order(mt_symbol, "long", sl, tp):
            last_buy_price[symbol] = cur_price

    if sell_signal and not position_exists(mt_symbol, "short"):
        sl = cur_price + sl_mult * atr_v.iloc[idx]
        tp = cur_price - tp_mult * atr_v.iloc[idx]
        if send_order(mt_symbol, "short", sl, tp):
            last_sell_price[symbol] = cur_price


# ─────────────────────────────────────────────
#  SCAN LOOP
# ─────────────────────────────────────────────
def scan_all() -> None:
    log.info("════ Scan started: %s ════", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    for symbol in SYMBOLS:
        try:
            analyze_symbol(symbol)
        except Exception as exc:
            log.exception("Error scanning %s: %s", symbol, exc)
    log.info("════ Scan complete ════\n\n")


def main() -> None:
    log.info("Starting GoldScalper X V2 PRO")
    log.info("Symbols: %s", SYMBOLS)
    log.info(
        "Strategy: EMA%d/EMA%d crossover | RSI%d | ATR>=%d ticks | DualTrend=%s | Pullback=%s | RR 1:%.1f",
        FAST_EMA_LEN, SLOW_EMA_LEN, RSI_LEN, MIN_ATR_TICKS,
        USE_DUAL_TREND, USE_PULLBACK, ATR_TP_MULT / ATR_SL_MULT,
    )

    if not connect():
        return

    # Run once immediately, then on schedule
    scan_all()
    schedule.every(SCAN_INTERVAL_SEC).seconds.do(scan_all)

    while True:
        schedule.run_pending()
        time.sleep(1)


if __name__ == "__main__":
    main()
