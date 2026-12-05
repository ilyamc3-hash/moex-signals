"""
Конфигурация бота сигналов MOEX.
Все настройки в одном месте — ничего не зашито в логику.
"""
import os
import tempfile
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()   # подхватывает .env локально; на VPS переменные обычно задаются в systemd unit (Environment=)

# --- MOEX ISS API ---
ISS_BASE = "https://iss.moex.com/iss"
ENGINE = "stock"
MARKET = "shares"
BOARD = "TQBR"          # основной режим торгов акциями


def _iss_ca_bundle() -> str | bool:
    """
    С августа 2026 ISS отдаёт TLS-сертификаты НУЦ Минцифры (Russian Trusted Root/Sub CA).
    Их нет в стандартном наборе корневых сертификатов (certifi / системное хранилище),
    поэтому любой запрос падал с SSLError: "self-signed certificate in certificate chain"
    и скан молча не доходил до отправки в Telegram.

    Собираем свой bundle: системные CA (certifi) + российские корневой и промежуточный
    из каталога certs/. Переопределяется переменной окружения MOEX_CA_BUNDLE.
    """
    env = os.environ.get("MOEX_CA_BUNDLE")
    if env:
        return env

    certs_dir = Path(__file__).resolve().parent.parent / "certs"
    ru_certs = [certs_dir / "russian_trusted_root_ca.pem",
                certs_dir / "russian_trusted_sub_ca.pem"]
    if not all(p.exists() for p in ru_certs):
        return True   # нет файлов — работает системное хранилище (как раньше)

    try:
        import certifi
        base = Path(certifi.where()).read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001 — без certifi останутся только российские CA
        base = ""

    payload = base + "\n" + "".join(p.read_text(encoding="utf-8") + "\n" for p in ru_certs)
    bundle = Path(tempfile.gettempdir()) / "moex_ca_bundle.pem"
    if not bundle.exists() or bundle.read_text(encoding="utf-8") != payload:
        bundle.write_text(payload, encoding="utf-8")
    return str(bundle)


ISS_CA_BUNDLE = _iss_ca_bundle()   # verify= для запросов к ISS

# --- Динамический отбор бумаг ---
TOP_N = 20              # сколько самых ликвидных бумаг отслеживать
MIN_AVG_VALUE_RUB = 100_000_000   # мин. средний дневной оборот, руб (фильтр ликвидности)
LIQUIDITY_LOOKBACK_DAYS = 20      # за сколько дней считать средний оборот

# Фиксированная группа: фонды и золото (не участвуют в динамическом отборе)
STATIC_TICKERS = ["TMOS", "SBMX", "TGLD"]

# --- Данные для анализа ---
CANDLE_INTERVAL = 24    # 24 = дневные свечи (ISS: 1,10,60,24,7,31)
HISTORY_DAYS = 400      # сколько дней истории тянуть (нужно для уровней и среднего объёма)

# --- Фильтры сигналов ---
VOLUME_LOOKBACK = 20            # средний объём за N дней
VOLUME_CONFIRM_RATIO = 1.3      # объём должен быть >= 130% среднего
LEVEL_LOOKBACK = 120            # на какой глубине искать уровни поддержки/сопротивления
LEVEL_TOLERANCE_PCT = 1.5       # цена "у уровня", если в пределах ±1.5%
MIN_SIGNAL_SCORE = 60           # сигналы слабее не отправляются

# --- Скоринг (веса, сумма = 100) ---
SCORE_WEIGHTS = {
    "pattern": 40,      # сам паттерн найден
    "volume": 25,       # объёмное подтверждение
    "level": 25,        # паттерн у значимого уровня
    "trend": 10,        # направление сигнала совпадает с трендом (цена vs SMA50)
}

# --- Риск-менеджмент (расчёт стопа/тейка от ATR) ---
ATR_PERIOD = 14
STOP_ATR_MULT = 1.5
TAKE_ATR_MULT = 3.0

# --- Проверка исхода сигнала (общая для бэктеста и live-проверки прод-сигналов) ---
# Если за это число свечей после сигнала цена не задела ни стоп, ни тейк — исход не засчитывается
# как WIN/LOSS (бэктест: OPEN, прод: EXPIRED), чтобы статистика была сравнимой в обоих режимах.
OUTCOME_HORIZON_DAYS = 15

# --- Telegram (значения берутся из переменных окружения / .env, не хардкодятся) ---
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "")       # токен от @BotFather
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")           # твой chat_id или id канала

# --- Хранилище ---
DB_PATH = "signals.db"

# --- Сводка ---
MIN_SAMPLE_FOR_CONFIDENCE = 30   # меньше закрытых сигналов — winrate в сводке помечается как ненадёжный

# --- Логирование ---
# Консоль (journalctl на проде) остаётся человекочитаемой; в файл пишем структурированные
# (JSON, по строке на событие) логи — чтобы потом было легко grep/парсить "что упало и почему".
LOG_PATH = "moex_signals.log"
LOG_MAX_BYTES = 5_000_000
LOG_BACKUP_COUNT = 5

# --- Сетевые настройки ---
HTTP_TIMEOUT = 20
HTTP_RETRIES = 3
HTTP_RETRY_DELAY = 3    # сек между повторами
