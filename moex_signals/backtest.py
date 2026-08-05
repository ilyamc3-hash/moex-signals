"""
Бэктест: прогоняет логику сигналов по всей истории свечей и считает,
как часто цена доходила до тейка раньше, чем до стопа.

Это НЕ полноценный симулятор портфеля (без комиссий, проскальзывания,
размера позиции) — а честная проверка: "паттерн + фильтры" лучше монетки или нет.
"""
from dataclasses import dataclass

import pandas as pd

from . import config
from .signals import evaluate_last_candle


@dataclass
class TradeResult:
    secid: str
    date: str
    pattern: str
    direction: str
    score: int
    outcome: str    # WIN / LOSS / OPEN


def check_outcome(direction: str, stop: float, take: float, future: pd.DataFrame) -> str:
    """
    Смотрит на будущие свечи: что задето раньше — стоп или тейк.
    WIN / LOSS / OPEN (если в пределах переданных свечей ничего не задето).
    Общая для бэктеста и live-проверки открытых прод-сигналов (check_open_signals
    в main.py) — исключает расхождение между оценкой исхода на истории и в проде.
    """
    for _, f in future.iterrows():
        if direction == "LONG":
            if f["low"] <= stop:
                return "LOSS"
            if f["high"] >= take:
                return "WIN"
        else:
            if f["high"] >= stop:
                return "LOSS"
            if f["low"] <= take:
                return "WIN"
    return "OPEN"


def backtest_ticker(secid: str, df: pd.DataFrame,
                    horizon: int = config.OUTCOME_HORIZON_DAYS) -> list[TradeResult]:
    """
    Идём по истории: на каждой свече вызываем ту же evaluate_last_candle,
    что работает в проде (никакой отдельной 'бэктест-логики' — исключаем расхождение).
    Затем смотрим следующие `horizon` свечей: что цена задела раньше — тейк или стоп.
    """
    results: list[TradeResult] = []
    for end in range(60, len(df)):
        window = df.iloc[:end + 1].reset_index(drop=True)
        sig = evaluate_last_candle(secid, window)
        if sig is None:
            continue

        future = df.iloc[end + 1: end + 1 + horizon]
        outcome = check_outcome(sig.direction, sig.stop, sig.take, future)

        results.append(TradeResult(secid, sig.date, sig.pattern,
                                   sig.direction, sig.score, outcome))
    return results


def pattern_winrates(closed: pd.DataFrame) -> list[tuple[str, int, float]]:
    """
    (паттерн, n закрытых WIN+LOSS, winrate%) по каждому паттерну, встретившемуся
    в `closed`. Общая формула для бэктеста (summarize) и прод-сводки
    (daily_summary в main.py) — чтобы посчитанный на истории и на живых
    сигналах winrate по паттерну не мог разойтись из-за двух разных формул.
    `closed` — DataFrame с колонками "pattern" и "outcome" (только WIN/LOSS строки).
    """
    out = []
    for pat, g in closed.groupby("pattern"):
        n = len(g)
        wr = (g["outcome"] == "WIN").mean() * 100
        out.append((pat, n, float(wr)))
    return out


def summarize(results: list[TradeResult]) -> str:
    if not results:
        return "Сигналов на истории не найдено."
    df = pd.DataFrame([r.__dict__ for r in results])
    closed = df[df["outcome"] != "OPEN"]
    lines = [f"Всего сигналов: {len(df)} (закрыто: {len(closed)})"]
    if len(closed):
        wr = (closed["outcome"] == "WIN").mean() * 100
        lines.append(f"Winrate: {wr:.0f}% при R:R = 1:{config.TAKE_ATR_MULT / config.STOP_ATR_MULT:.0f} "
                     f"(безубыток ≈ {100 / (1 + config.TAKE_ATR_MULT / config.STOP_ATR_MULT):.0f}%)")
        lines.append("")
        lines.append("По паттернам:")
        for pat, n, pwr in pattern_winrates(closed):
            lines.append(f"  {pat}: {n} сигн., winrate {pwr:.0f}%")
        lines.append("")
        lines.append("Средний скор WIN: {:.0f} | LOSS: {:.0f}".format(
            closed[closed.outcome == "WIN"]["score"].mean() if (closed.outcome == "WIN").any() else 0,
            closed[closed.outcome == "LOSS"]["score"].mean() if (closed.outcome == "LOSS").any() else 0,
        ))
    return "\n".join(lines)
