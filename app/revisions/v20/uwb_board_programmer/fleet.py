"""Independent RF clocks per cluster and a live device register."""
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, replace
import math
import uuid

from .event_time import HostTime, iso
from .models import Profile
from .window_config import WindowConfig
from .window_engine import WindowedPipeline
from .window_solver import TrajectorySolver


def uwb_mac(value):
    value = value.strip().upper()
    if len(value) != 16:
        raise ValueError('UWB MAC must contain 16 hexadecimal digits')
    try:
        contents = bytes.fromhex(value)
    except ValueError as error:
        raise ValueError('UWB MAC must contain 16 hexadecimal digits') from error
    if len(contents) != 8 or not any(contents):
        raise ValueError('Invalid UWB MAC')
    return value


@dataclass(frozen=True)
class Slot:
    id: str
    mac: str
    role: str
    cluster_id: str = ''
    generation: int = 0
    other_clusters: tuple = ()

    @property
    def clusters(self):
        return (self.cluster_id, *self.other_clusters) if self.cluster_id else ()


def physical_anchors(settings):
    """Collect explicitly shared receivers once, requiring one physical calibration."""
    groups = {}
    shared = set(settings.get('shared_anchors', []))
    for cluster in settings['clusters']:
        for anchor in cluster['profile']['anchors']:
            aid = anchor['id']
            if aid not in groups:
                groups[aid] = ([], anchor)
            memberships, original = groups[aid]
            if memberships:
                if aid not in shared or cluster['id'] in memberships:
                    raise ValueError('Duplicate Anchor ID. Declare a shared slave explicitly: ' + aid)
                if original['role'] != 'slave' or anchor['role'] != 'slave':
                    raise ValueError('Only Slave Anchors can be shared: ' + aid)
                if (uwb_mac(original['mac']) != uwb_mac(anchor['mac'])
                        or any(original.get(k) != anchor.get(k) for k in
                               ('position', 'yaw', 'pitch', 'roll', 'rx_bias_m', 'aoa_verified'))):
                    raise ValueError('Shared Anchor requires identical MAC, position and calibration: ' + aid)
            memberships.append(cluster['id'])
    if any(aid not in groups or len(groups[aid][0]) < 2 for aid in shared):
        raise ValueError('Shared Anchor must belong to at least two clusters')
    return list(groups.values())


