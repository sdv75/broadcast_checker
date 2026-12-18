from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from broadcast_checker.const import FALLBACK_STREAM_DURATION_SECONDS_RANGE
from broadcast_checker.monitor import (
    CHECK_INTERVAL,
    MANUAL_MODE,
    RETRY_INTERVAL,
    BroadcastMonitor,
    Config,
    logger,
    monitor_loop,
    parse_stop_time,
    pause_media_inputs,
    setup_logging,
    start_media_inputs,
)


def make_status(active: bool, reconnecting: bool = False) -> SimpleNamespace:
    return SimpleNamespace(output_active=active, output_reconnecting=reconnecting)


def make_config() -> Config:
    return Config(
        obs_host="localhost",
        obs_port=4455,
        obs_password="secret",
        tg_bot_token="token",
        tg_chat_id="12345",
    )


def test_parse_stop_time_empty() -> None:
    assert parse_stop_time("") is None
    assert parse_stop_time("   ") is None


def test_parse_stop_time_invalid() -> None:
    with pytest.raises(ValueError):
        parse_stop_time("25:00")
    with pytest.raises(ValueError):
        parse_stop_time("abc")


def test_parse_stop_time_same_day_and_overnight() -> None:
    now = datetime(2026, 12, 14, 22, 0, 0)
    assert parse_stop_time("23:30", now=now) == datetime(2026, 12, 14, 23, 30, 0)
    assert parse_stop_time("01:15", now=now) == datetime(2026, 12, 15, 1, 15, 0)


@patch("broadcast_checker.monitor.send_telegram")
@patch("broadcast_checker.monitor.alarm")
def test_drop_retries_every_3s_and_notifies_once(
    mock_alarm: MagicMock,
    mock_tg: MagicMock,
) -> None:
    client = MagicMock()
    client.get_stream_status.side_effect = [
        make_status(True),   # initial active
        make_status(False),  # drop 1
        make_status(False),  # drop 2
        make_status(True),   # recovered
        make_status(True),   # scheduled stop triggers
    ]

    stop_dt = datetime(2026, 12, 14, 23, 0, 0)
    times = iter(
        [
            datetime(2026, 12, 14, 22, 50, 0),  # check 1
            datetime(2026, 12, 14, 22, 51, 0),  # check 2 (drop 1)
            datetime(2026, 12, 14, 22, 51, 3),  # before start_stream 1
            datetime(2026, 12, 14, 22, 51, 3),  # check 3 (drop 2)
            datetime(2026, 12, 14, 22, 51, 6),  # before start_stream 2
            datetime(2026, 12, 14, 22, 51, 6),  # check 4 (recovered)
            datetime(2026, 12, 14, 23, 0, 0),   # check 5 (stop time)
        ]
    )
    sleeps: list[float] = []

    monitor_loop(
        client=client,
        stop_dt=stop_dt,
        config=make_config(),
        sleep_fn=sleeps.append,
        now_fn=lambda: next(times),
    )

    assert client.start_stream.call_count == 2
    assert client.stop_stream.call_count == 1
    assert mock_alarm.call_count == 2
    assert sleeps == [CHECK_INTERVAL, RETRY_INTERVAL, RETRY_INTERVAL, CHECK_INTERVAL]

    tg_messages = [call.args[0] for call in mock_tg.call_args_list]
    assert len(tg_messages) == 3
    assert "ОТВАЛИЛАСЬ" in tg_messages[0]
    assert "восстановлена" in tg_messages[1]
    assert "23:00" in tg_messages[2]


@patch("broadcast_checker.monitor.send_telegram")
@patch("broadcast_checker.monitor.alarm")
def test_reconnecting_alerts_once_and_does_not_restart(
    mock_alarm: MagicMock,
    mock_tg: MagicMock,
) -> None:
    client = MagicMock()
    client.get_stream_status.side_effect = [
        make_status(True, False),
        make_status(True, True),
        make_status(True, True),
        make_status(True, False),
        make_status(True, False),
    ]

    stop_dt = datetime(2026, 12, 14, 23, 0, 0)
    times = iter(
        [
            datetime(2026, 12, 14, 22, 50, 0),
            datetime(2026, 12, 14, 22, 51, 0),
            datetime(2026, 12, 14, 22, 51, 5),
            datetime(2026, 12, 14, 22, 51, 10),
            datetime(2026, 12, 14, 23, 0, 0),
        ]
    )

    monitor_loop(
        client=client,
        stop_dt=stop_dt,
        config=make_config(),
        sleep_fn=lambda _: None,
        now_fn=lambda: next(times),
    )

    client.start_stream.assert_not_called()
    assert mock_alarm.call_count == 2
    tg_messages = [call.args[0] for call in mock_tg.call_args_list]
    assert len(tg_messages) == 3
    assert "переподключиться" in tg_messages[0]
    assert "восстановлена" in tg_messages[1]
    assert "23:00" in tg_messages[2]


