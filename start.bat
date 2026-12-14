@echo off
chcp 65001 >nul
cd /d "%~dp0"

where uv >nul 2>nul
if errorlevel 1 (
    echo [ОШИБКА] Менеджер пакетов uv не найден в PATH.
    echo Установите uv по инструкции из README.md и перезапустите консоль.
    pause
    exit /b 1
)

if not exist ".env" (
    echo [ОШИБКА] Файл .env не найден.
    echo Скопируйте .env.example в .env и заполните настройки OBS и Telegram.
    pause
    exit /b 1
)

uv run broadcast-checker
if errorlevel 1 (
    echo.
    echo Программа завершилась с ошибкой.
)
echo.
pause
