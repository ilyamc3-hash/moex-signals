"""
Свечные паттерны на чистом pandas/numpy.
Сознательно БЕЗ TA-Lib: его C-зависимость — частая точка отказа при деплое,
а нужные нам 4 надёжных паттерна легко и прозрачно считаются вручную.

Каждая функция возвращает Series: +1 (бычий), -1 (медвежий), 0 (нет паттерна).
Сигнал ставится на СВЕЧЕ ЗАВЕРШЕНИЯ паттерна.
"""
import numpy as np
import pandas as pd


def _body(df: pd.DataFrame) -> pd.Series:
    return (df["close"] - df["open"]).abs()


def _range(df: pd.DataFrame) -> pd.Series:
    return (df["high"] - df["low"]).replace(0, np.nan)


def engulfing(df: pd.DataFrame) -> pd.Series:
    """
    Поглощение: тело текущей свечи полностью перекрывает тело предыдущей,
    направления свечей противоположны, тело текущей значимое (не микросвеча).
    Самый статистически стабильный паттерн — основной в нашей логике.
    """
    o, c = df["open"], df["close"]
    po, pc = o.shift(1), c.shift(1)

    body_ok = _body(df) > 0.5 * _body(df).shift(1).rolling(20, min_periods=5).mean()

    bull = (pc < po) & (c > o) & (c >= po) & (o <= pc) & body_ok
    bear = (pc > po) & (c < o) & (c <= po) & (o >= pc) & body_ok

    out = pd.Series(0, index=df.index)
    out[bull] = 1
    out[bear] = -1
    return out


def hammer(df: pd.DataFrame) -> pd.Series:
    """
    Молот (бычий) / Падающая звезда (медвежий).
    Молот: маленькое тело в верхней части диапазона, длинная нижняя тень (>= 2 тел),
    появляется после локального снижения.
    """
    o, h, l, c = df["open"], df["high"], df["low"], df["close"]
    body = _body(df)
    rng = _range(df)
    upper = h - pd.concat([o, c], axis=1).max(axis=1)
    lower = pd.concat([o, c], axis=1).min(axis=1) - l

    small_body = body <= 0.35 * rng
    downtrend = c.shift(1) < c.shift(1).rolling(5, min_periods=3).mean()
    uptrend = c.shift(1) > c.shift(1).rolling(5, min_periods=3).mean()

    is_hammer = small_body & (lower >= 2 * body) & (upper <= 0.3 * rng) & downtrend
    is_star = small_body & (upper >= 2 * body) & (lower <= 0.3 * rng) & uptrend

    out = pd.Series(0, index=df.index)
    out[is_hammer] = 1
    out[is_star] = -1
    return out


def morning_evening_star(df: pd.DataFrame) -> pd.Series:
    """
    Утренняя звезда (бычий разворот) / Вечерняя звезда (медвежий).
    Три свечи: длинная по тренду -> маленькое тело (нерешительность) ->
    длинная против тренда, закрывающаяся глубоко в теле первой.
    """
    o, c = df["open"], df["close"]
    body = _body(df)
    avg_body = body.shift(1).rolling(20, min_periods=5).mean()

    long1 = body.shift(2) > avg_body.shift(2)
    small2 = body.shift(1) < 0.5 * avg_body.shift(1)
    long3 = body > avg_body

    bear1 = c.shift(2) < o.shift(2)
    bull3 = c > o
    deep_up = c > (o.shift(2) + c.shift(2)) / 2
    morning = long1 & bear1 & small2 & long3 & bull3 & deep_up

    bull1 = c.shift(2) > o.shift(2)
    bear3 = c < o
    deep_dn = c < (o.shift(2) + c.shift(2)) / 2
    evening = long1 & bull1 & small2 & long3 & bear3 & deep_dn

    out = pd.Series(0, index=df.index)
    out[morning] = 1
    out[evening] = -1
    return out


def doji(df: pd.DataFrame) -> pd.Series:
    """
    Доджи — тело < 10% диапазона. Сам по себе НЕ сигнал:
    используется только как фильтр неопределённости (снижает скор других сигналов).
    Возвращает 1 если доджи, 0 иначе.
    """
    return ((_body(df) <= 0.1 * _range(df)).fillna(False)).astype(int)


PATTERN_FUNCS = {
    "Engulfing": engulfing,
    "Morning/Evening Star": morning_evening_star,
}
# Hammer/Star отключён: бэктест на реальных данных MOEX (2026-08-05) показал
# winrate 22.3% [95% CI 18-28%] при безубытке 33.3% на R:R 1:2 — статистически
# значимо убыточен (n=247). Функция hammer() оставлена в коде на случай
# пересмотра логики паттерна, но из отбора сигналов исключена.


def detect_all(df: pd.DataFrame) -> pd.DataFrame:
    """Прогоняет все паттерны, возвращает DataFrame с колонкой на каждый + doji."""
    out = pd.DataFrame(index=df.index)
    for name, fn in PATTERN_FUNCS.items():
        out[name] = fn(df)
    out["doji"] = doji(df)
    return out
