"""Local BLE and recorded-data entry points for the cluster preview."""
import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import queue
import threading
import time

from .ble_controller import run_ble
from .ble_transport import Binding, Central
from .event_time import ReplayTime
from .fleet import Fleet, uwb_mac
from .models import Observation, Profile, unique_path, utc, save_new
from .protocol import parse_line


def replay_fleet(path, *, settings=None, mode='compare', update=None, stop=None, window_settings=None):
    """Use recorded host time. Read ordinary 2.9 and cluster recordings."""
    path = Path(path)
    stopped = stop or threading.Event()
    with path.open(encoding='utf-8') as source:
        header = json.loads(source.readline() or '{}')
        if header.get('kind') != 'header':
            raise ValueError('Missing recording header')
        clock = ReplayTime(header['recorded_utc'])
        data = header['data']
        settings = settings or data.get('fleet')
        if settings is None:
            settings = Fleet.from_profile(Profile.from_dict(data['profile']))
        fleet = Fleet(settings, clock=clock, replay=True, rf_only=data.get('rf_only') is True)
        fleet.synthetic = data.get('mode') == 'synthetic'
        fleet.monitor_enabled = bool(data.get('monitor'))
        fleet.set_mode(mode)
        if window_settings is not None:
            fleet.set_window(window_settings)
        if not data.get('fleet'):
            start = source.tell()
            for line in iter(source.readline, ''):
                if stopped.is_set():
                    break
                if json.loads(line).get('kind') == 'processing':
                    fleet.compute = False
                    break
            source.seek(start)
        last_update = 0.
        for line in source:
            if stopped.is_set():
                break
            row = json.loads(line)
            clock.advance_to(row['recorded_utc'])
            kind, value = row['kind'], row.get('data', {})
            if kind == 'processing' and not fleet.rf_only:
                fleet.compute = bool(value['enabled'])
                for slot in fleet.anchor_slots():
                    if slot.role == 'master':
                        fleet.reset_anchor(slot.id)
            elif kind == 'reset':
                identifier = value.get('anchor_id')
                if identifier in fleet.slots:
                    fleet.reset_anchor(identifier)
            elif kind == 'observation':
                fleet.accept(Observation(**value))
            elif kind == 'board_replaced':
                fleet.replace_slot(value['device_id'], value['mac'],
                                   verified_role=value['role'], location_confirmed=True)
            elif kind == 'monitor_updated':
                fleet.monitor.reset()
                fleet.monitor_enabled = bool(value.get('enabled'))
            elif kind == 'window_updated' and window_settings is None:
                fleet.set_window(value['settings'])
            elif kind in ('connected', 'disconnected', 'error', 'retrying'):
                anchor_id = value.get('anchor_id')
                if anchor_id in fleet.slots:
                    fleet.event(kind, **{k: v for k, v in value.items() if k not in ('kind', 'time')})
            fleet.expire()
            if update and time.monotonic()-last_update >= .25:
                update(fleet.snapshot())
                last_update = time.monotonic()
    return fleet.snapshot()


