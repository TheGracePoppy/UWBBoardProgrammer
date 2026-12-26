"""Local-only delayed interpolation. It never creates published measurements."""
from collections import deque
from datetime import datetime, timedelta


class DisplayTimeline:
    def __init__(self):
        self.points = deque(maxlen=64)
        self.epoch = None

    def add(self, fix):
        if fix.get('track_epoch_id') != self.epoch:
            self.points.clear()
            self.epoch = fix.get('track_epoch_id')
        if self.points and fix['state_time_mono_ns'] <= self.points[-1]['state_time_mono_ns']:
            return
        self.points.append(dict(fix))

    def sample(self, now, extra_delay_s, step_s):
        if not self.points:
            return None
        latest = self.points[-1]
        if now - latest['born'] > 3:
            return None
        if extra_delay_s <= 0:
            return dict(latest, display_mode='sampled')
        delay = latest['algorithmic_delay_s'] + extra_delay_s
        target_ns = round((now - delay) * 1e9)
        for left, right in zip(self.points, list(self.points)[1:]):
            start, end = left['state_time_mono_ns'], right['state_time_mono_ns']
            if start <= target_ns <= end and end - start <= round(1.5 * step_s * 1e9):
                fraction = (target_ns - start) / (end - start)
                result = dict(left, display_mode='interpolated', state_time_mono_ns=target_ns)
                for key in ('x_m', 'y_m', 'z_m'):
                    result[key] = left[key] + fraction * (right[key] - left[key])
                stamp = datetime.fromisoformat(left['state_time_utc'].replace('Z', '+00:00'))
                result['time'] = result['state_time_utc'] = (stamp + timedelta(seconds=(target_ns-start)/1e9)).isoformat(timespec='milliseconds').replace('+00:00','Z')
                return result
        # Before the next endpoint exists, keep the last already-due sample.
        due = [point for point in self.points if point['state_time_mono_ns'] <= target_ns]
        return dict(due[-1], display_mode='held') if due else None
