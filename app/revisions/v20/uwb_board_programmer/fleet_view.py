"""Cluster map, time windows, live registration on one page."""
from copy import deepcopy
from dataclasses import asdict, replace
import json
from pathlib import Path
import threading
import time
import math

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from .commissioning import checked_draft
from .fleet import Fleet
from .fleet_session import FleetSession, replay_fleet
from .models import Anchor, Profile, save_new
from .window_config import WindowConfig


ALGORITHMS = {'tdoa': 'Timestamp (TDoA)', 'hybrid': 'Timestamp + AoA', 'compare': 'แสดงทั้งสองวิธี'}
COLORS = {'tdoa': '#087e99', 'hybrid': '#9951ad'}


class FleetGraph(W.QWidget):
    def __init__(self, timeline=False):
        super().__init__()
        self.setMinimumHeight(114 if timeline else 172)
        self.timeline = timeline
        self.state = {}
        self.tracks = {}
        self.tag = ''
        self.mode = 'compare'
        self.config = WindowConfig()
        self.samples = []
        self.three = not timeline
        self.yaw = .65
        self.pitch = .55
        self.zoom = 1.
        self.drag = None

    def reset_view(self):
        self.yaw, self.pitch, self.zoom = .65, .55, 1.
        self.update()

    def mousePressEvent(self, event):
        if not self.timeline and event.button() == C.Qt.LeftButton:
            self.drag = event.position()
            event.accept()

    def mouseMoveEvent(self, event):
        if self.drag is not None and self.three and not self.timeline:
            delta = event.position() - self.drag
            self.drag = event.position()
            self.yaw += delta.x() * .008
            self.pitch = max(.12, min(1.45, self.pitch + delta.y() * .008))
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event):
        self.drag = None

    def wheelEvent(self, event):
        if self.timeline:
            return super().wheelEvent(event)
        self.zoom = max(.4, min(5., self.zoom * math.exp(event.angleDelta().y() / 1200)))
        self.update()
        event.accept()

    def paintEvent(self, _event):
        painter = G.QPainter(self)
        painter.setRenderHint(G.QPainter.Antialiasing)
        painter.fillRect(self.rect(), G.QColor('#f4f8fb'))
        if self.timeline:
            self._timeline(painter)
        else:
            self._map(painter)
        painter.end()

    def _timeline(self, p):
        cfg = self.config
        state_x = self.width() - 28
        y = 46.
        span = max(2., cfg.window_duration_s + cfg.window_step_s + cfg.window_close_grace_s)
        scale = (self.width()-56)/span
        x = lambda seconds: state_x + scale*seconds
        end = -cfg.window_close_grace_s
        start = end-cfg.window_duration_s
        t0 = end-cfg.lookahead_s
        p.fillRect(C.QRectF(x(start-cfg.window_step_s), y+15, cfg.window_duration_s*scale, 17), G.QColor('#dce6ef'))
        p.fillRect(C.QRectF(x(start), y, cfg.lookback_s*scale, 16), G.QColor('#93cfdd'))
        p.fillRect(C.QRectF(x(t0), y, cfg.lookahead_s*scale, 16), G.QColor('#d1a9df'))
        p.fillRect(C.QRectF(x(end), y, cfg.window_close_grace_s*scale, 16), G.QColor('#ebd6a0'))
        p.setPen(C.Qt.NoPen)
        p.setBrush(G.QColor('#344b62'))
        for sample in self.samples:
            p.drawEllipse(C.QPointF(x(end+sample), y+8), 2.5, 2.5)
        p.setPen(G.QPen(G.QColor('#344b62'), 1))
        for sec, name, dy in ((t0,'t₀',-7), (end,'tₑ',42), (0,'ปิด',-7)):
            p.drawLine(C.QPointF(x(sec), y-4), C.QPointF(x(sec), y+34))
            p.drawText(C.QPointF(x(sec)-8, y+dy), name)
        p.drawText(12, 20, f'W {cfg.window_duration_s:g} s    S {cfg.window_step_s:g} s    '
                   f'เหลื่อม {max(0., cfg.window_duration_s-cfg.window_step_s):g} s')
        p.drawText(12, 107, f'เวลารอปิดกรอบ {cfg.lookahead_s+cfg.window_close_grace_s:g} s (F + G)')

    def _radio_matrix(self, p):
        receivers = [d for d in self.state['devices'] if d['role'] != 'tag']
        senders = [d for role in ('master', 'tag') for d in self.state['devices'] if d['role'] == role]
        radio = {(link['anchor_id'], link['peer_id']): link for link in self.state['rf_links']}
        width = (self.width()-16) / (1+len(senders))
        height = (self.height()-28) / (1+len(receivers))
        headers = ['Anchor'] + [('SYNC ' if d['role']=='master' else 'BLINK ')+d['id'] for d in senders]
        for col, text in enumerate(headers):
            p.drawText(C.QRectF(8+width*col, 0, width, height), C.Qt.AlignCenter, text)
        for row, receiver in enumerate(receivers, 1):
            y = row*height
            p.setPen(G.QColor('#344b62'))
            p.drawText(C.QRectF(8, y, width, height), C.Qt.AlignCenter, receiver['id'])
            for col, sender in enumerate(senders, 1):
                if sender['role'] == 'master' and not any(
                    c['master'] == sender['id'] for c in receiver['clocks'].values()
                ):
                    continue
                link = radio.get((receiver['id'], sender['id']))
                fill, label = '#e3ebf3', '0'
                if link:
                    fill = '#caece2' if link['fresh'] else '#f8e3c3'
                    label = str(link['usable'])
                    if link['usable'] != link['count']:
                        label += '/' + str(link['count'])
                box = C.QRectF(8+width*col, y, width, height)
                p.fillRect(box.adjusted(2, 1, -2, -1), G.QColor(fill))
                p.drawText(box, C.Qt.AlignCenter, label)
        p.drawText(C.QRectF(0, self.height()-27, self.width(), 26), C.Qt.AlignCenter,
                   'จำนวนเฟรมที่ใช้ได้ / รับได้ · เขียว ล่าสุด · ส้ม ขาดช่วงหรือ TX ไม่ครบ · เทา รอข้อมูล')

    def _map(self, p):
        anchors = self.state.get('positions', {})
        rows = self.state.get('fixes', [])
        algorithms = ('tdoa', 'hybrid') if self.mode == 'compare' else (self.mode,)
        rows = [row for row in rows if row['algorithm'] in algorithms]
        visible_tracks = {key: trail for key, trail in self.tracks.items() if key[1] in algorithms}
        points = list(anchors.values()) + [point for trail in visible_tracks.values() for point in trail]
        p.setPen(G.QColor('#344b62'))
        if self.state.get('rf_only'):
            self._radio_matrix(p)
            return
        if not points:
            p.drawText(self.rect(), C.Qt.AlignCenter, 'เปิดโปรไฟล์หรือไฟล์บันทึกเพื่อดูแผนที่ XY')
            return
        positions = [list(point) for point in points] + [row['xyz'] for row in rows]
        profiles = self.state.get('config', {}).get('clusters', [])
        if profiles:
            bounds = profiles[0]['profile'].get('bounds')
            if bounds:
                positions.extend(bounds)
        low = [min(p[i] for p in positions) for i in range(3)]
        high = [max(p[i] for p in positions) for i in range(3)]
        center = [(a + b) / 2 for a, b in zip(low, high)]
        def project(position):
            x, y, z = [v - c for v, c in zip(position, center)]
            if self.three:
                x, y = math.cos(self.yaw) * x - math.sin(self.yaw) * y, math.sin(self.yaw) * x + math.cos(self.yaw) * y
                y = math.sin(self.pitch) * y + math.cos(self.pitch) * z
            return x, y

        corners = [[x, y, z] for x in (low[0], high[0])
                   for y in (low[1], high[1]) for z in (low[2], high[2])]
        projected = [project(v) for v in corners]
        xmin, xmax = min(v[0] for v in projected), max(v[0] for v in projected)
        ymin, ymax = min(v[1] for v in projected), max(v[1] for v in projected)
        w, h = max(1., self.width() - 110), max(1., self.height() - 85)
        scale = min(w / max(.5, xmax - xmin), h / max(.5, ymax - ymin)) * self.zoom
        def pixel(position):
            x, y = project(position)
            return C.QPointF(self.width() / 2 + (x - (xmin + xmax) / 2) * scale,
                             (self.height() - 20) / 2 - (y - (ymin + ymax) / 2) * scale)
        p.setPen(G.QPen(G.QColor('#d2e2ed'), 1))
        p.drawRect(C.QRectF(20, 12, self.width()-40, self.height()-34))
        for index in range(6):
            x = low[0] + (high[0] - low[0]) * index / 5
            y = low[1] + (high[1] - low[1]) * index / 5
            p.drawLine(pixel([x, low[1], low[2]]), pixel([x, high[1], low[2]]))
            p.drawLine(pixel([low[0], y, low[2]]), pixel([high[0], y, low[2]]))
        if self.three:
            for first in corners:
                for axis in range(3):
                    if first[axis] == low[axis]:
                        end = first.copy()
                        end[axis] = high[axis]
                        p.drawLine(pixel(first), pixel(end))
        for axis, name, color in [(0, 'X', '#b94a58'), (1, 'Y', '#24875f'), (2, 'Z', '#3f72bc')]:
            if axis == 2 and not self.three:
                continue
            end = low.copy()
            end[axis] = high[axis]
            p.setPen(G.QPen(G.QColor(color), 2))
            p.drawLine(pixel(low), pixel(end))
            p.drawText(pixel(end) + C.QPointF(5, -5), f'{name} {high[axis]:g} m')
        p.setPen(G.QColor('#344b62'))
        p.drawText(28, 28, ('3D XYZ · ลากเพื่อหมุน / ล้อเมาส์ซูม' if self.three else '2D XY · ยังคำนวณและส่ง XYZ'))
        if self.state.get('config', {}).get('shared_anchors'):
            # Draw logical membership, not a claim of RF reception.
            colors = ('#248d95', '#ac6f38', '#8364aa', '#52739b')
            for cluster, tint in zip(self.state['config']['clusters'], colors):
                stations = cluster['profile']['anchors']
                master = next(a for a in stations if a['role'] == 'master')
                origin = pixel(anchors[master['id']])
                p.setPen(G.QPen(G.QColor(tint), 1.5, C.Qt.DashLine))
                for receiver in stations:
                    if receiver['role'] == 'slave':
                        p.drawLine(origin, pixel(anchors[receiver['id']]))
        for station in self.state.get('devices', []):
            if station['id'] not in anchors:
                continue
            dot = pixel(anchors[station['id']])
            color = '#315473' if station['role'] == 'master' else '#657c93'
            p.setPen(G.QColor(color)); p.setBrush(G.QColor(color))
            p.drawRect(C.QRectF(dot.x()-3, dot.y()-3, 6, 6))
            p.drawText(dot+C.QPointF(7, -5), station['id'])
        palette = ['#007d91','#e55124','#7354b6','#278245','#0161b4','#bd3670','#9a5910','#555e75']
        tag_color={t['id']:palette[i%len(palette)] for i,t in enumerate(self.state.get('config',{}).get('tags',[]))}
        for (tid, algorithm), trail in visible_tracks.items():
            color = G.QColor(tag_color.get(tid,COLORS[algorithm]))
            active = tid == self.tag
            has_fix = any(row['tag_id'] == tid and row['algorithm'] == algorithm for row in rows)
            if not has_fix and not self.state.get('replay'):
                continue
            color.setAlpha(255 if active else 170)
            if not has_fix:
                color.setAlpha(95)
            p.setPen(G.QPen(color, 3 if active else 2, C.Qt.DashLine if algorithm=='hybrid' else C.Qt.SolidLine))
            if len(trail) > 1:
                p.drawPolyline(G.QPolygonF([pixel(x) for x in trail]))
        for row in sorted(rows, key=lambda row: row['algorithm'] != 'tdoa'):
            color = G.QColor(tag_color.get(row['tag_id'],COLORS[row['algorithm']]))
            p.setPen(G.QPen(color, 2))
            dot = pixel(row['xyz'])
            tdoa = row['algorithm'] == 'tdoa'
            p.setBrush(G.QBrush(C.Qt.NoBrush) if tdoa else G.QBrush(color))
            radius = 7 if tdoa else 4
            p.drawEllipse(dot, radius, radius)
            label = row['tag_id'] + (' ~' if row.get('monitor_estimate') else '')
            p.drawText(dot+C.QPointF(9, 2 if tdoa else 17), label + f"  Z {row['xyz'][2]:.2f} m")
            if self.three:
                p.setPen(G.QPen(G.QColor('#bdccd7'), 1, C.Qt.DotLine))
                p.drawLine(dot, pixel([row['xyz'][0], row['xyz'][1], low[2]]))
        p.setPen(G.QColor('#344b62'))
        p.drawText(20, self.height()-6, 'XYZ (m)' if self.three else 'XY (m)')
        for index, algorithm in enumerate(algorithms):
            p.setPen(G.QColor('#344b62'))
            p.drawText(123 + 180*index, self.height()-6, ('○ ━ ' if algorithm=='tdoa' else '● ┄ ')+ALGORITHMS[algorithm])


