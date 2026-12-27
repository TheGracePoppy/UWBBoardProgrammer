"""Bind the measured visualization layout to the RTLS gateway, independently of the USB editor."""
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace
import math

from .coordinates import require_floor
from .fleet import physical_anchors, uwb_mac
from .models import Profile


@dataclass
class ClusterScope:
    site_id: str
    floor_id: str
    anchors: dict
    tags: dict
    geometry: dict
    title: str

    @classmethod
    def from_layout(cls, settings):
        if settings.get('stage') == 'commissioning':
            raise ValueError('ผังนี้ยังไม่มีพิกัดครบ ไปที่ 01 บอร์ดและเฟิร์มแวร์ → ใส่พิกัดสำรวจ แล้วบันทึกผัง')
        if not settings.get('clusters') or not settings.get('tags'):
            raise ValueError('เปิดผังที่มี Anchor และ Tag ก่อนที่หน้า 04')
        first = None
        for group in settings['clusters']:
            p = Profile.from_dict(group['profile'])
            if not p.survey_verified:
                raise ValueError(group['id'] + ' · ยังไม่ได้บันทึกพิกัดติดตั้ง เปิดผังที่สำรวจแล้วในหน้า 04')
            if not p.floor_verified or p.coordinate_frame != 'floor':
                raise ValueError(group['id'] + ' · ต้องระบุชั้นและกรอบพิกัดในผังหน้า 04 ก่อนส่งตำแหน่ง')
            require_floor(p)
            if first is None:
                first = p
            elif (p.site_id, p.floor_id) != (first.site_id, first.floor_id):
                raise ValueError('คลัสเตอร์อยู่คนละ Site หรือ Floor · ตรวจผังในหน้า 04')
        # Shared receivers are a single physical record even when used by two clocks.
        if first.site_id in ('local-site', '') or first.floor_id in ('local-floor', ''):
            raise ValueError('ผังนี้ยังไม่มี Site และ Floor ของ Cloud · เปิดผังที่ผูกกับชั้นจริงในหน้า 04')
        anchors = {a['id']: deepcopy(a) for _, a in physical_anchors(settings)}
        tags = {row['id']: uwb_mac(row['mac']) for row in settings['tags']}
        for anchor in anchors.values():
            if anchor.get('position') is None or len(anchor['position']) != 3 or not all(
                    isinstance(x, (int, float)) and math.isfinite(x) for x in anchor['position']):
                raise ValueError(anchor['id'] + ' ขาดพิกัด · ใส่พิกัดสำรวจในหน้า 01')
        title = settings.get('room', {}).get('site') or first.name
        return cls(first.site_id, first.floor_id, anchors, tags, first.floor_geometry, title)

    def check(self, config):
        try:
            return self._check(config)
        except (TypeError, KeyError, AttributeError) as error:
            raise ValueError('Cloud ส่งผังมาไม่ครบ · ตรวจ Site, Floor และรายการ Anchor ของ Gateway') from error

    def _check(self, config):
        scope = config.get('site') or {}
        if scope.get('id') != self.site_id:
            raise ValueError(f'Gateway อยู่คนละ Site กับ {self.title} · เลือก Gateway ของผังนี้ในหน้า 05')
        floor = next((f for f in config.get('floors', []) if f.get('id') == self.floor_id), None)
        if not floor:
            raise ValueError('Gateway ไม่ครอบคลุมชั้นนี้ · ตรวจ Floor ในการตั้งค่า Gateway บน Cloud')
        for local, remote in [('origin_x', 'originXM'), ('origin_y', 'originYM'), ('length', 'lengthM'),
                              ('width', 'widthM'), ('height', 'heightM')]:
            value = self.geometry.get(local)
            if value is not None and floor.get(remote) is not None and not close(value, floor[remote]):
                raise ValueError(f'ขนาดหรือจุดกำเนิดชั้นไม่ตรงกัน · {local} ในผัง {value} m / Cloud {floor[remote]} m')
        remote = {str(a['id']).upper(): a for a in config.get('anchors', [])}
        for aid, a in self.anchors.items():
            mac = uwb_mac(a['mac'])
            row = remote.get(mac)
            if not row:
                raise ValueError(f'Cloud ไม่พบ {aid} (MAC …{mac[-4:]}) · ตรวจ Anchor ของชั้นที่เลือก')
            if row.get('floorId') != self.floor_id:
                raise ValueError(f'{aid} อยู่คนละชั้น · ตรวจ Floor ของ Anchor ใน Cloud')
            if row.get('role') != a['role']:
                raise ValueError(f'{aid} บทบาทไม่ตรงกัน · ผัง {a["role"]} / Cloud {row.get("role")}')
            for axis, value in zip('XYZ', a['position']):
                actual = row.get('pos' + axis + 'M')
                if not close(value, actual):
                    raise ValueError(f'{aid} แกน {axis} · ผัง {value} m / Cloud {actual} m · ต้องตรงกันภายใน 1 ซม.')
        if 'tags' in config:
            enrolled = {str(row['id']).upper() for row in config['tags']}
            for tid, mac in self.tags.items():
                if mac not in enrolled:
                    raise ValueError(f'Cloud ไม่พบ {tid} (MAC …{mac[-4:]}) · ตรวจ Site ของ Tag บน Cloud')
        return True


