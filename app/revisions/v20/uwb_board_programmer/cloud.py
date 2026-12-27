import queue,threading,time
from collections import OrderedDict
from datetime import datetime,timezone
import numpy as np
import requests,socketio
from .models import utc
BASE='https://api-uwb.mangosgo.com'

def pull_config(token,base=BASE):
    if not token.strip():raise ValueError('Enter gateway bearer token (dashboard password is not a gateway token)')
    response=requests.get(base+'/api/v1/edge/config',headers={'Authorization':'Bearer '+token.strip()},timeout=(5,15))
    if response.status_code==401:raise ValueError('Gateway token invalid/revoked')
    response.raise_for_status();body=response.json()
    if not body.get('ok') or not isinstance(body.get('data'),dict):raise ValueError('Invalid edge/config response')
    return body['data']

def validate_scope(profile,config):
    from .fleet_cloud import ClusterScope
    if isinstance(profile, ClusterScope):
        return profile.check(config)
    from .coordinates import require_floor
    require_floor(profile)
    if config.get('site',{}).get('id')!=profile.site_id:raise ValueError('Gateway belongs to another site')
    if profile.floor_id not in {f['id'] for f in config.get('floors',[])}:raise ValueError('Gateway floor scope does not match profile')
    floor=next(f for f in config['floors'] if f['id']==profile.floor_id)
    for local,remote in [('origin_x','originXM'),('origin_y','originYM'),('length','lengthM'),('width','widthM'),('height','heightM')]:
        if profile.floor_geometry.get(local) is not None and floor.get(remote) is not None:
            if not np.isclose(profile.floor_geometry[local],floor[remote],rtol=0,atol=.01):raise ValueError('Floor geometry changed; review alignment before publishing')
    anchors={a['id']:a for a in config.get('anchors',[])}
    for a in profile.anchors:
        remote=anchors.get(a.id)
        if not remote:raise ValueError('Provision anchor '+a.id+' on RTLS first')
        if remote.get('floorId')!=profile.floor_id:raise ValueError(a.id+' floor mismatch')
        if remote.get('role')!=a.role:raise ValueError(a.id+' role mismatch')
        xyz=[remote.get('posXM'),remote.get('posYM'),remote.get('posZM')]
        if a.position is None or any(x is None for x in xyz) or not np.allclose(xyz,a.position,rtol=0,atol=.01):raise ValueError(a.id+' surveyed position differs from RTLS (>1 cm)')
    return True

def position_payload(fix,gateway_id):
    keys=['site_id','floor_id','tag_id','x_m','y_m','z_m','accuracy_m','num_anchors_used','residual','time']
    return {**{k:fix[k] for k in keys},'engine_id':gateway_id,**{k:fix[k] for k in ('quality','warning','accepted') if k in fix}}

