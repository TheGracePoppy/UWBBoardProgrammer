import asyncio
import threading
from types import SimpleNamespace
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path

import numpy as np
import pytest

from uwb_board_programmer.ble_transport import Binding, Central
from uwb_board_programmer.commissioning import checked_draft, measured_profile, new_draft, set_master
from uwb_board_programmer.event_time import iso
from uwb_board_programmer.fleet import Fleet
from uwb_board_programmer.fleet_cloud import ClusterScope, LivePublisher
from uwb_board_programmer.fleet_session import FleetSession, replay_fleet
from uwb_board_programmer.models import Anchor, C_M_S, Observation, Profile, TICK_S


ORIGIN = datetime(2026, 11, 7, tzinfo=timezone.utc)
GROUND_TRUTH = {'T1': [3., 3., 2.], 'T2': [4., 2., 1.5]}


def configuration():
    clusters = []
    for idx, prefix in enumerate(('A', 'B')):
        profile = Profile.for_mode('tdoa_4')
        profile.coordinate_frame = 'floor'
        profile.floor_verified = profile.survey_verified = True
        profile.bounds = [[0., 0., 0.], [10., 8., 5.]]
        profile.tdoa_sigma_m = .04
        profile.window_settings = dict(window_duration_s=2., window_step_s=1., lookahead_s=.5,
                                       solver_time_budget_s=.4, motion_acceleration_sigma_m_s2=0.)
        if idx:
            profile.anchors.append(Anchor('B5', '0200000000000025', 'slave'))
        for index, (anchor, xyz) in enumerate(zip(
            profile.anchors, [[0., 0., 0.], [10., 0., 1.], [0., 8., 0.], [1., 1., 5.], [8., 6., 3.]]
        )):
            anchor.id = f'{prefix}{index+1}'
            anchor.mac = f'{0x200000000000001 + idx*32 + index:016X}'
            anchor.position = xyz
            anchor.aoa_verified = True
        clusters.append(dict(id=prefix, profile=profile.to_dict()))
    return dict(clusters=clusters, tags=[dict(id='T1', mac='0200000000000101'),
                                         dict(id='T2', mac='0200000000000102')])


def observation(aid, peer, frame, index, rx, tx=None, az=None, el=None):
    return Observation(aid, peer, frame, index, rx, tx, 64, az, el,
                       90 if az is not None else 0, 90 if el is not None else 0,
                       False, '00000001', tx_bits=64 if tx is not None else 0)


def make_recording(path, setup, seconds=13):
    def row(kind, data, elapsed):
        return dict(kind=kind, recorded_utc=iso(ORIGIN+timedelta(seconds=elapsed)), data=data)

    events = []
    multiple_clusters = len(setup['clusters']) > 1
    for ci, cluster in enumerate(setup['clusters']):
        anchors = cluster['profile']['anchors']
        base = 2**60 + ci*10**10
        for index in range(seconds*2):
            elapsed = index/2
            if multiple_clusters and ci == 0 and elapsed >= 7:
                break
            tx = base+round(elapsed/TICK_S)
            for i, anchor in enumerate(anchors[1:], start=1):
                path_m = math.dist(anchor['position'], anchors[0]['position'])
                rx = tx+round(path_m/(TICK_S*C_M_S))+i*10**7
                o = observation(anchor['id'], anchors[0]['mac'], 'SYNC', index, rx, tx=tx)
                events.append((elapsed+i*.005, o))
        for tag in setup['tags']:
            if multiple_clusters and ci == 0 and tag['id'] == 'T2':
                continue
            for index in range(seconds*4):
                elapsed = .125+index/4
                if multiple_clusters and ((ci == 0 and elapsed >= 7)
                                          or (ci == 1 and tag['id'] == 'T1' and elapsed < 5)):
                    continue
                for i, anchor in enumerate(anchors):
                    if (index+i) % len(anchors) == 0:
                        continue
                    delta = np.asarray(GROUND_TRUTH[tag['id']])-anchor['position']
                    rx = base+round(elapsed/TICK_S)+round(np.linalg.norm(delta)/(C_M_S*TICK_S))+i*10**7
                    az = math.degrees(math.atan2(delta[1], delta[0]))
                    el = math.degrees(math.atan2(delta[2], math.hypot(delta[0], delta[1])))
                    o = observation(anchor['id'], tag['mac'], 'BLINK', index, rx, az=az, el=el)
                    events.append((elapsed+i*.005, o))
    with path.open('w', encoding='utf-8') as target:
        def write(value):
            target.write(json.dumps(value)+'\n')
        write(row('header', dict(fleet=setup, mode='synthetic'), 0))
        for elapsed, o in sorted(events, key=lambda entry: entry[0]):
            o.received_utc = row('', {}, elapsed)['recorded_utc']
            write(row('observation', asdict(o), elapsed))
        write(row('closed', {}, seconds+.3))


