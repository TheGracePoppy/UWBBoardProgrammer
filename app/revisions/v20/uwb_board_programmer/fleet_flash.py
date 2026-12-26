"""Select a stock or provisioned image for one identified USB board."""
from PySide6 import QtCore as C, QtWidgets as W

from . import standalone_flashing as flash


class FleetFlash(W.QGroupBox):
    def __init__(self, panel):
        super().__init__('แฟลชบอร์ดที่เลือกผ่าน USB')
        self.panel = panel
        self.owner = panel.owner
        self.board = None
        self.result = W.QLabel('เลือกบอร์ดจากตาราง')
        self.result.setWordWrap(True)
        self.port = W.QComboBox()
        self.role = W.QComboBox()
        self.revision = W.QComboBox()
        self.revision.addItems(['เลือก Rev ที่พิมพ์บนบอร์ด', '4.1'])
        self.image = W.QComboBox()
        layout = W.QVBoxLayout(self)
        fields = W.QHBoxLayout()
        layout.addLayout(fields)
        for label, combo, stretch in [('COM port / USB serial', self.port, 3), ('บทบาท', self.role, 1),
                                      ('EVK Rev', self.revision, 1), ('Firmware', self.image, 4)]:
            field = W.QVBoxLayout()
            field.addWidget(W.QLabel(label))
            field.addWidget(combo)
            fields.addLayout(field, stretch)
        actions = W.QHBoxLayout()
        layout.addLayout(actions)
        actions.addWidget(self.result, 1)
        panel._button(actions, 'รีเฟรช COM', self.refresh_ports)
        self.program = panel._button(actions, 'Flash บอร์ดนี้', self._flash)
        self.program.setProperty('variant', 'primary')
        self.role.activated.connect(lambda _: self.owner.guard(self._change_role))
        for combo in (self.port, self.revision, self.image):
            combo.currentIndexChanged.connect(self.refresh_enabled)
        self.refresh_ports()

    def refresh_ports(self):
        chosen = self.port.currentData()
        with C.QSignalBlocker(self.port):
            self.port.clear()
            self.port.addItem('เลือก COM ของบอร์ดที่เสียบ')
            for item in sorted(flash.inventory(), key=lambda value: value.device):
                self.port.addItem(f'{item.device} · {item.serial_number}', (item.device, item.serial_number))
            index = self.port.findData(chosen)
            self.port.setCurrentIndex(max(0, index))
        self.refresh_enabled()

    def set_board(self, board):
        changed = board != self.board
        self.board = board
        choices = [('-' if board is None else board[2].title(), board[2] if board else None)]
        if board and board[2] != 'tag' and self.panel.view.preparing:
            choices = [('Master', 'master'), ('Slave', 'slave')]
        self.panel._choices(self.role, choices)
        with C.QSignalBlocker(self.role):
            self.role.setCurrentIndex(max(0, self.role.findData(board[2])) if board else 0)
        self.role.setEnabled(len(choices) > 1)
        matches = [(f'{entry["version"]} · {entry["image_label"]}', entry['file'])
                   for entry in self.panel.images if board and flash.matches_slot(entry, board[2], board[3])]
        self.panel._choices(self.image, matches or [('รอ Firmware ที่ตรงกับ MAC และบทบาท', None)])
        if changed:
            self.port.setCurrentIndex(0)
            self.revision.setCurrentIndex(0)
            self.result.setText(' · '.join((board[0], board[3])) if board else 'เลือกบอร์ดจากผังอุปกรณ์')
        self.refresh_enabled()

    def refresh_enabled(self):
        if not hasattr(self, 'program'):
            return
        self.program.setEnabled(bool(self.board and self.port.currentData() and self.revision.currentIndex() == 1
                                     and self.image.currentData() and self.panel.flash_assets
                                     and not self.owner.busy and not self.owner.controller
                                     and not self.owner.cluster_acquiring()))

    def _change_role(self):
        if self.board is None:
            return
        try:
            self.panel.change_role(self.board, self.role.currentData())
        finally:
            self.set_board(self.panel._selected_row())

    def _flash(self):
        if not self.program.isEnabled():
            raise ValueError('เลือก Firmware, COM และ EVK Rev 4.1 ก่อนแฟลช')
        identifier, _, role, mac = self.board
        port, serial = self.port.currentData()
        entry = next(item for item in self.panel.images if item['file'] == self.image.currentData())
        root = self.panel.flash_assets
        if not flash.matches_slot(entry, role, mac):
            raise ValueError('Firmware ไม่ตรงกับบอร์ดที่เลือก')
        flash.validate_image(root, entry)
        flash._identity(port, serial)
        model = entry['model']
        note = (f'{identifier} · {model} Rev 4.1 · {role.title()}\n'
                f'{mac} · {port} · USB serial {serial}\n'
                f'{entry["version"]} · {entry["image_label"]}\n\n'
                'ยืนยันว่าบอร์ดจริงตรงกับรายการ โปรแกรมจะสำรองและตรวจสอบก่อนแฟลช')
        if W.QMessageBox.question(self, 'ยืนยัน Flash บอร์ดนี้', note, W.QMessageBox.Yes | W.QMessageBox.No,
                                  W.QMessageBox.No) != W.QMessageBox.Yes:
            return
        self.result.setText(f'กำลังแฟลช {identifier} · {port}')
        self.owner.job(lambda: flash.flash_selected(root, entry, port, serial, self.owner.signals.log.emit),
                       lambda result: self._finished(identifier, mac, result))

    def _finished(self, identifier, mac, result):
        self.port.setCurrentIndex(0)
        if result.get('program_verify_passed') and result.get('configuration_acknowledged'):
            self.result.setText(f'{identifier} · ตรวจ Firmware และ MAC ผ่าน · เลือกบอร์ดถัดไปได้')
            self.panel.flash_states[mac] = 'Flash และยืนยัน MAC แล้ว'
        else:
            self.result.setText(f'{identifier} · ตรวจสอบผล Flash ที่ {result.get("report", "")}')
        self.panel.refresh()
        self.owner.flash_finished(result)