class Fleet:
    """Owned by one processing thread. Never combines raw ticks across clusters."""

    def __init__(self, settings, *, clock=None, replay=False, record=None, rf_only=False):
        self.settings = deepcopy(settings)
        self.clock = clock or HostTime()
        self.replay = replay
        self.synthetic = False
        self.record = record or (lambda kind, data: None)
        self.session_id = uuid.uuid4().hex
        self.slots = {}
        self.profiles = {}
        self.pipelines = {}
        self.health = {}
        self.candidates = {}
        self.angles = {}
        self.recent = deque(maxlen=600)
        self.events = deque(maxlen=120)
        self.latest = {}
        self.active_cluster = {}
        self.last_windows = {}
        self.ready_state = {}
        self.revisions = []
        self.observations = 0
        self.accepted_fixes = 0
        self.selected_mode = 'tdoa'
        self.rf_only = rf_only
        self.compute = not rf_only
        self.monitor_enabled = False
        from .motion_monitor import MotionMonitor
        self.monitor = MotionMonitor(self)
        self.rf_links = {}
        self.masters = {}
        self.retired_macs = {uwb_mac(mac) for mac in settings.get('retired_macs', [])}
        self.traces = {}
        clusters, tags = settings['clusters'], settings['tags']
        if not 1 <= len(clusters) <= 4 or not 1 <= len(tags) <= 8:
            raise ValueError('Configure 1â€“4 clusters and 1â€“8 tags')
        if self.rf_only:
            from .commissioning import checked_draft
            self.settings = checked_draft(settings)
            clusters, tags = self.settings['clusters'], self.settings['tags']
        for memberships, anchor in physical_anchors(self.settings):
            self._add_slot(Slot(anchor['id'], uwb_mac(anchor['mac']), anchor['role'],
                                memberships[0], other_clusters=tuple(memberships[1:])))
        for row in tags:
            self._add_slot(Slot(row['id'], uwb_mac(row['mac']), 'tag'))
        shared_frame = None
        for row in clusters:
            cid = row['id']
            if not cid or cid in self.masters:
                raise ValueError('Cluster IDs must be unique')
            profile = Profile.from_dict(row['profile'])
            for anchor in profile.anchors:
                anchor.mac = self.slots[anchor.id].mac
            masters = [a for a in profile.anchors if a.role == 'master']
            if len(masters) != 1:
                raise ValueError('Each cluster requires exactly one master')
            self.masters[cid] = masters[0].id
            if self.rf_only:
                self.profiles[cid] = profile
                continue
            if not profile.survey_verified:
                raise ValueError(f'{cid}: confirm surveyed coordinates first')
            frame = (profile.site_id, profile.floor_id)
            if len(clusters) > 1 and (not profile.floor_verified or profile.coordinate_frame != 'floor'
                                      or (shared_frame and frame != shared_frame)):
                raise ValueError('Clusters must be aligned to the same confirmed floor before handoff')
            shared_frame = frame
            profile.mode = 'fleet_3d'
            profile.positioning_engine = 'windowed_tdoa_v1'
            profile.transport = 'ble'
            profile.validate()
            # The validated transform is tied to the survey record. The runtime
            # keeps floor coordinates and manages physical identity separately.
            profile.alignment = {}
            profile.survey_archive = {}
            self.profiles[cid] = profile
            for tag in tags:
                self.pipelines[cid, tag['id']] = self._pipeline(cid, tag['id'])
        if len(self.anchor_slots()) > 16:
            raise ValueError('This preview supports up to 16 configured anchor slots')

    @staticmethod
    def from_profile(profile):
        return dict(clusters=[dict(id='Cluster 1', profile=profile.to_dict())],
                    tags=[dict(id=profile.tag_id, mac=profile.tag_mac)])

    def _add_slot(self, slot):
        if not slot.id.strip() or slot.id in self.slots:
            raise ValueError('Device IDs must be unique across clusters and tags')
        if slot.mac in self.retired_macs or any(slot.mac == other.mac for other in self.slots.values()):
            raise ValueError('UWB MAC is assigned or retired')
        self.slots[slot.id] = slot
        self.health[slot.id] = dict(state='waiting', boot=None, firmware=None)

    def anchor_slots(self):
        return [slot for slot in self.slots.values() if slot.role != 'tag']

    def _pipeline(self, cid, tag_id):
        profile = deepcopy(self.profiles[cid])
        profile.tag_id, profile.tag_mac = tag_id, self.slots[tag_id].mac
        pipe = WindowedPipeline(profile, allow_history=self.replay, clock=self.clock,
                                session_id=f'{self.session_id}/{cid}/{tag_id}',
                                record=lambda kind, data: self._record(cid, tag_id, kind, data),
                                fix=lambda data: self._fix(cid, tag_id, data))
        self._enable_comparison(pipe)
        return pipe

    def _enable_comparison(self, pipe):
        if self.selected_mode != 'tdoa' and pipe.comparison_solver is None:
            pipe.comparison_solver = TrajectorySolver(pipe.profile, pipe.config, with_aoa=True)
        elif self.selected_mode == 'tdoa':
            pipe.comparison_solver = None

    def set_mode(self, mode):
        if mode not in ('tdoa', 'hybrid', 'compare'):
            raise ValueError('Unknown positioning mode')
        self.selected_mode = mode
        for pipe in self.pipelines.values():
            self._enable_comparison(pipe)
        if mode == 'tdoa':
            for key in [key for key in self.latest if key[2] == 'hybrid']:
                del self.latest[key]
            for pipe in self.pipelines.values():
                pipe.algorithm_windows.pop('hybrid', None)

    def _record(self, cluster_id, tag_id, kind, data):
        if kind != 'observation':
            event = dict(data, cluster_id=cluster_id, tag_id=tag_id)
            if kind == 'window_closed':
                self.last_windows[cluster_id, tag_id, data['algorithm']] = event
            self.record(kind, event)

    def _fix(self, cid, tid, data):
        self.accepted_fixes += 1
        self.latest[cid, tid, data['algorithm']] = dict(
            data, cluster_id=cid, xyz=[data[axis] for axis in ('x_m', 'y_m', 'z_m')])

    def event(self, kind, **data):
        event = dict(kind=kind, time=iso(self.clock.utc()), **data)
        self.events.append(event)
        self.record(kind, event)

    def replacement(self, identifier, new_mac, *, verified_role, location_confirmed=False):
        old = self.slots[identifier]
        mac = uwb_mac(new_mac)
        if (mac == old.mac or mac in self.retired_macs
                or any(s.mac == mac for s in self.slots.values())):
            raise ValueError('Replacement MAC is already assigned or retired')
        if verified_role != old.role:
            raise ValueError('New board role must match the slot')
        if old.role != 'tag' and not location_confirmed:
            raise ValueError('Confirm the antenna location and check calibration first')
        return replace(old, mac=mac, generation=old.generation+1)

    def replace_slot(self, identifier, new_mac, *, verified_role, location_confirmed=False):
        old = self.slots[identifier]
        slot = self.replacement(identifier, new_mac, verified_role=verified_role,
                                location_confirmed=location_confirmed)
        mac = slot.mac
        self.slots[identifier] = slot
        self.monitor.reset()
        self.retired_macs.add(old.mac)
        self.health[identifier] = dict(state='pending_validation', boot=None, firmware=None)
        self.angles = {k: v for k, v in self.angles.items() if identifier not in k}
        if old.role == 'tag':
            self.rf_links = {pair: link for pair, link in self.rf_links.items() if identifier not in pair}
            for (cid, tid), pipe in self.pipelines.items():
                if tid == identifier:
                    pipe.profile.tag_mac = mac
                    pipe._restart_track('tag_replaced')
            self._forget_fixes(tag_id=identifier)
            self.traces = {key: trace for key, trace in self.traces.items() if key[0] != identifier}
            next(row for row in self.settings['tags'] if row['id'] == identifier)['mac'] = mac
        else:
            for row in self.settings['clusters']:
                cid = row['id']
                if cid not in old.clusters:
                    continue
                profile = self.profiles[cid]
                for current in (profile, *(pipe.profile for (cluster, _), pipe in self.pipelines.items()
                                           if cluster == cid)):
                    anchor = next(a for a in current.anchors if a.id == identifier)
                    anchor.mac = mac
                    anchor.aoa_verified = False
                    anchor.rx_bias_m = 0.
                if row['profile'].get('alignment'):
                    row.setdefault('survey_reference', deepcopy(row['profile']))
                if self.rf_only:
                    anchor = next(a for a in row['profile']['anchors'] if a['id'] == identifier)
                    anchor.update(mac=mac, aoa_verified=False, rx_bias_m=0.)
                else:
                    row['profile'] = profile.to_dict()
            self.reset_anchor(identifier)
        self.settings['retired_macs'] = sorted(self.retired_macs)
        outcome = dict(device_id=identifier, previous_mac=old.mac, mac=mac, role=old.role,
                       cluster_id=old.cluster_id, generation=slot.generation)
        self.revisions.append(outcome)
        self.event('board_replaced', **outcome)
        return slot

    def _forget_fixes(self, *, cluster_id=None, tag_id=None):
        for key in list(self.latest):
            if (cluster_id is None or key[0] == cluster_id) and (tag_id is None or key[1] == tag_id):
                del self.latest[key]

    def reset_anchor(self, anchor_id):
        self.monitor.reset()
        slot = self.slots.get(anchor_id)
        if not slot or slot.role == 'tag':
            return
        for (cid, _), pipe in self.pipelines.items():
            if cid not in slot.clusters:
                continue
            if slot.role == 'master':
                pipe.reset(anchor_id)
            else:
                pipe.clocks[anchor_id] = pipe.clock_factory()
                pipe.counters[anchor_id] = type(pipe.counters[anchor_id])()
                for seq, group in list(pipe.groups.items()):
                    if anchor_id in group['items']:
                        del group['items'][anchor_id]
                        group['event_ticks'] = None
                        if not group['items']:
                            del pipe.groups[seq]
                pipe.algorithm_windows.clear()
                pipe.solver.previous = None
                if pipe.comparison_solver is not None:
                    pipe.comparison_solver.previous = None
            pipe.boots.pop(anchor_id, None)
            pipe.last_rx.pop(anchor_id, None)
        # A historical fix can rely on the removed board, so drop the current
        # solution in this cluster until a new window has been validated.
        for cid in slot.clusters:
            self._forget_fixes(cluster_id=cid)
            for key in [key for key in self.last_windows if key[0] == cid]:
                del self.last_windows[key]
        self.rf_links = {pair: link for pair, link in self.rf_links.items() if anchor_id not in pair}

    def _observe_blink(self, tag_id, frame):
        """Count sequence changes once per Tag, even with multiple shared receivers."""
        if not 0 <= frame <= 0xffffffff:
            return
        health = self.health[tag_id]
        now = self.clock.monotonic()
        stats = health.setdefault('blink_health', dict(rollbacks=0, longest_gap_s=0.))
        if 'frame' in stats:
            distance = (frame - stats['frame']) % (1 << 32)
            if distance == 0:
                return
            gap = now - stats['last_time']
            if distance >= (1 << 31):
                # BLE deliveries for adjacent frames may arrive out of order.
                if frame > 3 or stats['frame'] < 5 or gap < 0.6:
                    return
                stats['rollbacks'] += 1
                self.event('blink_counter_restart', tag_id=tag_id, previous=stats['frame'],
                           frame=frame, gap_s=round(gap, 3))
            elif now - stats['last_time'] < .6 and distance > 8:
                return
            stats['longest_gap_s'] = max(stats['longest_gap_s'], gap)
        stats.update(frame=frame, last_time=now)

    def accept(self, observation, *, source_mac=None, generation=None, arrived=None):
        slot = self.slots.get(observation.anchor_id)
        if slot is None or slot.role == 'tag':
            return False
        if source_mac is not None and (slot.mac != source_mac or slot.generation != generation):
            return False
        peer = observation.peer_mac.upper()
        if observation.frame_type == 'SYNC':
            # One RF domain per master. Only route a SYNC to that master's clocks.
            cluster = next((cid for cid in slot.clusters
                            if self.slots[self.masters[cid]].mac == peer), None)
            if cluster is None or slot.role != 'slave':
                return False
            peer_id = self.masters[cluster]
            targets = [pipe for (cid, _), pipe in self.pipelines.items() if cid == cluster]
        elif observation.frame_type == 'BLINK':
            tag = next((s for s in self.slots.values() if s.role == 'tag' and s.mac == peer), None)
            if tag is None:
                return False
            peer_id = tag.id
            # One physical BLINK and one recording, independent local time conversion.
            targets = [] if self.rf_only else [self.pipelines[cid, tag.id] for cid in slot.clusters]
            if not observation.status:
                self._observe_blink(tag.id, observation.frame_number)
                self.health[tag.id]['state'] = 'receiving'
                self.health[tag.id]['last_observation'] = self.clock.monotonic()
            self.angles[tag.id, slot.id] = observation
            self.recent.append((self.clock.monotonic(), ' / '.join(slot.clusters), tag.id, slot.id, observation))
        else:
            return False
        if not observation.status:
            link = self.rf_links.setdefault((slot.id, peer_id), dict(count=0, usable=0))
            valid_tx = observation.tx is not None and observation.tx_bits == 64
            if observation.frame_type == 'BLINK' or valid_tx:
                link['usable'] += 1
                link['last_usable'] = self.clock.monotonic()
            link.update(count=link['count'] + 1, last_seen=self.clock.monotonic(),
                        tx_bits=observation.tx_bits if observation.tx is not None else 0)
        self.observations += 1
        self.health[slot.id]['last_observation'] = self.clock.monotonic()
        if self.replay:
            self.health[slot.id]['state'] = 'recorded'
        for pipe in targets:
            pipe.compute = self.compute
            pipe.accept(observation, received_mono=arrived)
        return True

    def set_window(self, values):
        config = WindowConfig.from_dict(values)
        from dataclasses import asdict
        self.session_id = uuid.uuid4().hex
        for profile in self.profiles.values():
            profile.window_settings = asdict(config)
        for row in self.settings['clusters']:
            row['profile']['window_settings'] = asdict(config)
        for (cid, tid), pipe in list(self.pipelines.items()):
            # Keep synchronized clocks and recent RF data when regrouping.
            # Schedule the first future deadline under the new settings.
            successor = self._pipeline(cid, tid)
            successor.clocks, successor.boots = pipe.clocks, pipe.boots
            successor.counters, successor.master_epoch = pipe.counters, pipe.master_epoch
            successor.last_rx = pipe.last_rx
            successor.groups, successor.bridge = pipe.groups, pipe.bridge
            successor.latest_sequence = pipe.latest_sequence
            if successor.bridge is not None:
                elapsed = self.clock.monotonic() - successor.bridge.origin_mono
                previous = (elapsed-config.window_duration_s-config.window_close_grace_s)/config.window_step_s
                successor.next_window = max(0, math.floor(previous)+1)
            for clock in successor.clocks.values():
                clock.retention_s = config.buffer_retention_s
            self.pipelines[cid, tid] = successor
        self.latest.clear()
        self.traces.clear()
        self.last_windows.clear()
        self.monitor.reset()
        self.event('window_updated', settings=asdict(config))

    def expire(self):
        if self.compute:
            for pipe in self.pipelines.values():
                pipe.expire()
            self._select_fixes()

    def _select_fixes(self):
        now = self.clock.monotonic()
        candidates = {}
        for (cid, tid, algorithm), fix in self.latest.items():
            age = now - fix['state_time_mono_ns']/1e9
            if age <= max(3., fix['algorithmic_delay_s'] + 1.5):
                candidates.setdefault((tid, algorithm), []).append(dict(fix, age_s=max(0.,age)))
        chosen = []
        for key, fixes in candidates.items():
            best = min(fixes, key=lambda row: (row['accuracy_m'] + .15*row['age_s'], row['cluster_id']))
            current = next((row for row in fixes if row['cluster_id']==self.active_cluster.get(key)), None)
            if current and current['accuracy_m'] <= 1.2*best['accuracy_m'] and current['age_s'] <= best['age_s']+.75:
                best = current
            if self.active_cluster.get(key) != best['cluster_id']:
                self.event('cluster_selected', tag_id=key[0], algorithm=key[1],
                           previous_cluster=self.active_cluster.get(key), cluster_id=best['cluster_id'])
                self.active_cluster[key] = best['cluster_id']
            trace = self.traces.setdefault(key, deque(maxlen=45))
            if not trace or best['state_time_mono_ns'] > trace[-1]['state_time_mono_ns']:
                trace.append({k: best[k] for k in ('state_time_mono_ns', 'xyz', 'solution_id')})
            chosen.append(best)
        return chosen

    def snapshot(self):
        now = self.clock.monotonic()
        chosen = self._select_fixes()
        display = {}
        if self.monitor_enabled and self.compute and not self.rf_only:
            self.monitor.process(now)
            fallback = self.monitor.snapshot(now)
            # One result per physical tag and method for both sinks. A fresh
            # validated fix always takes precedence over a visual estimate.
            for candidate in fallback:
                key = candidate['tag_id'],candidate['algorithm']
                if not any((f['tag_id'],f['algorithm'])==key for f in chosen):
                    chosen.append(candidate)
                    display[key] = self.monitor.paths[key]
        clocks = {}
        windows = []
        for (cid, tid), pipe in self.pipelines.items():
            # SYNC is replicated to tag pipelines. Report it once per physical link.
            for aid, clock in pipe.clocks.items():
                key = cid, aid
                if key in clocks:
                    continue
                sync = dict(ready=clock.ready(), samples=len(clock.samples), reason=clock.not_ready_reason())
                clocks[key] = sync
                if self.ready_state.get(key, False) != sync['ready']:
                    self.ready_state[key] = sync['ready']
                    self.event('sync_ready' if sync['ready'] else 'sync_lost', anchor_id=aid,
                               cluster_id=cid, master_id=self.masters[cid], reason=sync['reason'])
            windows.extend(dict(value, cluster_id=cid, tag_id=tid)
                           for value in pipe.algorithm_windows.values())
        devices = []
        for ident, slot in self.slots.items():
            state = deepcopy(self.health[ident])
            seen = state.get('last_observation')
            if slot.role == 'tag' and seen is not None and now-seen > 3:
                state['state'] = 'stale'
            links = {}
            if slot.role == 'slave':
                for cid in slot.clusters:
                    master = self.masters[cid]
                    links[cid] = dict(master=master, **clocks.get((cid, ident), {}))
            devices.append(dict(id=ident, mac=slot.mac, role=slot.role, cluster_id=' / '.join(slot.clusters),
                                clusters=list(slot.clusters), clocks=links,
                                clock=clocks.get((slot.cluster_id, ident)), **state))
        radio = []
        for (anchor, peer), value in self.rf_links.items():
            sync = self.slots[peer].role == 'master'
            last = value.get('last_usable')
            radio.append(dict(anchor_id=anchor, peer_id=peer, count=value['count'], usable=value['usable'],
                              age_s=max(0., now-value['last_seen']), tx_bits=value['tx_bits'],
                              fresh=last is not None and now-last < (2.5 if sync else 3.),
                              frame='SYNC' if sync else 'BLINK'))
        if self.replay:
            windows = list(self.last_windows.values())
        return dict(now=now, routing_estimates=self.monitor_enabled, monitor_issues=[dict(tag_id=k[0], algorithm=k[1], reason=v)
                        for k, v in self.monitor.issues.items()] if self.monitor_enabled else [], devices=devices, fixes=chosen, windows=windows, rf_links=radio, rf_only=self.rf_only,
                    trajectories=[dict(tag_id=key[0], algorithm=key[1], points=list(trace))
                                  for key, trace in {**self.traces,**display}.items()],
                    candidates=list(self.candidates.values()), events=list(self.events),
                    observations=self.observations, accepted_fixes=self.accepted_fixes,
                    recent=list(self.recent), mode=self.selected_mode, replay=self.replay, synthetic=self.synthetic,
                    positions={a.id: a.position for p in self.profiles.values() for a in p.anchors if a.position is not None},
                    config=deepcopy(self.settings))