def test_two_independent_clocks_two_tags_and_handoff_from_recording(tmp_path):
    path = tmp_path/'synthetic.jsonl'
    setup = configuration()
    make_recording(path, setup)
    result = replay_fleet(path)
    assert result['synthetic']
    assert result['accepted_fixes'] > 20
    assert {(f['tag_id'], f['algorithm']) for f in result['fixes']} == {
        (tag, algo) for tag in GROUND_TRUTH for algo in ('tdoa', 'hybrid')
    }
    for fix in result['fixes']:
        assert fix['cluster_id'] == 'B'
        assert math.dist(fix['xyz'], GROUND_TRUTH[fix['tag_id']]) < .04
        assert {o['anchor_id'][0] for o in fix['observations_used']} == {'B'}
        if fix['algorithm'] == 'hybrid':
            assert fix['aoa_used']
            assert any(o['angle_used'] for o in fix['observations_used'])
    assert any(e['kind'] == 'cluster_selected' and e['tag_id'] == 'T1'
               and e['previous_cluster'] == 'A' and e['cluster_id'] == 'B' for e in result['events'])
    assert {r['id'] for r in result['devices'] if r['cluster_id'] == 'B'} == {'B1', 'B2', 'B3', 'B4', 'B5'}
    causal = dict(setup['clusters'][0]['profile']['window_settings'], lookahead_s=0.)
    causal_result = replay_fleet(path, mode='tdoa', window_settings=causal)
    assert causal_result['fixes']
    for fix in causal_result['fixes']:
        assert fix['lookahead_s'] == 0
        assert fix['state_to_close_s'] >= fix['window_close_grace_s']


def test_five_anchors_two_tags_use_same_capture_for_both_algorithms(tmp_path):
    setup = configuration()
    setup['clusters'] = setup['clusters'][1:]
    path = tmp_path/'five-anchors-two-tags.jsonl'
    make_recording(path, setup)
    result = replay_fleet(path)
    assert len(result['devices']) == 7
    fixes = {(row['tag_id'], row['algorithm']): row for row in result['fixes']}
    for tag, point in GROUND_TRUTH.items():
        tdoa, hybrid = fixes[tag, 'tdoa'], fixes[tag, 'hybrid']
        assert tdoa['window_id'] == hybrid['window_id']
        assert tdoa['state_time_utc'] == hybrid['state_time_utc']
        assert not tdoa.get('aoa_used') and hybrid['aoa_used']
        for fix in (tdoa, hybrid):
            assert len({o['anchor_id'] for o in fix['observations_used']}) == 5
            assert math.dist(fix['xyz'], point) < .04


def test_replacement_keeps_other_cluster_and_rejects_old_packets(tmp_path):
    session = FleetSession(tmp_path, configuration(), lambda _: None, lambda _: None)
    fleet = session.fleet
    c1 = fleet.pipelines['A','T1']
    c2 = fleet.pipelines['B','T1']
    c2_clocks = c2.clocks.copy()
    original = fleet.slots['A1']
    with pytest.raises(ValueError, match='role'):
        fleet.replace_slot('A1', '02000000000000EE', verified_role='slave', location_confirmed=True)
    with pytest.raises(ValueError, match='antenna'):
        fleet.replace_slot('A1', '02000000000000EE', verified_role='master')
    epoch = c1.track_epoch_id
    new = fleet.replace_slot('A1', '02000000000000EE', verified_role='master', location_confirmed=True)
    assert c1.track_epoch_id != epoch
    assert fleet.pipelines['B','T1'] is c2 and c2.clocks == c2_clocks
    assert original.mac in fleet.retired_macs and new.generation == original.generation + 1
    assert not c1.master.aoa_verified
    blink = observation('A1', fleet.slots['T1'].mac, 'BLINK', 1, 2**60)
    assert not fleet.accept(blink, source_mac=original.mac, generation=original.generation)
    assert fleet.accept(blink, source_mac=new.mac, generation=new.generation)
    groups = c1.groups
    fleet.set_window(dict(window_duration_s=4., window_step_s=1., lookahead_s=1.))
    assert fleet.pipelines['A','T1'].groups is groups and groups
    c2 = fleet.pipelines['B','T1']
    wrong_sync = observation('A2', fleet.slots['B1'].mac, 'SYNC', 1, 2**60+10, tx=2**60)
    assert not fleet.accept(wrong_sync)
    old_tag = fleet.slots['T1']
    fleet.replace_slot('T1', '02000000000000FF', verified_role='tag')
    assert not fleet.accept(observation('B2', old_tag.mac, 'BLINK', 2, 2**60+10))
    assert fleet.pipelines['B','T1'].clocks == c2_clocks
    reloaded = Fleet(json.loads(json.dumps(fleet.settings)))
    assert reloaded.slots['A1'].mac == new.mac
    assert original.mac in reloaded.retired_macs


