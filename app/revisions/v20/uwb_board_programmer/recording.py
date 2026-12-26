import json, threading
from pathlib import Path
from .models import unique_path,utc,Profile,Observation
from .engine import Pipeline
from .window_engine import make_pipeline
from .event_time import ReplayTime

class Recorder:
    def __init__(self,root,profile):
        self.path=unique_path(Path(root)/'data/sessions','rf-session','.jsonl');self.lock=threading.Lock()
        self.file=self.path.open('x',encoding='utf-8');self.write('header',{'profile':profile.to_dict(),'mode':'hardware','version':'2.9.0'})
    def write(self,kind,data):
        with self.lock:
            if self.file.closed:return
            self.file.write(json.dumps({'kind':kind,'recorded_utc':utc(),'data':data},ensure_ascii=False,allow_nan=False)+'\n');self.file.flush()
    def close(self):
        with self.lock:self.file.close()

def replay(path,on_fix=lambda *a:None,on_log=lambda *a:None,*,engine=None,window_settings=None,record=lambda *a:None):
    """Replay is deliberately constructed without a cloud publisher or serial port."""
    with open(path,encoding='utf-8') as source:
        has_processing=any(json.loads(line).get('kind')=='processing' for line in source)
    with open(path,encoding='utf-8') as f:
        first=json.loads(next(f))
        if first.get('kind')!='header':raise ValueError('Missing session header')
        profile=Profile.from_dict(first['data']['profile'])
        if engine is not None:profile.positioning_engine=engine
        if window_settings is not None:profile.window_settings=window_settings
        origin=first.get('recorded_utc')
        clock=ReplayTime(origin) if profile.positioning_engine=='windowed_tdoa_v1' else None
        pipe=make_pipeline(profile,fix=on_fix,allow_history=True,clock=clock,record=record,session_id=Path(path).stem,
                           compute=not has_processing if clock else True)
        for line in f:
            row=json.loads(line)
            if clock:
                clock.advance_to(row['recorded_utc'])
                # Live closes deadlines after draining observations already
                # received. Replay advances on every recorded event, including
                # silent intervals, rather than CPU execution speed.
                pipe.expire()
            if row['kind']=='reset':pipe.reset(row['data']['anchor_id'])
            elif clock and row['kind']=='processing':
                pipe.compute=bool(row['data']['enabled'])
                for anchor in profile.anchors:pipe.reset(anchor.id)
            elif row['kind']=='observation':
                try:pipe.accept(Observation(**row['data']))
                except ValueError as e:on_log(str(e))
        if clock:pipe.expire()
    return pipe.snapshot()
