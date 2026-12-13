# Polymarket Copy-Trading Simulator (Paper Mode) — Модуль №1

Асинхронный симулятор копитрейдинга на Polymarket в режиме **Paper Mode** (строго read-only публичные API, без приватных ключей и реальных ордеров). Подготовлен для автономного деплоя на Linux VPS через Docker Compose.

## Ключевые возможности

- **Строго Paper Mode**: использует только публичные GET-эндпоинты Polymarket:
  - Data API v2: `https://data-api.polymarket.com/v2/leaderboard`, `/v2/activity`, `/v2/positions`
  - CLOB API: `https://clob.polymarket.com/book?token_id=...`
  - Gamma API: `https://gamma-api.polymarket.com/markets`
  - Geoblock check: `https://polymarket.com/api/geoblock`
- **Сканер кошельков (`scanner.py`)**: отбирает топ-15 качественных кошельков-кандидатов с жёстким отсевом скальперов/ботов (>25 ордеров/день, 5m/15m крипто-рынков), арбитражников/маркет-мейкеров (двусторонние Yes+No рынки), «верняков» (> $0.90), коротких историй (< 30 рынков) и мега-китов (> $25 000/сделка).
- **Реалистичная симуляция исполнения (`bot_poly_copy.py`)**:
  - Задержка реакции **8 секунд** перед проверкой стакана.
  - Реальный расчёт **VWAP по живому стакану CLOB** (`asks` для BUY, `bids` для SELL) с учётом глубины уровней и принудительной сортировкой уровней.
  - Контроль проскальзывания: максимум **+4% ИЛИ +$0.03** (что строже), иначе `SKIP_SLIPPAGE`.
  - Комиссия **1.25%** на BUY/SELL и **0%** при автоматической экспирации рынка.
  - Пропорциональные продажи при выходе кита и фоновая проверка экспирации через Gamma API каждые 15 минут.
  - Автоматический **Kill-Switch** при дневном убытке >= 5%, просадке от пика >= 15% или 5 критических ошибках API подряд.
- **Общая SQLite БД (`data/sim_bots.db`)**: WAL-режим, мультиботовая архитектура через `bot_id` (для этого бота `bot_id = "poly_copy"`).
- **Telegram-управление и алерты**: мгновенные алерты (`BUY`, `SELL`, `RESOLVE`, `KILL_SWITCH`), ежедневная сводка в 22:00 (`Asia/Tomsk`, UTC+7) и команды владельца (`/status`, `/positions`, `/stats`, `/pause`, `/resume`).

---

## Структура проекта

```text
.
├── bot_poly_copy.py        # Основной демон симулятора (+ --dry-run и --add-wallet)
├── scanner.py              # CLI-сканер кошельков-кандидатов (выводит candidates.md)
├── config.json             # Параметры стратегии и список отслеживаемых кошельков
├── .env.example            # Шаблон переменных окружения (Telegram, TZ, overrides)
├── requirements.txt        # Зависимости Python 3.11+
├── Dockerfile              # Docker-образ Python 3.12-slim
├── docker-compose.yml      # Продакшн-запуск на Linux VPS с volume ./data
├── candidates.md           # Отчёт топ-15 кандидатов (генерируется scanner.py)
└── src/
    ├── config.py           # Загрузка config.json + .env
    ├── db.py               # Асинхронный репозиторий SQLite (aiosqlite, WAL)
    ├── polymarket_api.py   # Клиент Data API v2, CLOB, Gamma, Geoblock
    ├── orderbook.py        # Расчёт VWAP и проскальзывания по стакану
    └── telegram_bot.py     # Уведомления и long-polling команд Telegram
```

---

## Быстрый старт на Linux VPS (Docker)

### 1. Подготовка окружения

```bash
cp .env.example .env
nano .env
```