def test_ble_failed_preflight_preserves_current_link_and_success_is_targeted(monkeypatch):
    async def verify():
        first = Binding('A1', '0200000000000001', 'master')
        second = Binding('B1', '0200000000000021', 'master')
        new = Binding('A1', '02000000000000EE', 'master', 1)
        central = Central([first, second], lambda *_: None)
        central.tasks[first.mac] = original = asyncio.create_task(asyncio.Event().wait())
        central.tasks[second.mac] = other = asyncio.create_task(asyncio.Event().wait())
        verified = []
        try:
            async def rejected(_):
                raise ValueError('wrong device info')
            monkeypatch.setattr(central, '_verify_candidate', rejected)
            with pytest.raises(ValueError, match='wrong device'):
                await central.replace_binding(first, new, verified=lambda: verified.append(True))
            assert not original.done() and not other.done() and not verified
            assert central.bindings[first.mac] == first

            async def available(_):
                return object()
            monkeypatch.setattr(central, '_verify_candidate', available)
            await central.replace_binding(first, new, verified=lambda: verified.append(True))
            assert original.cancelled() and not other.done()
            assert central.bindings == {new.mac: new, second.mac: second}
            assert verified == [True]
        finally:
            other.cancel()
            await asyncio.gather(other, return_exceptions=True)

    asyncio.run(verify())


def test_skip_angles_opens_live_map_without_review_panel(monkeypatch):
    from PySide6 import QtWidgets as W
    from uwb_board_programmer.gui import Window

    app = W.QApplication.instance() or W.QApplication([])
    monkeypatch.setattr('uwb_board_programmer.legacy_gui.ports', lambda: [])
    window = Window(Path(__file__).resolve().parents[2])
    try:
        assert window.tabs.count() == 6
        window.enable_cluster_preview(configuration())
        window.navigation.setCurrentRow(3)
        window.cluster_toggle.setChecked(True)
        window.show()
        app.processEvents()
        assert window.tabs.currentWidget().isAncestorOf(window.cluster_view.map)
        window.cluster_view.map.grab()
        assert window.cluster_view.devices.rowCount() == 11
        assert not hasattr(window.cluster_view, 'tor')
        assert not any('TOR' in w.text() for w in window.findChildren(W.QLabel))
        window.navigation.setCurrentRow(2)
        window.fleet_pages.skip_angles.click()
        assert window.navigation.currentRow() == 3
        assert window.cluster_view.mode.currentData() == 'tdoa'
        assert window.cluster_view.live.isEnabled()
        assert window.cluster_view.mode.findData('hybrid') >= 0
    finally:
        window.close()
        app.processEvents()


