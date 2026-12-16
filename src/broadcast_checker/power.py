import ctypes
from dataclasses import dataclass
import logging
import sys
import threading
from typing import Callable, Optional

from broadcast_checker.const import POWER_CHECK_INTERVAL

logger = logging.getLogger("broadcast_checker")


class _SystemPowerStatus(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", ctypes.c_ulong),
        ("BatteryFullLifeTime", ctypes.c_ulong),
    ]


@dataclass(frozen=True)
class PowerStatus:
    """Snapshot of Windows AC/battery power state."""

    on_battery: bool
    battery_percent: Optional[int]


def get_power_status() -> Optional[PowerStatus]:
    """Return current AC/battery status on Windows, or None if unavailable."""
    if sys.platform != "win32":
        return None

    status = _SystemPowerStatus()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return None

    if status.ACLineStatus == 0:
        on_battery = True
    elif status.ACLineStatus == 1:
        on_battery = False
    else:
        return None

    battery_percent = status.BatteryLifePercent if status.BatteryLifePercent <= 100 else None
    return PowerStatus(on_battery=on_battery, battery_percent=battery_percent)


def _format_percent(battery_percent: Optional[int]) -> str:
    if battery_percent is None:
        return ""
    return f" (заряд: {battery_percent}%)"


class PowerMonitor:
    """Background monitor for AC <-> battery power transitions."""

    def __init__(
        self,
        notify_fn: Callable[[str], None],
        alarm_fn: Callable[[], None],
        status_fn: Callable[[], Optional[PowerStatus]] = get_power_status,
        interval: float = POWER_CHECK_INTERVAL,
    ) -> None:
        self._notify_fn = notify_fn
        self._alarm_fn = alarm_fn
        self._status_fn = status_fn
        self._interval = interval
        self._on_battery: Optional[bool] = None
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def check_once(self) -> None:
        """Check current power state once, alert and notify on transitions or battery."""
        status = self._status_fn()
        if status is None:
            return

        percent_suffix = _format_percent(status.battery_percent)

        if self._on_battery is None:
            self._on_battery = status.on_battery
            if status.on_battery:
                msg = f"🔋 Внимание! Скрипт запущен при работе от батареи{percent_suffix}."
                logger.warning(msg)
                self._notify_fn(msg)
                self._alarm_fn()
            return

        if status.on_battery and not self._on_battery:
            self._on_battery = True
            msg = f"🔋 Питание переключилось на батарею{percent_suffix}!"
            logger.warning(msg)
            self._notify_fn(msg)
            self._alarm_fn()
        elif status.on_battery and self._on_battery:
            self._alarm_fn()
        elif not status.on_battery and self._on_battery:
            self._on_battery = False
            msg = f"🔌 Питание от сети восстановлено{percent_suffix}."
            logger.info(msg)
            self._notify_fn(msg)

    def _run_loop(self) -> None:
        try:
            self.check_once()
        except Exception as exc:
            logger.error("Ошибка проверки питания: %s", exc)

        while not self._stop_event.wait(self._interval):
            try:
                self.check_once()
            except Exception as exc:
                logger.error("Ошибка проверки питания: %s", exc)

    def start(self) -> None:
        """Start background power monitoring."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="power-monitor",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop background power monitoring and wait briefly for thread exit."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
