# Polymarket News Sniper Bot — «Снайпер фактов» (`poly_news`, Paper Mode)

Модуль №3 системы бумажного трейдинга Polymarket. Работает строго в **Paper Mode** (без приватных ключей кошельков и реальных ордеров): отслеживает 25 живых первоисточников RSS/Atom, мгновенно сопоставляет свежие новости с проиндексированными активными рынками Polymarket без участия LLM, затем проводит двухступенчатую верификацию фактов через **Google Vertex AI (`gemini-3-flash-preview`, `locations/global`)** с **Google Search Grounding**, выдерживает 5-секундную задержку исполнения и симулирует сделки по реальному стакану CLOB.

## Архитектура конвейера (4 ступени)

1. **Индексатор рынков (`src/indexer.py`, `src/polymarket_api.py`, БЕЗ LLM, раз в 15 минут)**:
   - Загружает активные открытые бинарные (`Yes`/`No`) рынки Gamma API с ликвидностью `>= $2 000` или объёмом `>= $10 000` и ценой `YES` в `[0.06, 0.94]`.
   - Исключает 5m/15m крипто-скальпинг, дневные температурные рынки (`highest-temperature`) и лайв-матчи спорта/киберспорта.
   - Строит локальный BM25-индекс и словарь редких/именных сущностей и синонимов (`Fed/FOMC`, `SEC`, `BTC/Bitcoin`, компании, политики, законы).
2. **Мониторинг 25 RSS-лент (`src/feeds.py`, `feeds.json`, БЕЗ LLM, раз в 60 секунд)**:
   - Опрашивает проверенные HTTP 200 ленты (Tech & AI, Finance & Regulators, Crypto, Politics/World & Culture) с `ETag` / `If-Modified-Since` и таймаутами.
   - Дедуплицирует новости по URL/GUID и хэшу заголовка в SQLite (`seen_articles`), при первом запуске прогревает базу без торговли на старых статьях и игнорирует новости старше 90 минут.
   - Вызывает Vertex AI только при `>= 2` редких/именных совпадениях (минимум 1 прямо в заголовке), отсутствии открытой позиции и вне 45-минутного кулдауна по рынку.
3. **Двухступенчатая верификация Google Vertex AI (`src/vertex_ai.py`)**:
   - **Дневной предохранитель бюджета**: жёсткий лимит `max_llm_calls_per_day = 200`, полный учёт токенов, задержки и примерного расхода в USD в SQLite.
   - **Ступень 1** (`gemini-3-flash-preview`, `thinkingBudget=0`, строгий JSON Schema, ~1.5–2.2с): сверяет факт новости с полным текстом `Resolution Criteria` (`CONFIRMED_RESOLUTION` / `STRONG_CATALYST` / `RUMOR_OR_OPINION` / `IRRELEVANT`). Отсекает всё с `confidence < 0.80` или предварительным edge `< 10%` (`SKIP_LLM_FILTER`).
   - **Ступень 2 — «Адвокат дьявола»** (`gemini-3-flash-preview` + `google_search` Grounding, строгий JSON): проверяет реальность события, отсутствие опровержений, мелкий шрифт правил расчёта и факт отыгрыша рынком. При `approve = false` — `SKIP_SKEPTIC`.
4. **Дисциплина стакана CLOB, выходы и Kill-Switch (`src/orderbook.py`, `src/sizing.py`, `src/db.py`)**:
   - Банк `$2 000 USDC`, задержка `5 сек` после вердикта LLM перед запросом `/book`, обязательная сортировка `asks` (по возрастанию) и `bids` (по убыванию).
   - Спред `<= $0.06` (`SKIP_SPREAD`), авто-сайзинг Quarter Kelly в `[$15, $60]` в пределах глубины `best_ask + $0.03` (`SKIP_LIQUIDITY`), комиссия `1.25%`.
   - Пороги: `CONFIRMED_RESOLUTION` (`adjusted_prob >= 0.92`, `vwap <= 0.90`, `net_edge >= 5%`), `STRONG_CATALYST` (`0.12 <= vwap <= 0.85`, `net_edge >= 12%`).
   - Портфель: максимум 1 позиция на `condition_id`, максимум `$1 200` в позициях (резерв кэша `$800`).
   - Выходы (раз в 15 мин): экспирация Gamma (`closed=true`, `$1.00/$0.00`, 0% ком.) + умный `TAKE_PROFIT` для `STRONG_CATALYST` (`best_bid >= adjusted_prob - 0.03` и чистая прибыль после bids VWAP и комиссии `1.25%` `>= +20%`).
   - Kill-Switch (раз в минуту): только по **реализованному PnL** (`<= -$100` за день или `-15%` от пика реализованного капитала) + 5 ошибок API/Vertex подряд + дневной лимит 200 вызовов LLM.

## Команды Telegram (owner-only)

- `/status` — баланс (кэш, себестоимость + реал. PnL, справочный MTM по `mid`), статус, индекс рынков, расход LLM за сутки.
- `/positions` — открытые позиции с MTM и причиной входа.
- `/stats` — винрейт, PnL, разбивка `CONFIRMED_RESOLUTION` vs `STRONG_CATALYST`, счётчики `SKIP_*`.
- `/last` — последние 5 проверок, дошедших до Vertex AI.
- `/feeds` — состояние RSS-лент (`alive/total` и ошибки).
- `/pause` / `/resume` — ручная пауза и возобновление.

## Локальные тесты и dry-run

```bash
python -m unittest discover -s tests -v
python bot_poly_news.py --dry-run
```

## Деплой через Docker

```bash
cp .env.example .env
chmod 600 .env
# Поместите JSON сервисного аккаунта в ./secrets/vertex_sa.json (chmod 600)
docker compose up -d --build
docker logs -f sim_poly_news
```
