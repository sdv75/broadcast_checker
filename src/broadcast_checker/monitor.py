from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
import time
from typing import Callable, Optional
import winsound

from dotenv import load_dotenv
import obsws_python as obs
import requests

CHECK_INTERVAL = 5
RETRY_INTERVAL = 3
LOG_DIR = Path("log")
LOG_FILE = LOG_DIR / "broadcast_checker.log"

logger = logging.getLogger("broadcast_checker")


@dataclass(frozen=True)
class Config:
    obs_host: str
    obs_port: int
    obs_password: str
    tg_bot_token: str
    tg_chat_id: str


def setup_logging(log_dir: Path = LOG_DIR) -> Path:
    """Configure console and rotating file logging in the log/ directory."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "broadcast_checker.log"

    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    )

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S")
    )

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return log_path


def load_config() -> Config:
    """Load OBS and Telegram settings from environment / .env file."""
    load_dotenv()
    port_raw = os.getenv("OBS_PORT", "4455").strip() or "4455"
    return Config(
        obs_host=os.getenv("OBS_HOST", "localhost").strip() or "localhost",
        obs_port=int(port_raw),
        obs_password=os.getenv("OBS_PASSWORD", ""),
        tg_bot_token=os.getenv("TG_BOT_TOKEN", "").strip(),
        tg_chat_id=os.getenv("TG_CHAT_ID", "").strip(),
    )


def send_telegram(text: str, bot_token: str, chat_id: str) -> None:
    """Send a notification message to Telegram if credentials are configured."""
    if not bot_token or not chat_id:
        return
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    try:
        requests.post(url, json={"chat_id": chat_id, "text": text}, timeout=5)
    except Exception as exc:
        logger.error("Ошибка отправки в Telegram: %s", exc)


def alarm() -> None:
    """Play an audible alert on Windows."""
    try:
        winsound.Beep(1000, 700)
    except Exception:
        print("\a")


def parse_stop_time(raw_input: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """Parse HH:MM string into the next occurrence datetime, or None if empty."""
    cleaned = raw_input.strip()
    if not cleaned:
        return None
    parsed = datetime.strptime(cleaned, "%H:%M")
    current = now or datetime.now()
    target = current.replace(
        hour=parsed.hour,
        minute=parsed.minute,
        second=0,
        microsecond=0,
    )
    if target <= current:
        target += timedelta(days=1)
    return target


def ask_stop_time() -> Optional[datetime]:
    """Prompt the user for an optional scheduled stream stop time (HH:MM)."""
    while True:
        user_input = input(
            "Во сколько вы хотите, чтобы трансляция закончилась? "
            "(формат ЧЧ:ММ, например 23:30, или Enter — без таймера): "
        )
        try:
            return parse_stop_time(user_input)
        except ValueError:
            print("Неверный формат. Введите время как ЧЧ:ММ (например, 01:15 или 22:00).")


def create_obs_client(config: Config) -> obs.ReqClient:
    """Create a connected OBS WebSocket client."""
    return obs.ReqClient(
        host=config.obs_host,
        port=config.obs_port,
        password=config.obs_password,
        timeout=3,
    )


def stop_media_inputs(client: obs.ReqClient) -> int:
    """Stop playback on all media inputs in OBS. Returns number of stopped inputs."""
    stopped = 0
    try:
        response = client.get_input_list()
        inputs = getattr(response, "inputs", []) or []
    except Exception as exc:
        logger.warning("Не удалось получить список источников OBS: %s", exc)
        return 0

    for item in inputs:
        name = item.get("inputName") if isinstance(item, dict) else None
        if not name:
            continue
        try:
            client.trigger_media_input_action(name, "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_STOP")
            stopped += 1
        except Exception:
            # Ignore non-media inputs (audio, capture, text, etc.)
            pass

    if stopped:
        logger.info("Остановлено воспроизведение медиаисточников: %d.", stopped)
    return stopped


def _stop_on_schedule(
    client: Optional[obs.ReqClient],
    stop_dt: datetime,
    config: Config,
    is_active: bool,
) -> None:
    msg = f"⏰ Наступило {stop_dt.strftime('%H:%M')}. Завершаю трансляцию по расписанию."
    logger.info(msg)
    if client is not None:
        if is_active:
            client.stop_stream()
            logger.info("Команда остановки трансляции отправлена в OBS.")
        stop_media_inputs(client)
    send_telegram(msg, config.tg_bot_token, config.tg_chat_id)
    logger.info("Скрипт завершает работу.")


def monitor_loop(
    client: obs.ReqClient,
    stop_dt: Optional[datetime],
    config: Config,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], datetime] = datetime.now,
    client_factory: Optional[Callable[[Config], obs.ReqClient]] = None,
) -> None:
    """Monitor OBS stream status, auto-restart on drops, and stop on schedule."""
    make_client = client_factory or create_obs_client
    was_streaming = False
    notified_drop = False
    notified_reconnect = False
    restart_attempts = 0

    while True:
        try:
            status = client.get_stream_status()
            is_active = bool(status.output_active)
            is_reconnecting = bool(status.output_reconnecting)

            if stop_dt is not None and now_fn() >= stop_dt:
                _stop_on_schedule(client, stop_dt, config, is_active=is_active)
                break

            if is_active and not is_reconnecting:
                if notified_drop or notified_reconnect:
                    msg = "✅ Трансляция восстановлена и идет стабильно."
                    logger.info(msg)
                    send_telegram(msg, config.tg_bot_token, config.tg_chat_id)
                    notified_drop = False
                    notified_reconnect = False
                    restart_attempts = 0
                elif not was_streaming:
                    logger.info("[OK] Трансляция активна и идет стабильно.")
                was_streaming = True
                sleep_fn(CHECK_INTERVAL)

            elif is_reconnecting:
                msg = "⚠️ Потеряно соединение с Twitch! OBS пытается переподключиться..."
                logger.warning(msg)
                alarm()
                if not notified_reconnect:
                    send_telegram(msg, config.tg_bot_token, config.tg_chat_id)
                    notified_reconnect = True
                was_streaming = True
                sleep_fn(CHECK_INTERVAL)

            elif not is_active and was_streaming:
                msg = "🚨 Трансляция на Twitch ОТВАЛИЛАСЬ! Пытаюсь восстановить..."
                logger.warning(msg)
                alarm()
                if not notified_drop:
                    send_telegram(msg, config.tg_bot_token, config.tg_chat_id)
                    notified_drop = True

                sleep_fn(RETRY_INTERVAL)
                if stop_dt is not None and now_fn() >= stop_dt:
                    _stop_on_schedule(client, stop_dt, config, is_active=False)
                    break
                restart_attempts += 1
                logger.info("🔄 Отправка команды перезапуска трансляции в OBS (попытка #%d).", restart_attempts)
                client.start_stream()

            else:
                sleep_fn(CHECK_INTERVAL)

        except KeyboardInterrupt:
            logger.info("Скрипт остановлен пользователем (Ctrl+C).")
            break
        except Exception as exc:
            logger.error("Ошибка связи с OBS: %s", exc)
            if stop_dt is not None and now_fn() >= stop_dt:
                _stop_on_schedule(None, stop_dt, config, is_active=False)
                break
            sleep_fn(CHECK_INTERVAL)
            try:
                client = make_client(config)
                logger.info("Связь с OBS восстановлена.")
            except Exception:
                pass


def main() -> None:
    """CLI entry point."""
    log_path = setup_logging()
    logger.info("=== Запуск Broadcast Checker (лог: %s) ===", log_path)

    config = load_config()
    stop_dt = ask_stop_time()
    if stop_dt is not None:
        logger.info(
            "Запланирована остановка трансляции: %s",
            stop_dt.strftime("%Y-%m-%d %H:%M"),
        )
    else:
        logger.info("Запуск без таймера остановки.")

    logger.info("Подключение к OBS Studio (%s:%s)...", config.obs_host, config.obs_port)
    try:
        client = create_obs_client(config)
    except Exception as exc:
        logger.error(
            "Не удалось подключиться к OBS. Проверь, запущен ли OBS и включен ли WebSocket. Ошибка: %s",
            exc,
        )
        sys.exit(1)

    logger.info("Успешно подключено к OBS Studio. Отслеживание трансляции запущено.")
    monitor_loop(client, stop_dt, config)
