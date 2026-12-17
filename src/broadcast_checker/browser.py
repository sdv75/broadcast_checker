import logging
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

import requests
from dotenv import load_dotenv
from playwright.sync_api import (
    Browser,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeoutError,
    sync_playwright,
)

from broadcast_checker.const import (
    BROWSER_POLL_INTERVAL,
    DEFAULT_CDP_URL,
    DEFAULT_PROFILE_DIR,
    STREAM_MANAGER_URL,
    TWITCH_DASHBOARD_URL,
)

logger = logging.getLogger("broadcast_checker.browser")
_DURATION_UNKNOWN = object()


class TwitchBotBrowser:
    """Automates Chrome via Playwright CDP to manage Twitchbot viewer launches."""

    def __init__(
        self,
        cdp_url: str = DEFAULT_CDP_URL,
        user_data_dir: Path = DEFAULT_PROFILE_DIR,
        poll_interval: float = BROWSER_POLL_INTERVAL,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cdp_url = cdp_url
        self.user_data_dir = user_data_dir
        self.poll_interval = poll_interval
        self.sleep_fn = sleep_fn
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._page: Optional[Page] = None

    @staticmethod
    def find_chrome_executable() -> str:
        """Return the path to the installed Google Chrome executable."""
        candidates = [
            Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
        ]
        for path in candidates:
            if path.is_file():
                return str(path)

        which_chrome = shutil.which("chrome") or shutil.which("chrome.exe")
        if which_chrome:
            return which_chrome

        raise FileNotFoundError("Google Chrome executable was not found.")

    def is_cdp_ready(self) -> bool:
        """Check whether Chrome's CDP endpoint is responding."""
        try:
            response = requests.get(f"{self.cdp_url.rstrip('/')}/json/version", timeout=1)
            return response.status_code == 200
        except requests.RequestException:
            return False

    def ensure_chrome_cdp(self, timeout_seconds: float = 10.0) -> None:
        """Ensure Chrome is running with remote debugging enabled on cdp_url."""
        if self.is_cdp_ready():
            logger.info("Chrome CDP уже доступен по адресу %s.", self.cdp_url)
            return

        port = urlparse(self.cdp_url).port or 9222
        chrome_path = self.find_chrome_executable()
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        logger.info("Запуск Chrome (%s) с CDP на порту %d...", chrome_path, port)

        subprocess.Popen(
            [
                chrome_path,
                f"--remote-debugging-port={port}",
                f"--user-data-dir={self.user_data_dir}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if self.is_cdp_ready():
                logger.info("Chrome CDP готов к подключению.")
                return
            self.sleep_fn(0.25)

        raise RuntimeError(
            f"Chrome CDP did not become ready at {self.cdp_url} within {timeout_seconds}s."
        )

    def connect(self) -> Page:
        """Connect to Chrome via CDP and return an active Playwright Page."""
        self.ensure_chrome_cdp()
        if self._playwright is None:
            self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.connect_over_cdp(self.cdp_url)
        context = (
            self._browser.contexts[0]
            if self._browser.contexts
            else self._browser.new_context()
        )
        self._page = context.pages[0] if context.pages else context.new_page()
        self.ensure_twitch_dashboard_tab(context)
        return self._page

    def ensure_twitch_dashboard_tab(self, context) -> None:
        """Ensure TWITCH_DASHBOARD_URL is open in the second browser tab."""
        try:
            second_tab = context.pages[1] if len(context.pages) >= 2 else context.new_page()
            if not second_tab.url.startswith(TWITCH_DASHBOARD_URL):
                logger.info("Открываю Twitch Dashboard во второй вкладке: %s", TWITCH_DASHBOARD_URL)
                second_tab.goto(TWITCH_DASHBOARD_URL, wait_until="domcontentloaded")
            if self._page is not None:
                self._page.bring_to_front()
        except Exception as exc:
            logger.warning("Не удалось открыть вторую вкладку Twitch Dashboard: %s", exc)

    def reconnect(self) -> Page:
        """Recover the Chrome CDP connection and return a fresh Page."""
        logger.warning("Переподключение к Chrome CDP...")
        self.close()
        return self.connect()

    def close(self) -> None:
        """Disconnect Playwright from Chrome without terminating the browser."""
        self._page = None
        self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    def __enter__(self) -> "TwitchBotBrowser":
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    @property
    def page(self) -> Page:
        if self._page is None:
            return self.connect()
        return self._page

    def login_if_needed(self, page: Page, login: str | None, password: str | None) -> bool:
        """Open STREAM_MANAGER_URL and sign in if redirected to the login form."""
        page.goto(STREAM_MANAGER_URL, wait_until="domcontentloaded")

        login_input = page.locator("#login")
        if login_input.count() == 0 or not login_input.first.is_visible():
            logger.info("Авторизация не требуется — пользователь уже вошёл.")
            return False

        if not login or not password:
            raise ValueError("TWITCHBOT_LOGIN and TWITCHBOT_PASSWORD must be set in .env.")

        logger.info("Требуется авторизация. Выполняю вход в кабинет Twitchbot...")
        login_input.first.fill(login)
        page.locator("#password").fill(password)
        page.get_by_role("button", name="Войти в кабинет").click()
        page.wait_for_load_state("networkidle")
        logger.info("Вход в кабинет выполнен.")
        return True

    def ensure_stream_manager_page(
        self,
        page: Page,
        login: str | None = None,
        password: str | None = None,
    ) -> None:
        """Ensure the page is on STREAM_MANAGER_URL and authenticated."""
        login_input = page.locator("#login")
        if login_input.count() > 0 and login_input.first.is_visible():
            logger.warning("Обнаружена форма входа (сессия истекла). Повторный вход...")
            self.login_if_needed(page, login, password)
            return

        if not page.url.startswith(STREAM_MANAGER_URL):
            logger.info("Переход на страницу %s...", STREAM_MANAGER_URL)
            page.goto(STREAM_MANAGER_URL, wait_until="domcontentloaded")
            login_input = page.locator("#login")
            if login_input.count() > 0 and login_input.first.is_visible():
                self.login_if_needed(page, login, password)

    def is_cooldown_cleared(self, page: Page, panel_timeout_ms: int = 10000) -> bool:
        """Return True once the stream-manager panel is loaded and cooldown text is gone."""
        section = page.locator("section.tb-panel", has_text="Запуск зрителей").first
        section.get_by_role("button", name="Запустить зрителей").first.wait_for(
            state="visible",
            timeout=panel_timeout_ms,
        )
        next_run = section.get_by_text("Следующий запуск через")
        return next_run.count() == 0 or not next_run.first.is_visible()

    def wait_until_cooldown_cleared(
        self,
        login: str | None = None,
        password: str | None = None,
    ) -> None:
        """Wait until 'Следующий запуск через ...' disappears on stream-manager."""
        logger.info("Ожидание доступности запуска зрителей (исчезновения таймера ожидания)...")
        notified_waiting = False
        while True:
            try:
                self.ensure_stream_manager_page(self.page, login, password)
                if self.is_cooldown_cleared(self.page):
                    logger.info("Таймер ожидания истёк — запуск зрителей разрешён.")
                    return
                if not notified_waiting:
                    logger.info("Обнаружен таймер «Следующий запуск через ...». Ожидаю...")
                    notified_waiting = True
            except Exception as exc:
                logger.warning("Ошибка при проверке таймера запуска зрителей: %s", exc)
                try:
                    self.reconnect()
                except Exception as reconn_exc:
                    logger.warning("Не удалось переподключиться к Chrome: %s", reconn_exc)
            self.sleep_fn(self.poll_interval)

    def confirm_start_viewers_dialog(self, page: Page, timeout_ms: int = 10000) -> int | None:
        """Confirm the start-viewers modal, log and return duration in hours (or None if unavailable)."""
        dialog = page.get_by_role("dialog").filter(has_text="Запустить зрителей?").first
        dialog.wait_for(state="visible", timeout=timeout_ms)

        duration_hours: int | None = None
        try:
            duration_text = (
                dialog.get_by_text(re.compile(r"Продолжительность:\s*\d+\s*ч\."))
                .first.inner_text(timeout=2000)
            )
            match = re.search(r"(\d+)", duration_text)
            if match:
                duration_hours = int(match.group(1))
                logger.info("Длительность трансляции: %d ч.", duration_hours)
            else:
                logger.warning("Не удалось распознать длительность трансляции из: %r", duration_text)
        except Exception as exc:
            logger.warning("Не удалось получить длительность трансляции из браузера: %s", exc)

        dialog.get_by_role("checkbox").check()
        dialog.get_by_role("button", name="Да, запустить").click()
        dialog.wait_for(state="hidden", timeout=timeout_ms)
        logger.info("Запуск зрителей подтверждён в модальном окне.")
        return duration_hours

    def try_start_viewers(self, page: Page, check_live_timeout_ms: int = 5000) -> int | object | None:
        """Run the 3 panel checks, click 'Запустить зрителей', and return duration hours."""
        section = page.locator("section.tb-panel", has_text="Запуск зрителей").first

        next_run = section.get_by_text("Следующий запуск через")
        if next_run.count() > 0 and next_run.first.is_visible():
            logger.info("Присутствует текст «Следующий запуск через ...» — ждём.")
            return None

        not_live = section.get_by_text("Не в эфире", exact=True)
        if not_live.count() > 0 and not_live.first.is_visible():
            logger.info("Статус «Не в эфире» — нажимаю «Проверить эфир»...")
            section.get_by_role("button", name="Проверить эфир").click()
            try:
                section.get_by_text("В эфире", exact=True).first.wait_for(
                    state="visible",
                    timeout=check_live_timeout_ms,
                )
            except PlaywrightTimeoutError:
                logger.info("Надпись «В эфире» пока не появилась.")
                return None

        live = section.get_by_text("В эфире", exact=True)
        if live.count() == 0 or not live.first.is_visible():
            logger.info("Ожидание статуса «В эфире»...")
            return None

        start_button = section.get_by_role("button", name="Запустить зрителей")
        if start_button.count() == 0:
            return None

        btn = start_button.first
        if btn.get_attribute("disabled") is not None or not btn.is_enabled():
            logger.info("Кнопка «Запустить зрителей» пока неактивна (disabled).")
            return None

        logger.info("Все 3 проверки пройдены — нажимаю «Запустить зрителей».")
        btn.click()
        duration_hours = self.confirm_start_viewers_dialog(page)
        return duration_hours if duration_hours is not None else _DURATION_UNKNOWN

    def wait_and_start_viewers(
        self,
        login: str | None = None,
        password: str | None = None,
    ) -> int | None:
        """Poll stream-manager panel until viewers are started and return duration hours (or None)."""
        while True:
            try:
                self.ensure_stream_manager_page(self.page, login, password)
                result = self.try_start_viewers(self.page)
                if result is _DURATION_UNKNOWN:
                    return None
                if result is not None:
                    return result  # type: ignore[return-value]
            except Exception as exc:
                logger.warning("Ошибка при попытке запуска зрителей: %s", exc)
                try:
                    self.reconnect()
                except Exception as reconn_exc:
                    logger.warning("Не удалось переподключиться к Chrome: %s", reconn_exc)
            self.sleep_fn(self.poll_interval)


def load_twitchbot_credentials(env_path: Optional[Path] = None) -> tuple[str | None, str | None]:
    """Load Twitchbot login and password from .env."""
    target_env = env_path or (Path(__file__).resolve().parents[2] / ".env")
    load_dotenv(target_env)
    return os.getenv("TWITCHBOT_LOGIN"), os.getenv("TWITCHBOT_PASSWORD")


def main() -> int:
    if not logging.getLogger("broadcast_checker").handlers and not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
            datefmt="%H:%M:%S",
        )

    login, password = load_twitchbot_credentials()
    with TwitchBotBrowser() as bot:
        bot.login_if_needed(bot.page, login, password)
        bot.wait_until_cooldown_cleared(login, password)
        duration = bot.wait_and_start_viewers(login, password)
        return duration if duration is not None else 0


if __name__ == "__main__":
    main()