class FleetSession:
    """BLE callbacks enqueue records; only the processing thread mutates Fleet."""

    def __init__(self, root, settings, update, report):
        self.root = Path(root)
        self.path = unique_path(self.root/'data'/'sessions', 'cluster-session', '.jsonl')
        self.messages = queue.Queue(maxsize=4096)
        self.replacements = queue.SimpleQueue()
        self._writer = None
        self.fleet = Fleet(settings, record=self._write, rf_only=settings.get('stage') == 'commissioning')
        self.update, self.report = update, report
        self.stop = threading.Event()
        self.ble_ended = threading.Event()
        self.loop = self.central = None
        self.dropped = 0
        self._last_candidates = {}
        self.pending_replacement = None
        self.publisher = None
        self.threads = [threading.Thread(target=self._receive, daemon=True, name='Cluster BLE'),
                        threading.Thread(target=self._process, daemon=True, name='Cluster positioning')]

    @property
    def active(self):
        return any(thread.is_alive() for thread in self.threads)

    def start(self):
        self._writer = self.path.open('x', encoding='utf-8')
        self._write('header', {'fleet': self.fleet.settings, 'version': 'cluster-preview-v1', 'rf_only': self.fleet.rf_only, 'monitor':self.fleet.monitor_enabled})
        for thread in self.threads:
            thread.start()

    def close(self):
        if self.publisher:
            self.publisher.status = dict(devices=[], clock_status='unknown')
            self.publisher = None
        self.stop.set()
        if self.loop and self.central and not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(self.central.stop.set)
            except RuntimeError:
                pass

    def command(self, kind, **data):
        if self.stop.is_set():
            raise ValueError('The acquisition is closing')
        try:
            self.messages.put_nowait((time.monotonic(), '', kind, data))
        except queue.Full as error:
            raise ValueError('Acquisition queue is full; retry') from error

    def _write(self, kind, data):
        if self._writer is None:
            return
        line = json.dumps(dict(kind=kind, recorded_utc=utc(), data=data),
                          ensure_ascii=False, allow_nan=False)
        self._writer.write(line + '\n')

    def _ble_event(self, aid, kind, data):
        if kind == 'raw_ble':
            return
        try:
            self.messages.put_nowait((time.monotonic(), aid, kind, data))
        except queue.Full:
            self.dropped += 1

    def _candidate(self, mac, role, address):
        now = time.monotonic()
        if now-self._last_candidates.get(mac, -100.) >= 2:
            if len(self._last_candidates) >= 128:
                self._last_candidates.clear()
            self._last_candidates[mac] = now
            self._ble_event('', 'candidate', dict(mac=mac, role=role, address=address))

    def _receive(self):
        async def receive():
            self.loop = asyncio.get_running_loop()
            bindings = [Binding(s.id, s.mac, s.role, s.generation) for s in self.fleet.anchor_slots()]
            self.central = Central(bindings, self._ble_event, max_links=16, report_identity=True,
                                   discover_candidate=self._candidate)
            if self.stop.is_set():
                self.central.stop.set()
            await self.central.run()
        try:
            run_ble(receive())
        except Exception as error:
            self.report('BLE: ' + str(error))
        finally:
            self.ble_ended.set()

    def _read_identity(self, mac, role):
        candidate = self.fleet.candidates.get(mac)
        if (not candidate or candidate['role'] != role
                or time.monotonic()-candidate['seen_at'] > 12):
            raise ValueError('Select a recently discovered board with the matching role')

    def _replace(self, data):
        fleet = self.fleet
        identifier, mac = data['device_id'], uwb_mac(data['mac'])
        old = fleet.slots[identifier]
        self._read_identity(mac, old.role)
        if self.pending_replacement is not None:
            raise ValueError('Wait for the board identity check to finish')
        if old.role == 'master' and not data.get('old_master_off'):
            raise ValueError('Confirm the old Master has stopped transmitting')
        if old.role != 'tag' and (self.loop is None or self.central is None or self.ble_ended.is_set()):
            raise ValueError('The BLE receiver is not available')
        new = fleet.replacement(identifier, mac, verified_role=old.role,
                                location_confirmed=data.get('location_confirmed', False))
        if old.role == 'tag':
            self._commit_replacement(new)
            return
        self.pending_replacement = new
        fleet.event('replacement_verifying', device_id=identifier, mac=mac)
        coroutine = self.central.replace_binding(
            Binding(old.id, old.mac, old.role, old.generation),
            Binding(new.id, new.mac, new.role, new.generation),
            verified=lambda: self.replacements.put((new, None)))
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        except RuntimeError:
            coroutine.close()
            self.pending_replacement = None
            raise
        def changed(done):
            error = 'BLE stopped' if done.cancelled() else done.exception()
            if error:
                self.replacements.put((new, str(error)))
        future.add_done_callback(changed)

    def _commit_replacement(self, slot):
        self.pending_replacement = None
        if self.publisher is not None:
            self.publisher.client.ready = False
            self.publisher.client.config_issue = 'เปลี่ยนบอร์ดแล้ว · ตัดการเชื่อมต่อ RTLS แล้วเชื่อมใหม่เพื่อตรวจผัง'
            self.publisher.client.stop_event.set()
            self.publisher = None
        self.fleet.replace_slot(slot.id, slot.mac, verified_role=slot.role, location_confirmed=True)
        save_new(self.root/'data'/'fleet', 'fleet', self.fleet.settings)

    def _deliver_replacement(self):
        try:
            slot, error = self.replacements.get_nowait()
        except queue.Empty:
            return
        if slot != self.pending_replacement:
            return
        if error:
            self.pending_replacement = None
            self.fleet.event('replacement_rejected', device_id=slot.id, mac=slot.mac, reason=error)
            self.report(error)
        else:
            self._commit_replacement(slot)

    def _handle(self, received, identifier, kind, data):
        fleet = self.fleet
        if kind == 'replace':
            self._replace(data)
            return
        if kind == 'monitor':
            fleet.monitor.reset()
            fleet.monitor_enabled = bool(data['enabled'])
            self._write('monitor_updated',dict(enabled=fleet.monitor_enabled))
            return
        if kind == 'mode':
            fleet.set_mode(data['mode'])
            return
        if kind == 'window':
            fleet.set_window(data['settings'])
            return
        if kind == 'candidate':
            self._save_candidate(data, received)
            return
        slot = fleet.slots.get(identifier)
        if (slot is None or slot.mac != data.get('source_mac')
                or slot.generation != data.get('binding_generation')):
            return
        state = fleet.health[identifier]
        if kind == 'observation':
            if time.monotonic()-received > 2:
                return
            observation = parse_line(json.dumps(data), identifier)
            if not isinstance(observation, Observation):
                return
            if fleet.accept(observation, source_mac=slot.mac, generation=slot.generation, arrived=received):
                self._write('observation', asdict(observation))
                publisher = self.publisher
                if publisher and not self.stop.is_set():
                    publisher.measurement(fleet, observation)
            elif observation.frame_type == 'BLINK' and not observation.status:
                mac = uwb_mac(observation.peer_mac)
                if mac not in fleet.retired_macs:
                    self._save_candidate(dict(mac=mac, role='tag', address='UWB BLINK'), received)
            return
        if kind == 'reset':
            fleet.reset_anchor(identifier)
            self._write('reset', dict(anchor_id=identifier, reason=data.get('reason', 'link_reset')))
            return
        if kind == 'connected':
            state.update(state='connected', boot=data.get('boot'), firmware=data.get('firmware'))
        elif kind in ('disconnected', 'error', 'retrying'):
            state['state'] = kind
        fleet.event(kind, anchor_id=identifier, mac=slot.mac,
                    reason=data.get('reason') or data.get('message') or '',
                    firmware=data.get('firmware'), boot=data.get('boot'))

    def _save_candidate(self, value, received):
        fleet = self.fleet
        mac = value['mac']
        if mac in fleet.retired_macs:
            return
        if len(fleet.candidates) >= 80 and mac not in fleet.candidates:
            oldest = min(fleet.candidates, key=lambda key: fleet.candidates[key]['seen_at'])
            del fleet.candidates[oldest]
        fleet.candidates[mac] = dict(value, seen_at=received)

    def _process(self):
        last = 0.
        try:
            while not self.ble_ended.is_set() or not self.messages.empty() or not self.replacements.empty():
                try:
                    message = self.messages.get(timeout=.05)
                except queue.Empty:
                    message = None
                try:
                    self._deliver_replacement()
                    if message:
                        self._handle(*message)
                except (OSError, KeyError, RuntimeError, ValueError) as error:
                    self.report(str(error))
                now = time.monotonic()
                if self.messages.empty() and not self.stop.is_set():
                    self.fleet.expire()
                if now-last >= .2:
                    state = dict(self.fleet.snapshot(), queue_dropped=self.dropped)
                    publisher = self.publisher
                    if publisher and not self.stop.is_set():
                        publisher.update(self.fleet, state)
                    self.update(state)
                    self._writer.flush()
                    last = now
        except Exception as error:
            self.report('Cluster processing: ' + str(error))
            self.close()
        finally:
            self.update(dict(self.fleet.snapshot(), queue_dropped=self.dropped))
            try:
                self._write('closed', {})
                self._writer.close()
            except OSError as error:
                self.report('Cluster session recording: ' + str(error))
