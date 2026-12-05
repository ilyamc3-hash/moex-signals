"""
Точка входа.

Режимы:
  python -m moex_signals.main scan       — один проход: отобрать бумаги, найти сигналы, отправить
  python -m moex_signals.main backtest   — бэктест логики на истории по всем отобранным бумагам
  python -m moex_signals.main summary    — сводка по накопленным сигналам в Telegram

Прод-режим: повесить `scan` на systemd-timer на 23:55 МСК по будням
(после закрытия вечерней сессии MOEX, 19:05-23:50 МСК — до этого момента
дневная свеча ещё не финальна) — cron внутри процесса не нужен.
`summary` имеет смысл вешать на отдельный timer следом, например на 19:10.
"""
import json
import sqlite3
import sys
import logging
import logging.handlers
from datetime import date

import pandas as pd
import requests

from . import config
from .moex_client import get_liquid_tickers, get_candles
from .patterns import PATTERN_FUNCS
from .signals import evaluate_last_candle, format_signal, Signal
from .backtest import backtest_ticker, summarize, check_outcome, pattern_winrates

# Кириллица и эмодзи в логах/выводе ломают консоль Windows с кодировкой cp1251 —
# принудительно переводим stdout/stderr на UTF-8 (на Linux/systemd это уже так по умолчанию).
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")


class JsonFormatter(logging.Formatter):
    """По строке JSON на событие — удобно grep/парсить, что именно упало и почему."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "time": self.formatTime(record, "%Y-%m-%d %H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


_console_handler = logging.StreamHandler(sys.stdout)
_console_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))

_file_handler = logging.handlers.RotatingFileHandler(
    config.LOG_PATH, maxBytes=config.LOG_MAX_BYTES, backupCount=config.LOG_BACKUP_COUNT,
    encoding="utf-8")
_file_handler.setFormatter(JsonFormatter())

logging.basicConfig(level=logging.INFO, handlers=[_console_handler, _file_handler])
log = logging.getLogger("main")


# ---------- хранилище ----------

def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH)
    # WAL: таймер (scan/summary) и long-polling бот (bot.py) держат соединения
    # с одной и той же БД параллельно — WAL надёжнее rollback-journal при конкурентном доступе.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            secid TEXT, date TEXT, direction TEXT, pattern TEXT,
            price REAL, score INTEGER, stop REAL, take REAL,
            outcome TEXT, outcome_at TEXT,
            sent_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(secid, date, pattern)
        )""")
    # миграция для БД, созданных до появления outcome/outcome_at
    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(signals)")}
    for col in ("outcome", "outcome_at"):
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE signals ADD COLUMN {col} TEXT")
    conn.commit()
    return conn


