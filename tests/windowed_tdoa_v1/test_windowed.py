from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import queue
import math
import numpy as np
import pytest

from uwb_board_programmer.models import Profile, Observation, TICK_S, C_M_S
from uwb_board_programmer.event_time import ReplayTime, iso
from uwb_board_programmer.window_config import WindowConfig
from uwb_board_programmer.window_engine import WindowedPipeline
from uwb_board_programmer.window_solver import TrajectorySolver, WindowSolveError
from uwb_board_programmer.window_clock import HistoricalClockFit
from uwb_board_programmer.display_timeline import DisplayTimeline
from uwb_board_programmer.cloud import CloudClient, position_payload


BASE = (1 << 61) + 721
ORIGIN = datetime(2026, 11, 7, tzinfo=timezone.utc)


def profile(duration=4):
    p = Profile.for_mode('tdoa_4')
    p.positioning_engine = 'windowed_tdoa_v1'
    p.survey_verified = True
    p.bounds = [[0, 0, 0], [10, 8, 5]]
    p.tdoa_sigma_m = .03
    for a, xyz in zip(p.anchors, [[0, 0, 0], [10, 0, 1], [0, 8, 0], [1, 1, 5]]):
        a.position = xyz
    p.window_settings = dict(window_duration_s=float(duration), motion_acceleration_sigma_m_s2=0.)
    return p


def ticks(seconds):
    return BASE + round(seconds / TICK_S)


def group(p, seconds, frame, omitted=None, point=None):
    point = np.array(point if point is not None else [3 + .15 * seconds, 3 + .06 * seconds, 2.])
    observations, times = {}, {}
    for i, a in enumerate(p.anchors):
        if i == omitted:
            continue
        rx = ticks(seconds) + round(np.linalg.norm(point - a.position) / (C_M_S * TICK_S))
        observations[a.id] = Observation(a.id, p.tag_mac, 'BLINK', frame, rx, None, 64,
                                         None, None, 0, 0, False, str(i), received_utc=iso(ORIGIN))
        times[a.id] = rx
    return dict(observations=observations, times=times, event_ticks=ticks(seconds),
                clock_sigmas_m={a: 0 for a in times})


def simulate(p, seconds=12, blink_period=1., omitted=True, duplicate=False):
    clock = ReplayTime(iso(ORIGIN))
    fixes, records = [], []
    pipe = WindowedPipeline(p, record=lambda k, v: records.append((k, v)), fix=fixes.append,
                            clock=clock, session_id='test-session', allow_history=True)
    pipe.solver.budget_timer=lambda:0.
    events = []
    for s in np.arange(0, seconds, .5):
        tx = ticks(float(s))
        for i, a in enumerate(p.anchors[1:], 1):
            flight = round(np.linalg.norm(np.array(a.position) - p.anchors[0].position) / (C_M_S * TICK_S))
            arrival = float(s) + .02 * i
            o = Observation(a.id, p.anchors[0].mac, 'SYNC', 0, tx + flight + i * 10000000,
                            tx, 64, None, None, 0, 0, False, str(i), tx_bits=64)
            events.append((arrival, o))
    for frame, s in enumerate(np.arange(.25, seconds, blink_period)):
        g = group(p, float(s), frame, frame % 4 if omitted else None)
        for i, a in enumerate(p.anchors):
            if a.id not in g['observations']:
                continue
            o = g['observations'][a.id]
            o.rx += i * 10000000
            events.append((float(s) + .02 * (i + 1), o))
            if duplicate:
                events.append((float(s) + .02 * (i + 1) + .001, o))
    for arrival, o in sorted(events, key=lambda v: v[0]):
        stamp = iso(ORIGIN + timedelta(seconds=arrival))
        clock.advance_to(stamp)
        o.received_utc = stamp
        pipe.accept(o)
        pipe.expire()
    clock.advance_to(iso(ORIGIN + timedelta(seconds=seconds + 1)))
    pipe.expire()
    return pipe, fixes, records


def test_partial_blinks_jointly_estimate_position_and_velocity_without_master_each_time():
    p = profile()
    groups = [group(p, s, i, i % 4) for i, s in enumerate([.25, 1.25, 2.25, 3.25])]
    assert all(len(g['times']) == 3 for g in groups)
    result = TrajectorySolver(p, WindowConfig.from_dict(p.window_settings),budget_timer=lambda:0.).solve(groups, ticks(2.))
    assert result['solution_status'] == 'fused'
    assert result['num_independent_tdoa_used'] == 8
    assert np.linalg.norm(np.array([result[k] for k in ('x_m', 'y_m', 'z_m')]) - [3.3, 3.12, 2.]) < .03
    assert np.linalg.norm(np.array(result['velocity_m_s']) - [.15, .06, 0]) < .03


def test_two_partial_blinks_are_not_artificially_made_observable():
    p = profile(2)
    with pytest.raises(WindowSolveError, match='6 independent') as error:
        TrajectorySolver(p, WindowConfig()).solve([group(p, .25, 1, 0), group(p, 1.25, 2, 1)], ticks(1))
    assert error.value.code == 'insufficient_constraints'


def test_compute_budget_is_enforced_without_publishing_partial_optimizer_result():
    p=profile()
    calls=iter([0.,1.])
    solver=TrajectorySolver(p,WindowConfig(),budget_timer=lambda:next(calls))
    with pytest.raises(WindowSolveError) as error:
        solver.solve([group(p,s,i,i%4) for i,s in enumerate([.25,1.25,2.25,3.25])],ticks(2))
    assert error.value.code=='compute_budget'