@patch("broadcast_checker.monitor.send_telegram")
@patch("broadcast_checker.monitor.alarm")
def test_stop_time_during_drop_prevents_restart(
    mock_alarm: MagicMock,
    mock_tg: MagicMock,
) -> None:
    client = MagicMock()
    client.get_stream_status.side_effect = [
        make_status(True),
        make_status(False),
    ]

    stop_dt = datetime(2026, 12, 14, 23, 0, 0)
    times = iter(
        [
            datetime(2026, 12, 14, 22, 59, 50),  # check 1
            datetime(2026, 12, 14, 22, 59, 58),  # check 2 (dropped)
            datetime(2026, 12, 14, 23, 0, 1),    # after 3s sleep, before start_stream
        ]
    )

    monitor_loop(
        client=client,
        stop_dt=stop_dt,
        config=make_config(),
        sleep_fn=lambda _: None,
        now_fn=lambda: next(times),
    )

    client.start_stream.assert_not_called()
    client.stop_stream.assert_not_called()
    assert mock_alarm.call_count == 1
    assert mock_tg.call_count == 2


def test_setup_logging_creates_file_with_timestamps(tmp_path: Path) -> None:
    log_dir = tmp_path / "log"
    log_path = setup_logging(log_dir=log_dir)
    try:
        logger.info("Тестовая запись запуска")
        for handler in logger.handlers:
            handler.flush()

        assert log_path.exists()
        content = log_path.read_text(encoding="utf-8")
        assert "[INFO] Тестовая запись запуска" in content
    finally:
        for handler in list(logger.handlers):
            handler.close()
        logger.handlers.clear()


def test_pause_media_inputs_pauses_only_media_and_ignores_others() -> None:
    client = MagicMock()
    client.get_input_list.return_value = SimpleNamespace(
        inputs=[
            {"inputName": "IntroVideo"},
            {"inputName": "Mic"},
            {"inputName": "PlaylistVLC"},
        ]
    )

    def trigger_side_effect(name: str, action: str) -> None:
        if name == "Mic":
            raise RuntimeError("Not a media input")

    client.trigger_media_input_action.side_effect = trigger_side_effect

    paused = pause_media_inputs(client)

    assert paused == 2
    assert client.trigger_media_input_action.call_count == 3
    client.trigger_media_input_action.assert_any_call(
        "IntroVideo", "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PAUSE"
    )
    client.trigger_media_input_action.assert_any_call(
        "PlaylistVLC", "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PAUSE"
    )


def test_start_media_inputs_plays_and_falls_back_to_restart() -> None:
    client = MagicMock()
    client.get_input_list.return_value = SimpleNamespace(
        inputs=[
            {"inputName": "IntroVideo"},
            {"inputName": "PlaylistVLC"},
            {"inputName": "Mic"},
        ]
    )

    def trigger_side_effect(name: str, action: str) -> None:
        if name == "Mic":
            raise RuntimeError("Not a media input")
        if name == "PlaylistVLC" and action == "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PLAY":
            raise RuntimeError("Play unsupported")

    client.trigger_media_input_action.side_effect = trigger_side_effect

    started = start_media_inputs(client)

    assert started == 2
    client.trigger_media_input_action.assert_any_call(
        "IntroVideo", "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PLAY"
    )
    client.trigger_media_input_action.assert_any_call(
        "PlaylistVLC", "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART"
    )


def test_manual_mode_default_is_false() -> None:
    assert MANUAL_MODE is False


