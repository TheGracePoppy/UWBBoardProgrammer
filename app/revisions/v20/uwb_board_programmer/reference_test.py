"""Stationary RF acceptance checks, only on a bounded local recording.

Use a separate common-clock fit in each domain. Cross-domain equations share
a single physical stationary point, never RF counters, phase or emission time.
"""
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
import math
import json

import numpy as np
from .fleet import Fleet, physical_anchors
from .window_clock import HistoricalClockFit, AwaitingSync
from .window_solver import TrajectorySolver, WindowSolveError
from .window_config import WindowConfig
from .models import TICK_S,C_M_S,Anchor,Observation


def offline_groups(settings, rows, begin, end, tag):
    """Keep exactly one timestamp per Anchor/BLINK and one domain per shared RX."""
    receivers = {a['id']:a for _,a in physical_anchors(settings)}
    tag_mac = next(t['mac']for t in settings['tags'] if t['id']==tag)
    blinks = defaultdict(dict)
    reception = {}
    periods = defaultdict(list)
    metrics = Counter()
    last = None
    for t,kind,record,utc in rows:
        if t < begin-24 or t >= end+2:
            continue
        if kind == 'board_replaced':
            raise ValueError('เลือกช่วงก่อนหรือหลังเปลี่ยนบอร์ด')
        if kind=='reset':
            if t>=begin:
                raise ValueError('เลือกช่วงวัดหลังเชื่อมต่อบอร์ดครบแล้ว')
            periods[record['anchor_id']].clear()
        if kind!='observation' or record['status']:
            continue
        sample = Observation(**record)
        anchor = sample.anchor_id
        if sample.frame_type=='SYNC' and sample.tx_bits==64 and sample.tx is not None:
            periods[anchor].append((t,sample))
        elif sample.frame_type=='BLINK' and sample.peer_mac.upper()==tag_mac.upper() and begin<=t<end:
            if anchor not in receivers:
                continue
            num = sample.frame_number
            if last is not None and last-num>4:
                raise ValueError('เลขเฟรมเริ่มใหม่ระหว่างรอบทดสอบ · เลือกช่วงต่อเนื่อง')
            last = max(num,last or 0)
            reception.setdefault(num,t)
            blink = blinks[num]
            if anchor in blink and blink[anchor].rx!=sample.rx:
                raise ValueError('เลข BLINK ซ้ำแต่เวลาไม่ตรงกัน')
            blink[anchor] = sample
    tick = 0.
    buckets = defaultdict(list)
    for c in settings['clusters']:
        profile = c['profile']
        master = next(a for a in profile['anchors'] if a['role']=='master')
        ref = master['id']
        for slave in profile['anchors']:
            if slave['id']==ref:
                continue
            sid=slave['id']
            fit = HistoricalClockFit(lambda:tick,end-begin+30.)
            distance = math.dist(slave['position'],master['position'])
            for tick,signal in periods[sid]:
                if signal.peer_mac.upper()!=master['mac'].upper():
                    continue
                try:
                    fit.add(signal.rx,signal.tx,distance)
                except ValueError:
                    fit=HistoricalClockFit(lambda:tick,end-begin+30.)
            # Bound the lookahead of this retrospective check to 2 s.
            for seq,rx in blinks.items():
                if ref not in rx or sid not in rx:
                    continue
                try:
                    corrected,error=fit.correct_at(rx[sid].rx,slave.get('rx_bias_m',0),end+2)
                except AwaitingSync:
                    metrics['unbracketed']+=1
                    continue
                ref_rx=rx[ref].rx-round(master.get('rx_bias_m',0)/(C_M_S*TICK_S))
                diff=(corrected-ref_rx)*TICK_S*C_M_S
                if abs(diff)>distance+3*profile.get('tdoa_sigma_m',.3):
                    metrics['physical_baseline']+=1
                    continue
                buckets[sid,seq].append((error,ref,ref_rx,corrected))
    groups = {}
    for (sid,seq), options in buckets.items():
        error,ref,raw,corrected = min(options)
        group = groups.setdefault((ref,seq),dict(event_ticks=round((reception[seq]-(begin+end)/2)/TICK_S), times={ref:raw},
                                 observations={ref:blinks[seq][ref]},clock_sigmas_m={ref:0.}))
        group['times'][sid] = corrected
        group['observations'][sid] = blinks[seq][sid]
        group['clock_sigmas_m'][sid] = error
    # No cross-master subtraction. The stationary model has zero motion terms.
    return list(groups.values()),dict(metrics)


def reference_test(settings, rows, begin, end, tag):
    if not 2 <= end-begin <= 120:
        raise ValueError('เลือกช่วงวางนิ่ง 2 ถึง 120 วินาที')
    fleet = Fleet(settings)
    profile = next(iter(fleet.profiles.values()))
    if any((a.bounds,a.site_id,a.floor_id)!=(profile.bounds,profile.site_id,profile.floor_id)
           for a in fleet.profiles.values()):
        raise ValueError('ต้องใช้พื้นที่และขอบเขตเดียวกัน')
    profile.anchors=[Anchor(**a) for _,a in physical_anchors(settings)]
    groups,metrics = offline_groups(settings,rows,begin,end,tag)
    options = WindowConfig(solver_time_budget_s=.4)
    results = {}
    for key in ('tdoa','hybrid'):
        solver = TrajectorySolver(profile,options,with_aoa=key=='hybrid',stationary=True)
        try:
            result=solver.solve(groups,0)
        except WindowSolveError as error:
            result=dict(reason_code=error.code,**error.details)
        results[key]=result
    return dict(tag=tag,begin=begin,end=end,quality=metrics,results=results,
                reference_test_only=True,publish=False)


def read_stationary(file, settings, first, last):
    with Path(file).open(encoding='utf-8-sig')as source:
        header=json.loads(next(source))
        raw=header['data']['fleet']
        def identities(cfg):
            return sorted((a['id'],a['mac'].upper(),tuple(a.get('position') or []),tuple(ids))
                          for ids,a in physical_anchors(cfg)), sorted((a['id'],a['mac'].upper()) for a in cfg['tags'])
        if identities(raw)!=identities(settings):
            raise ValueError('บอร์ด ผัง หรือตำแหน่งติดตั้งไม่ตรงกับบันทึก')
        if header['data'].get('mode')=='synthetic':
            raise ValueError('ใช้ข้อมูลบอร์ดจริงเท่านั้น')
        origin=datetime.fromisoformat(header['recorded_utc'].replace('Z','+00:00'))
        rows=[]
        t=0.
        for line in source:
            row=json.loads(line)
            t=(datetime.fromisoformat(row['recorded_utc'].replace('Z','+00:00'))-origin).total_seconds()
            if t>=last+2:
                break
            if t>=first-24 and row['kind'] in ('observation','reset','board_replaced'):
                rows.append((t,row['kind'],row['data'],row['recorded_utc']))
        if t < last:
            raise ValueError('ช่วงที่เลือกยาวกว่าไฟล์')
        return rows
