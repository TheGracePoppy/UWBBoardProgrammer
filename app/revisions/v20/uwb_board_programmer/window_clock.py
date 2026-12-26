"""Keep validated, bounded RF interpolation segments for historical BLINKs."""
from dataclasses import dataclass
from .clock_recovery import InterpolatedClockFit, AwaitingSync
from .models import TICK_S, C_M_S


@dataclass(frozen=True)
class Segment:
    left: tuple
    right: tuple
    rms_s: float
    validated_at: float


class HistoricalClockFit(InterpolatedClockFit):
    def __init__(self, timer, retention_s):
        super().__init__(timer=timer)
        self.retention_s = retention_s
        self.segments = {}

    def add(self, rx, master_tx, flight_m, rx_bias_m=0, validated_at=None):
        super().add(rx, master_tx, flight_m, rx_bias_m)
        now = self.timer()
        self.segments = {k: v for k, v in self.segments.items()
                         if now - v.validated_at <= self.retention_s}
        if not self.ready():
            return
        samples = list(self.samples)
        for left, right in zip(samples, samples[1:]):
            slope = (right[1] - left[1]) / (right[0] - left[0])
            if (right[1] - left[1]) * TICK_S <= self.max_segment_s and abs(slope - 1) < 200e-6:
                key = (left[0], right[0])
                # Keep the original validation time: later data cannot alter a
                # finalized window or make a model available before it existed.
                self.segments.setdefault(key, Segment(left, right, self.rms_s, now if validated_at is None else validated_at))

    def correct_at(self, rx, bias_m, deadline):
        for key in sorted(self.segments, reverse=True):
            segment = self.segments[key]
            left, right = segment.left, segment.right
            if left[0] <= rx <= right[0] and segment.validated_at <= deadline:
                fraction = (rx - left[0]) / (right[0] - left[0])
                flight = left[2] + fraction * (right[2] - left[2])
                ticks = left[1] + round((rx - left[0]) * (right[1] - left[1]) /
                                        (right[0] - left[0]) + flight - bias_m / (C_M_S * TICK_S))
                return ticks, segment.rms_s * C_M_S
        raise AwaitingSync('No validated RF bracket available before window deadline')
