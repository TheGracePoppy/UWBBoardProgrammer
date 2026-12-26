"""Software fixtures for static RF replay and held-out angle calibration."""
from datetime import datetime,timezone,timedelta
import json
import numpy as np
import pytest

from uwb_board_programmer.fleet_calibration import fit_reference_angles, apply_calibration
from uwb_board_programmer.commissioning import measured_profile, overlapping_draft
from uwb_board_programmer.fleet import physical_anchors


def surveyed():
    draft=overlapping_draft()
    xyz={'MA1':[0.,0.,1.5], 'SA1':[.9,0.,1.65], 'SA2':[0.,1.4,1.15],
         'SA3':[1.3,.9,.75], 'MA2':[0.,2.85,1.7], 'SA4':[1.3,2.85,1.65]}
    return measured_profile(draft,xyz,[[0.,0.,0.],[1.3,2.85,2.]],'local-site','local-floor')


def test_rotation_requires_independent_validation_and_applies_to_both_clocks(tmp_path):
    cfg=surveyed()
    origin=datetime(2026,1,2,tzinfo=timezone.utc)
    samples=[]
    def line(sec,kind,**fields):
        samples.append(json.dumps(dict(kind=kind, recorded_utc=(origin+timedelta(seconds=sec)).isoformat(),data=fields)))
    line(0,'header',fleet=cfg)
    refs=[]
    for i,p in enumerate([[.8,1.4,1.],[1.,1.8,1.],[.9,1.2,1.5],[.8,1.7,1.3]]):
        refs.append(dict(tag_id='T1',xyz=p,start_s=i*10,end_s=i*10+8,holdout=i==3))
        ray=np.subtract(p,[0,1.4,1.15])
        yaw=np.rad2deg(np.arctan2(ray[1],ray[0]))-5
        pitch=np.rad2deg(np.arctan2(ray[2],np.linalg.norm(ray[:2])))
        for j in range(7):
            line(i*10+j,'observation',anchor_id='SA2',peer_mac=cfg['tags'][0]['mac'],frame_type='BLINK',
                 frame_number=i*10+j,az=yaw,el=pitch,az_fom=100,el_fom=100,nlos=False,status=0)
    path=tmp_path/'hardware-format-fixture.jsonl'
    path.write_text('\n'.join(samples),encoding='utf8')
    summary=fit_reference_angles(cfg,path,refs)
    assert summary['SA2']['verified'] and summary['SA2']['angles']['yaw']==pytest.approx(5.)
    updated=apply_calibration(cfg,summary,path,refs)
    assert all(a['aoa_verified']for g in updated['clusters'] for a in g['profile']['anchors']if a['id']=='SA2')
    assert not any(a['aoa_verified']for _,a in physical_anchors(cfg))
    refs[-1]['xyz']=[.3,2.4,.6]
    assert not fit_reference_angles(cfg,path,refs)['SA2']['verified']
    refs[-1]['xyz']=refs[0]['xyz']
    with pytest.raises(ValueError):
        fit_reference_angles(cfg,path,refs)

def test_validate_stationary_rejects_insufficient_intervals():
    from uwb_board_programmer.reference_test import reference_test
    cfg = surveyed()
    result = reference_test(cfg,[],10,25,'T1')
    assert result['publish'] is False
    assert result['results']['tdoa']['reason_code']=='insufficient_constraints'
    assert result['results']['hybrid']['reason_code']=='insufficient_aoa'
    with pytest.raises(ValueError):
        reference_test(cfg,[],10,10,'T2')
