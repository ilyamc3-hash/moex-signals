"""
Генерация сигналов: паттерн -> фильтры -> скоринг -> стоп/тейк.
Правило надёжности: голый паттерн никогда не отправляется —
только паттерн + объём/уровень/тренд, и только если скор >= порога.
"""
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from . import config
from .patterns import detect_all, PATTERN_FUNCS


@dataclass
class Signal:
    secid: str
    date: str
    direction: str          # LONG / SHORT
    pattern: str
    price: float
    score: int
    stop: float
    take: float
    details: dict = field(default_factory=dict)


# ---------- индикаторы-помощники ----------

def atr(df: pd.DataFrame, period: int = config.ATR_PERIOD) -> pd.Series:
    h, l, c = df["high"], df["low"], df["close"]
    tr = pd.concat([h - l, (h - c.shift(1)).abs(), (l - c.shift(1)).abs()], axis=1).max(axis=1)
    return tr.rolling(period, min_periods=period).mean()


def rsi(df: pd.DataFrame, period: int = 14) -> pd.Series:
    delta = df["close"].diff()
    gain = delta.clip(lower=0).rolling(period, min_periods=period).mean()
    loss = (-delta.clip(upper=0)).rolling(period, min_periods=period).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - 100 / (1 + rs)


def find_levels(df: pd.DataFrame, lookback: int = config.LEVEL_LOOKBACK) -> list[float]:
    """
    Значимые уровни = локальные экстремумы (окно 5 свечей) за lookback дней,
    сгруппированные: близкие экстремумы (<1%) сливаются в один уровень.
    Чем больше касаний, тем уровень значимее — берём уровни с >= 2 касаниями.
    """
    tail = df.tail(lookback)
    highs, lows = tail["high"].values, tail["low"].values
    raw: list[float] = []
    for i in range(2, len(tail) - 2):
        if highs[i] == max(highs[i - 2:i + 3]):
            raw.append(float(highs[i]))
        if lows[i] == min(lows[i - 2:i + 3]):
            raw.append(float(lows[i]))
    if not raw:
        return []

    raw.sort()
    groups: list[list[float]] = [[raw[0]]]
    for x in raw[1:]:
        if abs(x - groups[-1][-1]) / groups[-1][-1] < 0.01:
            groups[-1].append(x)
        else:
            groups.append([x])
    return [float(np.mean(g)) for g in groups if len(g) >= 2]


# ---------- скоринг и генерация ----------

def _near_level(price: float, levels: list[float]) -> float | None:
    for lv in levels:
        if abs(price - lv) / lv * 100 <= config.LEVEL_TOLERANCE_PCT:
            return lv
    return None


def evaluate_last_candle(secid: str, df: pd.DataFrame) -> Signal | None:
    """
    Проверяет ПОСЛЕДНЮЮ ЗАВЕРШЁННУЮ свечу на сигнал.
    Возвращает Signal или None (нет паттерна / скор ниже порога).
    """
    if len(df) < 60:
        return None

    pats = detect_all(df)
    i = df.index[-1]
    row = df.iloc[-1]

    # какой паттерн сработал (приоритет по порядку в PATTERN_FUNCS)
    hit_name, hit_dir = None, 0
    for name in PATTERN_FUNCS:
        v = int(pats.loc[i, name])
        if v != 0:
            hit_name, hit_dir = name, v
            break
    if hit_name is None:
        return None

    score = config.SCORE_WEIGHTS["pattern"]
    details: dict = {"pattern_dir": hit_dir}

    # фильтр 1: объём
    vol_avg = df["volume"].shift(1).rolling(config.VOLUME_LOOKBACK).mean().iloc[-1]
    vol_ratio = float(row["volume"] / vol_avg) if vol_avg and not np.isnan(vol_avg) else 0.0
    details["volume_ratio"] = round(vol_ratio, 2)
    if vol_ratio >= config.VOLUME_CONFIRM_RATIO:
        score += config.SCORE_WEIGHTS["volume"]

    # фильтр 2: уровень
    levels = find_levels(df)
    lv = _near_level(float(row["close"]), levels)
    details["level"] = round(lv, 2) if lv else None
    if lv is not None:
        score += config.SCORE_WEIGHTS["level"]

    # фильтр 3: тренд (цена относительно SMA50)
    sma50 = df["close"].rolling(50).mean().iloc[-1]
    trend_up = float(row["close"]) > float(sma50)
    if (hit_dir > 0 and trend_up) or (hit_dir < 0 and not trend_up):
        score += config.SCORE_WEIGHTS["trend"]
    details["trend_up"] = bool(trend_up)

    # штраф: доджи на предыдущей свече = неопределённость
    if int(pats["doji"].iloc[-2]) == 1:
        score -= 10
        details["doji_before"] = True

    details["rsi"] = round(float(rsi(df).iloc[-1]), 1)

    if score < config.MIN_SIGNAL_SCORE:
        return None

    a = float(atr(df).iloc[-1])
    price = float(row["close"])
    if hit_dir > 0:
        stop, take = price - config.STOP_ATR_MULT * a, price + config.TAKE_ATR_MULT * a
    else:
        stop, take = price + config.STOP_ATR_MULT * a, price - config.TAKE_ATR_MULT * a

    return Signal(
        secid=secid,
        date=str(pd.Timestamp(row["date"]).date()),
        direction="LONG" if hit_dir > 0 else "SHORT",
        pattern=hit_name,
        price=round(price, 2),
        score=int(score),
        stop=round(stop, 2),
        take=round(take, 2),
        details=details,
    )


def format_signal(sig: Signal) -> str:
    """Карточка сигнала для Telegram — тот формат, что обсуждали."""
    emoji = "📈" if sig.direction == "LONG" else "📉"
    lines = [
        f"{emoji} {sig.secid} — {sig.direction} (сила: {sig.score}/100)",
        "",
        f"Паттерн: {sig.pattern} (дневной ТФ)",
    ]
    d = sig.details
    if d.get("volume_ratio", 0) >= config.VOLUME_CONFIRM_RATIO:
        lines.append(f"Подтверждение: объём x{d['volume_ratio']} к среднему")
    if d.get("level"):
        kind = "поддержки" if sig.direction == "LONG" else "сопротивления"
        lines.append(f"Уровень: у {kind} {d['level']}")
    lines += [
        "",
        f"Цена: {sig.price}",
        f"RSI: {d.get('rsi', '—')}",
        f"Стоп: {sig.stop} | Тейк: {sig.take}",
        f"Дата свечи: {sig.date}",
    ]
    warns = []
    if d.get("volume_ratio", 0) < config.VOLUME_CONFIRM_RATIO:
        warns.append("объём ниже порога подтверждения")
    if not d.get("level"):
        warns.append("вдали от значимых уровней")
    if d.get("doji_before"):
        warns.append("доджи накануне (неопределённость)")
    if warns:
        lines += ["", "⚠️ " + "; ".join(warns)]
    return "\n".join(lines)
