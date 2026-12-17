from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from broadcast_checker.browser import STREAM_MANAGER_URL, TWITCH_DASHBOARD_URL, TwitchBotBrowser


def test_login_if_needed_skips_when_already_logged_in() -> None:
    bot = TwitchBotBrowser()
    page = MagicMock()
    login_locator = MagicMock()
    login_locator.count.return_value = 0
    page.locator.return_value = login_locator

    result = bot.login_if_needed(page, "user", "secret")

    assert result is False
    page.goto.assert_called_once_with(STREAM_MANAGER_URL, wait_until="domcontentloaded")
    page.get_by_role.assert_not_called()


def test_login_if_needed_submits_credentials_when_form_visible() -> None:
    bot = TwitchBotBrowser()
    page = MagicMock()
    login_locator = MagicMock()
    login_locator.count.return_value = 1
    login_locator.first.is_visible.return_value = True
    password_locator = MagicMock()
    submit_button = MagicMock()

    page.locator.side_effect = lambda selector: (
        login_locator if selector == "#login" else password_locator
    )
    page.get_by_role.return_value = submit_button

    result = bot.login_if_needed(page, "my_login", "my_pass")

    assert result is True
    login_locator.first.fill.assert_called_once_with("my_login")
    password_locator.fill.assert_called_once_with("my_pass")
    page.get_by_role.assert_called_once_with("button", name="Войти в кабинет")
    submit_button.click.assert_called_once_with()
    page.wait_for_load_state.assert_called_once_with("networkidle")


def test_login_if_needed_raises_when_credentials_missing() -> None:
    bot = TwitchBotBrowser()
    page = MagicMock()
    login_locator = MagicMock()
    login_locator.count.return_value = 1
    login_locator.first.is_visible.return_value = True
    page.locator.return_value = login_locator

    with pytest.raises(ValueError, match="TWITCHBOT_LOGIN"):
        bot.login_if_needed(page, None, "my_pass")


def test_ensure_chrome_cdp_noop_when_already_ready() -> None:
    bot = TwitchBotBrowser("http://localhost:9222")
    with patch.object(bot, "is_cdp_ready", return_value=True), patch("broadcast_checker.browser.subprocess.Popen") as popen:
        bot.ensure_chrome_cdp()
        popen.assert_not_called()


def test_ensure_chrome_cdp_launches_chrome_when_not_ready(tmp_path: Path) -> None:
    bot = TwitchBotBrowser("http://localhost:9222", user_data_dir=tmp_path, sleep_fn=lambda _: None)
    with (
        patch.object(bot, "is_cdp_ready", side_effect=[False, False, True]),
        patch.object(bot, "find_chrome_executable", return_value="C:/Chrome/chrome.exe"),
        patch("broadcast_checker.browser.subprocess.Popen") as popen,
    ):
        bot.ensure_chrome_cdp()

        popen.assert_called_once()
        args = popen.call_args[0][0]
        assert args[0] == "C:/Chrome/chrome.exe"
        assert "--remote-debugging-port=9222" in args
        assert f"--user-data-dir={tmp_path}" in args


def test_ensure_stream_manager_page_navigates_only_when_needed() -> None:
    bot = TwitchBotBrowser()
    page = MagicMock()
    login_locator = MagicMock()
    login_locator.count.return_value = 0
    page.locator.return_value = login_locator
    page.url = "https://cabinet.twitchbot.pro/login"

    bot.ensure_stream_manager_page(page)
    page.goto.assert_called_once_with(STREAM_MANAGER_URL, wait_until="domcontentloaded")

    page.reset_mock()
    page.url = STREAM_MANAGER_URL
    bot.ensure_stream_manager_page(page)
    page.goto.assert_not_called()


def test_wait_until_cooldown_cleared_retries_and_recovers_errors() -> None:
    sleeps: list[float] = []
    bot = TwitchBotBrowser(poll_interval=5.0, sleep_fn=sleeps.append)
    bot._page = MagicMock()

    with (
        patch.object(bot, "ensure_stream_manager_page"),
        patch.object(bot, "is_cooldown_cleared", side_effect=[False, RuntimeError("net err"), True]),
        patch.object(bot, "reconnect") as reconnect_mock,
    ):
        bot.wait_until_cooldown_cleared("u", "p")

    reconnect_mock.assert_called_once_with()
    assert sleeps == [5.0, 5.0]


def _make_section(
    *,
    not_live: bool = False,
    live: bool = True,
    next_run: bool = False,
    disabled_attr: str | None = None,
    enabled: bool = True,
) -> tuple[MagicMock, MagicMock, MagicMock]:
    section = MagicMock()
    not_live_loc = MagicMock()
    not_live_loc.count.return_value = 1 if not_live else 0
    not_live_loc.first.is_visible.return_value = not_live

    live_loc = MagicMock()
    live_loc.count.return_value = 1 if live else 0
    live_loc.first.is_visible.return_value = live

    next_run_loc = MagicMock()
    next_run_loc.count.return_value = 1 if next_run else 0
    next_run_loc.first.is_visible.return_value = next_run

    check_btn = MagicMock()
    start_btn = MagicMock()
    start_btn.count.return_value = 1
    start_btn.first.get_attribute.return_value = disabled_attr
    start_btn.first.is_enabled.return_value = enabled

    def get_by_text(text: str, exact: bool = False) -> MagicMock:
        if text == "Не в эфире":
            return not_live_loc
        if text == "В эфире":
            return live_loc
        return next_run_loc

    def get_by_role(role: str, name: str) -> MagicMock:
        return check_btn if name == "Проверить эфир" else start_btn

    section.get_by_text.side_effect = get_by_text
    section.get_by_role.side_effect = get_by_role
    return section, check_btn, start_btn


