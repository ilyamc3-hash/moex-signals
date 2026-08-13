"""
Второй, отдельный процесс: слушает входящие Telegram-команды (long polling,
aiogram) и отвечает read-only статистикой из signals.db. НЕ участвует в
генерации сигналов / скоринге / фильтрах — тот код (main.py, signals.py,
backtest.py) не трогаем, только читаем уже сохранённые данные.

Единственное исключение — мгновенные уведомления о закрытии сигналов
(notify_closed_signals): периодический таск внутри этого же долгоживущего
процесса, который дёргает check_open_signals из main.py (ту же функцию,
что использует run_scan раз в день) и шлёт короткую карточку, как только
сигнал перешёл из "открыт" в WIN/LOSS/EXPIRED. Формулу исхода не дублирует —
только вызывает существующую.

Запуск:  python -m moex_signals.bot
Прод:    отдельный systemd-сервис (deploy/moex-signals-bot.service, Type=simple,
         Restart=on-failure) — работает постоянно, параллельно с moex-signals.timer
         (тот раз в день делает scan и завершается, этот процесс не завершается никогда).

Команды:
  /pending  — открытые сигналы (outcome IS NULL): что ещё не закрылось
  /results  — статистика по закрытым сигналам (WIN/LOSS/EXPIRED) + winrate по паттернам
  /history  — последние закрытые сделки списком
  /help     — список команд
"""
import asyncio
import logging
from datetime import date, datetime, time as dtime
from zoneinfo import ZoneInfo

import pandas as pd
from aiogram import Bot, Dispatcher
from aiogram.filters import Command
from aiogram.types import BotCommand, Message
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from . import config
from .main import init_db, check_open_signals
from .backtest import pattern_winrates

log = logging.getLogger("bot")

dp = Dispatcher()

BOT_COMMANDS = [
    BotCommand(command="pending", description="Открытые сигналы, ожидающие исхода"),
    BotCommand(command="results", description="Статистика по закрытым сделкам"),
    BotCommand(command="history", description="Последние закрытые сделки"),
    BotCommand(command="help", description="Список команд бота"),
]

HELP_TEXT = (
    "Команды бота:\n\n"
    "/pending — открытые сигналы, ожидающие исхода\n"
    "/results — статистика по закрытым сделкам (winrate по паттернам)\n"
    "/history — последние закрытые сделки со списком (WIN/LOSS/EXPIRED)\n"
    "/help — этот список"
)

# Мгновенные уведомления о закрытии сигналов — только в течение торговой
# сессии MOEX (основная + вечерняя, см. main.py), по будням. Вне сессии
# новые свечи всё равно не появляются, лишние проверки не нужны.
_MOSCOW_TZ = ZoneInfo("Europe/Moscow")
_SESSION_START = dtime(9, 50)
_SESSION_END = dtime(23, 50)
_CLOSE_CHECK_INTERVAL_MINUTES = 20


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


_OUTCOME_EMOJI = {"WIN": "✅", "LOSS": "❌", "EXPIRED": "⏱️"}


def build_history_text(conn, limit: int = 10) -> str:
    rows = conn.execute(
        "SELECT secid, direction, pattern, outcome, price, outcome_at "
        "FROM signals WHERE outcome IN ('WIN','LOSS','EXPIRED') "
        "ORDER BY outcome_at DESC LIMIT ?", (limit,)
    ).fetchall()
    if not rows:
        return "Пока нет закрытых сделок, сигналы ещё в ожидании."

    entries = []
    for secid, direction, pattern, outcome, price, outcome_at in rows:
        emoji = _OUTCOME_EMOJI.get(outcome, "")
        closed_date = outcome_at.split(" ")[0] if outcome_at else "?"
        entries.append(
            f"{emoji} {secid} — {direction} ({pattern}): {outcome}\n"
            f"Вход: {price} | Закрыт: {closed_date}"
        )
    return f"📜 Последние закрытые сделки ({len(rows)}):\n\n" + "\n\n".join(entries)


def build_close_notification(c: dict) -> str:
    """Короткая карточка мгновенного уведомления о закрытии одного сигнала —
    её шлёт notify_closed_signals сразу по факту закрытия
    (отдельно от /history и вечерней сводки)."""
    emoji = _OUTCOME_EMOJI.get(c["outcome"], "")
    days = (date.today() - date.fromisoformat(c["date"])).days
    if c["outcome"] == "WIN":
        target = f"Вход {c['price']} → Тейк {c['take']}"
    elif c["outcome"] == "LOSS":
        target = f"Вход {c['price']} → Стоп {c['stop']}"
    else:
        target = f"Вход {c['price']} — за {config.OUTCOME_HORIZON_DAYS} дней ни стоп, ни тейк не достигнуты"
    return (
        f"{emoji} {c['secid']} {c['direction']} закрыт: {c['outcome']}\n"
        f"{target}\n"
        f"Держали {days} {_days_word(days)}"
    )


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


@dp.message(Command("history"))
async def cmd_history(message: Message) -> None:
    if not _authorized(message):
        return
    conn = init_db()
    try:
        text = build_history_text(conn)
    finally:
        conn.close()
    await message.answer(text)


@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    if not _authorized(message):
        return
    await message.answer(HELP_TEXT)


# ---------- мгновенные уведомления о закрытии (периодический таск) ----------

def _within_trading_session(now: datetime | None = None) -> bool:
    now = now or datetime.now(_MOSCOW_TZ)
    if now.weekday() >= 5:   # суббота/воскресенье
        return False
    return _SESSION_START <= now.time() <= _SESSION_END


def _check_open_signals_sync() -> list[dict]:
    """Открывает своё соединение и вызывает check_open_signals — вынесено в
    отдельную функцию, чтобы гонять её через asyncio.to_thread (сама проверка
    делает синхронные HTTP-запросы к ISS API за свечами, и без to_thread
    заблокировала бы event loop бота на время всего похода по тикерам,
    задерживая ответы на /pending и другие команды)."""
    conn = init_db()
    try:
        return check_open_signals(conn)
    finally:
        conn.close()


async def notify_closed_signals(bot: Bot) -> None:
    """Раз в _CLOSE_CHECK_INTERVAL_MINUTES минут в течение торговой сессии:
    проверяет открытые сигналы (через ту же check_open_signals, что и run_scan
    в main.py) и шлёт короткую карточку по каждому, что закрылся именно
    в этом вызове — не дожидаясь вечерней сводки."""
    if not config.TG_CHAT_ID or not _within_trading_session():
        return
    try:
        closed = await asyncio.to_thread(_check_open_signals_sync)
    except Exception:
        log.exception("Периодическая проверка закрытых сигналов упала")
        return

    for c in closed:
        try:
            await bot.send_message(config.TG_CHAT_ID, build_close_notification(c))
        except Exception:
            log.exception("Не удалось отправить уведомление о закрытии %s", c.get("secid"))


async def main() -> None:
    if not config.TG_BOT_TOKEN:
        raise SystemExit("TG_BOT_TOKEN не задан — бот не может запуститься")
    bot = Bot(token=config.TG_BOT_TOKEN)
    await bot.set_my_commands(BOT_COMMANDS)

    scheduler = AsyncIOScheduler(timezone=_MOSCOW_TZ)
    scheduler.add_job(notify_closed_signals, "interval",
                      minutes=_CLOSE_CHECK_INTERVAL_MINUTES, kwargs={"bot": bot},
                      max_instances=1, coalesce=True)
    scheduler.start()

    log.info("Бот команд запущен, слушаю /pending /results /history /help...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