def test_preview_devices_track_registry_clusters_and_replay_without_algorithm_control(monkeypatch):
    from PySide6 import QtCore as C
    from PySide6 import QtWidgets as W
    from uwb_board_programmer.gui import Window

    app = W.QApplication.instance() or W.QApplication([])
    monkeypatch.setattr('uwb_board_programmer.legacy_gui.ports', lambda: [])
    window = Window(Path(__file__).resolve().parents[2])
    try:
        window.enable_cluster_preview(configuration())
        window.navigation.setCurrentRow(0)
        window.show()
        app.processEvents()
        panel = window.fleet_devices
        assert panel.isVisible()
        assert not window.mode_combo.isVisible() and not window.mode_label.isVisible()
        assert panel.table.rowCount() == 11
        panel.filter.setCurrentText('B')
        assert panel.table.rowCount() == 5
        panel.table.selectRow(4)
        assert 'B5' in panel.selection.text()
        assert not panel.replace.isEnabled()
        panel.filter.setCurrentText('Tag ทุกตัว')
        assert panel.table.rowCount() == 2

        setup = configuration()
        setup['clusters'] = setup['clusters'][1:]
        replay = Fleet(setup, replay=True)
        replay.synthetic = True
        window.cluster_view.show_state(replay.snapshot())
        assert len(window.cluster_view.settings['clusters']) == 2
        panel.source.setCurrentIndex(panel.source.findData('replay'))
        panel.filter.setCurrentIndex(0)
        assert panel.table.rowCount() == 7
        assert not panel.replace.isEnabled()
        panel.source.setCurrentIndex(panel.source.findData('registered'))
        assert panel.table.rowCount() == 11
        panel.filter.setCurrentText('A')

        def enter_measured_anchor():
            dialog = app.activeModalWidget()
            for field, text in zip(dialog.findChildren(W.QLineEdit),
                                   ('A5', '0200000000000005', '8', '6', '3')):
                field.setText(text)
            dialog.accept()

        C.QTimer.singleShot(0, enter_measured_anchor)
        panel.anchor.click()
        assert panel.table.rowCount() == 5
        assert panel.table.item(4, 0).text() == 'A5'
        assert window.cluster_view.settings['clusters'][0]['profile']['anchors'][-1]['role'] == 'slave'

        window.fleet_legacy_toggle.click()
        assert not window.mode_combo.isVisible() and not window.mode_label.isVisible()
        panel._open_visualization()
        assert window.cluster_view.mode.isVisible()
        assert {window.cluster_view.mode.itemData(i) for i in range(window.cluster_view.mode.count())} == {
            'tdoa', 'hybrid', 'compare'
        }
    finally:
        window.close()
        app.processEvents()


def test_commissioning_starts_without_positions_and_preserves_mac_through_survey(monkeypatch):
    from PySide6 import QtCore as C, QtWidgets as W
    from uwb_board_programmer.gui import Window

    app = W.QApplication.instance() or W.QApplication([])
    monkeypatch.setattr('uwb_board_programmer.legacy_gui.ports', lambda: [])
    monkeypatch.setattr('uwb_board_programmer.fleet_view.FleetView.restore_saved_settings', lambda _: None)
    window = Window(Path(__file__).resolve().parents[2])
    try:
        window.enable_cluster_preview()
        window.navigation.setCurrentRow(0)
        window.show()
        app.processEvents()
        panel, view = window.fleet_devices, window.cluster_view
        assert panel.create.isEnabled() and panel.table.rowCount() == 0
        C.QTimer.singleShot(0, lambda: app.activeModalWidget().accept())
        panel.create.click()
        assert panel.table.rowCount() == 7 and view.preparing
        assert panel.survey.isEnabled() and not view.live.isEnabled()
        draft = view.settings
        slots = draft['clusters'][0]['profile']['anchors']
        assert all(slot['position'] is None for slot in slots)
        assert [slot['role'] for slot in slots] == ['master'] + ['slave']*4
        assert len({slot['mac'] for slot in slots+draft['tags']}) == 7
        with pytest.raises(ValueError, match='surveyed coordinates'):
            Fleet(draft)
        xy = [[0, 0, 0], [10, 0, 1], [0, 8, 0], [1, 1, 5], [8, 6, 3]]
        coordinate_map = {slot['id']: position for slot, position in zip(slots, xy)}
        result = measured_profile(draft, coordinate_map, [[0,0,0], [10,8,5]], 'S', 'F')
        assert [row['mac'] for row in result['clusters'][0]['profile']['anchors']] == [slot['mac'] for slot in slots]
        assert [slot['position'] for slot in slots] == [None]*5
        with pytest.raises(ValueError, match='non-coplanar'):
            measured_profile(draft, {key: [xyz[0],xyz[1],0] for key,xyz in coordinate_map.items()},
                             [[0,0,0], [10,8,5]], 'S', 'F')
        broken = new_draft([5], 2)
        broken['tags'][1]['mac'] = broken['tags'][0]['mac']
        with pytest.raises(ValueError, match='MAC'):
            checked_draft(broken)
        view._use_settings(result)
        assert view.live.isEnabled() and not view.preparing
    finally:
        window.close()
        app.processEvents()


