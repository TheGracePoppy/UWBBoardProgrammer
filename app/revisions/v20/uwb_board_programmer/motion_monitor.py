"""Live, low-confidence floor projection. Never masquerade as a validated 3-D fix."""
import math

import numpy as np

from .event_time import iso
from .models import C_M_S, TICK_S
from .positioning import bearing


class MotionMonitor:
    def __init__(self, fleet):
        self.fleet = fleet
        self.updated = {}
        self.filtered = {}
        self.paths = {}
        self.latest = {}
        self.last = -math.inf
        self.grid = None

    def reset(self):
        self.__init__(self.fleet)

    def _prepare(self):
        first = next(iter(self.fleet.profiles.values()))
        self.boards = {a.id:a for p in self.fleet.profiles.values()for a in p.anchors}
        positions = np.array([a.position for a in self.boards.values()])
        self.low, self.high = np.asarray(first.bounds,float)
        lo = np.maximum(self.low[:2],positions[:,:2].min(0))
        hi = np.minimum(self.high[:2],positions[:,:2].max(0))
        if np.any(hi<=lo):
            lo,hi = self.low[:2],self.high[:2]
        x,y = np.meshgrid(*(np.linspace(a,b,37) for a,b in zip(lo,hi)))
        self.grid = np.stack([x.ravel(),y.ravel(),np.full(x.size,np.clip(.7,self.low[2],self.high[2]))],axis=1)
        self.range = {}
        self.unit = {}
        for ident,a in self.boards.items():
            delta = self.grid - a.position
            self.range[ident] = np.linalg.norm(delta,axis=1)
            self.unit[ident] = delta/np.maximum(self.range[ident][:,None],.02)
        self.profile = first

    def process(self, now):
        if self.fleet.rf_only or not self.fleet.compute or now-self.last < .18:
            return
        self.last = now
        if self.grid is None:
            self._prepare()
        for tag in self.fleet.settings['tags']:
            tid = tag['id']
            links = {}
            angles = {}
            latest = {}
            # The same shared receiver can report to both masters. Use each
            # physical reception only once for angle and sequence evidence.
            for (cid,key),pipe in self.fleet.pipelines.items():
                if key != tid:
                    continue
                for seq,g in list(pipe.groups.items()):
                    if g['invalid']:
                        continue
                    valid = {aid:item for aid,item in g['items'].items()
                             if 0 <= now-item['arrival'] <= min(3.4,pipe.config.window_duration_s)}
                    if not valid:
                        continue
                    for aid,item in valid.items():
                        o = item['observation']
                        if o.status or o.peer_mac.upper()!=tag['mac'].upper():
                            continue
                        latest[aid,seq] = item['arrival']
                        if (o.az is not None and o.el is not None and
                            min(o.az_fom,o.el_fom)>=pipe.profile.min_fom and
                            math.isfinite(o.az) and math.isfinite(o.el) and
                            max(abs(o.az),abs(o.el))<60):
                            angles[aid,seq] = o
                    if len(valid)<2:
                        continue
                    mapped=pipe._mapped(dict(g,items=valid),now+1e-8)
                    if mapped is None or len(mapped['times'])<2:
                        continue
                    times=mapped['times']
                    ref=pipe.master.id if pipe.master.id in times else min(times)
                    for aid,rx in times.items():
                        if aid==ref:
                            continue
                        diff=(rx-times[ref])*C_M_S*TICK_S
                        if abs(diff)>math.dist(self.boards[aid].position,self.boards[ref].position)+.9:
                            continue
                        links[cid,seq,ref,aid] = (diff,min(valid[aid]['arrival'],valid[ref]['arrival']))
            for mode in ('tdoa','hybrid'):
                if mode=='hybrid' and self.fleet.selected_mode=='tdoa':
                    continue
                self._update(tid,mode,links,angles,latest,now)

    def _update(self,tid,mode,links,angles,latest,now):
        key=tid,mode
        if not links:
            return
        used=set()
        factors=[]
        weights=[]
        seen=[]
        errors=[]
        for (cid,seq,ref,aid),(diff,arrival) in links.items():
            w=math.exp(-(now-arrival)/1.25)
            distance=self.range[aid]-self.range[ref]-diff
            factors.append(np.log1p((distance/.38)**2))
            weights.append(w)
            errors.append(distance)
            used.update((aid,ref))
            seen.append(arrival)
        aids=set()
        if mode=='hybrid':
            for (aid,seq),o in angles.items():
                if not any(item[1]==seq for item in links):
                    continue
                anchor=self.boards[aid]
                calibrated=anchor.aoa_verified
                if calibrated:
                    direction=anchor.rotation() @ bearing(o.az,o.el)
                else:
                    # Mount-only approximation for this floor: azimuth clockwise,
                    # elevation positive down. Keep the calibrated pose separate.
                    direction=anchor.rotation() @ bearing(-o.az,-o.el)
                deviation=np.linalg.norm(self.unit[aid]-direction,axis=1)
                factors.append(np.log1p((deviation/(.15 if calibrated else .38))**2))
                weights.append((.3 if o.nlos else 1.)*math.exp(-(now-latest[aid,seq])/1.25))
                aids.add(aid)
                used.add(aid)
                seen.append(latest[aid,seq])
            if not aids:
                return
        if len(used)<3 or (mode=='tdoa' and len({k[2:] for k in links})<2):
            return
        stamp=max(seen)
        if now-stamp>2.5:
            return
        signature=(tuple(sorted(links)),tuple(sorted(angles)) if mode=='hybrid' else ())
        if self.updated.get(key)==signature or (key in self.filtered and stamp<=self.filtered[key][0]):
            return
        self.updated[key]=signature
        cost=np.average(factors,axis=0,weights=weights)
        idx=int(np.argmin(cost))
        estimate=self.grid[idx]
        old=self.filtered.get(key)
        if old and stamp-old[0]<3.0:
            estimate=old[1]*.35+estimate*.65
        self.filtered[key]=(stamp,estimate)
        cluster_ids=sorted({k[0] for k in links})
        residual=float(np.sqrt(np.mean(np.asarray(errors)[:,idx]**2)))
        wall=iso(self.fleet.clock.utc())
        source='TDoA + AoA' if aids else 'TDoA'
        warning=f'Approximate {source} · fixed height {estimate[2]:.2f} m · motion monitor'
        if any(not self.boards[a].aoa_verified for a in aids):
            warning+=' · nominal angle axes'
        fix=dict(tag_id=tid, algorithm=mode, cluster_id=' / '.join(cluster_ids), xyz=estimate.tolist(),
                 x_m=float(estimate[0]),y_m=float(estimate[1]),z_m=float(estimate[2]),
                 site_id=self.profile.site_id,floor_id=self.profile.floor_id, time=wall,
                 state_time_mono_ns=round(stamp*1e9),solution_id=f'{self.fleet.session_id}/{tid}/{mode}/{stamp:.6f}',
                 num_anchors_used=len(used),num_tdoa_pairs=len(links),aoa_anchors=sorted(aids),
                 accuracy_m=float(np.linalg.norm(self.high-self.low)), residual=residual,quality='estimated',
                 accepted=False,monitor_estimate=True,warning=warning,max_publish_queue_age_s=.9)
        self.latest[key]=fix
        self.fleet.record('monitor_estimate',fix)
        trail=self.paths.setdefault(key,[])
        if trail and stamp-trail[-1]['state_time_mono_ns']/1e9>3:
            trail.clear()
        trail.append(dict(xyz=estimate.tolist(),state_time_mono_ns=fix['state_time_mono_ns'],solution_id=fix['solution_id']))
        del trail[:-65]

    def snapshot(self,now):
        rows=[]
        for key,row in self.latest.items():
            age=now-row['state_time_mono_ns']/1e9
            if 0<=age<2.5 and (key[1]!='hybrid' or self.fleet.selected_mode!='tdoa'):
                rows.append(dict(row,age_s=max(0.,age)))
        return rows
