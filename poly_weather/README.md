# Polymarket Weather Bot v2 — Paper Mode Simulator (`poly_weather`)

Модуль №2 системы бумажного трейдинга для ежедневных температурных рынков Polymarket (*«Highest temperature in ... on ...»*). Работает строго в **Paper Mode**: без приватных ключей и реальных ордеров, с эмпирической калибровкой станций, локальными высокоточными моделями (США/Европа), живым 0d METAR nowcast, строгой дисциплиной исполнения по CLOB и Kill-Switch по реализованному PnL.

## Ключевые компоненты v2

- **Поиск рынков (`src/polymarket_api.py`)**: раз в 15 минут запрашивает активные рынки `tag_slug=highest-temperature` из Gamma API для горизонтов `0d` / `+1d` / `+2d` в локальной таймзоне каждой метеостанции.
- **Справочник станций и автокалибровка (`stations.json`, `src/stations.py`, `src/calibration.py`)**:
  - 50 верифицированных аэропортов с точными координатами AviationWeather `stationinfo`, кодами `iem_station`/`iem_network` и списками региональных моделей.
  - Раз в 24ч автоматически сравнивает фактические дневные максимумы IEM `/api/1/daily.json` с Open-Meteo `historical-forecast-api` за 21 день и сохраняет в `data/station_bias.json` индивидуальные `bias` (`факт − модель`) и `rmse` (при отсутствии истории — консервативный fallback `+0.5°C` / `+0.9°F`).
- **Модель вероятностей (`src/weather_api.py`, `src/probability.py`, `src/buckets.py`)**:
  - Глобальные ансамбли Open-Meteo (`ecmwf_ifs025`, `gfs_seamless`, `icon_seamless`, 122 члена) с коррекцией `station_bias`, смешанные с высокоточными моделями США (`gfs_hrrr`, `ncep_nbm_conus`, `NWS api.weather.gov`) и Европы (`icon_d2`, `ukmo_uk_deterministic_2km`, `meteofrance_arome_france_hd`, `icon_eu`).
  - **Живой 0d Nowcast**: при наличии свежего (<2ч) рутинного METAR (без `SPECI`) рассчитывает `delta = current_metar - model_at_hour` (ограничено `[-4,+5]°C` / `[-7,+9]°F`) и применяет сдвиг с затуханием (`0.85` на 3ч → линейно к `0.40` к концу дня) до взятия `max(observed_max_today, shifted_remaining_max)`.
  - **Честная неопределённость по горизонтам**: `sigma_eff = sqrt(sigma_ens^2 + sigma_model^2)` с минимумами `0d`: `max(rmse*0.7, 0.8°C/1.4°F)`, `1d`: `max(rmse, 1.2°C/2.2°F)`, `2d`: `max(rmse*1.25, 1.6°C/2.9°F)`.
- **Дисциплина исполнения и риск-менеджмент (`src/orderbook.py`, `src/sizing.py`, `config.json`)**:
  - Фильтр спреда `best_ask - best_bid <= $0.05` (`SKIP_SPREAD`).
  - Авто-сайзинг под глубину в пределах `best_ask + $0.02`: минимум `$15` (`SKIP_LIQUIDITY`), размер `min(kelly_usd, depth_within_2c)` в `[$15, $60]`.
  - Потолок аномального edge (`SKIP_SUSPECT_EDGE`): `<= 25%` на `+1d/+2d` и `<= 40%` на `0d` со свежим METAR.
  - Порог входа `net_edge >= 8%`, коридор `0.15 <= vwap <= 0.82`, комиссия 1.25%, максимум 1 позиция на событие (город+дата), максимум 5 новых сделок за 15-мин цикл, лимит портфеля `$1 200` (резерв кэша `$800`).
- **Kill-Switch и Telegram (`bot_poly_weather.py`, `src/telegram_bot.py`)**:
  - Kill-Switch срабатывает по **реализованному PnL** (`<= -5%` за день / `-15%` от пика реализованного капитала) + 5 критических ошибок API подряд.
  - `/status` показывает 3 метрики: свободный кэш, баланс по себестоимости + реализованный PnL, справочный MTM по `mid`.

## Локальные тесты и dry-run

```bash
python -m unittest discover -s tests -v
python bot_poly_weather.py --dry-run
```
