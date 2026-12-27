"""Workspace pages sharing the live fleet and its isolated offline snapshot."""
import json

from PySide6 import QtCore as C, QtWidgets as W

from copy import deepcopy
from .fleet import Fleet, physical_anchors
from .models import save_new


def table(owner, headings, height=220):
    grid = W.QTableWidget(0, len(headings))
    owner.table_style(grid, 36)
    grid.setHorizontalHeaderLabels(headings)
    grid.setHorizontalScrollMode(W.QAbstractItemView.ScrollPerPixel)
    grid.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
    grid.setSelectionMode(W.QAbstractItemView.SingleSelection)
    grid.horizontalHeader().setSectionResizeMode(W.QHeaderView.ResizeToContents)
    grid.horizontalHeader().setStretchLastSection(True)
    grid.setMinimumHeight(height)
    return grid


def populate(grid, records):
    grid.setRowCount(len(records))
    for i, row in enumerate(records):
        for j, value in enumerate(row):
            item = grid.item(i, j)
            if item is None:
                item = W.QTableWidgetItem()
                grid.setItem(i, j, item)
            if item.text() != str(value):
                item.setText(str(value))


def read_layout(cfg):
    if not cfg:
        return [], [], []
    anchors = physical_anchors(cfg)
    return anchors, cfg['clusters'], cfg['tags']


def layout_summary(cfg):
    anchors, clusters, tags = read_layout(cfg)
    if not clusters:
        return 'เปิดผังอุปกรณ์หรือสร้างผังที่หน้า 01'
    return f'{len(clusters)} คลัสเตอร์  ·  {len(anchors)} Anchor  ·  {len(tags)} Tag'


