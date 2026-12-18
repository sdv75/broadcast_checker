from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import random
import sys
import time
from typing import Callable, Optional
import winsound

from dotenv import load_dotenv
import obsws_python as obs
import requests

from broadcast_checker.ads import TwitchAdScheduler
from broadcast_checker.browser import TwitchBotBrowser, load_twitchbot_credentials
from broadcast_checker.const import (
    CHECK_INTERVAL,
    FALLBACK_STREAM_DURATION_SECONDS_RANGE,
    LOG_DIR,
    LOG_FILE,
    MANUAL_MODE,
    POST_START_DELAY_RANGE,
    RETRY_INTERVAL,
    STOP_BUFFER_SECONDS_RANGE,
)
from broadcast_checker.power import PowerMonitor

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


def _get_input_names(client: obs.ReqClient) -> list[str]:
    try:
        response = client.get_input_list()
        inputs = getattr(response, "inputs", []) or []
    except Exception as exc:
        logger.warning("Не удалось получить список источников OBS: %s", exc)
        return []
    return [
        item["inputName"]
        for item in inputs
        if isinstance(item, dict) and item.get("inputName")
    ]


def pause_media_inputs(client: obs.ReqClient) -> int:
    """Pause playback on all media inputs in OBS. Returns number of paused inputs."""
    paused = 0
    for name in _get_input_names(client):
        try:
            client.trigger_media_input_action(name, "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PAUSE")
            paused += 1
        except Exception:
            # Ignore non-media inputs (audio, capture, text, etc.)
            pass

    if paused:
        logger.info("Поставлено на паузу медиаисточников: %d.", paused)
    return paused


def start_media_inputs(client: obs.ReqClient) -> int:
    """Start playback on all media inputs in OBS (PLAY, fallback to RESTART)."""
    started = 0
    for name in _get_input_names(client):
        try:
            client.trigger_media_input_action(name, "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PLAY")
            started += 1
            continue
        except Exception:
            pass
        try:
            client.trigger_media_input_action(name, "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART")
            started += 1
        except Exception:
            # Ignore non-media inputs (audio, capture, text, etc.)
            pass

    if started:
        logger.info("Запущено медиаисточников в OBS: %d.", started)
    else:
        logger.info("Активных медиаисточников для запуска в OBS не найдено.")
    return started