def save_signal(conn: sqlite3.Connection, s: Signal) -> bool:
    """True если сигнал новый (не дубликат за эту дату)."""
    try:
        conn.execute(
            "INSERT INTO signals (secid,date,direction,pattern,price,score,stop,take) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (s.secid, s.date, s.direction, s.pattern, s.price, s.score, s.stop, s.take))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


def check_open_signals(conn: sqlite3.Connection) -> list[dict]:
    """
    Для сигналов без исхода (outcome IS NULL) проверяет по свежим свечам,
    задела ли цена стоп или тейк — используя ту же check_outcome, что и бэктест.
    Если прошло OUTCOME_HORIZON_DAYS свечей и ничего не задето — статус EXPIRED
    (аналог "OPEN" в бэктесте: горизонт вышел, исход не засчитан ни в WIN, ни в LOSS).
    Ошибка по одной бумаге не прерывает проверку остальных.

    Вызывается и из run_scan/run_summary (раз в день), и из отдельного
    периодического таска в bot.py (каждые 15-30 минут в течение сессии MOEX,
    для мгновенных уведомлений о закрытии) — оба процесса пишут в одну и ту
    же signals.db. UPDATE идёт с условием "AND outcome IS NULL", поэтому если
    оба вызова успеют выбрать один и тот же ещё открытый сигнал, обновит его
    только тот, чей UPDATE выполнится первым — второй получит rowcount=0 и не
    попадёт в возвращаемый список (без двойной пометки и двойного уведомления).

    Возвращает список сигналов, которые закрылись именно в этом вызове
    (для мгновенных уведомлений в bot.py) — секид, направление, паттерн,
    цена входа/стоп/тейк, дата сигнала и итоговый outcome.
    """
    rows = conn.execute(
        "SELECT id, secid, date, direction, pattern, price, stop, take "
        "FROM signals WHERE outcome IS NULL"
    ).fetchall()
    if not rows:
        return []

    by_secid: dict[str, list[tuple]] = {}
    for row in rows:
        by_secid.setdefault(row[1], []).append(row)

    closed: list[dict] = []
    for secid, sig_rows in by_secid.items():
        try:
            df = get_candles(secid)
        except Exception:
            log.exception("%s: не удалось загрузить свечи для проверки открытых сигналов", secid)
            continue
        if df.empty:
            continue

        for sig_id, _secid, sig_date, direction, pattern, price, stop, take in sig_rows:
            future = df[df["date"] > pd.Timestamp(sig_date)]
            if future.empty:
                continue
            outcome = check_outcome(direction, stop, take, future.head(config.OUTCOME_HORIZON_DAYS))
            if outcome in ("WIN", "LOSS"):
                new_outcome = outcome
            elif len(future) >= config.OUTCOME_HORIZON_DAYS:
                new_outcome = "EXPIRED"
            else:
                continue

            cur = conn.execute(
                "UPDATE signals SET outcome=?, outcome_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND outcome IS NULL",
                (new_outcome, sig_id))
            if cur.rowcount:
                closed.append({
                    "secid": secid, "direction": direction, "pattern": pattern,
                    "price": price, "stop": stop, "take": take,
                    "date": sig_date, "outcome": new_outcome,
                })
    conn.commit()
    log.info("Проверка открытых сигналов: обновлено %d из %d", len(closed), len(rows))
    return closed


def daily_summary(conn: sqlite3.Connection) -> str:
    """
    Формирует текст сводки: сколько сигналов отправлено сегодня + накопительный
    winrate по всей истории в БД, в целом и по каждому паттерну. Считаем
    накопительно, а не только за сегодня — у свежих сигналов исход ещё не
    известен (см. OUTCOME_HORIZON_DAYS), поэтому "за сегодня" почти всегда
    будет 0/0.
    """
    today = date.today().isoformat()
    today_count = conn.execute(
        "SELECT COUNT(*) FROM signals WHERE date = ?", (today,)
    ).fetchone()[0]

    df = pd.read_sql_query("SELECT pattern, outcome FROM signals", conn)
    wins = int((df["outcome"] == "WIN").sum())
    losses = int((df["outcome"] == "LOSS").sum())
    expired = int((df["outcome"] == "EXPIRED").sum())
    pending = int(df["outcome"].isna().sum())
    closed = df[df["outcome"].isin(("WIN", "LOSS"))]
    n_closed = len(closed)

    lines = [f"📊 Сводка на {today}", "", f"Сигналов сегодня: {today_count}"]
    if n_closed:
        wr = wins / n_closed * 100
        lines.append(f"Отработало в плюс: {wins}/{n_closed} ({wr:.0f}%)")
    else:
        lines.append("Отработало в плюс: пока нет закрытых сигналов")
    lines.append(f"В ожидании: {pending}, истёк горизонт: {expired}")

    lines.append("")
    header = f"Накопительно (n={n_closed}"
    if n_closed < config.MIN_SAMPLE_FOR_CONFIDENCE:
        header += ", мало данных — цифры ориентировочные"
    lines.append(header + "):")

    stats_by_pattern = {pat: (n, wr) for pat, n, wr in pattern_winrates(closed)}
    for pat in PATTERN_FUNCS:
        if pat in stats_by_pattern:
            n, wr = stats_by_pattern[pat]
            lines.append(f"{pat}: {wr:.0f}% (n={n})")

    return "\n".join(lines)


# ---------- Telegram ----------

def send_telegram(text: str) -> None:
    if not config.TG_BOT_TOKEN or not config.TG_CHAT_ID:
        log.info("TG не настроен — вывод в консоль:\n%s\n", text)
        return
    url = f"https://api.telegram.org/bot{config.TG_BOT_TOKEN}/sendMessage"
    r = requests.post(url, json={"chat_id": config.TG_CHAT_ID, "text": text},
                      timeout=config.HTTP_TIMEOUT)
    if not r.ok:
        log.error("Ошибка отправки в TG: %s", r.text)


# ---------- режимы ----------

def universe() -> list[str]:
    tickers = get_liquid_tickers()
    for t in config.STATIC_TICKERS:
        if t not in tickers:
            tickers.append(t)
    return tickers


def run_scan() -> None:
    conn = init_db()
    check_open_signals(conn)
    tickers = universe()
    found = 0
    for secid in tickers:
        try:
            df = get_candles(secid)
            if df.empty:
                log.warning("%s: нет свечей, пропускаю", secid)
                continue
            sig = evaluate_last_candle(secid, df)
            if sig and save_signal(conn, sig):
                send_telegram(format_signal(sig))
                found += 1
        except Exception:
            log.exception("%s: ошибка обработки — продолжаю остальные", secid)
    log.info("Скан завершён: %d новых сигналов из %d бумаг", found, len(tickers))
    if found == 0:
        log.info("Сегодня без сигналов — это нормально для строгих фильтров.")

    # Сводка тем же таймером сразу после скана — отдельный systemd timer не заводим.
    # conn уже открыт и check_open_signals уже отработал выше в этом же вызове,
    # поэтому берём daily_summary() напрямую, а не через run_summary()
    # (не хотим второй раз дёргать check_open_signals — это лишний проход по ISS API).
    send_telegram(daily_summary(conn))


def run_backtest() -> None:
    tickers = universe()
    all_results = []
    for secid in tickers:
        try:
            df = get_candles(secid)
            if len(df) < 100:
                continue
            res = backtest_ticker(secid, df)
            all_results.extend(res)
            log.info("%s: %d сигналов на истории", secid, len(res))
        except Exception:
            log.exception("%s: ошибка бэктеста", secid)
    print("\n===== ИТОГИ БЭКТЕСТА =====")
    print(summarize(all_results))


def run_summary() -> None:
    conn = init_db()
    check_open_signals(conn)   # обновить исходы перед подсчётом, если summary запущен отдельно от scan
    send_telegram(daily_summary(conn))


def check_env() -> None:
    """Быстрая диагностика на сервере: жив ли ISS (в первую очередь TLS) и Telegram."""
    print(f"CA bundle для ISS: {config.ISS_CA_BUNDLE}")
    try:
        df = get_candles("SBER", days=10)
        last = df["date"].iloc[-1].date() if len(df) else "—"
        print(f"ISS: OK, свечей SBER: {len(df)}, последняя: {last}")
    except Exception as e:  # noqa: BLE001 — это диагностика, показываем как есть
        print(f"ISS: ОШИБКА — {type(e).__name__}: {e}")

    if not config.TG_BOT_TOKEN or not config.TG_CHAT_ID:
        print("Telegram: не настроен (TG_BOT_TOKEN / TG_CHAT_ID пусты)")
        return
    try:
        r = requests.get(f"https://api.telegram.org/bot{config.TG_BOT_TOKEN}/getMe",
                         timeout=config.HTTP_TIMEOUT)
        data = r.json()
        if data.get("ok"):
            print(f"Telegram: OK, бот @{data['result']['username']} (chat_id {config.TG_CHAT_ID})")
        else:
            print(f"Telegram: ОШИБКА — {data.get('description')}")
    except Exception as e:  # noqa: BLE001
        print(f"Telegram: ОШИБКА — {type(e).__name__}: {e}")


def alert_failure(mode: str, exc: BaseException) -> None:
    """Раньше при падении скана бот просто замолкал — теперь приходит алерт в TG."""
    try:
        send_telegram(
            f"⚠️ MOEX Signals: режим «{mode}» упал\n"
            f"{type(exc).__name__}: {exc}\n\n"
            f"Сигналы/сводка не отправлены. Логи: journalctl -u moex-signals")
    except Exception:  # noqa: BLE001 — алерт не должен маскировать исходную ошибку
        log.exception("Не удалось отправить алерт в Telegram")


def run_with_alert(mode: str, fn) -> None:
    try:
        fn()
    except Exception as exc:
        log.exception("Режим «%s» завершился ошибкой", mode)
        alert_failure(mode, exc)
        raise


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if mode == "backtest":
        run_backtest()
    elif mode == "summary":
        run_with_alert("summary", run_summary)
    elif mode == "check":
        check_env()
    elif mode == "scan":
        run_with_alert("scan", run_scan)
    else:
        raise SystemExit(f"Неизвестный режим «{mode}»: scan | summary | backtest | check")
