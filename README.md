# MOEX Signals Bot

Бот сигналов по свечным паттернам на дневных графиках MOEX.
Ставка на надёжность: чистый pandas (без TA-Lib), строгие фильтры, обязательный бэктест.

## Архитектура

```
MOEX ISS API → отбор топ-20 ликвидных бумаг (динамически, без зашитых тикеров)
            → дневные свечи (400 дней истории)
            → детект паттернов (Engulfing, Morning/Evening Star)
            → фильтры: объём ≥130% среднего, близость к уровню, тренд по SMA50
            → скоринг 0–100, порог отправки: 60
            → стоп/тейк от ATR (1.5x / 3x)
            → SQLite (дедупликация, outcome WIN/LOSS/EXPIRED) → Telegram
```

> Паттерн Hammer/Star отключён (2026-08-05): бэктест на реальных данных MOEX
> показал winrate 22.3% [95% CI 18–28%] при безубытке 33.3% — статистически
> значимо убыточен (n=247). Функция осталась в `patterns.py`, но убрана из
> `PATTERN_FUNCS`.

## Файлы

| Файл | Что делает |
|---|---|
| `moex_signals/config.py` | Все настройки (пороги, веса скоринга); секреты TG читает из окружения |
| `moex_signals/moex_client.py` | ISS API: отбор бумаг + свечи, с ретраями |
| `moex_signals/patterns.py` | Свечные паттерны на pandas |
| `moex_signals/signals.py` | Фильтры, скоринг, стоп/тейк, карточка сигнала |
| `moex_signals/backtest.py` | Бэктест той же прод-логики на истории + `check_outcome` (общая проверка WIN/LOSS для бэктеста и прода) |
| `moex_signals/main.py` | Точка входа: `scan` / `backtest` / `summary` |
| `moex_signals/bot.py` | Второй процесс: Telegram-команды `/pending` / `/results` / `/history` / `/help` (long polling, read-only) + мгновенные уведомления о закрытии сигналов |

## Установка (VPS)

