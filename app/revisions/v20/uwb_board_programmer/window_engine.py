"""Bounded, deadline-driven partial-BLINK pipeline; no radio/cloud operations."""
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import math
from time import perf_counter
import uuid
import numpy as np

from .engine import Pipeline
from .event_time import HostTime, EventTimeBridge, iso
from .models import C_M_S, TICK_S
from .clock_recovery import AwaitingSync
from .window_config import WindowConfig
from .window_clock import HistoricalClockFit
from .window_solver import TrajectorySolver, WindowSolveError


class WindowedPipeline(Pipeline):
    windowed = True

    def __init__(self, profile, record=lambda *a: None, fix=lambda *a: None,
                 raw=lambda *a: None, compute=True, allow_history=False, *, clock=None, session_id=None):
        if profile.mode not in ('tdoa_4', 'fleet_3d') or profile.transport != 'ble':
            raise ValueError('Windowed TDoA requires a surveyed BLE cluster')
        super().__init__(profile, record, fix, raw, compute, allow_history)
        self.config = WindowConfig.from_dict(profile.window_settings)
        self.clock = clock or HostTime()
        self.session_id = session_id or uuid.uuid4().hex
        self.config_version = hashlib.sha256(json.dumps(
            {'window': self.config.to_dict(), 'anchors': [asdict(a) for a in profile.anchors]},
            sort_keys=True).encode()).hexdigest()[:16]
        self.clock_factory = lambda: HistoricalClockFit(self.clock.monotonic, self.config.buffer_retention_s)
        self.clocks = {aid: self.clock_factory() for aid in self.clocks}
        self.solver = TrajectorySolver(profile, self.config)
        self.comparison_solver = None
        self.algorithm_windows = {}
        self.continuous_display = False
        self.groups = {}
        self.bridge = None
        self.next_window = 0
        self.track_epoch = 0
        self.latest_sequence = None
        self.windows_closed = 0
        self.late_observations = 0
        self.duplicate_observations = 0
        self.last_window = None
        self.last_received_mono = None
        self.record('window_config', dict(engine='windowed_tdoa_v1', config_version=self.config_version,
                                         **self.config.to_dict()))

    def reset(self, anchor_id):
        super().reset(anchor_id)
        self._restart_track('anchor_reset:' + anchor_id)

    def _restart_track(self, reason):
        self.track_epoch += 1
        self.groups.clear()
        self.bridge = None
        self.next_window = 0
        self.latest_sequence = None
        self.preview = None
        self.solver.previous = None
        if self.comparison_solver is not None:
            self.comparison_solver.previous = None
        self.algorithm_windows.clear()
        self.record('track_epoch', dict(track_epoch_id=self.track_epoch_id, reason=reason))

    @property
    def track_epoch_id(self):
        return self.session_id + ':' + str(self.track_epoch)

    def _note_time(self, ticks, received_mono, received_utc):
        if self.bridge is None:
            self.bridge = EventTimeBridge(ticks, received_mono, received_utc)

    def accept(self, o, received_mono=None):
        now = self.clock.monotonic()
        arrival = now if received_mono is None else received_mono
        self.record('observation', asdict(o))
        if o.anchor_id not in self.anchors:
            self.reject('Unknown anchor')
            return
        if not self.allow_history:
            age = (self.clock.utc() - datetime.fromisoformat(o.received_utc.replace('Z', '+00:00'))).total_seconds()
            if age > 2 or age < -2:
                self.reject('RF input outside host freshness budget')
                return
        if o.anchor_id in self.boots and self.boots[o.anchor_id] != o.boot:
            self.reset(o.anchor_id)
        previous = self.last_rx.get(o.anchor_id)
        if previous is not None and arrival - previous > 7 and o.bits == 40:
            self.reset(o.anchor_id)
        self.boots[o.anchor_id] = o.boot
        self.last_rx[o.anchor_id] = arrival
        if o.status:
            self.reject('Radio status ' + str(o.status))
            return
        if o.frame_type == 'SYNC':
            if o.anchor_id == self.master.id or o.peer_mac != self.master.mac.upper() or o.tx is None:
                return
            if o.tx_bits != 64:
                self.reject('Master SYNC must carry 64-bit TX timestamp')
                return
            local = self.counters[o.anchor_id].unwrap(o.rx, o.bits)
            master_tx = self.master_time(o.tx, o.tx_bits)
            distance = float(np.linalg.norm(np.array(self.anchors[o.anchor_id].position) - self.master.position))
            try:
                self.clocks[o.anchor_id].add(local, master_tx, distance, validated_at=arrival)
            except ValueError as error:
                self.reset(o.anchor_id)
                self.reject(str(error))
                return
            if self.compute:
                self._note_time(master_tx, arrival, o.received_utc)
            self.on_raw(o.raw_payload(self.profile))
            return
        if o.peer_mac != self.profile.tag_mac.upper():
            return
        self.last_blink[o.anchor_id] = arrival
        self.latest_angles[o.anchor_id] = o
        self.on_raw(o.raw_payload(self.profile))
        if not self.compute:
            self.reason = 'Recording RF observations; positioning paused'
            return
        if not self.profile.survey_verified:
            self.reason = 'Measured anchor coordinates must be confirmed'
            return
        if not 0 <= o.frame_number <= 0xffffffff:
            self.reject('BLINK sequence outside firmware uint32 domain')
            return
        seq = o.frame_number
        if self.latest_sequence is not None:
            modulus = 1 << 32
            seq += ((self.latest_sequence - seq + modulus // 2) // modulus) * modulus
            if seq < self.latest_sequence - 64:
                if o.anchor_id != self.master.id:
                    self.reject('Ambiguous old BLINK sequence')
                    return
                self._restart_track('tag_sequence_restart')
                seq = o.frame_number
        self.latest_sequence = seq if self.latest_sequence is None else max(seq, self.latest_sequence)
        if sum(len(g['items']) for g in self.groups.values()) >= self.config.max_records:
            self.reject('Window buffer record limit reached')
            self._restart_track('buffer_overflow')
        local = self.master_time(o.rx, o.bits) if o.anchor_id == self.master.id else self.counters[o.anchor_id].unwrap(o.rx, o.bits)
        group = self.groups.setdefault(seq, dict(items={}, event_ticks=None, invalid=False))
        if o.anchor_id in group['items']:
            prior = group['items'][o.anchor_id]['observation']
            if prior.rx == o.rx and prior.boot == o.boot:
                self.duplicate_observations += 1
            else:
                group['invalid'] = True
                self.reject('Conflicting observations for one BLINK and anchor')
            return
        group['items'][o.anchor_id] = dict(observation=o, local=local, arrival=arrival)
        if o.anchor_id == self.master.id:
            self._note_time(local, arrival, o.received_utc)
        mapped=self._mapped(group,float('inf'))
        if self.bridge is not None and mapped is not None:
            seconds=self.bridge.seconds(mapped['event_ticks'])
            first=max(0,math.floor((seconds-self.config.window_duration_s)/self.config.window_step_s)+1)
            last=min(self.next_window-1,math.floor(seconds/self.config.window_step_s))
            if last>=first:
                self.late_observations+=1
                self.record('late_after_close',dict(anchor_id=o.anchor_id,frame_number=str(seq),
                                                    window_ids=list(range(first,last+1))))
        self.last_received_mono = arrival
        self.reason = 'Collecting BLINKs in overlapping time windows'

    def _mapped(self, group, deadline):
        times, observations, sigmas = {}, {}, {}
        if group['invalid']:
            return None
        for aid, item in group['items'].items():
            if item['arrival'] >= deadline:
                continue
            anchor = self.anchors[aid]
            try:
                if aid == self.master.id:
                    corrected = item['local'] - round(anchor.rx_bias_m / (C_M_S * TICK_S))
                    sigma = 0.
                else:
                    corrected, sigma = self.clocks[aid].correct_at(item['local'], anchor.rx_bias_m, deadline)
            except AwaitingSync:
                continue
            times[aid], observations[aid], sigmas[aid] = corrected, item['observation'], sigma
        if not times:
            return None
        ref = self.master.id if self.master.id in times else min(times)
        if max(times.values()) - min(times.values()) > self.gate:
            return None
        if group['event_ticks'] is None:
            group['event_ticks'] = times[ref]
        return dict(event_ticks=group['event_ticks'], times=times, observations=observations,
                    clock_sigmas_m=sigmas)

    def expire(self):
        if not self.compute or self.bridge is None:
            return
        now = self.clock.monotonic()
        cfg = self.config
        elapsed = now - self.bridge.origin_mono
        due = math.floor((elapsed - cfg.window_duration_s - cfg.window_close_grace_s) / cfg.window_step_s)
        if due - self.next_window > 64:
            self.record('window_schedule_gap', dict(skipped=due - self.next_window))
            self.next_window = due
        while self.next_window <= due:
            index = self.next_window
            self.next_window += 1
            start = index * cfg.window_step_s
            end = start + cfg.window_duration_s
            deadline = self.bridge.host_mono(end + cfg.window_close_grace_s)
            selected = []
            for group in self.groups.values():
                mapped = self._mapped(group, deadline)
                if mapped and self.bridge.ticks(start) <= mapped['event_ticks'] < self.bridge.ticks(end):
                    selected.append(mapped)
            self._close(index, start, end, deadline, selected)
        cutoff = now - cfg.buffer_retention_s
        self.groups = {seq: g for seq, g in self.groups.items()
                       if max(item['arrival'] for item in g['items'].values()) >= cutoff}

    def _close(self, index, start, end, deadline, groups):
        cfg, bridge = self.config, self.bridge
        state_seconds = start + cfg.lookback_s
        support = [g['event_ticks'] for g in groups if len(g['times']) >= 2]
        if self.profile.mode == 'fleet_3d' and support:
            # At either boundary use the closest measured BLINK. The nominal
            # endpoint can itself lack a measurement, particularly for F=0.
            if cfg.lookahead_s == 0:
                state_seconds = bridge.seconds(max(support))
            elif cfg.lookback_s == 0:
                state_seconds = bridge.seconds(min(support))
        state_ticks = bridge.ticks(state_seconds)
        began = self.clock.monotonic()
        metadata = dict(window_id=index, track_epoch_id=self.track_epoch_id, config_version=self.config_version,
                        state_time_ticks=str(state_ticks), state_time_utc=bridge.utc(state_seconds),
                        state_time_mono_ns=round(bridge.host_mono(state_seconds)*1e9),
                        window_start_utc=bridge.utc(start), window_end_utc=bridge.utc(end),
                        window_duration_s=cfg.window_duration_s, window_step_s=cfg.window_step_s,
                        lookahead_s=cfg.lookahead_s, window_close_grace_s=cfg.window_close_grace_s,
                        algorithmic_delay_s=cfg.lookahead_s + cfg.window_close_grace_s,
                        processing_queue_delay_ms=max(0., (began - deadline) * 1000),
                        time_alignment_uncertainty_ms=None, time_alignment='estimated_from_host_arrival')
        if self.profile.mode == 'fleet_3d':
            metadata.update(
                state_to_close_s=max(0., deadline-bridge.host_mono(state_seconds)),
                received_blinks=len(groups),
                blink_offsets_s=sorted(bridge.seconds(g['event_ticks']) - end for g in groups),
            )
        self.windows_closed += 1
        self._solve_window('tdoa', self.solver, metadata, groups, state_ticks, deadline)
        if self.comparison_solver is not None:
            self._solve_window('hybrid', self.comparison_solver, metadata, groups, state_ticks, deadline)

    def _solve_window(self, algorithm, solver, metadata, groups, state_ticks, deadline):
        cfg, bridge = self.config, self.bridge
        began = self.clock.monotonic()
        wall_began = perf_counter()
        metadata = {**metadata, 'algorithm': algorithm}
        self.solver_attempts += 1
        try:
            if began-deadline>cfg.max_publish_position_age_s:
                raise WindowSolveError('processing_timeout','Window became stale while waiting for computation')
            result = solver.solve(groups, state_ticks)
        except WindowSolveError as error:
            status = 'insufficient' if error.code.startswith('insufficient') else 'rejected'
            self.last_window = dict(**metadata, solution_status=status, reason_code=error.code,
                                    reason=str(error), **error.details)
            self.algorithm_windows[algorithm] = self.last_window
            self.record('window_closed', self.last_window)
            self.reject(str(error), self.last_window)
            self.last_solver_rejection = self.last_rejection
            return
        # No unbounded prediction: the target must lie inside the contributing
        # measurement time span. The motion model interpolates between BLINKs.
        support = [g['event_ticks'] for g in groups if len(g['times']) >= 2]
        if not min(support) <= state_ticks <= max(support):
            self.last_window = dict(**metadata, solution_status='insufficient', reason_code='state_outside_measurements')
            self.algorithm_windows[algorithm] = self.last_window
            self.record('window_closed', self.last_window)
            self.reject('Window state has no measurements on both sides', self.last_window)
            return
        finished = self.clock.monotonic()
        solution_id = ':'.join([self.track_epoch_id, self.config_version, str(metadata['window_id']), algorithm])
        result.update(metadata)
        if self.profile.mode == 'fleet_3d':
            result['local_compute_ms'] = (perf_counter() - wall_began)*1000
            angle_factors = {(entry['anchor_id'], entry['blink']) for entry in result.get('aoa_used', [])}
            result['observations_used'] = [
                dict(anchor_id=aid, blink=o.frame_number, raw_ticks=str(o.rx),
                     corrected_ticks=str(g['times'][aid]), azimuth=o.az,
                     elevation=o.el, fom=min(o.az_fom, o.el_fom), nlos=o.nlos,
                     angle_used=(aid, o.frame_number) in angle_factors)
                for g in groups if len(g['times']) >= 2
                for aid, o in g['observations'].items()
            ]
        result.update(solution_id=solution_id, engine_id='UWBBoardProgrammer/2.9.0-WindowedTDoA',
                      computed_at_utc=iso(self.clock.utc()), compute_latency_ms=(finished - began) * 1000,
                      time=metadata['state_time_utc'], site_id=self.profile.site_id,
                      floor_id=self.profile.floor_id, tag_id=self.profile.tag_id,
                      accepted=True, quality='estimated', prediction_horizon_s=0.,
                      warning='Windowed TDoA: constant-velocity model; event UTC is estimated',
                      latest_measurement_time_utc=bridge.utc(bridge.seconds(max(support))),
                      max_publish_position_age_s=cfg.max_publish_position_age_s,
                      max_publish_queue_age_s=cfg.max_publish_queue_age_s)
        self.preview = dict(result, born=finished)
        self.last_window = result
        self.algorithm_windows[algorithm] = result
        self.fix_count += 1
        self.reason = 'Windowed TDoA ' + result['solution_status']
        self.last_solver_rejection = None
        self.record('window_closed', result)
        self.record('fix', result)
        self.on_fix(result)

    def snapshot(self):
        data = super().snapshot()
        now = self.clock.monotonic()
        preview = self.preview if self.preview and now - self.preview['born'] < 3 else None
        groups=list(self.groups.values())
        data.update(preview=preview, clock_method='validated historical RF brackets',
                    positioning_engine='windowed_tdoa_v1', window_config=self.config.to_dict(),
                    windows_closed=self.windows_closed, last_window=self.last_window,
                    buffered_blinks=len(groups), buffered_observations=sum(len(g['items']) for g in groups),
                    duplicate_observations=self.duplicate_observations, late_observations=self.late_observations,
                    measurement_silence_s=None if self.last_received_mono is None else now - self.last_received_mono)
        return data


def make_pipeline(profile, **kwargs):
    enabled = profile.positioning_engine == 'windowed_tdoa_v1'
    if enabled:
        return WindowedPipeline(profile, **kwargs)
    kwargs.pop('clock', None)
    kwargs.pop('session_id', None)
    return Pipeline(profile, **kwargs)
