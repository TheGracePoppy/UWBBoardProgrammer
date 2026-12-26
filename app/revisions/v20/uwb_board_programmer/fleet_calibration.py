"""Validate surveyed reference directions against independent RF measurements."""
from collections import defaultdict
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path

import numpy as np

from .fleet import Fleet, physical_anchors
from .models import Anchor
from .positioning import bearing, calibrate_rotation


def aggregate(path, settings, intervals):
    """Read [start,end) windows in seconds from one recording. Group by physical board."""
    expected = {a['id']:a['mac'].upper() for _,a in physical_anchors(settings)}
    macs = {t['id']:t['mac'].upper() for t in settings['tags']}
    used = defaultdict(list)
    for x in intervals:
        lo,hi = x['start_s'],x['end_s']
        xyz = np.array(x['xyz'],float)
        if not np.isfinite([lo,hi]).all() or not 0 <= lo < hi or xyz.shape!=(3,) or not np.isfinite(xyz).all():
            raise ValueError('กรอกเวลาและพิกัด XYZ ให้ครบ')
        used[macs[x['tag_id']]].append((lo,hi))
    for ranges in used.values():
        ranges.sort()
        if any(a[1]>b[0] for a,b in zip(ranges,ranges[1:])):
            raise ValueError('ช่วงอ้างอิงของ Tag เดียวกันซ้อนกัน')
    values = defaultdict(list)
    minimum = max(c['profile'].get('min_fom',50) for c in settings['clusters'])
    with Path(path).open(encoding='utf-8-sig') as stream:
        header = json.loads(next(stream,'{}'))
        data = header['data']
        if data.get('mode')=='synthetic' or not data.get('fleet'):
            raise ValueError('ใช้ข้อมูลสำรวจจากบอร์ดจริงเท่านั้น')
        recorded = data['fleet']
        if {a['id']:a['mac'].upper() for _,a in physical_anchors(recorded)} != expected:
            raise ValueError('ผังบอร์ดไม่ตรงกับการสำรวจ')
        for _,a in physical_anchors(recorded):
            if a['mac'].upper()!=expected.get(a['id']):
                raise ValueError('MAC Anchor ไม่ตรงกับผัง · '+a['id'])
        if any(macs.get(t['id'])!=t['mac'].upper() for t in recorded['tags']):
            raise ValueError('Tag ไม่ตรงกับผัง')
        origin = datetime.fromisoformat(header['recorded_utc'].replace('Z','+00:00'))
        end = max(i['end_s'] for i in intervals)
        for line in stream:
            row = json.loads(line)
            t = (datetime.fromisoformat(row['recorded_utc'].replace('Z','+00:00'))-origin).total_seconds()
            if t >= end:
                break
            if row['kind']=='board_replaced':
                raise ValueError('เลือกไฟล์ก่อนเปลี่ยนบอร์ด')
            if row['kind']!='observation':
                continue
            o = row['data']
            if (o['frame_type']!='BLINK' or o['status'] or o['nlos'] or o['az'] is None or o['el'] is None
                    or min(o['az_fom'],o['el_fom']) < minimum or max(abs(o['az']),abs(o['el']))>=60):
                continue
            for i,x in enumerate(intervals):
                if x['start_s']<=t<x['end_s'] and o['peer_mac'].upper()==macs[x['tag_id']]:
                    values[o['anchor_id'],i].append([o['az'],o['el']])
    return values


def fit_reference_angles(settings, path, intervals):
    """Require three training sites, a physically separate check and usable directions."""
    if len(intervals)<4 or not any(x.get('holdout') for x in intervals):
        raise ValueError('ต้องมีจุดฝึก 3 จุดขึ้นไปและจุดตรวจอิสระ 1 จุด')
    points = [i['xyz'] for i in intervals]
    training = [i for i,x in enumerate(intervals) if not x.get('holdout')]
    checks = [i for i,x in enumerate(intervals) if x.get('holdout')]
    if len(training)<3 or any(np.linalg.norm(np.subtract(points[i],points[j])) < .15
                              for i in checks for j in training):
        raise ValueError('ใช้จุดตรวจแยกจากจุดสอบเทียบอย่างน้อย 15 ซม.')
    if len({tuple(points[i]) for i in training}) < 3:
        raise ValueError('ต้องมีจุดอ้างอิงต่างกันอย่างน้อย 3 จุด')
    values = aggregate(path,settings,intervals)
    summary = {}
    for _,board in physical_anchors(settings):
        if board['position'] is None:
            raise ValueError('ต้องระบุตำแหน่ง Anchor ก่อนสอบเทียบ')
        aid = board['id']
        rows = {}
        for i,x in enumerate(intervals):
            samples = values[aid,i]
            if len(samples)<6:
                continue
            az,el = np.median(samples,axis=0)
            mad = np.median(np.abs(np.subtract(samples,[az,el])),axis=0)
            if max(mad)>6:
                continue
            rows[i] = dict(position=x['xyz'],az=float(az),el=float(el),count=len(samples))
        samples = [rows[i] for i in training if i in rows]
        hold = [rows[i] for i in checks if i in rows]
        result = summary[aid] = dict(training=len(samples),validation=len(hold),verified=False)
        if len(samples)<3 or not hold:
            result['reason']='จำนวนจุดอิสระไม่พอ'
            continue
        unit = np.asarray([np.subtract(r['position'],board['position']) for r in samples])
        if np.linalg.matrix_rank(unit-unit.mean(0), tol=.05)<2:
            result['reason']='จุดอ้างอิงอยู่แนวเดียวกัน'
            continue
        try:
            fit = calibrate_rotation(Anchor(**board),samples)
        except ValueError as error:
            result['reason']=str(error)
            continue
        rotation = Anchor('test',board['mac'],board['role'],**{k:fit[k] for k in ('yaw','pitch','roll')}).rotation()
        def error(r):
            d = np.subtract(r['position'],board['position'])
            norm = np.linalg.norm(d)
            if norm < .1:
                raise ValueError('Tag อยู่ใกล้จุดติดตั้งเกินไป')
            return float(np.degrees(np.arccos(np.clip(np.dot(rotation@bearing(r['az'],r['el']),d/norm),-1,1))))
        training_rms = float(np.sqrt(np.mean([error(r)**2 for r in samples])))
        validation = max(error(r) for r in hold)
        result.update(angles={k:fit[k] for k in ('yaw','pitch','roll')},
                      training_rms_deg=training_rms, validation_max_deg=validation)
        sigma = min(c['profile'].get('aoa_sigma_deg',3.) for c in settings['clusters'])
        result['verified'] = bool(training_rms<=2*sigma and validation<=3*sigma)
        result['reason']='ผ่าน' if result['verified'] else 'มุมคลาดเคลื่อนเกินเกณฑ์'
    return summary


def apply_calibration(settings, result, source, intervals):
    """Create a validated layout copy. Each shared board uses one physical rotation."""
    candidate = deepcopy(settings)
    if not any(r['verified'] for r in result.values()):
        raise ValueError('ยังไม่มี Anchor ที่สอบเทียบผ่านทั้งชุดฝึกและจุดตรวจ')
    for cluster in candidate['clusters']:
        for board in cluster['profile']['anchors']:
            check = result[board['id']]
            if check['verified']:
                board.update(**check['angles'],aoa_verified=True)
    candidate['angle_survey'] = dict(file=Path(source).name,references=intervals,results=result)
    return Fleet(candidate).settings
