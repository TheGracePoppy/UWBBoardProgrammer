from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path

from uwb_board_programmer.commissioning import overlapping_draft
from uwb_board_programmer.event_time import ReplayTime, iso
from uwb_board_programmer.fleet import Fleet
from uwb_board_programmer.models import Observation


def test_blink_health_shared_receptions_and_counter_wrap():
    start = datetime(2026, 12, 26, tzinfo=timezone.utc)
    clock = ReplayTime(iso(start))
    draft = overlapping_draft()
    fleet = Fleet(draft, clock=clock, replay=True, rf_only=True)
    def send(seconds, frame, number=1, status=0):
        clock.advance_to(iso(start + timedelta(seconds=seconds)))
        for anchor in ('SA2','MA2','SA3'):
            record = Observation(anchor, draft['tags'][number]['mac'], 'BLINK', frame, frame*42,
                                 None,64,None,None,0,0,False,'boot',status=status)
            assert fleet.accept(record)
    send(0, 0xffffffff, 0)
    send(1, 0, 0)
    send(1, 31)
    earlier = fleet.snapshot()
    send(2, 32)
    send(2.05, 31)
    send(3, 1, status=1)
    send(6, 1)
    send(7, 2)
    send(8, 1)
    tags = {d['id']:d['blink_health'] for d in fleet.snapshot()['devices'] if d['role']=='tag'}
    assert tags['T1']['rollbacks'] == 0
    assert tags['T2']['rollbacks'] == 1
    assert tags['T2']['frame'] == 2
    assert tags['T2']['longest_gap_s'] == 4
    assert next(d for d in earlier['devices'] if d['id']=='T2')['blink_health']['frame'] == 31


def test_pages_follow_shared_layout_and_replay(tmp_path,monkeypatch):
    os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
    from PySide6 import QtWidgets as W
    from uwb_board_programmer.gui import Window
    from uwb_board_programmer import legacy_gui
    monkeypatch.setattr(legacy_gui, 'ports', lambda:[])
    app = W.QApplication.instance() or W.QApplication([])
    root = Path(__file__).resolve().parents[2]
    w = Window(root)
    w.root = tmp_path
    cfg = overlapping_draft()
    folder = tmp_path/'data'/'sessions'
    folder.mkdir(parents=True)
    (folder/'sample.jsonl').write_text(json.dumps(dict(kind='header', recorded_utc='2026-12-26T00:00:00Z',
                                                        data=dict(fleet=cfg)))+'\n',encoding='utf8')
    try:
        w.enable_cluster_preview(cfg)
        w.show()
        ui = w.fleet_pages
        w.navigation.setCurrentRow(1)
        app.processEvents()
        assert ui.radios.rowCount()==6 and ui.tags.rowCount()==2
        assert len(ui.radios.item(2,1).text().split('/'))==2
        ui.scan_done([dict(mac=ui.radios.item(0,3).text(),role='master',rssi=-42)])
        assert '-42' in ui.radios.item(0,4).text()
        w.navigation.setCurrentRow(2)
        assert ui.geometry.rowCount()==6 and ui.measure.isVisible()
        w.navigation.setCurrentRow(5)
        assert [ui.files.item(0,col).text() for col in [1,2,3]]==['2','6','2']
        state=Fleet(cfg, rf_only=True,replay=True).snapshot()
        state['windows']=[dict(tag_id='T2',algorithm='tdoa',cluster_id='Cluster 2',
                               solution_status='insufficient',reason_code='insufficient_constraints')]
        w.cluster_view.show_state(state)
        ui.refresh()
        assert ui.reasons.rowCount()==1 and ui.reasons.item(0,1).text()=='T2'
        assert not ui.scan.isEnabled() and not ui.measure.isEnabled()
        ui.return_live()
        assert not w.cluster_view.state['replay'] and ui.reasons.rowCount()==0
    finally:
        w.close()
        app.processEvents()
