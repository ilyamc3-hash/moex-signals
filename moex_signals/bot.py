"""
Второй, отдельный процесс: слушает входящие Telegram-команды (long polling,
aiogram) и отвечает read-only статистикой из signals.db. НЕ участвует в
генерации сигналов / скоринге / фильтрах — тот код (main.py, signals.py,
backtest.py) не трогаем, только читаем уже сохранённые данные.

Запуск:  python -m moex_signals.bot
Прод:    отдельный systemd-сервис (deploy/moex-signals-bot.service, Type=simple,
         Restart=on-failure) — работает постоянно, параллельно с moex-signals.timer
         (тот раз в день делает scan и завершается, этот процесс не завершается никогда).

Команды:
  /pending  — открытые сигналы (outcome IS NULL): что ещё не закрылось
  /results  — статистика по закрытым сигналам (WIN/LOSS/EXPIRED) + winrate по паттернам
"""
import asyncio
import logging
from datetime import date

import pandas as pd
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import Message

from . import config
from .main import init_db
from .backtest import pattern_winrates

log = logging.getLogger("bot")

dp = Dispatcher()


def _authorized(message: Message) -> bool:
    """Отвечаем только владельцу (TG_CHAT_ID из .env) — в БД реальные торговые сигналы,
    не хотим, чтобы их мог запросить кто угодно, кто напишет боту."""
    return not config.TG_CHAT_ID or str(message.chat.id) == str(config.TG_CHAT_ID)


def _days_word(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not (12 <= n % 100 <= 14):
        return "дня"
    return "дней"


# ---------- построение текста ответа (без Telegram, чтобы можно было проверить отдельно) ----------

def build_pending_text(conn) -> str:
    rows = conn.execute(
        "SELECT secid, direction, pattern, price, stop, take, date "
        "FROM signals WHERE outcome IS NULL ORDER BY date, secid"
    ).fetchall()
    if not rows:
        return "Открытых сигналов нет — все сделки закрыты."

    today = date.today()
    entries = []
    for secid, direction, pattern, price, stop, take, sig_date in rows:
        days = (today - date.fromisoformat(sig_date)).days
        emoji = "📈" if direction == "LONG" else "📉"
        entries.append(
            f"{emoji} {secid} — {direction} ({pattern})\n"
            f"Вход: {price} | Стоп: {stop} | Тейк: {take}\n"
            f"Свеча от {sig_date}, в ожидании {days} {_days_word(days)}"
        )
    return f"⏳ В ожидании: {len(rows)}\n\n" + "\n\n".join(entries)


def build_results_text(conn) -> str:
    df = pd.read_sql_query(
        "SELECT pattern, outcome FROM signals WHERE outcome IN ('WIN','LOSS','EXPIRED')", conn)
    if df.empty:
        return "Пока нет закрытых сделок, сигналы ещё в ожидании."

    wins = int((df["outcome"] == "WIN").sum())
    losses = int((df["outcome"] == "LOSS").sum())
    expired = int((df["outcome"] == "EXPIRED").sum())
    closed = df[df["outcome"].isin(("WIN", "LOSS"))]
    n = len(closed)

    lines = ["📊 Результаты закрытых сделок", "", f"WIN: {wins} | LOSS: {losses} | EXPIRED: {expired}"]
    if n:
        wr = wins / n * 100
        lines.append(f"Winrate: {wr:.0f}% (n={n})")
        if n < config.MIN_SAMPLE_FOR_CONFIDENCE:
            lines.append("⚠️ мало данных — цифры ориентировочные")
    else:
        lines.append("Winrate: н/д (есть только истёкшие сигналы, WIN/LOSS пока нет)")

    stats = pattern_winrates(closed)
    if stats:
        lines += ["", "По паттернам:"]
        for pat, pn, pwr in stats:
            lines.append(f"  {pat}: {pwr:.0f}% (n={pn})")

    return "\n".join(lines)


# ---------- handlers ----------

@dp.message(Command("pending"))
async def cmd_pending(message: Message) -> None:
    if not _authorized(message):
        return
    conn = init_db()
    try:
        text = build_pending_text(conn)
    finally:
        conn.close()
    await message.answer(text)


@dp.message(Command("results"))
async def cmd_results(message: Message) -> None:
    if not _authorized(message):
        return
    conn = init_db()
    try:
        text = build_results_text(conn)
    finally:
        conn.close()
    await message.answer(text)


async def main() -> None:
    if not config.TG_BOT_TOKEN:
        raise SystemExit("TG_BOT_TOKEN не задан — бот не может запуститься")
    bot = Bot(token=config.TG_BOT_TOKEN)
    log.info("Бот команд запущен, слушаю /pending и /results...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
