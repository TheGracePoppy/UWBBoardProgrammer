import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from pathlib import Path
import time
from PySide6 import QtWidgets as W
from uwb_board_programmer.gui import Window
from uwb_board_programmer.models import Profile
from uwb_board_programmer.ble_controller import BleController


ROOT=Path(__file__).resolve().parents[2]


def test_window_controls_round_trip_and_lock_during_capture(tmp_path,monkeypatch):
    app=W.QApplication.instance() or W.QApplication([])
    monkeypatch.setattr('uwb_board_programmer.legacy_gui.ports',lambda:[])
    window=Window(ROOT)
    p=Profile.for_mode('tdoa_4');p.positioning_engine='windowed_tdoa_v1';p.survey_verified=True
    for a,xyz in zip(p.anchors,[[0,0,0],[10,0,0],[0,8,0],[0,0,5]]):a.position=xyz
    window.profile=p;window.populate_profile()
    try:
        window.window_fields['window_duration_s'].setValue(4)
        window.window_fields['window_step_s'].setValue(.25)
        selected=window.collect()
        assert selected.positioning_engine=='windowed_tdoa_v1'
        assert selected.window_settings['window_duration_s']==4
        assert selected.window_settings['window_step_s']==.25
        selected.validate()
        window.language_combo.setCurrentIndex(1)
        assert 'ความเหลื่อม' in window.window_summary.text()
        controller=BleController(tmp_path,selected,lambda _:None,lambda _:None,autostart_threads=False)
        window.controller=controller;window.refresh_status()
        assert not window.window_controls.isEnabled()
        assert not window.continuity_check.isEnabled()
        assert controller.pipe.windowed
        assert window.collect().window_settings==selected.window_settings
        old=time.monotonic()-6
        window.window_timeline.add(dict(track_epoch_id=controller.pipe.track_epoch_id,
                state_time_mono_ns=round((old-1.5)*1e9),state_time_utc='2026-11-07T00:00:00Z',
                born=old,algorithmic_delay_s=1.5,x_m=1.,y_m=2.,z_m=1.,solution_status='fused'))
        window.render_window_position()
        assert window.quality.text().startswith('held / ')
    finally:
        window.close();app.processEvents()
