"""Device selection for the configured fleet and offline recordings."""
from copy import deepcopy

from PySide6 import QtCore as C, QtWidgets as W

from . import standalone_flashing
from .commissioning import measured_profile, new_draft, overlapping_draft, set_master
from .fleet import physical_anchors
from .fleet_flash import FleetFlash


class FleetDevices(W.QWidget):
    def __init__(self, owner, view):
        super().__init__()
        self.owner = owner
        self.view = view
        self.images = []
        self.flash_assets = None
        self.flash_states = {}
        self.rows = []
        self.rendered = None
        panel = W.QVBoxLayout(self)
        panel.setContentsMargins(0, 8, 0, 8)
        actions = W.QHBoxLayout()
        panel.addLayout(actions)
        self.create = self._button(actions, 'สร้างผังเตรียมบอร์ด', self._new_draft)
        self.load = self._button(actions, 'เปิดผังอุปกรณ์', view.load_profile)
        self.cluster = self._button(actions, 'เพิ่มคลัสเตอร์', lambda: view.load_profile(add=True))
        self.anchor = self._button(actions, 'เพิ่ม Anchor', self._add_anchor)
        self.tag = self._button(actions, 'เพิ่ม Tag', view.register_tag)
        self.save = self._button(actions, 'บันทึกผัง', view.save_settings)
        actions.addStretch()
        self._button(actions, 'ไปที่ Visualization', self._open_visualization)

        filters = W.QHBoxLayout()
        panel.addLayout(filters)
        filters.addWidget(W.QLabel('แหล่งข้อมูล'))
        self.source = W.QComboBox()
        filters.addWidget(self.source, 1)
        filters.addWidget(W.QLabel('คลัสเตอร์'))
        self.filter = W.QComboBox()
        filters.addWidget(self.filter, 1)
        self.search = W.QLineEdit()
        self.search.setPlaceholderText('ค้นหา ID หรือ MAC')
        filters.addWidget(self.search, 1)
        self.summary = W.QLabel()
        self.summary.setWordWrap(True)
        panel.addWidget(self.summary)
        self.table = W.QTableWidget(0, 6)
        self.table.setObjectName('FleetDeviceTable')
        self.table.setHorizontalHeaderLabels(['ID ติดตั้ง', 'คลัสเตอร์', 'บทบาท', 'UWB MAC',
                                              'สถานะ', 'Firmware ที่ตรงกับอุปกรณ์'])
        owner.table_style(self.table, 39)
        self.table.setSelectionMode(W.QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(W.QAbstractItemView.NoEditTriggers)
        self.table.setMinimumHeight(290)
        self.table.horizontalHeader().setSectionResizeMode(W.QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        panel.addWidget(self.table, 1)

        selected = W.QHBoxLayout()
        panel.addLayout(selected)
        self.selection = W.QLabel()
        self.selection.setWordWrap(True)
        selected.addWidget(self.selection, 1)
        self.edit = self._button(selected, 'แก้ ID / MAC', self._edit_draft_slot)
        self.survey = self._button(selected, 'ใส่พิกัดสำรวจ', self._measure)
        self.replace = self._button(selected, 'เปลี่ยนบอร์ดที่เลือก', self._replace)
        self._button(selected, 'โหลดรายการ Firmware ใหม่', self._load_images)
        note = W.QLabel('Anchor ส่ง Timestamp และค่า AoA ที่อ่านได้ เลือกวิธีคำนวณและเปรียบเทียบผลที่หน้า Visualization')
        note.setWordWrap(True)
        panel.addWidget(note)
        self.flash = FleetFlash(self)
        panel.addWidget(self.flash)

        self.source.currentIndexChanged.connect(self.refresh)
        self.filter.currentIndexChanged.connect(self.refresh)
        self.search.textChanged.connect(self.refresh)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        view.devices_changed.connect(self.refresh)
        view.timer.timeout.connect(self._enable_controls)
        self._load_images()

    def _button(self, layout, title, callback):
        button = W.QPushButton(title)
        button.clicked.connect(lambda: self.owner.guard(callback))
        layout.addWidget(button)
        return button

    def _open_visualization(self):
        if self.owner.fleet_legacy_toggle.isChecked() and self.owner.fleet_legacy_toggle.isEnabled():
            self.owner.fleet_legacy_toggle.setChecked(False)
        self.owner.navigation.setCurrentRow(3)
        self.owner.cluster_toggle.setChecked(True)

    def _load_images(self):
        self.flash_assets = next((root for root in (self.owner.root, self.owner.root/'releases/flash-assets-2.9.0')
                                  if (root/'tools/dk6/DK6Programmer.exe').is_file()), None)
        self.images = standalone_flashing.fleet_firmware_images(self.flash_assets) if self.flash_assets else []
        self.packaged_images = self.flash_assets is None
        if self.packaged_images:
            self.images = standalone_flashing.packaged_pilot_images(self.owner.root)
        self.refresh()

    def change_role(self, board, wanted):
        identifier, cluster, role, _ = board
        if wanted == role or not self.view.preparing:
            return
        if identifier in self.view.settings.get('shared_anchors', []):
            raise ValueError('SA ที่ใช้ร่วมกันต้องเป็น Slave ทุกคลัสเตอร์')
        chosen = identifier
        if wanted == 'slave':
            group = next(group for group in self.view.settings['clusters'] if group['id'] == cluster)
            others = [anchor['id'] for anchor in group['profile']['anchors'] if anchor['id'] != identifier
                      and anchor['id'] not in self.view.settings.get('shared_anchors', [])]
            if not others:
                raise ValueError('คลัสเตอร์นี้ไม่มี Anchor อื่นที่รับบท Master ได้')
            chosen, accepted = W.QInputDialog.getItem(self, 'เลือก Master ของคลัสเตอร์',
                                                      f'เลือก Master แทน {identifier}', others, editable=False)
            if not accepted:
                return
        self.view._use_settings(set_master(self.view.settings, cluster, chosen))
        self.view.status.setText(f'{cluster} · Master {chosen} · ตรวจ Firmware ของบอร์ดที่เปลี่ยนบทบาท')

    def _new_draft(self):
        dialog = W.QDialog(self)
        dialog.setWindowTitle('สร้างผังเตรียมบอร์ด')
        form = W.QFormLayout(dialog)
        shared = W.QCheckBox('ใช้ SA2 และ SA3 ร่วมกัน · 6 Anchor + 2 Tag')
        form.addRow(shared)
        counts = W.QLineEdit('5')
        tags = W.QSpinBox()
        tags.setRange(1, 8)
        tags.setValue(2)
        form.addRow('จำนวน Anchor ต่อคลัสเตอร์', counts)
        form.addRow('จำนวน Tag', tags)
        hint = W.QLabel('ใส่ 5 สำหรับหนึ่งคลัสเตอร์ หรือ 4,4 สำหรับสองคลัสเตอร์ โปรแกรมตั้งหนึ่ง Master ต่อคลัสเตอร์')
        hint.setWordWrap(True)
        form.addRow(hint)
        def layout_changed(enabled):
            counts.setDisabled(enabled)
            tags.setDisabled(enabled)
            if enabled:
                tags.setValue(2)
                counts.setText('4,4')
                hint.setText('Cluster 1   MA1, SA1, SA2, SA3\nCluster 2   MA2, SA2, SA3, SA4')
            else:
                hint.setText('ใส่จำนวน Anchor แยกแต่ละคลัสเตอร์ด้วยเครื่องหมายจุลภาค')
        shared.toggled.connect(layout_changed)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.Ok | W.QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != W.QDialog.Accepted:
            return
        if shared.isChecked():
            setup = overlapping_draft()
        else:
            setup = new_draft([int(value.strip()) for value in counts.text().split(',')], tags.value())
        self.view._use_settings(setup)

    def _edit_draft_slot(self):
        row = self._selected_row()
        if row is None:
            return
        identifier, cluster, _, mac = row
        dialog = W.QDialog(self)
        dialog.setWindowTitle('แก้ ID และ MAC ของบอร์ด')
        form = W.QFormLayout(dialog)
        name, address = W.QLineEdit(identifier), W.QLineEdit(mac)
        form.addRow('ID ติดตั้ง', name)
        form.addRow('UWB MAC ที่จะกำหนดใน Firmware', address)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.Ok | W.QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != W.QDialog.Accepted:
            return
        settings = deepcopy(self.view.settings)
        rows = ([a for c in settings['clusters'] for a in c['profile']['anchors']]
                if cluster else settings['tags'])
        new_id = name.text().strip()
        for slot in rows:
            if slot['id'] == identifier:
                slot.update(id=new_id, mac=address.text().strip())
        if identifier in settings.get('shared_anchors', []):
            shared = settings['shared_anchors']
            shared[shared.index(identifier)] = new_id
        self.view._use_settings(settings)

    def _measure(self):
        settings = self.view.settings
        dialog = W.QDialog(self)
        dialog.setWindowTitle('บันทึกพิกัดที่สำรวจแล้ว')
        layout = W.QVBoxLayout(dialog)
        hint = W.QLabel('กรอกพิกัดเสาอากาศที่วัดจริงเป็นเมตร ให้ทุกคลัสเตอร์ใช้จุดกำเนิดและแกนพื้นเดียวกัน')
        hint.setWordWrap(True)
        layout.addWidget(hint)
        form = W.QFormLayout()
        layout.addLayout(form)
        profile = settings['clusters'][0]['profile']
        site, floor = W.QLineEdit(profile['site_id']), W.QLineEdit(profile['floor_id'])
        lower, upper = [W.QLineEdit(', '.join(str(value) for value in row)) for row in profile['bounds']]
        form.addRow('Site ID', site)
        form.addRow('Floor ID', floor)
        form.addRow('ขอบเขตต่ำสุด X, Y, Z (m)', lower)
        form.addRow('ขอบเขตสูงสุด X, Y, Z (m)', upper)
        rows = [(' / '.join(cids), anchor) for cids, anchor in physical_anchors(settings)]
        table = W.QTableWidget(len(rows), 5)
        table.setHorizontalHeaderLabels(['คลัสเตอร์', 'ID', 'X (m)', 'Y (m)', 'Z (m)'])
        table.horizontalHeader().setSectionResizeMode(W.QHeaderView.Stretch)
        for i, (cluster, anchor) in enumerate(rows):
            for column, text in enumerate((cluster, anchor['id'])):
                item = W.QTableWidgetItem(text)
                item.setFlags(item.flags() & ~C.Qt.ItemIsEditable)
                table.setItem(i, column, item)
            for column, value in enumerate(anchor.get('position') or ('', '', ''), 2):
                table.setItem(i, column, W.QTableWidgetItem(str(value)))
        layout.addWidget(table)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.Ok | W.QDialogButtonBox.Cancel)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)

        def apply():
            try:
                coordinates = {a['id']: [float(table.item(i, j).text()) for j in range(2, 5)]
                               for i, (_, a) in enumerate(rows)}
                bounds = [[float(value) for value in box.text().split(',')] for box in (lower, upper)]
                if any(len(row) != 3 for row in bounds):
                    raise ValueError('กรอกขอบเขตครบ X, Y, Z')
                result = measured_profile(settings, coordinates, bounds, site.text().strip(), floor.text().strip())
            except ValueError as error:
                W.QMessageBox.warning(dialog, 'ตรวจพิกัดและขอบเขต', str(error))
                return
            self.view._use_settings(result)
            self.view.status.setText('พิกัดสำรวจพร้อมใช้ · กดบันทึกผังเพื่อเก็บไว้')
            dialog.accept()

        buttons.accepted.connect(apply)
        dialog.resize(670, 425)
        dialog.exec()

    def _add_anchor(self):
        selection = self.filter.currentData()
        cid = selection[1] if selection and selection[0] == 'cluster' else None
        self.view.register_anchor(cid)

    def _device_image(self, role, mac, source):
        if source == 'replay':
            return 'ข้อมูลจากไฟล์บันทึก'
        matches = [image for image in self.images if standalone_flashing.matches_slot(image, role, mac)]
        versions = ', '.join(sorted({image['version'] for image in matches}))
        if versions and self.packaged_images:
            return 'ชุด 2.9.0 · ' + versions
        return versions or 'รอชุด Firmware สำหรับ MAC นี้'

    @staticmethod
    def _choices(combo, items):
        previous = combo.currentData()
        if [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())] != items:
            with C.QSignalBlocker(combo):
                combo.clear()
                for label, key in items:
                    combo.addItem(label, key)
                index = combo.findData(previous)
                combo.setCurrentIndex(index if index >= 0 else 0)

    def refresh(self):
        state = self.view.state
        registered = self.view.settings
        sources = [('ผังอุปกรณ์ที่ลงทะเบียน', 'registered')]
        if state.get('replay'):
            name = 'ผังจาก Replay จำลอง' if state.get('synthetic') else 'ผังจาก Replay'
            sources.append((name, 'replay'))
            if registered is None:
                sources.pop(0)
        self._choices(self.source, sources)
        source = self.source.currentData()
        cfg = state['config'] if source == 'replay' else registered
        cfg = cfg or {'clusters': [], 'tags': []}
        self._choices(self.filter, [('ทั้งหมด', None)]
                      + [(c['id'], ('cluster', c['id'])) for c in cfg['clusters']]
                      + ([('Tag ทุกตัว', ('tag', ''))] if cfg['tags'] else []))
        health = {(d['id'], d['mac']): d['state'] for d in state.get('devices', [])
                  if state.get('replay', False) == (source == 'replay')}
        rows = []
        filter_key = self.filter.currentData()
        anchors = physical_anchors(cfg)
        for cids, anchor in anchors:
            if not filter_key or (filter_key[0] == 'cluster' and filter_key[1] in cids):
                rows.append((anchor['id'], ' / '.join(cids), anchor['role'], anchor['mac'].upper()))
        if not filter_key or filter_key == ('tag', ''):
            rows.extend((t['id'], '', 'tag', t['mac'].upper()) for t in cfg['tags'])
        query = self.search.text().strip().upper()
        if query:
            rows = [row for row in rows if query in row[0].upper() or query in row[3]]
        self.rows = rows
        labels = {'waiting':'รอข้อมูล', 'recorded':'จากบันทึก', 'receiving':'กำลังรับข้อมูล',
                  'connected':'เชื่อมแล้ว', 'stale':'ข้อมูลขาดช่วง', 'pending_validation':'กำลังตรวจบอร์ดใหม่',
                  'disconnected':'หลุดการเชื่อมต่อ', 'retrying':'กำลังเชื่อมใหม่', 'error':'ผิดปกติ'}
        if source == 'replay':
            labels.update(waiting='อยู่ในผังบันทึก', receiving='มี BLINK ในบันทึก')
        preparing = source == 'registered' and self.view.preparing and not self.owner.cluster_acquiring()
        values = [(identifier, cluster or '—', role.title(), mac,
                   (self.flash_states.get(mac, 'เตรียมบอร์ด · รอสำรวจ') if preparing
                    else labels.get(health.get((identifier, mac)), 'ลงทะเบียนแล้ว')),
                   self._device_image(role, mac, source))
                  for identifier, cluster, role, mac in rows]
        if (source, values) != self.rendered:
            previous = self.table.item(self.table.currentRow(), 0)
            selected = previous.text() if previous else None
            with C.QSignalBlocker(self.table):
                self.table.setRowCount(len(values))
                self.table.clearSelection()
                self.table.setCurrentCell(-1, -1)
                for index, row in enumerate(values):
                    for column, text in enumerate(row):
                        self.table.setItem(index, column, W.QTableWidgetItem(text))
                    if row[0] == selected:
                        self.table.selectRow(index)
            self.rendered = (source, values)
        if cfg['clusters']:
            count = len(anchors)
            self.summary.setText(f'{len(cfg["clusters"])} คลัสเตอร์ · {count} Anchor · {len(cfg["tags"])} Tag · '
                                 f'แสดง {len(rows)} อุปกรณ์'
                                 + (' · ใช้เลือกบอร์ดและ Firmware ก่อนวัดพิกัด' if preparing else ''))
            if registered is not None:
                installed = len(physical_anchors(registered))
                self.owner.hardware_label.setText(f'{installed} × Type2BP\n{len(registered["tags"])} × Type2DK')
        else:
            self.summary.setText('เริ่มจากสร้างผังเตรียมบอร์ด หรือเปิดผังที่บันทึกไว้')
        self._enable_controls()

    def _enable_controls(self):
        registered = self.source.currentData() == 'registered'
        self.load.setEnabled(self.view.load.isEnabled())
        self.create.setEnabled(self.load.isEnabled())
        self.cluster.setEnabled(registered and self.view.add_cluster.isEnabled() and not self.view.preparing)
        self.anchor.setEnabled(registered and self.view.add_cluster.isEnabled())
        self.survey.setEnabled(registered and self.view.preparing and self.load.isEnabled())
        self.tag.setEnabled(registered and self.view.add_tag.isEnabled())
        self.save.setEnabled(registered and self.view.save.isEnabled())
        self._selection_changed()

    def _selected_row(self):
        selection = self.table.selectedItems()
        return self.rows[selection[0].row()] if selection else None

    def _selection_changed(self):
        row = self._selected_row()
        self.edit.setEnabled(bool(row and self.source.currentData() == 'registered'
                                  and self.view.preparing and self.load.isEnabled()))
        self.replace.setEnabled(bool(row and self.source.currentData() == 'registered'
                                     and self.view.swap.isEnabled() and not self.view.state.get('replay')))
        if row:
            identifier, cluster, role, mac = row
            self.selection.setText(f'{identifier} · {cluster or "Tag"} · {role.title()} · {mac}')
        else:
            self.selection.setText('เลือกบอร์ดจากตารางด้วย ID ติดตั้งและ MAC')
        self.flash.set_board(row if self.source.currentData() == 'registered' else None)

    def _replace(self):
        row = self._selected_row()
        if row:
            self.view.replace_device(row[0])
