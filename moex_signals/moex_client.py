"""
Клиент MOEX ISS API.
- Динамический отбор топ-N ликвидных бумаг (никаких зашитых тикеров)
- Загрузка дневных свечей с пагинацией
- Ретраи при сетевых сбоях — надёжность важнее скорости
"""
import time
import logging
from datetime import date, timedelta

import requests
import pandas as pd

from . import config

log = logging.getLogger(__name__)


def _get(url: str, params: dict | None = None) -> dict:
    """GET с ретраями. Бросает исключение только после всех попыток."""
    last_exc = None
    for attempt in range(1, config.HTTP_RETRIES + 1):
        try:
            r = requests.get(url, params=params, timeout=config.HTTP_TIMEOUT,
                             verify=config.ISS_CA_BUNDLE)
            r.raise_for_status()
            return r.json()
        except Exception as e:  # noqa: BLE001 — логируем и повторяем любую сетевую ошибку
            last_exc = e
            log.warning("ISS запрос неудачен (%s/%s): %s", attempt, config.HTTP_RETRIES, e)
            time.sleep(config.HTTP_RETRY_DELAY * attempt)
    raise RuntimeError(f"ISS API недоступен после {config.HTTP_RETRIES} попыток: {last_exc}")


def _iss_block_to_df(payload: dict, block: str) -> pd.DataFrame:
    """ISS отдаёт данные как {block: {columns: [...], data: [[...]]}} — превращаем в DataFrame."""
    blk = payload.get(block, {})
    return pd.DataFrame(blk.get("data", []), columns=blk.get("columns", []))


def get_liquid_tickers() -> list[str]:
    """
    Динамический отбор: топ-N бумаг по среднему дневному обороту за последние N торговых дней.
    Возвращает актуальные тикеры прямо с биржи — устаревших кодов не будет.
    """
    since = (date.today() - timedelta(days=config.LIQUIDITY_LOOKBACK_DAYS * 2)).isoformat()
    url = (f"{config.ISS_BASE}/history/engines/{config.ENGINE}/markets/{config.MARKET}"
           f"/boards/{config.BOARD}/securities.json")

    frames: list[pd.DataFrame] = []
    start = 0
    while True:
        payload = _get(url, {
            "from": since,
            "start": start,
            "history.columns": "SECID,TRADEDATE,VALUE",
        })
        df = _iss_block_to_df(payload, "history")
        if df.empty:
            break
        frames.append(df)
        cursor = _iss_block_to_df(payload, "history.cursor")
        if not cursor.empty:
            idx, total, page = cursor.iloc[0][["INDEX", "TOTAL", "PAGESIZE"]]
            start = int(idx) + int(page)
            if start >= int(total):
                break
        else:
            break

    if not frames:
        raise RuntimeError("ISS не вернул историю торгов — проверь доступность API")

    hist = pd.concat(frames, ignore_index=True)
    hist["VALUE"] = pd.to_numeric(hist["VALUE"], errors="coerce").fillna(0)

    avg_value = hist.groupby("SECID")["VALUE"].mean().sort_values(ascending=False)
    liquid = avg_value[avg_value >= config.MIN_AVG_VALUE_RUB].head(config.TOP_N)

    tickers = list(liquid.index)
    log.info("Отобрано %d ликвидных бумаг: %s", len(tickers), ", ".join(tickers))
    return tickers


def get_candles(secid: str, days: int = config.HISTORY_DAYS) -> pd.DataFrame:
    """
    Дневные свечи по бумаге за последние `days` дней.
    Возвращает DataFrame: date, open, high, low, close, volume, value.
    """
    since = (date.today() - timedelta(days=days)).isoformat()
    url = (f"{config.ISS_BASE}/engines/{config.ENGINE}/markets/{config.MARKET}"
           f"/securities/{secid}/candles.json")

    frames: list[pd.DataFrame] = []
    start = 0
    while True:
        payload = _get(url, {
            "from": since,
            "interval": config.CANDLE_INTERVAL,
            "start": start,
        })
        df = _iss_block_to_df(payload, "candles")
        if df.empty:
            break
        frames.append(df)
        if len(df) < 500:   # ISS отдаёт страницами по 500
            break
        start += len(df)

    if not frames:
        return pd.DataFrame()

    candles = pd.concat(frames, ignore_index=True)
    candles = candles.rename(columns={"begin": "date"})
    candles["date"] = pd.to_datetime(candles["date"])
    cols = ["date", "open", "high", "low", "close", "volume", "value"]
    candles = candles[[c for c in cols if c in candles.columns]].copy()
    for c in ("open", "high", "low", "close", "volume", "value"):
        if c in candles.columns:
            candles[c] = pd.to_numeric(candles[c], errors="coerce")
    candles = candles.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    return candles