def test_pipeline_overlaps_deduplicates_and_preserves_represented_time():
    p = profile()
    pipe, fixes, records = simulate(p, duplicate=True)
    assert len(fixes) >= 3
    assert len({f['solution_id'] for f in fixes}) == len(fixes)
    assert pipe.duplicate_observations > 0
    for f in fixes:
        state = (datetime.fromisoformat(f['state_time_utc'].replace('Z', '+00:00')) - ORIGIN).total_seconds()
        assert np.linalg.norm(np.array([f[k] for k in ('x_m', 'y_m', 'z_m')]) - [3+.15*state, 3+.06*state, 2]) < .06
        assert f['state_time_utc'] == f['time']
        assert f['computed_at_utc'] > f['time']
        assert f['algorithmic_delay_s'] == 1.5
        assert f['num_unique_anchors_used'] == 4
        assert f['num_independent_tdoa_used'] == 8
    before = len(fixes)
    pipe.expire()
    assert len(fixes) == before


def test_historical_clock_remains_usable_when_current_clock_goes_stale():
    time = ReplayTime(iso(ORIGIN))
    c = HistoricalClockFit(time.monotonic, 10)
    for i in range(6):
        time.advance_to(iso(ORIGIN + timedelta(seconds=.5*i)))
        c.add(ticks(.5*i) + 1000, ticks(.5*i), 0)
    proof = time.monotonic()
    time.advance_to(iso(ORIGIN + timedelta(seconds=5.1)))
    assert not c.ready()
    corrected, sigma = c.correct_at(ticks(2.25)+1000, 0, proof+.01)
    assert abs(corrected-ticks(2.25)) <= 1 and sigma < .01
    with pytest.raises(ValueError):
        c.correct_at(ticks(2.25)+1000, 0, proof-.01)
    with pytest.raises(ValueError):
        c.correct_at(ticks(3.)+1000, 0, 20)


def test_reset_drops_old_groups_and_cannot_cross_epochs():
    pipe, fixes, records = simulate(profile(), seconds=8)
    epoch = pipe.track_epoch_id
    pipe.reset('A3')
    assert pipe.track_epoch_id != epoch
    assert not pipe.groups and pipe.bridge is None and pipe.snapshot()['preview'] is None


@pytest.mark.parametrize('settings', [dict(window_step_s=4.), dict(lookahead_s=4.),
                         dict(buffer_retention_s=1.), dict(window_duration_s=float('nan')),
                         dict(max_records=True), dict(window_overlap_s=1.)])
def test_invalid_window_parameters_rejected(settings):
    with pytest.raises((ValueError, TypeError)):
        WindowConfig.from_dict(settings)


def test_single_receiver_per_blink_still_has_no_tdoa():
    p = profile()
    groups = []
    for i in range(5):
        g = group(p, i, i)
        aid = list(g['times'])[i % 4]
        g['times'] = {aid:g['times'][aid]}
        groups.append(g)
    with pytest.raises(WindowSolveError) as error:
        TrajectorySolver(p, WindowConfig()).solve(groups, ticks(2.))
    assert error.value.code == 'insufficient_constraints'


def test_display_interpolation_is_local_and_never_refreshes_measurement_age():
    timeline = DisplayTimeline()
    def fix(t, x, epoch='one'):
        return dict(track_epoch_id=epoch, state_time_mono_ns=round(t*1e9), state_time_utc=iso(ORIGIN+timedelta(seconds=t)),
                    time=iso(ORIGIN+timedelta(seconds=t)), algorithmic_delay_s=1.5,
                    born=t+1.5, x_m=x, y_m=0., z_m=1.)
    timeline.add(fix(1, 0));timeline.add(fix(2, 2))
    point = timeline.sample(4, 1, 1)
    assert point['x_m'] == 1 and point['display_mode'] == 'interpolated'
    assert point['born'] == 2.5
    assert timeline.sample(8, 1, 1) is None
    timeline.add(fix(3, 3, 'two'))
    assert len(timeline.points) == 1


def test_cloud_keeps_original_wire_schema_and_rejects_old_state_time():
    client = CloudClient.__new__(CloudClient)
    client.connected = client.ready = True
    client.queue = queue.Queue()
    client.gateway_id = 'gateway'
    client.dropped = 0
    now = datetime.now(timezone.utc)
    f = dict(site_id='s', floor_id='f', tag_id='t', x_m=1., y_m=2., z_m=1., accuracy_m=.5,
             num_anchors_used=4, residual=.1, time=iso(now-timedelta(seconds=1.5)),
             state_time_utc=iso(now-timedelta(seconds=1.5)), max_publish_position_age_s=3.,
             max_publish_queue_age_s=.5, solution_status='fused', solution_id='x', accepted=True,
             quality='estimated', warning='windowed')
    client.publish_fix(f)
    queued = client.queue.get_nowait()
    assert 'solution_id' not in queued[2] and 'state_time_utc' not in queued[2]
    assert queued[2]['time'] == f['time'] and queued[3] == .5
    f['state_time_utc'] = iso(now-timedelta(seconds=5))
    client.publish_fix(f)
    assert client.queue.empty() and client.dropped == 1
