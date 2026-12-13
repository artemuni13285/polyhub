# PolyHub — Центр управления ботами Polymarket

Локальный веб-дашборд для мониторинга и безопасного управления торговыми ботами на VPS `equicore-server` (`poly_copy`, `poly_weather`, `poly_news` + декларативное подключение будущих ботов).

## Безопасность и изоляция

- Весь код дашборда находится строго внутри `poly_dashboard/` — исходники ботов не затронуты.
- На VPS не открывается **ни одного нового порта** и не запускается постоянный контейнер.
- На `equicore-server` лежит один легковесный скрипт `~/sim_bots/hub_collector.py` (только стандартная библиотека Python 3).
- Приватный IPv4-прокси/Live egress-узел вынесен на отдельный VPS `poly-riga` (`proxy_ssh_host` в `bots_registry.json`, доступ строго по SSH-ключу; URL прокси хранится на `equicore-server` в `/root/sim_bots/.proxy.env` с правами `chmod 600` и используется в preflight-проверке геоблока и в `sim_poly_sport`).
- Чтение всех SQLite-баз выполняется строго в **read-only WAL-совместимом режиме** (`file:...?mode=ro`, `PRAGMA busy_timeout=5000`, `PRAGMA query_only=ON`).
- Кнопки **Пауза / Возобновить** вызывают `hub_collector.py --action pause|resume --bot <bot_id>`, который обновляет только `bots_state.is_active` и `pause_reason='manual_dashboard'` (с `busy_timeout=5000`), не перезапуская Docker-контейнеры и не трогая позиции.

## Быстрый запуск (Windows)

Запустите двойным кликом или из терминала:

```bat
poly_dashboard\start_dashboard.bat
```

Скрипт поднимет FastAPI-сервер на `http://127.0.0.1:8080` (если порт 8080 уже занят другим приложением на ПК, автоматически выберет следующий свободный порт `8081`–`8099`) и автоматически откроет дашборд в браузере.

### Ручной запуск из PowerShell

```powershell
cd poly_dashboard
.\.venv\Scripts\python.exe run_server.py --host 127.0.0.1 --port 8080 --open-browser
```

## Подключение нового бота (например, Avito Radar)

1. Откройте `poly_dashboard/bots_registry.json`.
2. Добавьте новый объект в массив `bots` (шаблон также доступен в интерфейсе по кнопке **`+ Подключить бота`**):

```json
{
  "id": "avito_radar",
  "name": "Avito Radar",
  "subtitle": "Мониторинг выгодных объявлений и арбитраж",
  "strategy_type": "Classifieds Sniper",
  "module_type": "generic",
  "icon": "radar",
  "accent_color": "#f59e0b",
  "db_path": "/root/sim_bots/avito_radar/data/avito_radar.db",
  "container_name": "sim_avito_radar",
  "enabled": true
}
```

3. Нажмите **«Обновить»** в верхней панели — локальный бэкенд передаст реестр коллектору на VPS через stdin, и бот сразу появится в интерфейсе.

## Тестирование и пересборка

```powershell
# Юнит-тесты коллектора и API
cd poly_dashboard
.\.venv\Scripts\pytest.exe -v

# Пересборка фронтенда (если правили React-код)
cd poly_dashboard\frontend
npm.cmd run build

# Обновление скрипта коллектора на VPS (при необходимости)
scp poly_dashboard/collector/hub_collector.py equicore-server:~/sim_bots/hub_collector.py
```