def test_confirm_start_viewers_dialog_checks_box_and_returns_duration() -> None:
    bot = TwitchBotBrowser()
    page = MagicMock()
    dialog = MagicMock()
    page.get_by_role.return_value.filter.return_value.first = dialog
    dialog.get_by_text.return_value.first.inner_text.return_value = "Продолжительность: 8 ч."

    duration = bot.confirm_start_viewers_dialog(page)

    assert duration == 8
    dialog.wait_for.assert_any_call(state="visible", timeout=10000)
    dialog.get_by_role.assert_any_call("checkbox")
    dialog.get_by_role.return_value.check.assert_called_once_with()
    dialog.get_by_role.assert_any_call("button", name="Да, запустить")
    dialog.get_by_role.return_value.click.assert_called_once_with()
    dialog.wait_for.assert_any_call(state="hidden", timeout=10000)


def test_confirm_start_viewers_dialog_returns_none_when_duration_missing() -> None:
    bot = TwitchBotBrowser()
    page = MagicMock()
    dialog = MagicMock()
    page.get_by_role.return_value.filter.return_value.first = dialog
    dialog.get_by_text.return_value.first.inner_text.side_effect = TimeoutError("not found")

    duration = bot.confirm_start_viewers_dialog(page)

    assert duration is None
    dialog.get_by_role.assert_any_call("checkbox")
    dialog.get_by_role.return_value.check.assert_called_once_with()
    dialog.get_by_role.assert_any_call("button", name="Да, запустить")
    dialog.get_by_role.return_value.click.assert_called_once_with()
    dialog.wait_for.assert_any_call(state="hidden", timeout=10000)


def test_wait_and_start_viewers_returns_none_when_duration_not_obtained() -> None:
    bot = TwitchBotBrowser(poll_interval=5.0, sleep_fn=lambda _: None)
    bot._page = MagicMock()
    section, _, _ = _make_section(not_live=False, live=True, next_run=False)
    bot._page.locator.return_value.first = section

    with (
        patch.object(bot, "ensure_stream_manager_page"),
        patch.object(bot, "confirm_start_viewers_dialog", return_value=None),
    ):
        duration = bot.wait_and_start_viewers("u", "p")

    assert duration is None


def test_try_start_viewers_checks_live_and_clicks_start() -> None:
    bot = TwitchBotBrowser()
    page = MagicMock()
    section, check_btn, start_btn = _make_section(not_live=True, live=True, next_run=False)
    page.locator.return_value.first = section

    with patch.object(bot, "confirm_start_viewers_dialog", return_value=2) as confirm_mock:
        assert bot.try_start_viewers(page) == 2

    check_btn.click.assert_called_once_with()
    start_btn.first.click.assert_called_once_with()
    confirm_mock.assert_called_once_with(page)


def test_try_start_viewers_returns_none_when_cooldown_or_disabled() -> None:
    bot = TwitchBotBrowser()
    page = MagicMock()
    section_cd, _, start_cd = _make_section(live=True, next_run=True)
    page.locator.return_value.first = section_cd
    assert bot.try_start_viewers(page) is None
    start_cd.first.click.assert_not_called()

    section_dis, _, start_dis = _make_section(live=True, next_run=False, disabled_attr="")
    page.locator.return_value.first = section_dis
    assert bot.try_start_viewers(page) is None
    start_dis.first.click.assert_not_called()


def test_wait_and_start_viewers_polls_until_ready() -> None:
    sleeps: list[float] = []
    bot = TwitchBotBrowser(poll_interval=5.0, sleep_fn=sleeps.append)
    bot._page = MagicMock()

    with (
        patch.object(bot, "ensure_stream_manager_page"),
        patch.object(bot, "try_start_viewers", side_effect=[None, None, 2]) as try_mock,
    ):
        duration = bot.wait_and_start_viewers("u", "p")

    assert duration == 2
    assert try_mock.call_count == 3
    assert sleeps == [5.0, 5.0]


def test_ensure_twitch_dashboard_tab_opens_second_tab_and_keeps_first_active() -> None:
    bot = TwitchBotBrowser()
    first_tab = MagicMock()
    second_tab = MagicMock()
    second_tab.url = "about:blank"
    context = MagicMock()
    context.pages = [first_tab]
    context.new_page.return_value = second_tab
    bot._page = first_tab

    bot.ensure_twitch_dashboard_tab(context)

    context.new_page.assert_called_once_with()
    second_tab.goto.assert_called_once_with(TWITCH_DASHBOARD_URL, wait_until="domcontentloaded")
    first_tab.bring_to_front.assert_called_once_with()


def test_ensure_twitch_dashboard_tab_skips_reload_when_already_open() -> None:
    bot = TwitchBotBrowser()
    first_tab = MagicMock()
    second_tab = MagicMock()
    second_tab.url = TWITCH_DASHBOARD_URL
    context = MagicMock()
    context.pages = [first_tab, second_tab]
    bot._page = first_tab

    bot.ensure_twitch_dashboard_tab(context)

    context.new_page.assert_not_called()
    second_tab.goto.assert_not_called()
    first_tab.bring_to_front.assert_called_once_with()