class FleetPages:
    """Only the active acquisition owns BLE, recording and window settings."""

    def __init__(self, owner):
        self.owner = owner
        self.view = owner.cluster_view
        self.scan_results = {}
        self._layout = object()
        self._cache = {}
        self._last_closed = object()
        self._last_record = None
        self._final_results = {}
        self._radio()
        self._survey()
        self._sessions()
        self.cloud_scope = W.QLabel()
        self.cloud_scope.setWordWrap(True)
        self.sent_status = W.QLabel()
        self.sent_status.setWordWrap(True)
        owner.cloud_widget.layout().insertWidget(0,self.sent_status)
        self.cloud_scope.setTextFormat(C.Qt.PlainText)
        owner.cloud_widget.layout().insertWidget(0, self.cloud_scope)
        self.view.devices_changed.connect(self.refresh)
        self.view.timer.timeout.connect(self.refresh)
        self.cloud_scope.setObjectName('BodyText')
        owner.fleet_legacy_toggle.toggled.connect(self.cloud_scope.setHidden)
        owner.fleet_legacy_toggle.toggled.connect(lambda _: owner.navigate(owner.navigation.currentRow()))
        self.refresh()

    def page(self, index):
        old = self.owner.panel_workspaces[index]
        page = W.QWidget()
        layout = W.QVBoxLayout(page)
        layout.setContentsMargins(0, 6, 0, 6)
        layout.setSpacing(12)
        old.parentWidget().layout().insertWidget(0, page, 1)
        old.hide()
        self.owner.fleet_legacy_toggle.toggled.connect(old.setVisible)
        self.owner.fleet_legacy_toggle.toggled.connect(page.setHidden)
        return layout

    def actions(self, parent, *items):
        row = W.QHBoxLayout()
        parent.addLayout(row)
        buttons = [self.owner.button(text, fn, row, 'primary' if i == 0 else None)
                   for i, (text, fn) in enumerate(items)]
        row.addStretch()
        return buttons

    def visualize(self):
        self.owner.fleet_devices._open_visualization()

    def _radio(self):
        layout = self.page(1)
        self.radio_status = self.owner.label('', layout)
        self.radio_status.setTextFormat(C.Qt.PlainText)
        self.receive, self.scan, self.swap, _ = self.actions(
            layout, ('เชื่อม BLE / บันทึก', self.view.toggle_live),
            ('สแกน Anchor ตามผัง', self.owner.scan_ble), ('เปลี่ยนบอร์ด', self.view.replace_device),
            ('ดูตำแหน่งสด', self.visualize))
        self.scan_note = self.owner.label('สแกนเทียบ UWB MAC จากผัง หรือเริ่มรับ BLE ได้ทันที · Tag ตรวจจาก BLINK ผ่าน Anchor', layout)
        self.radios = table(self.owner, ['Anchor', 'คลัสเตอร์', 'บทบาท', 'UWB MAC', 'BLE / RSSI', 'สถานะ', 'SYNC ตาม Master'])
        layout.addWidget(self.radios, 2)
        self.tags = table(self.owner, ['Tag', 'UWB MAC', 'เฟรมล่าสุด', 'เริ่มนับใหม่', 'ขาดช่วงสูงสุด', 'รับล่าสุด', 'Anchor ใน 3 วินาที'], 120)
        layout.addWidget(self.tags, 1)
        self.owner.label('เลขเฟรมย้อนกลับเป็นข้อมูลที่รับจาก Tag · หากไฟจาก Power Bank ดับ ให้ใช้ USB ที่จ่ายไฟต่อเนื่อง แล้วดูว่าเลขเฟรมเพิ่มต่อเนื่องหรือไม่', layout)

    def scan_done(self, values):
        self.scan_results = {d['mac'].upper(): d for d in values}
        anchors, _, _ = read_layout(self.view.settings)
        matched = sum(a['mac'].upper() in self.scan_results for _, a in anchors)
        other = [d['mac'] for d in values if all(a['mac'].upper() != d['mac'].upper() for _, a in anchors)]
        info = ' · นอกผัง ' + ', '.join(other) if other else ''
        self.scan_note.setText(f'พบ {matched}/{len(anchors)} Anchor ตามผัง{info}')
        self.refresh()

    def _survey(self):
        layout = self.page(2)
        self.room = self.owner.label('', layout)
        self.room.setTextFormat(C.Qt.PlainText)
        self.measure, self.open_layout, self.save, _ = self.actions(
            layout, ('ใส่พิกัดสำรวจ', self.owner.fleet_devices._measure),
            ('เปิดผังอุปกรณ์', self.view.load_profile), ('บันทึกผัง', self.view.save_settings),
            ('ดูแผนที่', self.visualize))
        self.skip_angles = self.owner.button('ข้ามการสอบเทียบมุม ไปหน้า 04 ด้วย TDoA', self.skip_calibration, layout, 'primary')
        self.edit_orientation = W.QPushButton('แก้มุมติดตั้งของ Anchor ที่เลือก')
        self.edit_orientation.clicked.connect(lambda: self.owner.guard(self.edit_angle))
        row = W.QHBoxLayout()
        row.addWidget(self.edit_orientation)
        self.calibrate = self.owner.button('สอบเทียบ AoA จาก BLINK จริง',self.survey_angles,row,'primary')
        layout.addLayout(row)
        self.geometry = table(self.owner, ['Anchor', 'คลัสเตอร์', 'บทบาท', 'X (m)', 'Y (m)', 'Z (m)',
                                           'Yaw °', 'Pitch °', 'Roll °', 'AoA'], 270)
        layout.addWidget(self.geometry, 1)
        self.survey_note = self.owner.label('', layout)
        self.owner.label('ถ้าบันทึกพิกัด Anchor แล้ว ข้ามการสอบเทียบมุมได้ทันที · TDoA ใช้เวลา ส่วน Timestamp + AoA ใช้มุมที่ผ่านเกณฑ์ร่วมด้วย', layout)

    def skip_calibration(self):
        self.view.mode.setCurrentIndex(self.view.mode.findData('tdoa'))
        self.visualize()

    def survey_angles(self):
        from .fleet_calibration import apply_calibration, fit_reference_angles
        from pathlib import Path
        if not self.calibrate.isEnabled() or self.owner.cluster_acquiring() or self.owner.cloud:
            raise ValueError('หยุด BLE และตัด RTLS ก่อนสอบเทียบ')
        file,_ = W.QFileDialog.getOpenFileName(self.geometry,'เลือกไฟล์จากการสำรวจจริง',
                                               str(self.owner.root/'data'/'sessions'),'BLE (*.jsonl)')
        if not file:
            return
        dialog = W.QDialog(self.geometry)
        dialog.setWindowTitle('สอบเทียบ Azimuth / Elevation · '+Path(file).name)
        dialog.resize(760,435)
        box = W.QVBoxLayout(dialog)
        inverted = self.view.settings.get('room',{}).get('display_transform')=='X=x, Y=-y, Z=z'
        direction = 'Y บวกลงตามแผนผัง' if inverted else 'แกนโปรไฟล์จริง'
        self.owner.label('ใช้จุดฝึกอย่างน้อย 3 จุดและจุดตรวจแยก 1 จุด · ระบุ Tag เวลาเริ่มและสิ้นสุดจากต้นไฟล์ (s) พร้อมพิกัดเป็นเมตร · '+direction,box)
        grid = W.QTableWidget(0,7)
        grid.setHorizontalHeaderLabels(['Tag','เริ่ม (s)','สิ้นสุด (s)','X','Y','Z','ชุดข้อมูล'])
        grid.horizontalHeader().setSectionResizeMode(W.QHeaderView.Stretch)
        box.addWidget(grid)
        def add(check=False):
            i = grid.rowCount()
            grid.insertRow(i)
            tid = W.QComboBox()
            tid.addItems([t['id']for t in self.view.settings['tags']])
            grid.setCellWidget(i,0,tid)
            for col in range(1,6):
                grid.setItem(i,col,W.QTableWidgetItem(''))
            usage = W.QComboBox()
            usage.addItems(['ฝึก','ตรวจ'])
            usage.setCurrentIndex(int(check))
            grid.setCellWidget(i,6,usage)
        for i in range(4):
            add(i==3)
        self.actions(box,('เพิ่มจุด',lambda:add(False)),
                     ('ลบแถวที่เลือก',lambda:grid.removeRow(grid.currentRow())))
        controls = W.QDialogButtonBox(W.QDialogButtonBox.Ok|W.QDialogButtonBox.Cancel)
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        box.addWidget(controls)
        if dialog.exec()!=W.QDialog.Accepted:
            return
        refs = []
        for i in range(grid.rowCount()):
            start,end,x,y,z = [float(grid.item(i,j).text()) for j in range(1,6)]
            refs.append(dict(tag_id=grid.cellWidget(i,0).currentText(),start_s=start,end_s=end,
                             xyz=[x,-y if inverted else y,z],holdout=bool(grid.cellWidget(i,6).currentIndex())))
        original = deepcopy(self.view.settings)
        def review(evidence):
            lines = [f"{aid} · ฝึก {r['training']} · ตรวจ {r['validation']} · {r['reason']}"+
                     (f" · ตรวจคลาดเคลื่อน {r['validation_max_deg']:.1f}°" if 'validation_max_deg' in r else '')
                     for aid,r in evidence.items()]
            if not any(r['verified'] for r in evidence.values()):
                self.survey_note.setText(chr(10).join(lines))
                return
            if W.QMessageBox.question(self.geometry,'ใช้เฉพาะมุมที่ตรวจผ่านในผังใหม่',
                                     chr(10).join(lines)) != W.QMessageBox.Yes:
                return
            if self.view.settings!=original or self.owner.cloud or self.owner.cluster_acquiring() or self.view.state.get('replay'):
                raise ValueError('ผังหรือการเชื่อมต่อเปลี่ยนระหว่างสอบเทียบ')
            fitted = apply_calibration(original,evidence,file,refs)
            save_new(self.owner.root/'data'/'fleet','fleet',fitted)
            self.view._use_settings(fitted)
            self.survey_note.setText(chr(10).join(lines))
        self.owner.job(lambda: fit_reference_angles(original,file,refs),review)

    def edit_angle(self):
        if not self.edit_orientation.isEnabled() or self.owner.cluster_acquiring() or self.owner.cloud:
            raise ValueError('หยุด BLE และตัด RTLS ก่อนปรับผัง')
        index = self.geometry.currentRow()
        if not 0 <= index < len(self.anchors):
            raise ValueError('เลือก Anchor ที่ต้องการแก้ไขในตาราง')
        _, board = self.anchors[index]
        dialog = W.QDialog(self.geometry)
        dialog.setWindowTitle('มุมติดตั้ง · '+board['id'])
        layout = W.QFormLayout(dialog)
        inputs = {}
        for key in ('yaw','pitch','roll'):
            field = W.QDoubleSpinBox()
            field.setRange(-360,360)
            field.setDecimals(4)
            field.setValue(board.get(key,0))
            field.setSuffix(' °')
            layout.addRow(key.title(),field)
            inputs[key] = field
        note = W.QLabel('Yaw วัดจาก +X ไปทาง +Y ในแกนคำนวณ · เปลี่ยนมุมแล้วต้องตรวจสอบ AoA ใหม่ทั้งสองคลัสเตอร์ที่ใช้บอร์ดนี้')
        note.setWordWrap(True)
        layout.addRow(note)
        controls = W.QDialogButtonBox(W.QDialogButtonBox.Save | W.QDialogButtonBox.Cancel)
        controls.accepted.connect(dialog.accept)
        controls.rejected.connect(dialog.reject)
        layout.addRow(controls)
        dialog.resize(490,260)
        if dialog.exec() != W.QDialog.Accepted:
            return
        values = {k:field.value() for k,field in inputs.items()}
        if all(values[k] == board.get(k,0.) for k in values):
            return
        updated = deepcopy(self.view.settings)
        for cluster in updated['clusters']:
            for a in cluster['profile']['anchors']:
                if a['id'] == board['id']:
                    a.update(values, aoa_verified=False)
        for entry in updated.get('physical_registry', []):
            if entry.get('name') == board['id']:
                entry.update(azimuth_deg=values['yaw'], aim_reference=None, bearing_to_reference_deg=None)
        updated = Fleet(updated).settings
        path = save_new(self.owner.root/'data'/'fleet','fleet',updated)
        self.view._use_settings(updated)
        self.view.status.setText('บันทึกมุมติดตั้งแล้ว · '+path.name)

    def test_position(self):
        from .reference_test import read_stationary, reference_test
        index = self.files.currentRow()
        if not self.reference.isEnabled() or self.owner.cloud or self.owner.cluster_acquiring() or not 0 <= index < len(self.paths):
            raise ValueError('หยุดคลัสเตอร์ ตัดการส่ง RTLS แล้วเลือกไฟล์อ้างอิง')
        file = self.paths[index]
        measured = deepcopy(self.view.settings)
        dlg = W.QDialog(self.files)
        dlg.setWindowTitle('เทียบสองวิธีในช่วง Tag หยุดนิ่ง · '+file.name)
        form = W.QFormLayout(dlg)
        help_text = W.QLabel('ใช้เวลาเริ่มและเวลาจบจากต้นไฟล์ หน่วยวินาที · คำนวณตำแหน่งคงที่เฉพาะรอบนี้ ด้วยมุมที่สอบเทียบในผังที่เปิดอยู่')
        help_text.setWordWrap(True)
        form.addRow(help_text)
        fields = []
        for label,value in [('เริ่ม (s)',30),('จบ (s)',60)]:
            box = W.QDoubleSpinBox()
            box.setRange(0,86400.)
            box.setDecimals(2)
            box.setValue(value)
            fields.append(box)
            form.addRow(label,box)
        ok = W.QDialogButtonBox(W.QDialogButtonBox.Ok|W.QDialogButtonBox.Cancel)
        form.addRow(ok)
        ok.accepted.connect(dlg.accept)
        ok.rejected.connect(dlg.reject)
        dlg.resize(515,230)
        if dlg.exec()!=W.QDialog.Accepted:
            return
        first,last=[f.value()for f in fields]
        def work():
            data=read_stationary(file,measured,first,last)
            return [reference_test(measured,data,first,last,t['id'])for t in measured['tags']]
        def finish(reports):
            evidence = dict(recording=file.name, method='offline_static_3d', reports=reports)
            result=save_new(self.owner.root/'data'/'survey-results','stationary',evidence)
            lines=[]
            for report in reports:
                for method,r in report['results'].items():
                    label = 'TDoA + AoA' if method=='hybrid' else 'TDoA'
                    notes = (f"X {r['x_m']:.3f}   Y {r['y_m']:.3f}   Z {r['z_m']:.3f} m" if 'x_m' in r
                             else r['reason_code'])
                    lines.append(f"{report['tag']} · {label} · {notes} · TDoA {r.get('num_independent_tdoa_used',0)} · AoA {len(r.get('aoa_used',[]))}")
            W.QMessageBox.information(self.files,'ตรวจจุดนิ่ง 3D · พิกัดแกนคำนวณ · ไม่ส่ง Cloud',
                                      chr(10).join(lines)+chr(10)+str(result))
        self.owner.job(work,finish)

    def _sessions(self):
        layout = self.page(5)
        self.record_status = self.owner.label('', layout)
        self.record_status.setTextInteractionFlags(C.Qt.TextSelectableByMouse)
        self.open_session, self.replay, self.cancel, self.restore, _ = self.actions(
            layout, ('เล่นไฟล์ที่เลือก', self.play_selected), ('เปิด JSONL อื่น', self.view.open_recording),
            ('หยุด Replay', self.view.stop), ('กลับผังจริง', self.return_live),
            ('โฟลเดอร์ข้อมูล', self.open_folder))
        self.files = table(self.owner, ['วันที่บันทึก', 'คลัสเตอร์', 'Anchor', 'Tag', 'ขนาด', 'ชื่อไฟล์'], 205)
        layout.addWidget(self.files, 2)
        self.files.cellDoubleClicked.connect(lambda *_: self.owner.guard(self.play_selected))
        self.reference = W.QPushButton('วัดจุดนิ่ง · TDoA / TDoA + AoA')
        self.reference.clicked.connect(lambda: self.owner.guard(self.test_position))
        self.reference.setToolTip('คำนวณจากบันทึกจริงในผังเดิมโดยใช้ผังสอบเทียบที่เปิดอยู่ · ผลทดสอบแยกจาก Cloud')
        layout.addWidget(self.reference)
        self.reasons = table(self.owner, ['คลัสเตอร์', 'Tag', 'วิธี', 'BLINK', 'ผลหน้าต่างล่าสุด'], 155)
        layout.addWidget(self.reasons, 1)
        self.session_tags = table(self.owner, ['Tag','เฟรมล่าสุด','เลขเฟรมย้อนกลับ','ขาดช่วงสูงสุด','สถานะ'], 118)
        layout.addWidget(self.session_tags)
        self.owner.label('Replay ใช้ผังจากไฟล์ คำนวณในเครื่องเท่านั้น · ปรับ W / S / F / G และดูตำแหน่ง ในหน้า 04', layout)
        self.paths = []
        self.reload, = self.actions(layout, ('อ่านรายการใหม่', self.list_files))
        self.list_files()

    def open_folder(self):
        import os
        folder = self.owner.root / 'data' / 'sessions'
        folder.mkdir(parents=True, exist_ok=True)
        os.startfile(str(folder))

    def list_files(self):
        folder = self.owner.root / 'data' / 'sessions'
        current = self.files.currentRow()
        selected = self.paths[current] if 0 <= current < len(self.paths) else None
        self.paths = sorted(folder.glob('*.jsonl'), reverse=True)
        records = []
        for p in self.paths:
            try:
                key = (p, p.stat().st_size)
                if key in self._cache:
                    records.append(self._cache[key])
                    continue
                with p.open(encoding='utf-8-sig') as src:
                    row = json.loads(src.readline(2**20))
                data = row['data']
                if 'fleet' in data:
                    anchors, clusters, tags = read_layout(data['fleet'])
                    counts = len(clusters), len(anchors), len(tags)
                else:
                    counts = 1, len(data['profile']['anchors']), 1
                records.append([row['recorded_utc'][:19].replace('T',' ')+' UTC', *counts,
                                f'{p.stat().st_size/1048576:.1f} MB', p.name])
                self._cache[key] = records[-1]
            except (OSError, TypeError, ValueError, KeyError, AttributeError):
                records.append(['อ่านส่วนหัวไม่ได้', '—', '—', '—', '—', p.name])
        populate(self.files, records)
        if records:
            self.files.selectRow(self.paths.index(selected) if selected in self.paths else 0)

    def play_selected(self):
        i = self.files.currentRow()
        if not self.view.replay.isEnabled() or self.owner.cloud or self.owner.cluster_acquiring() or not 0 <= i < len(self.paths):
            raise ValueError('เลือกไฟล์หลังหยุด BLE และตัดการเชื่อมต่อ RTLS ก่อน Replay')
        self.view.window_override = None
        self.view._run_replay(self.paths[i])
        self.visualize()

    def return_live(self):
        if self.view.replay_stop is not None or self.owner.cloud or self.owner.cluster_acquiring():
            return
        if self.view.settings:
            self.view._use_settings(self.view.settings)
            self.view.status.setText('กลับผังจริงแล้ว · พร้อมเริ่ม BLE')
        else:
            self.view.replay_path = self.view.recording = self.view.window_override = None
            self.view.state = {}
            self.view.map.state = {}
            self.view.map.tracks = {}
            self.view.metrics.clear()
            self.view.window_summary.clear()
            self.view.rf_status.hide()
            self.view.log.clear()
            self.view.map.update()
            self.view.devices.setRowCount(0)
            self.view.tag.clear()
            self.view.status.setText('เปิดผังจริงก่อนเริ่ม BLE')
            self.view.devices_changed.emit()
        self.view._controls()
        self.refresh()

    def refresh(self):
        view, owner = self.view, self.owner
        state = view.state
        replay = state.get('replay', False) or view.replay_stop is not None
        active = owner.cluster_acquiring()
        cfg = state.get('config') if replay else view.settings
        title = 'Replay' if replay else 'BLE' if active else 'ผังอุปกรณ์'
        if cfg != self._layout:
            self._layout = deepcopy(cfg)
            self.scan_results.clear()
            self.anchors, clusters, self.tag_rows = read_layout(cfg)
            self.heading = layout_summary(cfg)
            self._show_survey(cfg, clusters)
        anchors = self.anchors
        devices = {d['id']: d for d in state.get('devices', [])}
        online = sum(devices.get(a['id'], {}).get('state') == 'connected' for _, a in anchors)
        summary = title + '   /   ' + self.heading
        if active:
            summary += f'   ·   BLE {online}/{len(anchors)}'
        self.radio_status.setText(summary)
        self.owner.fleet_legacy_toggle.setEnabled(not (active or replay or owner.controller or owner.busy or owner.cloud))
        self.owner.cluster_toggle.setEnabled(not (active or replay or owner.controller or owner.busy or owner.cloud))
        if not owner.fleet_legacy_toggle.isChecked():
            owner.cluster_toggle.hide()
        owner.hardware_label.setText(f'{len(anchors)} × Type2BP\n{len(self.tag_rows)} × Type2DK')
        if not owner.controller and not owner.fleet_legacy_toggle.isChecked():
            badge = owner.hardware_badge
            badge.setText(f'BLE {online}/{len(anchors)}' if active else 'Replay · Offline' if replay else owner.tr('Hardware offline'))
            if bool(active and online) != badge.property('active'):
                badge.setProperty('active', bool(active and online))
                badge.style().unpolish(badge)
                badge.style().polish(badge)
        self.receive.setText(view.live.text())
        if not active and view.session and getattr(view.session, 'stop', None) and view.session.stop.is_set() and view.replay_path is None:
            self.radio_status.setText(summary + '   ·   จบรอบ BLE · ตารางแสดงข้อมูลครั้งสุดท้าย')
        self.receive.setEnabled(active or (view.live.isEnabled() and not owner.controller and not owner.busy))
        self.swap.setEnabled(view.swap.isEnabled())
        self.scan.setEnabled(bool(anchors) and not (active or replay or owner.busy or owner.controller))
        self.measure.setEnabled(bool(cfg) and view.preparing and not replay and view.load.isEnabled())
        self.measure.setVisible(view.preparing and not replay)
        self.open_layout.setEnabled(view.load.isEnabled())
        self.edit_orientation.setEnabled(bool(anchors) and not view.preparing and not replay and view.load.isEnabled()
                                         and not any(c['profile'].get('alignment') for c in (cfg or {}).get('clusters', [])))
        self.calibrate.setEnabled(self.edit_orientation.isEnabled())
        self.save.setEnabled(view.save.isEnabled() and not replay)
        self.open_session.setEnabled(bool(self.paths) and view.replay.isEnabled())
        self.replay.setEnabled(view.replay.isEnabled())
        self.reference.setEnabled(self.open_session.isEnabled() and not replay and bool(cfg)
                                  and not view.preparing and not owner.controller)
        self.cancel.setEnabled(view.replay_stop is not None)
        self.restore.setEnabled(replay and view.replay_stop is None and not owner.cloud and not active)
        layout = view.settings or {}
        self.cloud_scope.setText('RTLS   /   '+layout_summary(layout)+'   ·   '+
                                 '   |   '.join(c['id']+' · '+', '.join(a['id'] for a in c['profile']['anchors'])
                                               for c in layout.get('clusters', []))+
                                 '   ·   '+', '.join(t['id'] for t in layout.get('tags', [])))
        acks=getattr(owner.cloud,'position_acks',{})
        if not owner.fleet_legacy_toggle.isChecked():
            stats = '   /   '.join(t['id']+'  ·  ACK '+str(acks.get(t['mac'].upper(),0))for t in layout.get('tags',[]))
            primary = 'Timestamp + AoA' if view.mode.currentData()=='hybrid' else 'Timestamp (TDoA)'
            self.sent_status.setText('RTLS  ·  '+primary+'   |   '+stats+'   ·   '+('XYZ ประมาณ · Z คำนวณจากข้อมูล 3D' if view.monitor.isChecked() else 'เฉพาะพิกัดผ่านเกณฑ์'))
        else:
            self.sent_status.clear()
        if owner.navigation.currentRow() in (1, 5):
            self.show_radio(devices, state, active, replay)
        if self._last_record != view.recording:
            self._final_results.clear()
            self._last_record = view.recording
            self._last_closed = object()
        if state.get('windows'):
            self._final_results = {(r['cluster_id'],r['tag_id'],r['algorithm']):r for r in state['windows']}
        elif not state.get('observations'):
            self._final_results.clear()
        if owner.navigation.currentRow() == 5:
            path = view.recording
            if path != self._last_closed:
                self.list_files()
                self._last_closed = path
            self.record_status.setText(f'{summary}   ·   RF {state.get("observations",0):,}   ·   '
                                       f'พิกัดผ่านเกณฑ์ {state.get("accepted_fixes",0):,}\n{path or "เลือกไฟล์เพื่อเล่นซ้ำ"}')
            populate(self.reasons, [(w['cluster_id'], w['tag_id'], w['algorithm'], w.get('received_blinks',0),
                                      self.describe(w)) for w in self._final_results.values()])

    def describe(self, window):
        code = window.get('reason_code')
        if not code:
            return window.get('solution_status','—')
        return {
            'insufficient_constraints':'ข้อมูลเวลาไม่พอ · ตรวจ BLINK และ SYNC',
            'insufficient_aoa':'ไม่มีมุมที่สอบเทียบและผ่าน FoM',
            'compute_budget':'เกินเวลาคำนวณ',
            'no_convergence':'หาคำตอบไม่สำเร็จ',
            'poor_geometry':'รูปทรงการวัดไม่เหมาะสม',
            'high_uncertainty':'ความไม่แน่นอนสูง',
            'physical_baseline':'ผลต่างระยะทางเกินขอบเขต',
        }.get(code, code)

    def _show_survey(self, cfg, clusters):
        room = (cfg or {}).get('room', {})
        inverted = room.get('display_transform') == 'X=x, Y=-y, Z=z'
        direction = 'แกนผัง +Y ลง · Y ในตัวคำนวณ = −Y ในผัง' if inverted else 'พิกัดตามแกนของโปรไฟล์'
        origin = room.get('origin','')
        self.room.setText(f'{layout_summary(cfg)}   /   {direction}\n{origin}')
        data = []
        for groups, anchor in self.anchors:
            point = list(anchor.get('position') or [None]*3)
            if inverted and point[1] is not None:
                point[1] = -point[1] or 0.
            data.append([anchor['id'], ' / '.join(groups), anchor['role'].title(),
                         *('—' if n is None else f'{n:.3f}' for n in point),
                         *(anchor.get(k,0) for k in ('yaw','pitch','roll')),
                         'ยืนยันแล้ว' if anchor.get('aoa_verified') else 'เลือกสอบเทียบได้'])
        populate(self.geometry, data)
        self.survey_note.setText('\n'.join(
            f"{c['id']}  ·  {', '.join(a['id'] for a in c['profile']['anchors'])}  ·  "+
            ('ยืนยันพิกัดแล้ว' if c['profile'].get('survey_verified') else 'รอพิกัด') for c in clusters))

    def show_radio(self, devices, state, active, replay):
        rows = []
        for groups, a in self.anchors:
            info = devices.get(a['id'], {})
            scan = self.scan_results.get(a['mac'].upper()) if not replay else None
            rssi = '—' if not scan else str(scan['rssi']) + ' dBm'
            if scan and scan['role'] != a['role']:
                rssi += ' · บทบาทไม่ตรง'
            clocks = [c['master']+' '+('✓' if c.get('ready') else c.get('reason') or 'รอ SYNC')
                      for c in info.get('clocks',{}).values()]
            rows.append([a['id'], ' / '.join(groups), a['role'].title(), a['mac'], rssi,
                         info.get('state','—') if active or replay else 'พร้อมเชื่อม',
                         '  ·  '.join(clocks) if active or replay else '—'])
        populate(self.radios, rows)
        tags = []
        for t in self.tag_rows:
            tid = t['id']
            info = devices.get(tid,{})
            stats = info.get('blink_health', {})
            seen = stats.get('last_time')
            age = max(0., state.get('now',0)-seen) if seen is not None else None
            recent = [r['anchor_id'] for r in state.get('rf_links',[]) if r['peer_id']==tid and r['fresh']]
            tags.append([tid, t['mac'], stats.get('frame','—'), stats.get('rollbacks',0),
                         f"{stats.get('longest_gap_s',0):.1f} s" if stats else '—',
                         f'{age:.1f} s' if age is not None else 'รอ BLINK',
                         ', '.join(recent) if (replay or active) else 'จบรอบแล้ว' if stats else '—'])
        populate(self.tags, tags)
        populate(self.session_tags, [[row[0], row[2], row[3], row[4], devices.get(row[0],{}).get('state','—')] for row in tags])
