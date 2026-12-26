"""Versioned window settings. RF event time and host arrival time are distinct."""
from dataclasses import asdict, dataclass
import math


@dataclass(frozen=True)
class WindowConfig:
    window_duration_s: float = 3.0
    window_step_s: float = 1.0
    lookahead_s: float = 1.0
    window_close_grace_s: float = 0.5
    buffer_retention_s: float = 10.0
    max_records: int = 4096
    max_speed_m_s: float = 3.0
    motion_acceleration_sigma_m_s2: float = 0.5
    max_publish_position_age_s: float = 3.0
    max_publish_queue_age_s: float = 0.5
    display_interpolation_delay_s: float = 1.0
    solver_time_budget_s: float = 0.2

    @property
    def window_overlap_s(self):
        return self.window_duration_s - self.window_step_s

    @property
    def lookback_s(self):
        return self.window_duration_s - self.lookahead_s

    def validate(self):
        for key, value in asdict(self).items():
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError('Invalid window parameter: ' + key)
        if not 0.5 <= self.window_duration_s <= 10:
            raise ValueError('Window duration must be 0.5..10 s')
        if not 0.1 <= self.window_step_s <= self.window_duration_s:
            raise ValueError('Window step must be 0.1 s..window duration')
        if not 0 <= self.lookahead_s <= self.window_duration_s:
            raise ValueError('Lookahead must be inside the window')
        if not 0 <= self.window_close_grace_s <= 3:
            raise ValueError('Window close grace must be 0..3 s')
        if not self.window_duration_s + self.window_close_grace_s + 2 <= self.buffer_retention_s <= 60:
            raise ValueError('Buffer must retain window + grace + 2 s, at most 60 s')
        if type(self.max_records) is not int or not 64 <= self.max_records <= 65536:
            raise ValueError('Window record limit must be 64..65536')
        if not 0 < self.max_speed_m_s <= 20 or not 0 <= self.motion_acceleration_sigma_m_s2 <= 10:
            raise ValueError('Invalid motion limits')
        if self.max_publish_position_age_s <= self.lookahead_s + self.window_close_grace_s:
            raise ValueError('Publish age must exceed lookahead + close grace')
        if not 0 < self.max_publish_queue_age_s <= 2:
            raise ValueError('Publish queue age must be 0..2 s')
        if not 0 <= self.display_interpolation_delay_s <= 3:
            raise ValueError('Display interpolation delay must be 0..3 s')
        if not 0.02 <= self.solver_time_budget_s <= .4:
            raise ValueError('Solver time budget must be 0.02..0.4 s')
        return self

    @classmethod
    def from_dict(cls, values):
        return cls(**values).validate()

    def to_dict(self):
        return asdict(self)
