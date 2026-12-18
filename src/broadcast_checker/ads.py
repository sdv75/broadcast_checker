from datetime import datetime, timedelta
import logging
import random
import threading
from typing import Callable, Optional, Sequence

from broadcast_checker.browser import TwitchBotBrowser
from broadcast_checker.const import (
    AD_HOUR_WINDOW_MINUTES,
    AD_POLL_INTERVAL,
    AD_WAIT_CLICKABLE_TIMEOUT,
    TWITCH_AD_BUTTON_LABELS,
)

logger = logging.getLogger("broadcast_checker.ads")


def compute_next_ad_run_time(
    now: datetime,
    *,
    allow_current_hour: bool,
    minute_range: tuple[int, int] = AD_HOUR_WINDOW_MINUTES,
    randint_fn: Callable[[int, int], int] = random.randint,
) -> datetime:
    """Compute a random timestamp in :min_m..:max_m of the current or next calendar hour."""
    min_minute, max_minute = minute_range
    if allow_current_hour and now.minute < max_minute:
        low_minute = max(min_minute, now.minute + 1)
        target_minute = randint_fn(low_minute, max_minute)
        target_second = randint_fn(0, 59)
        return now.replace(minute=target_minute, second=target_second, microsecond=0)

    next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    target_minute = randint_fn(min_minute, max_minute)
    target_second = randint_fn(0, 59)
    return next_hour.replace(minute=target_minute, second=target_second, microsecond=0)


class TwitchAdScheduler:
    """Background hourly scheduler that clicks a random Twitch ad button in :00-:20."""

    def __init__(
        self,
        auto_launch_chrome: bool = True,
        browser_factory: Optional[Callable[[], TwitchBotBrowser]] = None,
        now_fn: Callable[[], datetime] = datetime.now,
        choice_fn: Callable[[Sequence[str]], str] = random.choice,
        randint_fn: Callable[[int, int], int] = random.randint,
        button_labels: Sequence[str] = TWITCH_AD_BUTTON_LABELS,
        wait_timeout_seconds: float = AD_WAIT_CLICKABLE_TIMEOUT,
        poll_interval: float = AD_POLL_INTERVAL,
    ) -> None:
        self._auto_launch_chrome = auto_launch_chrome
        self._browser_factory = browser_factory or (
            lambda: TwitchBotBrowser(
                auto_launch_chrome=self._auto_launch_chrome,
                ensure_bot_tab=False,
            )
        )
        self._now_fn = now_fn
        self._choice_fn = choice_fn
        self._randint_fn = randint_fn
        self._button_labels = tuple(button_labels)
        self._wait_timeout_seconds = wait_timeout_seconds
        self._poll_interval = poll_interval
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def run_once(self) -> bool:
        """Connect to Chrome, wait for a random ad button to be clickable, click it, and disconnect."""
        label = self._choice_fn(self._button_labels)
        connected = False
        try:
            with self._browser_factory() as browser:
                connected = True
                logger.info("Подключился к браузеру.")
                return browser.click_twitch_ad_button(
                    label=label,
                    timeout_seconds=self._wait_timeout_seconds,
                    poll_interval=self._poll_interval,
                    stop_event=self._stop_event,
                )
        except Exception as exc:
            logger.error("Ошибка при запуске рекламы Twitch («%s»): %s", label, exc)
            return False
        finally:
            if connected:
                logger.info("Отключился от браузера.")

    def _run_loop(self) -> None:
        allow_current_hour = True
        while not self._stop_event.is_set():
            try:
                now = self._now_fn()
                target_dt = compute_next_ad_run_time(
                    now,
                    allow_current_hour=allow_current_hour,
                    randint_fn=self._randint_fn,
                )
                logger.info(
                    "Запланирована проверка и запуск рекламы Twitch на %s.",
                    target_dt.strftime("%Y-%m-%d %H:%M:%S"),
                )
                delay = max(0.0, (target_dt - now).total_seconds())
                if self._stop_event.wait(delay):
                    break
                self.run_once()
                allow_current_hour = False
            except Exception as exc:
                logger.error("Непредвиденная ошибка планировщика рекламы Twitch: %s", exc)
                if self._stop_event.wait(60.0):
                    break

    def start(self) -> None:
        """Start background hourly Twitch ad scheduling."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="twitch-ad-scheduler",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop background hourly Twitch ad scheduling and wait briefly for exit."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
