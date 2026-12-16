import time
from unittest.mock import MagicMock, patch

import pytest

from broadcast_checker.monitor import BroadcastMonitor, Config
from broadcast_checker.power import PowerMonitor, PowerStatus


def make_config() -> Config:
    return Config(
        obs_host="localhost",
        obs_port=4455,
        obs_password="secret",
        tg_bot_token="token",
        tg_chat_id="12345",
    )


def test_power_monitor_ac_to_battery_repeats_alarm_and_recovers() -> None:
    statuses = iter(
        [
            PowerStatus(on_battery=False, battery_percent=100),
            PowerStatus(on_battery=True, battery_percent=95),
            PowerStatus(on_battery=True, battery_percent=92),
            PowerStatus(on_battery=False, battery_percent=93),
        ]
    )
    notifications: list[str] = []
    alarms: list[bool] = []

    monitor = PowerMonitor(
        notify_fn=notifications.append,
        alarm_fn=lambda: alarms.append(True),
        status_fn=lambda: next(statuses),
    )

    monitor.check_once()  # initial AC
    assert notifications == []
    assert alarms == []

    monitor.check_once()  # switched to battery
    assert len(notifications) == 1
    assert "переключилось на батарею" in notifications[0]
    assert "95%" in notifications[0]
    assert len(alarms) == 1

    monitor.check_once()  # still on battery: repeats alarm, no duplicate TG
    assert len(notifications) == 1
    assert len(alarms) == 2

    monitor.check_once()  # restored AC
    assert len(notifications) == 2
    assert "от сети восстановлено" in notifications[1]
    assert "93%" in notifications[1]
    assert len(alarms) == 2


def test_power_monitor_alerts_immediately_when_started_on_battery() -> None:
    statuses = iter(
        [
            PowerStatus(on_battery=True, battery_percent=None),
            PowerStatus(on_battery=False, battery_percent=None),
        ]
    )
    notifications: list[str] = []
    alarms: list[bool] = []

    monitor = PowerMonitor(
        notify_fn=notifications.append,
        alarm_fn=lambda: alarms.append(True),
        status_fn=lambda: next(statuses),
    )

    monitor.check_once()
    assert len(notifications) == 1
    assert "запущен при работе от батареи" in notifications[0]
    assert "%" not in notifications[0]
    assert len(alarms) == 1

    monitor.check_once()
    assert len(notifications) == 2
    assert "от сети восстановлено" in notifications[1]
    assert "%" not in notifications[1]
    assert len(alarms) == 1


def test_power_monitor_ignores_unavailable_status() -> None:
    notifications: list[str] = []
    alarms: list[bool] = []

    monitor = PowerMonitor(
        notify_fn=notifications.append,
        alarm_fn=lambda: alarms.append(True),
        status_fn=lambda: None,
    )

    monitor.check_once()
    assert notifications == []
    assert alarms == []


def test_power_monitor_background_thread_runs_and_stops() -> None:
    calls = 0

    def status_fn() -> PowerStatus:
        nonlocal calls
        calls += 1
        return PowerStatus(on_battery=False, battery_percent=100)

    monitor = PowerMonitor(
        notify_fn=lambda _: None,
        alarm_fn=lambda: None,
        status_fn=status_fn,
        interval=0.02,
    )

    monitor.start()
    time.sleep(0.08)
    monitor.stop()

    assert calls >= 2


def test_broadcast_monitor_run_starts_and_stops_power_monitor_on_error() -> None:
    power_mock = MagicMock()
    monitor = BroadcastMonitor(
        config=make_config(),
        power_monitor_factory=lambda _: power_mock,
    )

    with patch.object(monitor, "run_auto", side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError, match="boom"):
            monitor.run(manual_mode=False)

    power_mock.start.assert_called_once_with()
    power_mock.stop.assert_called_once_with()
