@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

echo ========================================================
echo   PolyHub — Центр управления ботами (equicore-server)
echo ========================================================
echo.

if not exist ".venv\Scripts\python.exe" (
    echo [1/2] Создаём локальное окружение Python .venv...
    python -m venv .venv
    if errorlevel 1 (
        echo Ошибка: Python не найден в PATH.
        pause
        exit /b 1
    )
    ".venv\Scripts\python.exe" -m pip install --upgrade pip
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
)

if not exist "frontend\dist\index.html" (
    echo [!] Фронтенд ещё не собран. Выполняем сборку Vite...
    pushd frontend
    call npm.cmd install --no-audit --no-fund
    call npm.cmd run build
    popd
)

echo Запускаем локальный сервер (по умолчанию http://127.0.0.1:8080, при занятости — следующий свободный порт)...
echo Закройте это окно или нажмите Ctrl+C для остановки.
echo.

".venv\Scripts\python.exe" run_server.py --host 127.0.0.1 --port 8080 --open-browser

endlocal