class CloudClient:
    def __init__(self,profile,token,gateway_id,log,health,base=BASE):
        if not gateway_id.strip():raise ValueError('Gateway ID is required')
        self.profile=profile;self.token=token.strip();self.gateway_id=gateway_id.strip();self.log=log;self.health=health;self.base=base
        self.queue=queue.Queue(256);self.stop_event=threading.Event();self.refresh=threading.Event();self.connected=False;self.ready=False;self.ack_ok=0;self.ack_error=0;self.dropped=0
        self.position_acks={}
        self.pending_positions = OrderedDict()
        self.pending_lock = threading.Lock()
        self.coalesced = 0
        self.ack_events={};self.error_events={};self.config_issue=None;self.started=time.monotonic();self.sio=None;self.thread=threading.Thread(target=self.run,daemon=True,name='rtls-cloud')
    def start(self):self.thread.start()
    def enqueue(self,event,payload,max_queue_age_s=2,expires_mono=None):
        # No backfill: record locally, discard while disconnected or outside the freshness budget.
        if not self.connected or not self.ready:self.dropped+=1;return
        packet = (time.monotonic(), event, payload, max_queue_age_s, expires_mono)
        if event == 'edge:position':
            # Keep only the latest live fix per tag. Rotate tags fairly even
            # when one receiver produces far more frames than the other.
            with self.pending_lock:
                tag = payload['tag_id']
                if tag in self.pending_positions:
                    self.coalesced += 1
                elif len(self.pending_positions) >= 256:
                    self.pending_positions.popitem(last=False)
                    self.dropped += 1
                self.pending_positions[tag] = packet
            return
        try:self.queue.put_nowait(packet)
        except queue.Full:self.dropped+=1
    def _next_packet(self):
        with self.pending_lock:
            if self.pending_positions:
                return self.pending_positions.popitem(last=False)[1]
        return self.queue.get(timeout=.05)

    def publish_fix(self,fix):
        expires_mono=None
        if 'state_time_utc' in fix:
            try:
                state_time=datetime.fromisoformat(fix['state_time_utc'].replace('Z','+00:00'))
                age=(datetime.now(timezone.utc)-state_time).total_seconds()
                if not -2<=age<=fix['max_publish_position_age_s']:
                    self.dropped+=1;return
                expires_mono=time.monotonic()+fix['max_publish_position_age_s']-age
            except (ValueError,KeyError,TypeError):
                self.dropped+=1;return
        self.enqueue('edge:position',position_payload(fix,self.gateway_id),fix.get('max_publish_queue_age_s',2),expires_mono)
    def publish_raw(self,payload):self.enqueue('edge:rawMeasurement',payload)
    def ack(self,event,payload):
        result=self.sio.call(event,payload,namespace='/edge',timeout=5)
        if not isinstance(result,dict) or result.get('ok') is not True:
            self.ack_error+=1;self.error_events[event]=self.error_events.get(event,0)+1;self.log(event+' rejected: '+str(result));return False
        self.ack_ok+=1;self.ack_events[event]=self.ack_events.get(event,0)+1
        if event=='edge:position':
            mac=payload.get('tag_id','')
            self.position_acks[mac]=self.position_acks.get(mac,0)+1
            self.log('RTLS position acknowledged for '+str(payload.get('tag_id',''))+' at '+str(payload.get('time','')))
        return True
    def close(self):
        self.stop_event.set()
        if self.sio:
            try:self.sio.disconnect()
            except Exception:pass
        self.thread.join(timeout=3)
    def apply_config(self,cfg):
        self.config=cfg;self.ready=False;self.config_issue=None
        try:validate_scope(self.profile,cfg);self.ready=True
        except ValueError as error:
            self.config_issue=str(error)
            self.log('Gateway authenticated; publishing paused until configuration matches: '+self.config_issue)
    def run(self):
        backoff=2
        while not self.stop_event.is_set():
            try:
                cfg=pull_config(self.token,self.base);self.apply_config(cfg)
                if self.config_issue and hasattr(self.profile,'check'):
                    self.stop_event.set()
                    return
                if self.stop_event.is_set():
                    return
                self.sio=socketio.Client(reconnection=False,request_timeout=10,logger=False,engineio_logger=False)
                self.sio.on('edge:configChanged',lambda *_:self.refresh.set(),namespace='/edge')
                self.sio.on('edge:error',lambda data:self.log('RTLS edge error '+str(data)),namespace='/edge')
                self.sio.on('disconnect',lambda *_:setattr(self,'connected',False),namespace='/edge')
                self.sio.connect(self.base,auth={'token':self.token},namespaces=['/edge'],wait_timeout=15)
                self.connected=True;backoff=2;self.log('RTLS connected; config '+str(cfg.get('configVersion')))
                heartbeat=0;status_at=0;config_at=time.monotonic()
                while not self.stop_event.is_set() and self.connected:
                    now=time.monotonic()
                    if self.refresh.is_set() or now-config_at>300:
                        self.ready=False;cfg=pull_config(self.token,self.base);self.apply_config(cfg);self.refresh.clear();config_at=now
                        if self.config_issue and hasattr(self.profile,'check'):
                            self.stop_event.set()
                            return
                    state=self.health()
                    if now-heartbeat>=20:
                        accepted=self.ack('edge:heartbeat',{'gateway_id':self.gateway_id,'site_id':self.config['site']['id'],'timestamp':utc(),'clock_status':state.get('clock_status','unknown'),'uptime_seconds':int(now-self.started),'software_version':'UWBBoardProgrammer/2.10.0'})
                        if heartbeat==0 and not accepted:raise ValueError('Initial heartbeat rejected: check gateway ID/token')
                        heartbeat=now
                    if self.ready and now-status_at>=30:
                        for row in state.get('devices',[]):
                            self.ack('edge:deviceStatus',{'site_id':self.profile.site_id,'floor_id':self.profile.floor_id,'timestamp':utc(),**row})
                        status_at=now
                    try:born,event,payload,max_queue_age,expires_mono=self._next_packet()
                    except queue.Empty:continue
                    if (not self.ready or time.monotonic()-born>max_queue_age or
                        expires_mono is not None and time.monotonic()>expires_mono):self.dropped+=1;continue
                    self.ack(event,payload)
            except Exception as e:
                # Never include the token, request headers, or dashboard password in logs.
                message=str(e).replace(self.token,'[redacted]')
                if hasattr(self.profile,'check'):
                    self.config_issue = ('Token ใช้ไม่ได้ · ตรวจ Bearer Token ของ Gateway' if 'token' in message.lower()
                                         else 'ติดต่อ Gateway ไม่สำเร็จ · ตรวจ Gateway ID และเครือข่าย')
                self.log('RTLS: '+message)
            finally:
                self.connected=False;self.ready=False
                if self.sio:
                    try:self.sio.disconnect()
                    except Exception:pass
                with self.pending_lock:
                    self.dropped += len(self.pending_positions)
                    self.pending_positions.clear()
                while True:
                    try:self.queue.get_nowait();self.dropped+=1
                    except queue.Empty:break
            self.stop_event.wait(backoff);backoff=min(60,backoff*2)