def close(a, b):
    try:
        return math.isclose(float(a), float(b), rel_tol=0., abs_tol=.010000001)
    except (TypeError, ValueError):
        return False


class LivePublisher:
    """Publish one chosen solution per tag/time, never the replay or a second cluster copy."""

    def __init__(self, client):
        self.client = client
        self.scope = client.profile
        self.last_sent = {}
        self.last_algorithm = {}
        self.positions = True
        self.raw = False
        self.status = dict(devices=[], clock_status='unknown')

    def _enabled(self, fleet):
        return (not fleet.rf_only and not fleet.replay and not fleet.synthetic and fleet.compute
                and self.client.ready and self.client.connected and not self.client.stop_event.is_set())

    def measurement(self, fleet, obs):
        if not self.raw or obs.status or not self._enabled(fleet):
            return
        station = self.scope.anchors[obs.anchor_id]
        row = obs.raw_payload(SimpleNamespace(site_id=self.scope.site_id, floor_id=self.scope.floor_id,
                                              tag_id=obs.peer_mac.upper()))
        row['anchor_id'] = station['mac'].upper()
        self.client.publish_raw(row)

    def update(self, fleet, state):
        if not self._enabled(fleet):
            return
        endpoints = []
        for device in state['devices']:
            status = device['state']
            if device['role'] == 'tag':
                if status not in ('receiving', 'stale'):
                    continue
                role, report = 'tag', 'online' if status == 'receiving' else 'lost'
            else:
                role = 'anchor'
                report = 'online' if status == 'connected' else 'offline'
            endpoints.append(dict(device_id=device['mac'], device_type=role, status=report))
        self.status = dict(devices=endpoints, clock_status='unknown')
        selected = 'hybrid' if state['mode'] == 'hybrid' else 'tdoa'
        for fix in state['fixes']:
            tid = fix['tag_id']
            estimated = (fix.get('monitor_estimate') is True and getattr(fleet,'monitor_enabled',False)
                         and fix.get('quality')=='estimated' and fix.get('warning')
                         and 0 <= fix.get('age_s',99) < 2.5)
            if (not fix.get('accepted') and not estimated) or fix['algorithm'] != selected:
                continue
            timestamp = fix['state_time_mono_ns']
            if self.last_algorithm.get(tid)==selected and timestamp <= self.last_sent.get(tid, -1):
                continue
            if self.positions:
                self.last_algorithm[tid] = selected
                self.last_sent[tid] = timestamp
                self.client.publish_fix(dict(fix, tag_id=self.scope.tags[tid]))
