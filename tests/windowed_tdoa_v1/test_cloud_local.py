"""Exercise the unchanged Socket.IO protocol against a loopback-only server."""
from datetime import datetime,timedelta,timezone
import json
from socketserver import ThreadingMixIn
import threading
import time
from wsgiref.simple_server import make_server,WSGIServer,WSGIRequestHandler
import socketio
from uwb_board_programmer.cloud import CloudClient
from uwb_board_programmer.models import Profile
from uwb_board_programmer.event_time import iso


class Threaded(ThreadingMixIn,WSGIServer):daemon_threads=True
class Quiet(WSGIRequestHandler):
    def log_message(self,*args):pass


def test_windowed_position_uses_existing_event_fields_and_receives_ack():
    p=Profile.for_mode('tdoa_4');p.coordinate_frame='floor';p.floor_verified=True
    for a,xyz in zip(p.anchors,[[0,0,0],[10,0,0],[0,8,0],[0,0,5]]):a.position=xyz
    config=dict(site={'id':p.site_id},floors=[{'id':p.floor_id}],anchors=[dict(id=a.id,floorId=p.floor_id,role=a.role,
                posXM=a.position[0],posYM=a.position[1],posZM=a.position[2]) for a in p.anchors])
    server=socketio.Server(async_mode='threading');received=[]
    @server.on('connect',namespace='/edge')
    def connect(sid,environ,auth):return auth=={'token':'loopback-test-only'}
    @server.on('edge:heartbeat',namespace='/edge')
    def heartbeat(sid,payload):return {'ok':True}
    @server.on('edge:position',namespace='/edge')
    def position(sid,payload):
        expected={'site_id','floor_id','tag_id','x_m','y_m','z_m','accuracy_m','num_anchors_used','residual','time',
                  'engine_id','quality','warning','accepted'}
        assert set(payload)==expected
        received.append(payload)
        return {'ok':True}
    app=socketio.WSGIApp(server)
    def application(environ,start):
        if environ['PATH_INFO']=='/api/v1/edge/config':
            body=json.dumps({'ok':True,'data':config}).encode()
            start('200 OK',[('Content-Type','application/json'),('Content-Length',str(len(body)))])
            return [body]
        return app(environ,start)
    http=make_server('127.0.0.1',0,application,server_class=Threaded,handler_class=Quiet)
    thread=threading.Thread(target=http.serve_forever,daemon=True);thread.start()
    logs=[]
    client=CloudClient(p,'loopback-test-only','gateway',logs.append,lambda:{'devices':[]},
                       base='http://127.0.0.1:'+str(http.server_port))
    client.start()
    try:
        deadline=time.monotonic()+8
        while not client.ready or not client.connected:
            assert time.monotonic()<deadline,logs
            time.sleep(.02)
        stamp=iso(datetime.now(timezone.utc)-timedelta(seconds=1.5))
        fix=dict(site_id=p.site_id,floor_id=p.floor_id,tag_id=p.tag_id,x_m=2.,y_m=3.,z_m=1.5,
                 accuracy_m=.5,residual=.1,num_anchors_used=4,time=stamp,state_time_utc=stamp,
                 solution_id='local-only',solution_status='fused',accepted=True,quality='estimated',warning='windowed',
                 max_publish_position_age_s=3.,max_publish_queue_age_s=.5)
        client.publish_fix(fix)
        while not received or client.ack_events.get('edge:position',0)!=1:
            assert time.monotonic()<deadline,logs
            time.sleep(.02)
        assert received[0]['time']==stamp
        assert not client.ack_error
    finally:
        client.close();http.shutdown();http.server_close()