class FleetView(W.QWidget):
    updated = C.Signal(object)
    reported = C.Signal(str)
    finished = C.Signal(object)
    devices_changed = C.Signal()

    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.settings = None
        self.state = {}
        self.session = None
        self.replay_stop = None
        self.recording = None
        self.replay_path = None
        self.window_override = None
        self.base_config = WindowConfig()
        self.setMinimumHeight(670)
        main = W.QVBoxLayout(self)
        self.status = W.QLabel('เปิดโปรไฟล์ที่สำรวจแล้วหรือ Replay ไฟล์ JSONL')
        self.status.setWordWrap(True)
        main.addWidget(self.status)
        controls = W.QHBoxLayout()
        main.addLayout(controls)
        self.load = self._button(controls, 'เปิดโปรไฟล์', self.load_profile)
        self.add_cluster = self._button(controls, 'เพิ่มคลัสเตอร์', lambda: self.load_profile(add=True))
        self.add_tag = self._button(controls, 'เพิ่ม Tag', self.register_tag)
        self.save = self._button(controls, 'บันทึกผัง', self.save_settings)
        self.replay = self._button(controls, 'Replay JSONL', self.open_recording)
        self.live = self._button(controls, 'เชื่อม BLE / บันทึก', self.toggle_live)
        self.swap = self._button(controls, 'เปลี่ยนบอร์ด', self.replace_device)
        controls.addStretch(1)
        panel = W.QVBoxLayout()
        main.addLayout(panel, 1)
        form = W.QHBoxLayout()
        panel.addLayout(form)
        self.tag = W.QComboBox()
        self.tag.setMinimumContentsLength(8)
        form.addWidget(W.QLabel('Tag'))
        form.addWidget(self.tag)
        self.mode = W.QComboBox()
        for key, title in ALGORITHMS.items():
            self.mode.addItem(title, key)
        self.mode.setCurrentIndex(2)
        form.addWidget(W.QLabel('วิธีคำนวณพิกัด'))
        form.addWidget(self.mode, 1)
        self.tag.currentTextChanged.connect(lambda _: self._draw())
        self.mode.currentIndexChanged.connect(self._change_mode)
        self.monitor = W.QCheckBox('ทุก Tag · XYZ ประมาณ (3D)')
        self.monitor.setChecked(True)
        self.monitor.setToolTip('ประมาณ X/Y/Z ภายในขอบเขตห้องจากคู่เวลาและมุมติดตั้ง · ใช้ได้ก่อนสอบเทียบ AoA · RTLS ส่งเมื่อเปิดส่งตำแหน่ง')
        self.monitor.toggled.connect(self._motion_mode)
        form.addWidget(self.monitor)
        view_row = W.QHBoxLayout()
        panel.addLayout(view_row)
        view_row.addWidget(W.QLabel('มุมมอง'))
        self.view_mode = W.QComboBox()
        self.view_mode.addItem('2D · XY', False)
        self.view_mode.addItem('3D · XYZ', True)
        self.view_mode.setCurrentIndex(1)
        view_row.addWidget(self.view_mode)
        self.view_mode.currentIndexChanged.connect(self._change_view)
        self._button(view_row, 'รีเซ็ตมุมมอง', lambda: self.map.reset_view())
        hint = W.QLabel('คำนวณ XYZ ทั้งสองมุมมอง · Z อยู่ในขอบเขตห้อง · มุมที่ยังไม่สอบเทียบใช้ทิศติดตั้งโดยประมาณ')
        hint.setWordWrap(True)
        view_row.addWidget(hint, 1)
        self.track_info = W.QLabel()
        self.track_info.setTextFormat(C.Qt.PlainText)
        self.track_info.setWordWrap(True)
        panel.addWidget(self.track_info)
        self.map = FleetGraph()
        self.map.setMinimumHeight(250)
        panel.addWidget(self.map, 1)
        self.metrics = W.QLabel()
        self.metrics.setWordWrap(True)
        self.metrics.setMinimumHeight(42)
        self.metrics.setAlignment(C.Qt.AlignTop)
        panel.addWidget(self.metrics)
        times = W.QHBoxLayout()
        panel.addLayout(times)
        self.fields = {}
        for field, label, lo, hi, help_text in [
            ('window_duration_s', 'W', .5, 10, 'ความกว้างหน้าต่างเวลา (s)'),
            ('window_step_s', 'S', .1, 10, 'ระยะเลื่อนหน้าต่าง (s)'),
            ('lookahead_s', 'F', 0., 10, 'ระยะเวลาอนาคตหลัง t₀ (s)'),
            ('window_close_grace_s', 'G', 0., 3, 'ระยะเผื่อการส่งข้อมูล (s)'),
        ]:
            spin = W.QDoubleSpinBox()
            spin.setRange(lo, hi)
            spin.setSingleStep(.1)
            spin.setSuffix(' s')
            spin.setToolTip(help_text)
            self.fields[field] = spin
            times.addWidget(W.QLabel(label))
            times.addWidget(spin, 1)
            spin.valueChanged.connect(self._update_graph)
        self.apply = self._button(times, 'ใช้หน้าต่าง', self.apply_window)
        self.timeline = FleetGraph(timeline=True)
        panel.addWidget(self.timeline)
        self.window_summary = W.QLabel()
        self.window_summary.setWordWrap(True)
        panel.addWidget(self.window_summary)
        self.rf_status = W.QLabel()
        self.rf_status.setWordWrap(True)
        self.rf_status.setTextInteractionFlags(C.Qt.TextSelectableByMouse)
        panel.addWidget(self.rf_status)
        self.devices = W.QTableWidget(0, 5)
        self.devices.setMinimumHeight(124)
        self.devices.setMaximumHeight(190)
        self.devices.setHorizontalHeaderLabels(['อุปกรณ์', 'คลัสเตอร์', 'บทบาท', 'UWB MAC', 'สถานะ / SYNC'])
        self.devices.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        self.devices.horizontalHeader().setSectionResizeMode(W.QHeaderView.ResizeToContents)
        self.devices.horizontalHeader().setStretchLastSection(True)
        panel.addWidget(self.devices)
        self.log = W.QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText('เหตุการณ์ BLE, SYNC, เปลี่ยนบอร์ด และสลับคลัสเตอร์')
        self.log.setFixedHeight(90)
        panel.addWidget(self.log)
        self.updated.connect(self.show_state)
        self.reported.connect(self.status.setText)
        self.finished.connect(self._replay_finished)
        self.timer = C.QTimer(self)
        self.timer.timeout.connect(self._controls)
        self.timer.start(300)
        self._set_fields(WindowConfig())
        self._controls()

    def _button(self, layout, label, action):
        button = W.QPushButton(label)
        button.clicked.connect(lambda: self.owner.guard(action))
        layout.addWidget(button)
        return button

    def _controls(self):
        active = self.session is not None and self.session.active
        busy = self.replay_stop is not None
        for button in (self.load, self.add_cluster, self.add_tag, self.replay):
            button.setEnabled(not active and not busy and not self.owner.cloud and not self.owner.busy)
        self.add_cluster.setEnabled(self.load.isEnabled() and bool(self.settings))
        self.add_tag.setEnabled(self.add_cluster.isEnabled())
        self.save.setEnabled(bool(self.settings) and not busy)
        rf_test = self.preparing and bool(self.settings.get('shared_anchors'))
        self.live.setEnabled(active or (bool(self.settings) and (not self.preparing or rf_test)
                                       and not busy and not self.owner.busy and not self.owner.controller))
        self.live.setToolTip('ตรวจเฟรมวิทยุโดยยังไม่คำนวณพิกัด' if rf_test else
                             'บันทึกพิกัดที่สำรวจแล้วในหน้า Devices & firmware ก่อนเริ่ม' if self.preparing else '')
        label = 'ตรวจ RF / บันทึก' if rf_test else 'เชื่อม BLE / บันทึก'
        self.live.setText('หยุด BLE รอบนี้' if active else label)
        self.swap.setEnabled(active and not self.owner.cloud and not self.preparing and not self.session.stop.is_set())
        self.monitor.setEnabled(not busy and not self.state.get('replay') and not self.preparing)
        self.apply.setEnabled(not busy and not self.state.get('rf_only')
                              and (not self.preparing or bool(self.replay_path)))

    @property
    def preparing(self):
        return bool(self.settings and self.settings.get('stage') == 'commissioning')

    def restore_saved_settings(self):
        folder = self.owner.root/'data'/'fleet'
        for path in sorted(folder.glob('fleet-*.json'), reverse=True):
            try:
                self._use_settings(json.loads(path.read_text(encoding='utf-8')))
            except (KeyError, TypeError, ValueError, OSError) as error:
                self.owner.log(f'Cannot restore {path.name}: {error}')
            else:
                self.status.setText(f'เปิดผังล่าสุด · {path.name}')
                return

    def load_profile(self, add=False):
        file, _ = W.QFileDialog.getOpenFileName(self, 'เปิดโปรไฟล์ที่สำรวจแล้ว', str(self.owner.root), 'JSON (*.json)')
        if not file:
            return
        data = json.loads(Path(file).read_text(encoding='utf-8-sig'))
        if add:
            if self.preparing:
                raise ValueError('กำหนดจำนวนคลัสเตอร์ตอนสร้างผังเตรียมบอร์ด หรือวัดพิกัดของผังนี้ให้ครบก่อน')
            candidate = deepcopy(self.settings)
            profile = Profile.from_dict(data)
            identifier, ok = W.QInputDialog.getText(self, 'เพิ่มคลัสเตอร์', 'ID คลัสเตอร์',
                                                    text=f'Cluster {len(candidate["clusters"])+1}')
            if not ok:
                return
            identifier = identifier.strip()
            configured = {anchor['mac'].upper(): anchor for cluster in candidate['clusters']
                          for anchor in cluster['profile']['anchors']}
            installed_ids = {anchor['id'] for row in candidate['clusters'] for anchor in row['profile']['anchors']}
            installed_ids.update(tag['id'] for tag in candidate['tags'])
            for anchor in profile.anchors:
                existing = configured.get(anchor.mac.upper())
                if existing and existing['id'] == anchor.id and existing['role'] == anchor.role == 'slave':
                    shared = candidate.setdefault('shared_anchors', [])
                    if anchor.id not in shared:
                        shared.append(anchor.id)
                    continue
                if anchor.id in installed_ids:
                    anchor.id = f'{identifier}/{anchor.id}'
                installed_ids.add(anchor.id)
            candidate['clusters'].append({'id': identifier, 'profile': profile.to_dict()})
        else:
            candidate = data if 'clusters' in data else Fleet.from_profile(Profile.from_dict(data))
        self._use_settings(candidate)
        if not self.preparing:
            self.status.setText(file)

    def _use_settings(self, settings):
        if settings.get('stage') == 'commissioning':
            cfg = checked_draft(settings)
            self.recording = self.replay_path = self.window_override = None
            if cfg.get('shared_anchors'):
                self.show_state(Fleet(cfg, rf_only=True).snapshot())
            else:
                self.show_state(dict(config=cfg, devices=[], positions={}, fixes=[], windows=[], trajectories=[],
                                     candidates=[], recent=[], events=[], replay=False, synthetic=False,
                                     observations=0, accepted_fixes=0))
            if cfg.get('shared_anchors'):
                self.status.setText('ตรวจ RF ได้ทันที · กรอกพิกัดสำรวจก่อนคำนวณตำแหน่ง')
            else:
                self.status.setText('ผังเตรียมบอร์ด · เลือก Firmware ได้จาก Devices & firmware · รอพิกัดสำรวจ')
            self._controls()
            return
        fleet = Fleet(settings)
        self.settings = fleet.settings
        self.recording = self.replay_path = self.window_override = None
        self._set_fields(next(iter(fleet.pipelines.values())).config)
        self.show_state(fleet.snapshot())
        self._controls()

    def register_tag(self):
        identifier, ok = W.QInputDialog.getText(self, 'เพิ่ม Tag', 'ID ติดตั้ง')
        if not ok:
            return
        mac, ok = W.QInputDialog.getText(self, 'เพิ่ม Tag', 'UWB MAC (16 หลัก)')
        if ok:
            settings = deepcopy(self.settings)
            settings['tags'].append({'id': identifier.strip(), 'mac': mac})
            self._use_settings(settings)

    def register_anchor(self, cluster_id=None):
        if not self.add_cluster.isEnabled():
            raise ValueError('เปิดผังและหยุดรับข้อมูลก่อนเพิ่ม Anchor')
        dialog = W.QDialog(self)
        dialog.setWindowTitle('เพิ่ม Slave Anchor')
        form = W.QFormLayout(dialog)
        cluster = W.QComboBox()
        cluster.addItems([row['id'] for row in self.settings['clusters']])
        if cluster_id in [row['id'] for row in self.settings['clusters']]:
            cluster.setCurrentText(cluster_id)
        form.addRow('คลัสเตอร์', cluster)
        values = [W.QLineEdit() for _ in range(5)]
        labels = ('ID ติดตั้ง', 'UWB MAC (16 หลัก)', 'X (m)', 'Y (m)', 'Z (m)')
        for text, field in zip(labels[:2] if self.preparing else labels, values):
            form.addRow(text, field)
        if not self.preparing:
            hint = W.QLabel('กรอกพิกัดเสาอากาศที่วัดแล้วในกรอบพิกัดของคลัสเตอร์')
            hint.setWordWrap(True)
            form.addRow(hint)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.Ok | W.QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != W.QDialog.Accepted:
            return
        identifier, mac, *xyz = [field.text().strip() for field in values]
        try:
            position = None if self.preparing else [float(value) for value in xyz]
        except ValueError as error:
            raise ValueError('กรอกพิกัด X, Y และ Z ของเสาอากาศให้ครบ') from error
        settings = deepcopy(self.settings)
        row = next(row for row in settings['clusters'] if row['id'] == cluster.currentText())
        profile = row['profile']
        if profile.get('alignment'):
            row.setdefault('survey_reference', deepcopy(profile))
            profile['alignment'] = {}
        profile['anchors'].append(asdict(Anchor(identifier, mac.upper(), 'slave', position=position)))
        self._use_settings(settings)
        self.status.setText(f'เพิ่ม {identifier} ใน {row["id"]} · บันทึกผังเพื่อใช้ครั้งถัดไป')

    def save_settings(self):
        path = save_new(self.owner.root/'data'/'fleet', 'fleet', self.settings)
        self.status.setText(f'บันทึกผัง {path}')

    def open_recording(self):
        file, _ = W.QFileDialog.getOpenFileName(self, 'Replay แบบออฟไลน์', str(self.owner.root), 'JSONL (*.jsonl)')
        if not file:
            return
        self.window_override = None
        self._run_replay(Path(file))

    def _run_replay(self, path):
        if self.owner.cloud or self.owner.controller or self.owner.cluster_acquiring() or self.replay_stop is not None:
            raise ValueError('หยุด BLE และตัด RTLS ก่อน Replay เพื่อใช้ข้อมูลเฉพาะในเครื่อง')
        self.recording = self.replay_path = path
        self.replay_stop = threading.Event()
        stop = self.replay_stop
        override = self.window_override
        self.status.setText(f'Replay ออฟไลน์ · {path.name}')
        self._controls()
        def work():
            try:
                result = replay_fleet(path, mode='compare', update=self.updated.emit, stop=stop, window_settings=override)
                self.finished.emit(result)
            except (OSError, KeyError, ValueError, RuntimeError) as error:
                self.finished.emit(None)
                self.reported.emit(str(error))
        threading.Thread(target=work, name='Cluster replay', daemon=True).start()

    def _replay_finished(self, state):
        self.replay_stop = None
        if state is not None:
            self.show_state(state)
            cfg = state['config']['clusters'][0]['profile'].get('window_settings')
            self._set_fields(WindowConfig.from_dict(cfg or {}))
            source = 'ข้อมูลจำลอง' if state['synthetic'] else 'ไฟล์บันทึก'
            self.status.setText(f'Replay เสร็จ · {source} · {self.replay_path.name} · {state["observations"]:,} ระเบียน · '
                                f'{state["accepted_fixes"]:,} ผลคำนวณ')
        self._controls()

    def toggle_live(self):
        if self.session and self.session.active:
            self.session.close()
            self.status.setText('กำลังปล่อยการเชื่อมต่อ BLE ของคลัสเตอร์')
            return
        if self.owner.controller or (self.owner.cloud and not self.owner.fleet_sender) or self.owner.busy:
            raise ValueError('ปิด BLE/USB และ RTLS ที่เปิดไว้ก่อนเริ่มรับข้อมูลคลัสเตอร์')
        if not self.settings or (self.preparing and not self.settings.get('shared_anchors')):
            raise ValueError('เปิดหรือบันทึกผังที่มีพิกัดสำรวจแล้วก่อนเชื่อม BLE')
        if self.state.get('replay'):
            self._use_settings(self.settings)
        self.replay_path = None
        self._set_fields(WindowConfig.from_dict(self.settings['clusters'][0]['profile'].get('window_settings', {})))
        session = FleetSession(self.owner.root, self.settings, self.updated.emit, self.reported.emit)
        if self.owner.cloud:
            from .fleet_cloud import ClusterScope
            if self.preparing or ClusterScope.from_layout(self.settings) != self.owner.fleet_sender.scope:
                raise ValueError('ผังเปลี่ยนแล้ว · ตัดการเชื่อมต่อ RTLS ก่อนเปิดผังใหม่')
            session.publisher = self.owner.fleet_sender
            session.publisher.last_sent.clear()
        session.fleet.monitor_enabled = self.monitor.isChecked()
        session.fleet.set_mode(self.mode.currentData())
        session.start()
        self.session = session
        self.recording = session.path
        title = 'ตรวจ RF · รอพิกัดสำรวจก่อนคำนวณตำแหน่ง' if self.preparing else 'BLE คลัสเตอร์'
        self.status.setText(f'{title} · บันทึกที่ {session.path}')
        self._controls()

    def replace_device(self, identifier=None):
        if not self.session or not self.session.active or self.session.stop.is_set() or self.state.get('replay'):
            raise ValueError('เริ่มรับ BLE จากผังอุปกรณ์จริงก่อนเปลี่ยนบอร์ด')
        devices = {f'{d["cluster_id"] or "Tag"} · {d["id"]} · {d["role"]} · {d["mac"]}': d
                   for d in self.state.get('devices', [])}
        if not devices:
            raise ValueError('รอรายการอุปกรณ์ก่อน')
        if identifier is None:
            label, ok = W.QInputDialog.getItem(self, 'เปลี่ยนบอร์ด', 'ตำแหน่งเดิม', list(devices), editable=False)
            if not ok:
                return
            device = devices[label]
        else:
            device = next((row for row in devices.values() if row['id'] == identifier), None)
            if device is None:
                raise ValueError('ไม่พบ ID นี้ในผังที่กำลังรับ BLE')
        candidates = [d['mac'] for d in self.state['candidates']
                      if d['role'] == device['role'] and time.monotonic()-d['seen_at'] < 12]
        if not candidates:
            raise ValueError('ยังไม่พบ MAC ใหม่ที่มีบทบาทตรงกัน เปิดบอร์ดที่เตรียมช่องและ Session ตรงกับคลัสเตอร์')
        mac, ok = W.QInputDialog.getItem(self, 'ลงทะเบียน MAC ใหม่', 'บอร์ดที่เพิ่งตรวจพบ', candidates, editable=False)
        if not ok:
            return
        text = f'{device["id"]}: {device["mac"]} → {mac}'
        if device['role'] != 'tag':
            text += '\nยืนยันว่าพิกัดเสาอากาศอยู่ที่จุดเดิมและเตรียมช่อง/Session ตรงกับคลัสเตอร์แล้ว ค่า AoA ของบอร์ดใหม่ต้องสอบเทียบแยก'
        if device['role'] == 'master':
            text += '\nยืนยันว่า Master เดิมหยุดส่งสัญญาณ และ Slave ถูกตั้งให้รับ SYNC จาก Master ใหม่'
        if W.QMessageBox.question(self, 'ยืนยันเปลี่ยนบอร์ดเฉพาะจุด', text) == W.QMessageBox.Yes:
            self.session.command('replace', device_id=device['id'], mac=mac,
                                 location_confirmed=True, old_master_off=device['role'] == 'master')

    def stop(self):
        if self.replay_stop:
            self.replay_stop.set()
        if self.session:
            self.session.close()

    def _change_view(self, _index):
        self.map.three = self.view_mode.currentData()
        self.map.update()

    def _motion_mode(self, checked):
        if self.session and self.session.active:
            self.owner.guard(lambda: self.session.command('monitor',enabled=checked))

    def _change_mode(self, _index):
        if self.session and self.session.active:
            self.owner.guard(lambda: self.session.command('mode', mode=self.mode.currentData()))
        self._draw()

    def _set_fields(self, cfg):
        self.base_config = cfg
        for field, spin in self.fields.items():
            spin.setValue(getattr(cfg, field))
        self._update_graph()
        self._draw()

    def _current_window(self):
        values = {key: field.value() for key, field in self.fields.items()}
        duration = values['window_duration_s']
        grace = values['window_close_grace_s']
        return replace(
            self.base_config, **values,
            buffer_retention_s=max(self.base_config.buffer_retention_s, duration + grace + 2),
            max_publish_position_age_s=max(self.base_config.max_publish_position_age_s,
                                           values['lookahead_s'] + grace + 1),
        ).validate()

    def _update_graph(self, _value=None):
        if not hasattr(self, 'timeline') or len(self.fields) != 4:
            return
        try:
            self.timeline.config = self._current_window()
        except ValueError as error:
            self.timeline.setToolTip(str(error))
            return
        self.timeline.setToolTip('จุดดำคือ BLINK ที่จัดเข้ากรอบล่าสุดตามเวลา RF ที่ชดเชยแล้ว')
        self.timeline.update()

    def apply_window(self):
        values = self._current_window().to_dict()
        if self.session and self.session.active:
            self.session.command('window', settings=values)
        elif self.replay_path:
            self.window_override = values
            self._run_replay(self.replay_path)
        elif self.settings:
            settings = deepcopy(self.settings)
            fleet = Fleet(settings)
            fleet.set_window(values)
            self._use_settings(fleet.settings)

    def show_state(self, state):
        self.state = state
        if not state['replay']:
            self.settings = state['config']
        tags = [t['id'] for t in state['config']['tags']]
        if tags != [self.tag.itemText(i) for i in range(self.tag.count())]:
            current = self.tag.currentText()
            self.tag.clear()
            self.tag.addItems(tags)
            if current in tags:
                self.tag.setCurrentText(current)
        radio = {(r['anchor_id'], r['peer_id']): r for r in state.get('rf_links', [])}
        shared = state['config'].get('shared_anchors', [])
        lines = []
        self.devices.setRowCount(len(state['devices']))
        for index, row in enumerate(state['devices']):
            status = row['state']
            if stats := row.get('blink_health'):
                age = max(0., state['now'] - stats['last_time'])
                status += f" · #{stats['frame']} · {age:.1f} s · เริ่มนับใหม่ {stats['rollbacks']} ครั้ง"
            for cid, clock in row.get('clocks', {}).items():
                master = clock['master']
                link = radio.get((row['id'], master))
                received = str(link['count']) if link else '0'
                if link and link['age_s'] > 2.5:
                    received += ' ขาดช่วง'
                elif link and link['tx_bits'] != 64:
                    received += ' รอ TX 64-bit'
                if 'ready' in clock:
                    received += ' ✓' if clock['ready'] else ' รอปรับเวลา'
                status += f' · {master} {received}'
            if row['id'] in shared:
                lines.append(f'{row["id"]}  {status}')
            for column, value in enumerate((row['id'], row['cluster_id'], row['role'], row['mac'], status)):
                item = self.devices.item(index, column)
                if item is None:
                    item = W.QTableWidgetItem()
                    self.devices.setItem(index, column, item)
                if item.text() != value:
                    item.setText(value)
        if shared:
            required = [(d['id'], c['master']) for d in state['devices'] if d['id'] in shared
                        for c in d.get('clocks', {}).values()]
            if required:
                valid = sum(bool(radio.get(key, {}).get('fresh')) for key in required)
                lines.insert(0, f'รับล่าสุด {valid}/{len(required)} คู่')
            for tag in tags:
                receivers = [aid for aid in shared if (aid, tag) in radio and radio[aid, tag]['fresh']]
                lines.append(f'{tag} BLINK  ' + (', '.join(receivers) or 'รอข้อมูล'))
        self.rf_status.setVisible(bool(shared))
        label = 'ตรวจ RF · SYNC แยกตาม Master' if state.get('rf_only') else 'SYNC แยกตาม Master'
        self.rf_status.setText(label + '  ·  ' + ('    |    '.join(lines) or 'รอข้อมูลจาก Anchor'))
        log = '\n'.join(f'{row["time"][11:23]}  {row["kind"]}  '
                        + ' · '.join(str(row[k]) for k in ('anchor_id','device_id','tag_id','cluster_id',
                                                          'mac','reason') if row.get(k))
                        for row in state['events'][-30:])
        if state.get('queue_dropped'):
            log += f'\nBLE queue dropped: {state["queue_dropped"]}'
        if self.log.toPlainText() != log:
            self.log.setPlainText(log)
            self.log.verticalScrollBar().setValue(self.log.verticalScrollBar().maximum())
        self._draw()
        self.devices_changed.emit()

    def _draw(self):
        if not self.state or not hasattr(self, 'map'):
            return
        state, tag, mode = self.state, self.tag.currentText(), self.mode.currentData()
        self.map.state, self.map.tag, self.map.mode = state, tag, mode
        self.map.tracks = {(row['tag_id'], row['algorithm']): [point['xyz'] for point in row['points']]
                           for row in state['trajectories']}
        self.map.update()
        display = [row for row in state['fixes'] if (mode=='compare' or row['algorithm']==mode)]
        ids = [item['id'] for item in state.get('config',{}).get('tags',[])]
        self.track_info.setText('   ·   '.join(
            tid+' '+(' / '.join(('T' if row['algorithm']=='tdoa' else 'H')+('~' if row.get('monitor_estimate')else '') for row in display if row['tag_id']==tid) or 'รอสัญญาณ')
            for tid in ids) + ('   |   ~ ประมาณ · RTLS ใช้ TDoA เมื่อเปรียบเทียบ' if mode=='compare' else ''))
        rows = [row for row in state['fixes'] if row['tag_id'] == tag and (mode == 'compare' or mode == row['algorithm'])]
        self.metrics.setText('\n'.join(
            f'{ALGORITHMS[row["algorithm"]]} · {row["cluster_id"]} · XYZ {", ".join(f"{v:.2f}" for v in row["xyz"])} m · '
            f'ความไม่แน่นอน {row["accuracy_m"]:.2f} m · อายุ {row["age_s"]:.2f} s'
            for row in rows) or 'รอผลพิกัดที่ผ่านเกณฑ์สำหรับ Tag นี้')
        windows = [row for row in state['windows'] if row['tag_id'] == tag
                   and (mode == 'compare' or row['algorithm'] == mode)]
        fitted = next((window for row in rows for window in windows
                       if row['algorithm'] == window['algorithm'] and row['cluster_id'] == window['cluster_id']), None)
        chosen = fitted or (windows[0] if windows else {})
        settings = self.timeline.config
        match = all(abs(getattr(settings, field) - chosen.get(field, -1)) < .001 for field in self.fields)
        self.timeline.samples = chosen.get('blink_offsets_s', []) if match else []
        self.timeline.update()
        summary = '\n'.join(f'{row["cluster_id"]} · {ALGORITHMS[row["algorithm"]]} · '
                            f'{row["solution_status"]} · {row.get("reason_code", "")} '
                            f'· {row.get("received_blinks", 0)} BLINK · '
                            f'รอจริง {row.get("state_to_close_s", 0):.2f} s'
                            + (f' · คำนวณ {row["local_compute_ms"]:.1f} ms' if 'local_compute_ms' in row else '')
                            for row in windows)
        self.window_summary.setText('โหมดตรวจ RF' if state.get('rf_only') else summary or 'รอหน้าต่างข้อมูลชุดแรก')
        if mode != 'tdoa' and state.get('config'):
            ready = sorted({a['id'] for g in state['config']['clusters']for a in g['profile']['anchors']
                            if a.get('aoa_verified')})
            if not ready and not state.get('rf_only'):
                self.metrics.setText(self.metrics.text()+' · ใช้ TDoA ได้ทันทีเมื่อเวลาและเฟรมครบ ส่วนมุม AoA ยังไม่ผ่านการสอบเทียบ')
        if state.get('routing_estimates'):
            lines = [f"{r['tag_id']} · {ALGORITHMS[r['algorithm']]} · X {r['xyz'][0]:.2f}  Y {r['xyz'][1]:.2f}  Z {r['xyz'][2]:.2f} m · "
                     + ('~ ประมาณ' if r.get('monitor_estimate')else 'ผ่านเกณฑ์')
                     + f" · {r['age_s']:.1f} s · {r.get('num_tdoa_pairs',r.get('num_independent_tdoa_used',0))} TDoA"
                     + (f" · AoA {','.join(r.get('aoa_anchors',[])) or len(r.get('aoa_used',[]))}" if r['algorithm']=='hybrid' else '')
                     for r in state['fixes'] if mode=='compare' or mode==r['algorithm']]
            self.metrics.setText('   /   '.join(lines) or 'รอ BLINK ที่เทียบเวลาได้จากหลาย Anchor')
            reasons = [r['tag_id'] + ' · ' + ALGORITHMS[r['algorithm']] + ' · ' + r['reason']
                       for r in state.get('monitor_issues', [])
                       if mode == 'compare' or r['algorithm'] == mode]
            if reasons:
                self.metrics.setText(self.metrics.text() + '\n' + '\n'.join(reasons))
