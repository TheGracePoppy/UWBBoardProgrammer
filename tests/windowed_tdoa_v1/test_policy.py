from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import pytest

from uwb_board_programmer.event_time import ReplayTime, EventTimeBridge, iso
from uwb_board_programmer.models import Profile, Observation, TICK_S
from uwb_board_programmer.window_engine import WindowedPipeline
from uwb_board_programmer.window_solver import WindowSolveError
from uwb_board_programmer.recording import replay


ORIGIN=datetime(2026,11,7,tzinfo=timezone.utc)


def setup(duration=2):
    p=Profile.for_mode('tdoa_4');p.survey_verified=True;p.positioning_engine='windowed_tdoa_v1'
    for a,xyz in zip(p.anchors,[[0,0,0],[10,0,0],[0,8,0],[0,0,5]]):a.position=xyz
    p.bounds=[[0,0,0],[10,8,5]];p.window_settings={'window_duration_s':duration,'max_records':64}
    clock=ReplayTime(iso(ORIGIN));events=[]
    pipe=WindowedPipeline(p,clock=clock,session_id='policy',record=lambda k,v:events.append((k,v)),allow_history=True)
    return pipe,clock,events


def observation(pipe,seq,seconds):
    return Observation('A1',pipe.profile.tag_mac,'BLINK',seq,round(seconds/TICK_S),None,64,
                       None,None,0,0,False,'master',received_utc=iso(ORIGIN+timedelta(seconds=seconds)))


def test_half_open_window_deadline_and_late_arrival_are_not_conflated():
    pipe,clock,events=setup()
    pipe.bridge=EventTimeBridge(0,0,iso(ORIGIN))
    def add(seq,event_seconds,arrival):
        o=observation(pipe,seq,event_seconds)
        pipe.groups[seq]=dict(invalid=False,event_ticks=o.rx,items={'A1':dict(observation=o,local=o.rx,arrival=arrival)})
    add(1,.5,.6);add(2,1.5,2.49);add(3,1.75,2.5);add(4,2.,2.1)
    captured=[]
    def solve(groups,state_ticks):
        captured.append([g['observations']['A1'].frame_number for g in groups])
        raise WindowSolveError('insufficient_constraints','test insufficient')
    pipe.solver.solve=solve
    clock.advance_to(iso(ORIGIN+timedelta(seconds=2.499)))
    pipe.expire();assert not captured
    clock.advance_to(iso(ORIGIN+timedelta(seconds=2.5)))
    pipe.expire();assert captured==[[1,2]]
    clock.advance_to(iso(ORIGIN+timedelta(seconds=3.5)))
    pipe.expire();assert captured[1]==[2,3,4]


def test_uint32_blink_wrap_does_not_reset_track():
    pipe,clock,events=setup()
    epoch=pipe.track_epoch_id
    pipe.accept(observation(pipe,0xffffffff,1))
    pipe.accept(observation(pipe,0,2))
    assert pipe.track_epoch_id==epoch
    assert set(pipe.groups)=={0xffffffff,0x100000000}


def test_memory_limit_is_enforced_and_conflicting_blink_cannot_be_solved():
    pipe,clock,events=setup()
    pipe.accept(observation(pipe,1,1))
    pipe.accept(observation(pipe,1,1.01))
    assert pipe.groups[1]['invalid']
    for i in range(2,140):pipe.accept(observation(pipe,i,i*.1))
    assert sum(len(g['items']) for g in pipe.groups.values())<=64
    assert any(k=='track_epoch' and v['reason']=='buffer_overflow' for k,v in events)


def test_replay_advances_deadlines_during_silence_and_does_not_connect(tmp_path):
    pipe,clock,events=setup()
    path=tmp_path/'recording.jsonl'
    rows=[dict(kind='header',recorded_utc=iso(ORIGIN),data={'profile':pipe.profile.to_dict()}),
          dict(kind='observation',recorded_utc=iso(ORIGIN+timedelta(seconds=1)),data=observation(pipe,1,1).__dict__),
          dict(kind='closed',recorded_utc=iso(ORIGIN+timedelta(seconds=8)),data={})]
    path.write_text(''.join(json.dumps(row)+'\n' for row in rows),encoding='utf-8')
    records=[]
    state=replay(path,record=lambda k,v:records.append((k,v)))
    assert state['windows_closed']>=4
    assert not state['fixes']
    assert all(v['solution_status'] in ('insufficient','rejected') for k,v in records if k=='window_closed')
    assert all(v['reason_code'] in ('insufficient_constraints','processing_timeout') for k,v in records if k=='window_closed')


def test_replay_respects_recorded_processing_start_and_pause(tmp_path):
    pipe,clock,events=setup()
    path=tmp_path/'paused.jsonl'
    rows=[dict(kind='header',recorded_utc=iso(ORIGIN),data={'profile':pipe.profile.to_dict()}),
          dict(kind='observation',recorded_utc=iso(ORIGIN+timedelta(seconds=1)),data=observation(pipe,1,1).__dict__),
          dict(kind='processing',recorded_utc=iso(ORIGIN+timedelta(seconds=6)),data={'enabled':True}),
          dict(kind='observation',recorded_utc=iso(ORIGIN+timedelta(seconds=7)),data=observation(pipe,2,7).__dict__),
          dict(kind='processing',recorded_utc=iso(ORIGIN+timedelta(seconds=10)),data={'enabled':False})]
    path.write_text(''.join(json.dumps(row)+'\n' for row in rows),encoding='utf-8')
    records=[]
    state=replay(path,record=lambda k,v:records.append((k,v)))
    assert state['windows_closed']==1
    assert not state['fixes']