def test_large_flash_roster_and_single_master_per_cluster():
    settings = new_draft([8]*40, 2)
    assert sum(len(group['profile']['anchors']) for group in checked_draft(settings)['clusters']) == 320
    changed = set_master(settings, 'Cluster 1', 'A6')
    anchors = changed['clusters'][0]['profile']['anchors']
    assert next(row['id'] for row in anchors if row['role'] == 'master') == 'A6'
    assert changed['clusters'][1] == settings['clusters'][1]
    with pytest.raises(ValueError, match='16 Anchor'):
        measured_profile(changed, {}, [[0,0,0], [10,8,5]], 'S', 'F')


def test_usb_flash_selector_matches_slot_and_requires_detected_identity(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PySide6 import QtWidgets as W
    from uwb_board_programmer import standalone_flashing as flash
    from uwb_board_programmer.gui import Window

    app = W.QApplication.instance() or W.QApplication([])
    monkeypatch.setattr('uwb_board_programmer.legacy_gui.ports', lambda: [])
    monkeypatch.setattr(flash, 'inventory', lambda: [SimpleNamespace(device='COM6', serial_number='USB-1')])
    window = Window(Path(__file__).resolve().parents[2])
    try:
        window.enable_cluster_preview(new_draft([6], 2))
        window.navigation.setCurrentRow(0)
        panel = window.fleet_devices
        panel.flash_assets = tmp_path
        panel.images = [
            dict(file='expected', model='Type2BP', role='slave', provisioned_mac='0200000000000006',
                 version='1.4.1-pilot', image_label='slave6'),
            dict(file='wrong-role', model='Type2BP', role='master', provisioned_mac='0200000000000006',
                 version='1.4.1-pilot', image_label='master6'),
            dict(file='wrong-mac', model='Type2BP', role='slave', provisioned_mac='0200000000000005',
                 version='1.4.1-pilot', image_label='slave5'),
        ]
        assert panel.table.rowCount() == 8
        panel.table.selectRow(5)
        card = panel.flash
        assert card.role.currentData() == 'slave'
        assert card.image.count() == 1 and card.image.currentData() == 'expected'
        assert not card.program.isEnabled()
        card.port.setCurrentIndex(1)
        card.revision.setCurrentIndex(1)
        assert card.program.isEnabled()
        monkeypatch.setattr(flash, 'inventory', lambda: [SimpleNamespace(device='COM6', serial_number='USB-2')])
        card.refresh_ports()
        assert card.port.currentData() is None and not card.program.isEnabled()
        panel.search.setText('T2')
        assert panel.table.rowCount() == 1 and panel.table.item(0, 0).text() == 'T2'
    finally:
        window.close()
        app.processEvents()


def shared_setup():
    from uwb_board_programmer.commissioning import overlapping_draft
    points = {
        'MA1': [0., 0., 2.], 'SA1': [2., 0., 3.], 'SA2': [0., 2., 3.],
        'SA3': [2., 2., 2.], 'MA2': [0., 4., 2.], 'SA4': [2., 4., 3.],
    }
    return measured_profile(overlapping_draft(), points, [[0., 0., 0.], [2., 4., 4.]], 'S', 'F')


def test_shared_binding_routing_reset_and_replacement():
    setup = shared_setup()
    fleet = Fleet(setup, replay=True)
    assert len(fleet.anchor_slots()) == 6
    assert fleet.slots['SA2'].clusters == ('Cluster 1', 'Cluster 2')
    a, b = fleet.pipelines['Cluster 1', 'T1'], fleet.pipelines['Cluster 2', 'T1']
    for number in range(7):
        local = 2**55 + round(number*.5/TICK_S)
        for master, offset in [('MA1', 10**12), ('MA2', 10**14)]:
            assert fleet.accept(observation('SA2', fleet.slots[master].mac, 'SYNC', number, local, local+offset))
    assert not fleet.accept(observation('SA1', fleet.slots['MA2'].mac, 'SYNC', 7, local, local))
    assert all(pipe.clocks['SA2'].ready() for pipe in fleet.pipelines.values())
    assert a.clocks['SA2'].samples[-1][1] == local+10**12
    assert b.clocks['SA2'].samples[-1][1] == local+10**14
    blink = observation('SA2', fleet.slots['T1'].mac, 'BLINK', 9, local+500)
    assert fleet.accept(blink)
    assert set(a.groups) == set(b.groups) == {9}
    assert all(not p.groups for (cid, tid), p in fleet.pipelines.items() if tid == 'T2')
    result = fleet.snapshot()
    assert result['observations'] == 15 and len(result['recent']) == 1
    assert len(result['devices']) == 8
    receiver = next(d for d in result['devices'] if d['id'] == 'SA2')
    assert all(c['ready'] for c in receiver['clocks'].values())
    fleet.reset_anchor('MA1')
    assert not a.clocks['SA2'].ready() and b.clocks['SA2'].ready()
    assert [r['peer_id'] for r in fleet.snapshot()['rf_links'] if r['frame']=='SYNC'] == ['MA2']
    old = fleet.slots['SA2']
    fresh = fleet.replace_slot('SA2', '02000000000000AB', verified_role='slave', location_confirmed=True)
    assert all(not p.clocks['SA2'].samples for p in fleet.pipelines.values())
    assert not fleet.accept(blink, source_mac=old.mac, generation=old.generation)
    restored = Fleet(json.loads(json.dumps(fleet.settings)))
    assert restored.slots['SA2'].clusters == old.clusters
    for p in restored.pipelines.values():
        assert p.anchors['SA2'].mac == fresh.mac


def test_shared_receivers_reject_ambiguous_or_inconsistent_registry():
    from uwb_board_programmer.commissioning import overlapping_draft
    for field, value in [('mac', '02000000000000EF'), ('position', [1., 2., 3.]), ('yaw', 10.)]:
        setup = shared_setup()
        setup['clusters'][1]['profile']['anchors'][1][field] = value
        with pytest.raises(ValueError, match='Shared'):
            Fleet(setup)
    draft = overlapping_draft()
    with pytest.raises(ValueError):
        set_master(draft, 'Cluster 2', 'SA3')
    del draft['shared_anchors']
    with pytest.raises(ValueError, match='Duplicate'):
        checked_draft(draft)


def test_shared_rf_inspection_replay_without_survey(tmp_path):
    from uwb_board_programmer.commissioning import overlapping_draft
    setup = overlapping_draft()
    session = FleetSession(tmp_path, setup, lambda _: None, lambda _: None)
    assert len(session.fleet.anchor_slots()) == 6 and not session.fleet.pipelines
    path = tmp_path/'rf-only.jsonl'
    with path.open('w', encoding='utf8') as stream:
        def write(kind, data):
            print(json.dumps(dict(kind=kind, recorded_utc=iso(ORIGIN), data=data)), file=stream)
        write('header', dict(fleet=setup, rf_only=True, mode='synthetic'))
        for aid in ('SA2', 'SA3'):
            for peer in ('MA1', 'MA2', 'T1', 'T2'):
                sync = peer.startswith('M')
                value = observation(aid, session.fleet.slots[peer].mac, 'SYNC' if sync else 'BLINK',
                                    1, 1000, 200 if sync else None)
                write('observation', asdict(value))
    state = replay_fleet(path)
    assert state['observations'] == 8 and len(state['rf_links']) == 8
    assert state['rf_only'] and not state['fixes'] and not state['positions']


def test_shared_preset_gui(monkeypatch):
    from PySide6 import QtCore as C, QtWidgets as W
    from uwb_board_programmer.gui import Window
    app = W.QApplication.instance() or W.QApplication([])
    monkeypatch.setattr('uwb_board_programmer.legacy_gui.ports', lambda: [])
    monkeypatch.setattr('uwb_board_programmer.fleet_view.FleetView.restore_saved_settings', lambda _: None)
    window = Window(Path(__file__).resolve().parents[2])
    try:
        window.enable_cluster_preview()
        panel, view = window.fleet_devices, window.cluster_view
        def select_shared():
            dialog = app.activeModalWidget()
            dialog.findChild(W.QCheckBox).setChecked(True)
            dialog.accept()
        C.QTimer.singleShot(0, select_shared)
        panel.create.click()
        assert view.preparing and view.live.isEnabled()
        assert panel.table.rowCount() == 8
        for index in (1, 2):
            panel.filter.setCurrentIndex(index)
            assert len(panel.rows) == 4
            assert {'SA2', 'SA3'}.issubset({a[0] for a in panel.rows})
        panel.filter.setCurrentIndex(0)
        draft = Fleet(view.settings, rf_only=True)
        for mid in ('MA1', 'MA2'):
            draft.accept(observation('SA3', draft.slots[mid].mac, 'SYNC', 1, 1000, 500))
        view.show_state(draft.snapshot())
        assert 'MA1 1' in view.rf_status.text() and 'MA2 1' in view.rf_status.text()
        assert view.devices.rowCount() == 8
        assert '2/4' in view.rf_status.text()
        view.map.grab()
        view._use_settings(shared_setup())
        view.map.grab()
        assert view.live.isEnabled() and not view.preparing
    finally:
        window.close()
        app.processEvents()


def test_shared_handoff_two_tags_distinct_master_epochs(tmp_path):
    """Shared radios have one local oscillator. Master TX counters are unrelated."""
    setup = shared_setup()
    for cluster in setup['clusters']:
        cluster['profile']['window_settings'] = configuration()['clusters'][0]['profile']['window_settings']
        cluster['profile']['tdoa_sigma_m'] = .04
    model = Fleet(setup)
    points = model.snapshot()['positions']
    offsets = {aid: i*10**7 for i, aid in enumerate(points)}
    offsets['MA2'] = 10**13
    events = []
    def ticks(meters):
        return round(meters/(TICK_S*C_M_S))
    for index in range(32):
        for mid, lag in [('MA1', 0.), ('MA2', .25)]:
            elapsed = index*.5 + lag
            if mid == 'MA1' and elapsed >= 8:
                continue
            tx = 2**60+round(elapsed/TICK_S)+offsets[mid]
            for slot in model.anchor_slots():
                if slot.role != 'slave' or model.slots[mid].cluster_id not in slot.clusters:
                    continue
                rx = tx-offsets[mid]+offsets[slot.id]+ticks(math.dist(points[slot.id],points[mid]))
                events.append((elapsed, observation(slot.id, model.slots[mid].mac, 'SYNC', index, rx, tx)))
    for tag, y in [('T1', 1.), ('T2', 3.)]:
        for seq in range(60):
            elapsed = .11 + seq/4 + (.04 if tag=='T2' else 0.)
            if tag == 'T1' and elapsed >= 8:
                y = 3.
            for aid, xyz in points.items():
                if (y == 1 and aid in ('MA2', 'SA4')) or (y == 3 and aid in ('MA1', 'SA1')):
                    continue
                local = 2**60+round(elapsed/TICK_S)+offsets[aid]
                rx = local+ticks(math.dist(xyz, [1., y, 1.5]))
                events.append((elapsed, observation(aid, model.slots[tag].mac, 'BLINK', seq, rx)))
    path = tmp_path/'shared.jsonl'
    with path.open('w', encoding='utf8') as stream:
        def write(kind, data, elapsed):
            print(json.dumps(dict(kind=kind, recorded_utc=iso(ORIGIN+timedelta(seconds=elapsed)), data=data)), file=stream)
        write('header', dict(fleet=setup, mode='synthetic'), 0)
        for elapsed, obs in sorted(events, key=lambda row: row[0]):
            obs.received_utc = iso(ORIGIN+timedelta(seconds=elapsed))
            write('observation', asdict(obs), elapsed)
        write('closed', {}, 16.)
    result = replay_fleet(path, mode='tdoa')
    assert result['observations'] == len(events)
    assert {(fix['tag_id'],fix['cluster_id']) for fix in result['fixes']} == {('T1','Cluster 2'),('T2','Cluster 2')}
    assert any(e['kind']=='cluster_selected' and e['tag_id']=='T1' and e.get('previous_cluster')=='Cluster 1'
               and e['cluster_id']=='Cluster 2' for e in result['events'])
    for fix in result['fixes']:
        assert math.dist(fix['xyz'], [1.,3.,1.5]) < .1
        assert {obs['anchor_id'] for obs in fix['observations_used']} == {'MA2','SA2','SA3','SA4'}


def test_shared_rf_independent_freshness_and_ble_wire(tmp_path):
    from uwb_board_programmer.commissioning import overlapping_draft
    from uwb_ble_wire import decode, encode
    session = FleetSession(tmp_path, overlapping_draft(), lambda _: None, lambda _: None)
    fleet = session.fleet
    slot = fleet.slots['SA2']
    import time
    def inject(peer, seq, bits):
        record = decode(encode(boot=99, sequence=seq, role=0, rx_bits=64, tx_bits=bits, frame_type=1,
                               frame_number=seq, peer_mac=fleet.slots[peer].mac, rx=5500+seq, tx=5000+seq))
        session._handle(time.monotonic(), 'SA2', 'observation',
                        dict(record, source_mac=slot.mac, binding_generation=slot.generation))
    inject('MA1', 1, 64)
    inject('MA2', 2, 40)
    links = {r['peer_id']:r for r in fleet.snapshot()['rf_links']}
    assert links['MA1']['fresh'] and links['MA1']['usable'] == 1
    assert not links['MA2']['fresh'] and links['MA2']['usable'] == 0
    inject('MA2', 3, 64)
    assert all(r['fresh'] for r in fleet.snapshot()['rf_links'])
    fleet.reset_anchor('MA2')
    assert [r['peer_id'] for r in fleet.snapshot()['rf_links']] == ['MA1']
    fleet.reset_anchor('SA2')
    assert not fleet.snapshot()['rf_links']


def remote_config(scope):
    return dict(site={'id':scope.site_id},floors=[{'id':scope.floor_id}],
                anchors=[dict(id=a['mac'],role=a['role'],floorId=scope.floor_id,
                              **{'pos'+axis+'M':v for axis,v in zip('XYZ',a['position'])})
                         for a in scope.anchors.values()])

def test_cluster_rtls_uses_six_physical_rows_no_legacy_collect(monkeypatch, tmp_path):
    from PySide6 import QtWidgets as W
    from uwb_board_programmer.gui import Window
    from uwb_board_programmer import cloud
    app = W.QApplication.instance() or W.QApplication([])
    monkeypatch.setattr('uwb_board_programmer.legacy_gui.ports', lambda: [])
    monkeypatch.setattr('uwb_board_programmer.fleet_view.FleetView.restore_saved_settings', lambda _: None)
    win=Window(Path(__file__).resolve().parents[2])
    try:
        settings=shared_setup()
        win.enable_cluster_preview(settings)
        win.navigation.setCurrentRow(4)
        win.gateway_id.setText('demo')
        win.token.setText('offline')
        scope=ClusterScope.from_layout(settings)
        assert len(scope.anchors)==6
        remote=remote_config(scope)
        monkeypatch.setattr(cloud, 'pull_config', lambda _:remote)
        monkeypatch.setattr(win, 'job', lambda work, done: done(work()))
        monkeypatch.setattr(win, 'collect', lambda: pytest.fail('Do not use legacy profile'))
        opened=[]
        monkeypatch.setattr(win,'_connect_layout',lambda profile,*args:opened.append(profile))
        win.connect_cloud()
        win.refresh_status()
        assert opened==[scope] and '6' in win.cloud_status.text()
        remote['anchors'][2]['posYM']+=.02
        win.connect_cloud()
        win.refresh_status()
        assert len(opened)==1 and 'SA2' in win.cloud_status.text() and 'Y' in win.cloud_status.text()
        win.cluster_view.state['replay']=True
        win.connect_cloud()
        assert 'Replay' in win.cloud_status.text() and len(opened)==1
    finally:
        win.close()
        app.processEvents()


def test_cluster_rtls_maps_once_for_shared_blink_and_accepted_position():
    fleet=Fleet(shared_setup())
    scope=ClusterScope.from_layout(fleet.settings)
    sent, raw=[], []
    client=SimpleNamespace(profile=scope,ready=True,connected=True,stop_event=threading.Event(),
                           publish_fix=sent.append,publish_raw=raw.append)
    pub=LivePublisher(client)
    pub.raw=True
    o=observation('SA2',fleet.slots['T2'].mac,'BLINK',1,10)
    pub.measurement(fleet,o)
    assert len(raw)==1 and raw[0]['anchor_id']==fleet.slots['SA2'].mac
    assert raw[0]['tag_id']==fleet.slots['T2'].mac
    state=fleet.snapshot()
    state.update(mode='compare', fixes=[dict(tag_id='T1',algorithm='tdoa',accepted=True,state_time_mono_ns=1),
                                        dict(tag_id='T1',algorithm='hybrid',accepted=True,state_time_mono_ns=1),
                                        dict(tag_id='T2',algorithm='tdoa',accepted=False,state_time_mono_ns=1)])
    pub.update(fleet,state)
    pub.update(fleet,state)
    assert len(sent)==1 and sent[0]['tag_id']==fleet.slots['T1'].mac
    fleet.replay=True
    state['fixes'][0]['state_time_mono_ns']=2
    pub.update(fleet,state)
    pub.measurement(fleet,o)
    assert len(sent)==len(raw)==1