def test_run_auto_executes_full_sequence_and_computes_stop_time() -> None:
    sleeps: list[float] = []
    now = datetime(2026, 12, 15, 18, 0, 0)
    client = MagicMock()
    client.get_stream_status.return_value = make_status(False)
    client.get_input_list.return_value = SimpleNamespace(inputs=[{"inputName": "Video"}])

    browser_mock = MagicMock()
    browser_mock.__enter__.return_value = browser_mock
    browser_mock.wait_and_start_viewers.return_value = 2

    monitor = BroadcastMonitor(
        config=make_config(),
        sleep_fn=sleeps.append,
        now_fn=lambda: now,
        client_factory=lambda _: client,
        uniform_fn=lambda a, b: 17.5,
        randint_fn=lambda a, b: 150,
    )

    with (
        patch.object(monitor, "monitor_loop") as loop_mock,
        patch("broadcast_checker.monitor.send_telegram") as tg_mock,
    ):
        monitor.run_auto(
            browser_factory=lambda: browser_mock,
            credentials_loader=lambda: ("login", "pass"),
        )

    browser_mock.login_if_needed.assert_called_once_with(browser_mock.page, "login", "pass")
    browser_mock.wait_until_cooldown_cleared.assert_called_once_with("login", "pass")
    client.start_stream.assert_called_once_with()
    client.trigger_media_input_action.assert_called_once_with(
        "Video", "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PLAY"
    )
    assert sleeps == [17.5]
    browser_mock.wait_and_start_viewers.assert_called_once_with("login", "pass")
    browser_mock.focus_twitch_tab.assert_called_once_with()
    tg_mock.assert_called_once()
    assert "Трансляция успешно запущена" in tg_mock.call_args.args[0]
    assert "зрители подключены" in tg_mock.call_args.args[0]
    loop_mock.assert_called_once_with(client, datetime(2026, 12, 15, 20, 2, 30))


def test_run_auto_uses_fallback_duration_when_browser_returns_none() -> None:
    now = datetime(2026, 12, 15, 18, 0, 0)
    client = MagicMock()
    client.get_stream_status.return_value = make_status(False)
    client.get_input_list.return_value = SimpleNamespace(inputs=[])

    browser_mock = MagicMock()
    browser_mock.__enter__.return_value = browser_mock
    browser_mock.wait_and_start_viewers.return_value = None

    randint_calls: list[tuple[int, int]] = []

    def fake_randint(a: int, b: int) -> int:
        randint_calls.append((a, b))
        return 8 * 3600 + 5 * 60

    monitor = BroadcastMonitor(
        config=make_config(),
        sleep_fn=lambda _: None,
        now_fn=lambda: now,
        client_factory=lambda _: client,
        uniform_fn=lambda a, b: 10.0,
        randint_fn=fake_randint,
    )

    with (
        patch.object(monitor, "monitor_loop") as loop_mock,
        patch("broadcast_checker.monitor.send_telegram") as tg_mock,
    ):
        monitor.run_auto(
            browser_factory=lambda: browser_mock,
            credentials_loader=lambda: ("login", "pass"),
        )

    assert FALLBACK_STREAM_DURATION_SECONDS_RANGE == (8 * 3600, 8 * 3600 + 10 * 60)
    assert randint_calls == [FALLBACK_STREAM_DURATION_SECONDS_RANGE]
    assert "8 ч 05 мин" in tg_mock.call_args.args[0]
    loop_mock.assert_called_once_with(client, datetime(2026, 12, 16, 2, 5, 0))


@patch("broadcast_checker.monitor.send_telegram")
def test_monitor_loop_starts_and_stops_ad_scheduler(mock_tg: MagicMock) -> None:
    client = MagicMock()
    client.get_stream_status.return_value = make_status(True)
    stop_dt = datetime(2026, 12, 18, 15, 0, 0)

    ad_scheduler = MagicMock()
    factory = MagicMock(return_value=ad_scheduler)

    monitor = BroadcastMonitor(
        config=make_config(),
        sleep_fn=lambda _: None,
        now_fn=lambda: stop_dt,
        ad_scheduler_factory=factory,
    )

    monitor.monitor_loop(client, stop_dt)

    factory.assert_called_once_with(True)
    ad_scheduler.start.assert_called_once_with()
    ad_scheduler.stop.assert_called_once_with()
