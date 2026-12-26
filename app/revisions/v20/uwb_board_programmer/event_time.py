"""Injectable replay time and an explicitly estimated RF/host time bridge."""
from datetime import datetime, timedelta, timezone
import time

from .models import TICK_S


class HostTime:
    def monotonic(self):
        return time.monotonic()

    def utc(self):
        return datetime.now(timezone.utc)


class ReplayTime:
    def __init__(self, utc):
        self.origin = datetime.fromisoformat(utc.replace('Z', '+00:00'))
        self.elapsed = 0.0

    def advance_to(self, utc):
        stamp = datetime.fromisoformat(utc.replace('Z', '+00:00'))
        self.elapsed = max(self.elapsed, (stamp - self.origin).total_seconds())

    def monotonic(self):
        return self.elapsed

    def utc(self):
        return self.origin + timedelta(seconds=self.elapsed)


def iso(stamp):
    return stamp.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


class EventTimeBridge:
    """No claim of absolute RF-to-UTC accuracy without a hardware time reference.

    The first valid mapped RF observation anchors an epoch. Arrival includes
    unknown BLE latency; cross-host position ages are explicitly estimates.
    Deadlines never move when a later observation arrives or UTC changes.
    """
    def __init__(self, rf_ticks, received_mono, received_utc):
        self.origin_ticks = rf_ticks
        self.origin_mono = received_mono
        self.origin_utc = datetime.fromisoformat(received_utc.replace('Z', '+00:00'))

    def seconds(self, rf_ticks):
        return (rf_ticks - self.origin_ticks) * TICK_S

    def ticks(self, seconds):
        return self.origin_ticks + round(seconds / TICK_S)

    def host_mono(self, seconds):
        return self.origin_mono + seconds

    def utc(self, seconds):
        return iso(self.origin_utc + timedelta(seconds=seconds))
