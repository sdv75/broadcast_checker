from pathlib import Path

# Режим работы: False — автоматический запуск и остановка, True — ручной режим
MANUAL_MODE = False

# Интервалы мониторинга OBS (секунды)
CHECK_INTERVAL = 5
RETRY_INTERVAL = 3
POWER_CHECK_INTERVAL = 5

# Диапазоны случайных пауз (секунды)
POST_START_DELAY_RANGE = (10.0, 30.0)
STOP_BUFFER_SECONDS_RANGE = (100, 200)
FALLBACK_STREAM_DURATION_SECONDS_RANGE = (8 * 3600, 8 * 3600 + 10 * 60)

# Логирование
LOG_DIR = Path("log")
LOG_FILE = LOG_DIR / "broadcast_checker.log"

# Настройки браузера и Twitchbot
STREAM_MANAGER_URL = "https://cabinet.twitchbot.pro/dashboard/stream-manager"
TWITCH_DASHBOARD_URL = "https://dashboard.twitch.tv/u/sdv_75/stream-manager"
DEFAULT_CDP_URL = "http://localhost:9222"
DEFAULT_PROFILE_DIR = Path.home() / ".twitchbot-chrome-profile"
CHROME_BAT_PATH = Path(__file__).resolve().parents[2] / "start_chrome.bat"
BROWSER_POLL_INTERVAL = 5.0

# Ежечасный запуск рекламы на Twitch
TWITCH_AD_BUTTON_LABELS = ("1 мин.", "2 мин.", "3 мин.")
AD_HOUR_WINDOW_MINUTES = (0, 20)
AD_WAIT_CLICKABLE_TIMEOUT = 20 * 60.0
AD_POLL_INTERVAL = 5.0
