"""Board identities before survey, and promotion to a measured fleet profile."""
from copy import deepcopy
from dataclasses import asdict

from .fleet import Fleet, physical_anchors, uwb_mac
from .models import Anchor, Profile


def new_draft(anchor_counts, tag_count):
    if not anchor_counts or any(not 4 <= n <= 8 for n in anchor_counts) or not 1 <= tag_count <= 8:
        raise ValueError('กำหนด Anchor คลัสเตอร์ละ 4–8 ตัว และ Tag 1–8 ตัว')
    tags = [{'id': f'T{slot}', 'mac': f'{0x0200000000000100 + slot:016X}'} for slot in range(1, tag_count+1)]
    clusters = []
    slot = 1
    for cluster, count in enumerate(anchor_counts, 1):
        profile = Profile.for_mode('tdoa_4')
        profile.anchors = []
        for index in range(slot, slot + count):
            mac = 0x0200000000000000 + index + (256 if index >= 256 else 0)
            profile.anchors.append(Anchor(f'A{index}', f'{mac:016X}', 'master' if index == slot else 'slave'))
        profile.tag_id, profile.tag_mac = tags[0]['id'], tags[0]['mac']
        clusters.append({'id': f'Cluster {cluster}', 'profile': profile.to_dict()})
        slot += count
    return {'stage': 'commissioning', 'clusters': clusters, 'tags': tags}


def overlapping_draft():
    """Six physical receivers, two overlapping four-anchor domains, two tags."""
    settings = new_draft([4, 4], 2)
    first, second = [group['profile']['anchors'] for group in settings['clusters']]
    for slot, identifier in zip(first + second[:2], ('MA1', 'SA1', 'SA2', 'SA3', 'MA2', 'SA4')):
        slot['id'] = identifier
    second[:] = [second[0], deepcopy(first[2]), deepcopy(first[3]), second[1]]
    settings['shared_anchors'] = ['SA2', 'SA3']
    return checked_draft(settings)


def checked_draft(settings):
    settings = deepcopy(settings)
    if settings.get('stage') != 'commissioning':
        raise ValueError('เปิดผังเตรียมบอร์ดก่อน')
    slots, macs, clusters = set(), set(), set()
    if not 1 <= len(settings['tags']) <= 8 or not settings['clusters']:
        raise ValueError('ผังต้องมีอย่างน้อยหนึ่งคลัสเตอร์และ Tag 1–8 ตัว')
    for cluster in settings['clusters']:
        anchors = cluster['profile']['anchors']
        if (not cluster['id'].strip() or cluster['id'] in clusters or not 4 <= len(anchors) <= 8
                or sum(row['role'] == 'master' for row in anchors) != 1
                or any(row['role'] not in ('master', 'slave') for row in anchors)):
            raise ValueError('แต่ละคลัสเตอร์ต้องมี ID ที่ไม่ซ้ำ 1 Master และ Anchor รวม 4–8 ตัว')
        clusters.add(cluster['id'])
    rows = settings['tags'] + [a for _, a in physical_anchors(settings)]
    for row in rows:
        mac = uwb_mac(row['mac'])
        if not row['id'].strip() or row['id'] in slots or mac in macs:
            raise ValueError('ID และ MAC ต้องไม่ซ้ำทั้งระบบ')
        slots.add(row['id'])
        macs.add(mac)
        row['mac'] = mac
    for cluster in settings['clusters']:
        for row in cluster['profile']['anchors']:
            row['mac'] = uwb_mac(row['mac'])
    return settings


def set_master(settings, cluster_id, identifier):
    settings = checked_draft(settings)
    if identifier in settings.get('shared_anchors', []):
        raise ValueError('Anchor ที่ใช้ร่วมกันต้องเป็น Slave ทั้งสองคลัสเตอร์')
    group = next(group for group in settings['clusters'] if group['id'] == cluster_id)
    if not any(anchor['id'] == identifier for anchor in group['profile']['anchors']):
        raise ValueError('ไม่พบ Anchor ในคลัสเตอร์ที่เลือก')
    for anchor in group['profile']['anchors']:
        anchor['role'] = 'master' if anchor['id'] == identifier else 'slave'
    return settings


def measured_profile(settings, coordinates, bounds, site_id, floor_id):
    settings = checked_draft(settings)
    if len(settings['clusters']) > 4 or len(physical_anchors(settings)) > 16:
        raise ValueError('เลือกผังย่อยสำหรับคำนวณตำแหน่ง ไม่เกิน 4 คลัสเตอร์และ 16 Anchor ต่อผัง')
    del settings['stage']
    for group in settings['clusters']:
        profile = Profile.from_dict(group['profile'])
        profile.site_id, profile.floor_id = site_id, floor_id
        profile.tag_id, profile.tag_mac = (settings['tags'][0][key] for key in ('id', 'mac'))
        profile.coordinate_frame = 'floor'
        profile.floor_verified = profile.survey_verified = True
        profile.bounds = bounds
        for anchor in profile.anchors:
            anchor.position = coordinates[anchor.id]
            anchor.aoa_verified = False
        group['profile'] = asdict(profile)
    return Fleet(settings).settings