Заполните в `.env`:
- `TELEGRAM_BOT_TOKEN` — токен от `@BotFather`
- `TELEGRAM_CHAT_ID` — ваш числовой chat_id (можно узнать у `@userinfobot`; бот отвечает **только** этому ID)
- `TIMEZONE` — по умолчанию `Asia/Tomsk` (UTC+7)

### 2. Отбор кошельков (если нужно обновить список)

Локально (Python 3.11+):
```bash
pip install -r requirements.txt
python scanner.py
```

Или прямо через Docker:
```bash
docker compose run --rm poly_copy python scanner.py
```

Откройте сгенерированный `candidates.md`, выберите 3–5 кошельков и добавьте их в `config.json` в секцию `"tracked_wallets"`:

```json
"tracked_wallets": [
  {"address": "0x...", "label": "Whale1", "is_active": true},
  {"address": "0x...", "label": "Whale2", "is_active": true}
]
```

> Также можно добавлять кошельки напрямую в БД:
> `docker compose run --rm poly_copy python bot_poly_copy.py --add-wallet 0x... --label "Whale1"`

### 3. Пробный прогон (Dry-Run)

Проверяет подключение ко всем публичным API, парсинг живого стакана CLOB, расчёт VWAP, фильтрацию проскальзывания и запись в тестовую SQLite-базу (основная `data/sim_bots.db` не затрагивается):

```bash
python bot_poly_copy.py --dry-run
# или в Docker:
docker compose run --rm poly_copy python bot_poly_copy.py --dry-run
```

### 4. Запуск демона на VPS

```bash
mkdir -p data
docker compose up -d --build
```

Просмотр логов в реальном времени:
```bash
docker compose logs -f --tail=100
```

Остановка / перезапуск после правки `config.json`:
```bash
docker compose restart
```

---

## Параметры стратегии по умолчанию (`config.json`)

| Параметр | Значение | Описание |
|---|---:|---|
| `initial_balance_usd` | `$2 000` | Виртуальный банк |
| `trade_size_usd` | `$60` | Фиксированный размер одного входа |
| `max_market_exposure_usd` | `$180` | Максимум в одном рынке (`condition_id`) |
| `max_total_open_usd` | `$1 400` | Максимум одновременно в открытых позициях |
| `min_cash_reserve_usd` | `$600` | Неснижаемый остаток свободного кэша |
| `min_whale_trade_usd` | `$200` | Минимальный объём сделки кита |
| `min_whale_price` / `max_whale_price` | `$0.10 .. $0.88` | Ценовой коридор входа кита |
| `reaction_delay_sec` | `8 сек` | Искусственная задержка перед чтением стакана |
| `max_slippage_pct` / `max_slippage_abs` | `+4%` / `+$0.03` | Максимальное проскальзывание (что строже) |
| `fee_rate` | `1.25%` | Комиссия на BUY и SELL (0% на RESOLVE) |
| `poll_interval_sec` | `12 сек` | Интервал опроса Data API v2 |
| `resolution_check_interval_sec` | `15 мин` | Интервал проверки экспирации через Gamma API |
| `daily_loss_limit_pct` / `max_drawdown_pct` | `5%` / `15%` | Пороги Kill-Switch (`-$100` / `-$300`) |

---

## Команды Telegram

- `/status` — кэш, рыночная оценка открытых позиций (по лучшим bids), equity, дневной и общий PnL, просадка, статус работы.
- `/positions` — подробный список всех открытых виртуальных позиций.
- `/stats` — общая статистика сделок (винрейт, реализованный/нереализованный PnL, `SKIP_SLIPPAGE`, средний slippage) + **разбивка PnL и числа `SKIP_SLIPPAGE` по каждому отслеживаемому кошельку** (отсортировано от лидеров к отстающим).
- `/pause` — ручная пауза (остановка новых покупок).
- `/resume` — возобновление работы (обновляет `last_processed_ts` на текущее время, чтобы не копировать сделки за период паузы).