```bash
cd /opt
git clone <твой-репозиторий> moex-signals
cd moex-signals
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Заполнить `.env` реальными `TG_BOT_TOKEN`/`TG_CHAT_ID` (не коммитится — см. `.gitignore`).
`config.py` подхватывает их через `python-dotenv` при импорте, вручную ничего указывать не нужно.

### Установка (Windows / PowerShell, локальная разработка)

```powershell
py -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env   # вписать TG_BOT_TOKEN и TG_CHAT_ID
```

Без `.env` можно и через переменные окружения текущей сессии PowerShell —
удобно для разовой проверки, не создавая файл:

```powershell
$env:TG_BOT_TOKEN = "..."
$env:TG_CHAT_ID = "..."
.\venv\Scripts\python.exe -m moex_signals.main scan
```

(`$env:` живёт только в текущей сессии терминала; для постоянного значения
на уровне пользователя — `setx TG_BOT_TOKEN "..."`, но тогда потребуется
перезапустить терминал, чтобы переменная подхватилась.)

## Обязательный первый шаг — бэктест

```bash
venv/bin/python -m moex_signals.main backtest
```

Смотри на winrate относительно безубытка (~33% при R:R 1:2).
Если по какому-то паттерну winrate стабильно ниже — отключай его
(убери из `PATTERN_FUNCS` в `patterns.py`) или поднимай `MIN_SIGNAL_SCORE`.

## Прод: systemd timer (запуск в 23:55 МСК по будням)

```bash
sudo cp deploy/moex-signals.service deploy/moex-signals.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now moex-signals.timer
systemctl list-timers moex-signals*    # проверить расписание
journalctl -u moex-signals -f          # логи
```

Юнит подтягивает секреты через `EnvironmentFile=/opt/moex-signals/.env`
(файл вида `KEY=VALUE` построчно, `chmod 600`, тот же формат, что и локальный `.env`).

`scan` при каждом запуске сам проверяет открытые сигналы из прошлых сканов
(`check_open_signals`) на касание стопа/тейка по свежим свечам и пишет
исход (WIN/LOSS/EXPIRED) в SQLite — отдельного шага не нужно.

## Ежедневная сводка

```bash
venv/bin/python -m moex_signals.main summary
```

Шлёт в Telegram: сколько сигналов сегодня + накопительный winrate по всей
истории в БД, в целом и по каждому паттерну из `PATTERN_FUNCS` (паттерны
без закрытых сигналов в разбивку не попадают). Если закрытых сигналов
меньше `MIN_SAMPLE_FOR_CONFIDENCE` (config.py, по умолчанию 30) — сводка
явно помечается как "мало данных". Повесить на отдельный systemd timer
следом за `scan` (например, 19:10 МСК) по аналогии с `deploy/moex-signals.timer`.

## Telegram-команды: /pending, /results, /history, /help

Помимо разовых `scan`/`backtest`/`summary` (запускаются таймером и завершаются),
есть второй, отдельный процесс — `moex_signals/bot.py`. Он не завершается:
слушает входящие сообщения в Telegram через long polling (aiogram) и отвечает
на команды, читая уже накопленные данные из `signals.db`. Генерацию сигналов,
скоринг и фильтры не трогает — только читает.

| Команда | Что делает |
|---|---|
| `/pending` | Открытые сигналы (`outcome IS NULL`): тикер, направление, паттерн, цена входа, стоп, тейк, дата свечи и сколько дней уже в ожидании |
| `/results` | Статистика по закрытым сигналам: счёт WIN/LOSS/EXPIRED, winrate (с пометкой "мало данных" при n меньше `MIN_SAMPLE_FOR_CONFIDENCE`), разбивка по паттернам. Если закрытых сделок ещё нет — вежливое сообщение об этом вместо пустой статистики |
| `/history` | Последние 10 закрытых сделок (WIN/LOSS/EXPIRED), самые недавние закрытия первыми: тикер, направление, паттерн, исход, цена входа, дата закрытия |
| `/help` | Список всех команд бота с коротким описанием каждой |

Команды также зарегистрированы через `Bot.set_my_commands` при старте —
появляются как подсказки при вводе `/` в Telegram, не только в `/help`.

Отвечает только владельцу — чат с `TG_CHAT_ID` из `.env`, чтобы данные о
сделках не мог запросить кто угодно, кто напишет боту.

Локальный запуск:

```bash
venv/bin/python -m moex_signals.bot
# Windows: .\venv\Scripts\python.exe -m moex_signals.bot
```

### Мгновенные уведомления о закрытии сигнала

`bot.py` дополнительно держит фоновую периодическую задачу (APScheduler,
каждые 20 минут, только по будням в течение торговой сессии MOEX ~09:50–23:50
МСК). Она вызывает ту же `check_open_signals` из `main.py`, что и `scan`
раз в день, — никакой отдельной формулы проверки исхода. Как только сигнал
переходит из "открыт" в WIN/LOSS/EXPIRED, сразу уходит короткая карточка, не
дожидаясь вечерней сводки:

```
✅ MAGN LONG закрыт: WIN
Вход 22.48 → Тейк 25.64
Держали 4 дня
```

`check_open_signals` обновляет исход в БД через
`UPDATE ... WHERE id=? AND outcome IS NULL` — если периодическая проверка
в `bot.py` и `check_open_signals` внутри `run_scan` (main.py) выполнятся
одновременно (SQLite в WAL-режиме допускает конкурентный доступ), это условие
в самом SQL-запросе гарантирует, что сигнал закроет и о нём уведомит только
тот вызов, чей `UPDATE` выполнится первым — без дублей.

### Прод: отдельный systemd-сервис (не таймер)

Это долгоживущий процесс, а не разовый запуск, поэтому у него **нет** timer-юнита —
только `.service` с `Type=simple`, который поднимается один раз и работает постоянно,
параллельно с `moex-signals.timer`:

```bash
sudo cp deploy/moex-signals-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now moex-signals-bot
journalctl -u moex-signals-bot -f   # логи, в т.ч. видно "Run polling for bot @..."
```

## Логи

Консоль (и `journalctl -u moex-signals`) — человекочитаемая, как раньше.
Дополнительно все события пишутся в `LOG_PATH` (config.py, по умолчанию
`moex_signals.log`) построчным JSON — удобно grep/парсить, что именно упало
и почему. Ротация по `LOG_MAX_BYTES`/`LOG_BACKUP_COUNT`, чтобы файл не рос
бесконечно на VPS.

## Диагностика: «бот замолчал» (TLS-сертификаты НУЦ Минцифры)

С августа 2026 Московская биржа перевела ISS API на сертификаты НУЦ Минцифры
(`Russian Trusted Root CA` / `Russian Trusted Sub CA`), потому что зарубежные
удостоверяющие центры начали отзывать её TLS-сертификаты
([новость биржи](https://www.moex.com/n103530)). Стандартный набор корневых
сертификатов (certifi в `requests`, системное хранилище Ubuntu) их не содержит,
поэтому **каждый** запрос к `iss.moex.com` падает с:

```
SSLError: certificate verify failed: self-signed certificate in certificate chain
```

`run_scan` в этом случае не доходит до `send_telegram` (исключение летит из
`get_liquid_tickers`), так что не приходит ни сигнал, ни вечерняя сводка —
снаружи это выглядит как «бот молча перестал присылать сообщения».

Проверить на сервере одной командой:

```bash
venv/bin/python -m moex_signals.main check
```

Ожидаемый вывод при проблеме: `ISS: ОШИБКА — RuntimeError: ISS API недоступен
после 3 попыток: ... certificate verify failed`.

Лечение — в репозитории уже лежат нужные CA (`certs/russian_trusted_root_ca.pem`,
`certs/russian_trusted_sub_ca.pem`, скачаны с <https://gu-st.ru/content/lending/>),
а `config.ISS_CA_BUNDLE` собирает из них bundle: `certifi` + российские CA,
и подставляет его в `requests.get(..., verify=...)` для всех запросов к ISS.
Ничего ставить в систему не нужно — достаточно `git pull`. Переопределить путь
можно переменной `MOEX_CA_BUNDLE`.

Если нужен именно системный вариант (без файлов в репозитории):

```bash
sudo curl -o /usr/local/share/ca-certificates/russian_trusted_root_ca.crt \
  https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt
sudo curl -o /usr/local/share/ca-certificates/russian_trusted_sub_ca.crt \
  https://gu-st.ru/content/lending/russian_trusted_sub_ca_pem.crt
sudo update-ca-certificates
# и в оба unit-файла (moex-signals.service, moex-signals-bot.service) добавить:
#   Environment=REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
sudo systemctl daemon-reload && sudo systemctl restart moex-signals-bot
```

Начиная с этой версии падение `scan`/`summary` больше не бывает молчаливым:
`run_with_alert` логирует исключение и отправляет в Telegram короткий алерт
с текстом ошибки, чтобы о поломке было видно сразу.

## Что дальше (по мере обкатки)

- Картинка графика в сигнале (`mplfinance`)
- Подтверждение на часовике (H1) как доп. фильтр
- AI-интерпретация контекста сигнала (DeepSeek)

## Дисклеймер

Сигналы — для личного использования. Продажа сигналов третьим лицам в РФ
может квалифицироваться как индивидуальные инвестиционные рекомендации
(требуется статус инвестсоветника в реестре ЦБ).