class BroadcastMonitor:
    """Coordinates OBS streaming, media playback, Twitchbot launch, and drop recovery."""

    def __init__(
        self,
        config: Config,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] = datetime.now,
        client_factory: Optional[Callable[[Config], obs.ReqClient]] = None,
        uniform_fn: Callable[[float, float], float] = random.uniform,
        randint_fn: Callable[[int, int], int] = random.randint,
        power_monitor_factory: Optional[Callable[[Config], PowerMonitor]] = None,
        ad_scheduler_factory: Optional[Callable[[bool], TwitchAdScheduler]] = None,
    ) -> None:
        self.config = config
        self.sleep_fn = sleep_fn
        self.now_fn = now_fn
        self.client_factory = client_factory or create_obs_client
        self.uniform_fn = uniform_fn
        self.randint_fn = randint_fn
        self.power_monitor_factory = power_monitor_factory or self._create_power_monitor
        self.ad_scheduler_factory = ad_scheduler_factory or self._create_ad_scheduler
        self._auto_launch_chrome = True

    @staticmethod
    def _create_ad_scheduler(auto_launch_chrome: bool) -> TwitchAdScheduler:
        return TwitchAdScheduler(auto_launch_chrome=auto_launch_chrome)

    @staticmethod
    def _create_power_monitor(config: Config) -> PowerMonitor:
        return PowerMonitor(
            notify_fn=lambda text: send_telegram(text, config.tg_bot_token, config.tg_chat_id),
            alarm_fn=alarm,
        )

    def connect_obs_with_retry(self, max_attempts: Optional[int] = None) -> obs.ReqClient:
        """Connect to OBS WebSocket, retrying on transient failures."""
        attempt = 0
        while True:
            attempt += 1
            try:
                logger.info(
                    "Подключение к OBS Studio (%s:%s)...",
                    self.config.obs_host,
                    self.config.obs_port,
                )
                client = self.client_factory(self.config)
                logger.info("Успешно подключено к OBS Studio.")
                return client
            except Exception as exc:
                logger.error(
                    "Не удалось подключиться к OBS (попытка #%d): %s",
                    attempt,
                    exc,
                )
                if max_attempts is not None and attempt >= max_attempts:
                    raise
                self.sleep_fn(CHECK_INTERVAL)

    def start_obs_stream_and_media(self, client: obs.ReqClient) -> obs.ReqClient:
        """Start the OBS stream (if not already active) and start media inputs."""
        while True:
            try:
                status = client.get_stream_status()
                if not bool(status.output_active):
                    logger.info("Запуск трансляции в OBS Studio...")
                    client.start_stream()
                else:
                    logger.info("Трансляция в OBS Studio уже запущена.")
                start_media_inputs(client)
                return client
            except Exception as exc:
                logger.warning("Ошибка запуска трансляции/медиа в OBS: %s. Повтор...", exc)
                self.sleep_fn(RETRY_INTERVAL)
                client = self.connect_obs_with_retry()

    def stop_on_schedule(
        self,
        client: Optional[obs.ReqClient],
        stop_dt: datetime,
        is_active: bool,
    ) -> None:
        msg = f"⏰ Наступило {stop_dt.strftime('%H:%M')}. Завершаю трансляцию по расписанию."
        logger.info(msg)
        if client is not None:
            if is_active:
                client.stop_stream()
                logger.info("Команда остановки трансляции отправлена в OBS.")
            pause_media_inputs(client)
        send_telegram(msg, self.config.tg_bot_token, self.config.tg_chat_id)
        logger.info("Скрипт завершает работу.")

    def monitor_loop(
        self,
        client: obs.ReqClient,
        stop_dt: Optional[datetime],
    ) -> None:
        """Monitor OBS stream status, auto-restart on drops, and stop on schedule."""
        was_streaming = False
        notified_drop = False
        notified_reconnect = False
        restart_attempts = 0

        ad_scheduler = self.ad_scheduler_factory(self._auto_launch_chrome)
        ad_scheduler.start()
        try:
            while True:
                try:
                    status = client.get_stream_status()
                    is_active = bool(status.output_active)
                    is_reconnecting = bool(status.output_reconnecting)

                    if stop_dt is not None and self.now_fn() >= stop_dt:
                        self.stop_on_schedule(client, stop_dt, is_active=is_active)
                        break

                    if is_active and not is_reconnecting:
                        if notified_drop or notified_reconnect:
                            msg = "✅ Трансляция восстановлена и идет стабильно."
                            logger.info(msg)
                            send_telegram(msg, self.config.tg_bot_token, self.config.tg_chat_id)
                            notified_drop = False
                            notified_reconnect = False
                            restart_attempts = 0
                        elif not was_streaming:
                            logger.info("[OK] Трансляция активна и идет стабильно.")
                        was_streaming = True
                        self.sleep_fn(CHECK_INTERVAL)

                    elif is_reconnecting:
                        msg = "⚠️ Потеряно соединение с Twitch! OBS пытается переподключиться..."
                        logger.warning(msg)
                        alarm()
                        if not notified_reconnect:
                            send_telegram(msg, self.config.tg_bot_token, self.config.tg_chat_id)
                            notified_reconnect = True
                        was_streaming = True
                        self.sleep_fn(CHECK_INTERVAL)

                    elif not is_active and was_streaming:
                        msg = "🚨 Трансляция на Twitch ОТВАЛИЛАСЬ! Пытаюсь восстановить..."
                        logger.warning(msg)
                        alarm()
                        if not notified_drop:
                            send_telegram(msg, self.config.tg_bot_token, self.config.tg_chat_id)
                            notified_drop = True

                        self.sleep_fn(RETRY_INTERVAL)
                        if stop_dt is not None and self.now_fn() >= stop_dt:
                            self.stop_on_schedule(client, stop_dt, is_active=False)
                            break
                        restart_attempts += 1
                        logger.info(
                            "🔄 Отправка команды перезапуска трансляции в OBS (попытка #%d).",
                            restart_attempts,
                        )
                        client.start_stream()

                    else:
                        self.sleep_fn(CHECK_INTERVAL)

                except KeyboardInterrupt:
                    logger.info("Скрипт остановлен пользователем (Ctrl+C).")
                    break
                except Exception as exc:
                    logger.error("Ошибка связи с OBS: %s", exc)
                    if stop_dt is not None and self.now_fn() >= stop_dt:
                        self.stop_on_schedule(None, stop_dt, is_active=False)
                        break
                    self.sleep_fn(CHECK_INTERVAL)
                    try:
                        client = self.client_factory(self.config)
                        logger.info("Связь с OBS восстановлена.")
                    except Exception:
                        pass
        finally:
            ad_scheduler.stop()

    def run_manual(self) -> None:
        """Run in manual mode: prompt for stop time and monitor an already-started stream."""
        self._auto_launch_chrome = True
        stop_dt = ask_stop_time()
        if stop_dt is not None:
            logger.info(
                "Запланирована остановка трансляции: %s",
                stop_dt.strftime("%Y-%m-%d %H:%M"),
            )
        else:
            logger.info("Запуск без таймера остановки.")

        try:
            client = self.connect_obs_with_retry(max_attempts=1)
        except Exception as exc:
            logger.error(
                "Не удалось подключиться к OBS. Проверь, запущен ли OBS и включен ли WebSocket. Ошибка: %s",
                exc,
            )
            sys.exit(1)

        logger.info("Отслеживание трансляции запущено.")
        self.monitor_loop(client, stop_dt)

    def run_auto(
        self,
        browser_factory: Callable[[], TwitchBotBrowser] = TwitchBotBrowser,
        credentials_loader: Callable[[], tuple[str | None, str | None]] = load_twitchbot_credentials,
    ) -> None:
        """Run in automatic mode: wait for Twitchbot window, start OBS/media, launch viewers, monitor."""
        self._auto_launch_chrome = True
        login, password = credentials_loader()

        with browser_factory() as browser:
            browser.login_if_needed(browser.page, login, password)
            browser.wait_until_cooldown_cleared(login, password)

            client = self.connect_obs_with_retry()
            client = self.start_obs_stream_and_media(client)

            post_start_delay = round(self.uniform_fn(*POST_START_DELAY_RANGE), 1)
            logger.info(
                "Пауза после запуска трансляции: %.1f сек перед проверкой и запуском зрителей.",
                post_start_delay,
            )
            self.sleep_fn(post_start_delay)

            duration_hours = browser.wait_and_start_viewers(login, password)
            browser.focus_twitch_tab()

        if duration_hours is not None:
            buffer_seconds = self.randint_fn(*STOP_BUFFER_SECONDS_RANGE)
            stop_dt = self.now_fn() + timedelta(hours=duration_hours, seconds=buffer_seconds)
            logger.info(
                "Буфер к длительности трансляции: %d сек. Запланирована остановка: %s",
                buffer_seconds,
                stop_dt.strftime("%Y-%m-%d %H:%M:%S"),
            )
            duration_label = f"{duration_hours} ч"
        else:
            fallback_seconds = self.randint_fn(*FALLBACK_STREAM_DURATION_SECONDS_RANGE)
            stop_dt = self.now_fn() + timedelta(seconds=fallback_seconds)
            hours, remainder = divmod(fallback_seconds, 3600)
            minutes = remainder // 60
            duration_label = f"{hours} ч {minutes:02d} мин"
            logger.warning(
                "Время трансляции не получено от браузера. Использую запасную длительность (%s). "
                "Запланирована остановка: %s",
                duration_label,
                stop_dt.strftime("%Y-%m-%d %H:%M:%S"),
            )

        start_msg = (
            f"🚀 Трансляция успешно запущена, зрители подключены "
            f"(длительность: {duration_label}, остановка в {stop_dt.strftime('%H:%M')})."
        )
        send_telegram(start_msg, self.config.tg_bot_token, self.config.tg_chat_id)
        self.monitor_loop(client, stop_dt)

    def run(self, manual_mode: bool = MANUAL_MODE) -> None:
        """Run the monitor in either manual or automatic mode."""
        power_monitor = self.power_monitor_factory(self.config)
        power_monitor.start()
        try:
            if manual_mode:
                logger.info("Режим работы: ручной (MANUAL_MODE=True).")
                self.run_manual()
            else:
                logger.info("Режим работы: автоматический (MANUAL_MODE=False).")
                self.run_auto()
        finally:
            power_monitor.stop()


def monitor_loop(
    client: obs.ReqClient,
    stop_dt: Optional[datetime],
    config: Config,
    sleep_fn: Callable[[float], None] = time.sleep,
    now_fn: Callable[[], datetime] = datetime.now,
    client_factory: Optional[Callable[[Config], obs.ReqClient]] = None,
) -> None:
    """Backward-compatible wrapper around BroadcastMonitor.monitor_loop."""
    BroadcastMonitor(
        config=config,
        sleep_fn=sleep_fn,
        now_fn=now_fn,
        client_factory=client_factory,
    ).monitor_loop(client, stop_dt)


def main() -> None:
    """CLI entry point."""
    log_path = setup_logging()
    logger.info("=== Запуск Broadcast Checker (лог: %s) ===", log_path)
    config = load_config()
    BroadcastMonitor(config=config).run()
