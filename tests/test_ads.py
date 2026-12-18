from datetime import datetime
from unittest.mock import MagicMock

from broadcast_checker.ads import TwitchAdScheduler, compute_next_ad_run_time


def test_compute_next_ad_run_time_within_current_hour_first_half() -> None:
    now = datetime(2026, 12, 18, 14, 10, 30)
    calls: list[tuple[int, int]] = []

    def fake_randint(a: int, b: int) -> int:
        calls.append((a, b))
        return a

    target = compute_next_ad_run_time(now, allow_current_hour=True, randint_fn=fake_randint)

    assert calls == [(11, 20), (0, 59)]
    assert target == datetime(2026, 12, 18, 14, 11, 0)


def test_compute_next_ad_run_time_moves_to_next_calendar_hour() -> None:
    now = datetime(2026, 12, 18, 14, 20, 5)
    target = compute_next_ad_run_time(
        now,
        allow_current_hour=True,
        randint_fn=lambda a, b: 15 if b == 20 else 42,
    )
    assert target == datetime(2026, 12, 18, 15, 15, 42)

    now_early = datetime(2026, 12, 18, 14, 5, 0)
    target_next = compute_next_ad_run_time(
        now_early,
        allow_current_hour=False,
        randint_fn=lambda a, b: 7 if b == 20 else 12,
    )
    assert target_next == datetime(2026, 12, 18, 15, 7, 12)


def test_ad_scheduler_run_once_clicks_random_button_and_disconnects() -> None:
    browser_mock = MagicMock()
    browser_mock.__enter__.return_value = browser_mock
    browser_mock.click_twitch_ad_button.return_value = True

    scheduler = TwitchAdScheduler(
        auto_launch_chrome=False,
        browser_factory=lambda: browser_mock,
        choice_fn=lambda labels: labels[2],
        wait_timeout_seconds=1200.0,
        poll_interval=5.0,
    )

    assert scheduler.run_once() is True
    browser_mock.click_twitch_ad_button.assert_called_once_with(
        label="3 мин.",
        timeout_seconds=1200.0,
        poll_interval=5.0,
        stop_event=scheduler._stop_event,
    )
    browser_mock.__exit__.assert_called_once()


def test_ad_scheduler_run_once_catches_exceptions() -> None:
    def failing_factory() -> MagicMock:
        raise RuntimeError("CDP unavailable")

    scheduler = TwitchAdScheduler(
        auto_launch_chrome=False,
        browser_factory=failing_factory,
        choice_fn=lambda labels: labels[0],
    )

    assert scheduler.run_once() is False
