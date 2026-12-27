"""Bounded XYZ tracking from synchronized TDoA and optional AoA, labeled estimated."""
import math

import numpy as np
from scipy.optimize import least_squares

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
        self.issues = {}

    def reset(self):
        self.__init__(self.fleet)

    def _prepare(self):
        first = next(iter(self.fleet.profiles.values()))
        self.boards = {a.id:a for p in self.fleet.profiles.values()for a in p.anchors}
        positions = np.array([a.position for a in self.boards.values()])
        self.low, self.high = np.asarray(first.bounds,float)
        if np.any(self.high <= self.low):
            raise ValueError('Room bounds must define a positive XYZ volume')
        axes = [np.linspace(a, b, n) for a, b, n in zip(self.low, self.high, (17, 25, 19))]
        self.grid = np.stack(np.meshgrid(*axes, indexing='ij'), axis=-1).reshape(-1, 3)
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
            self.issues[key] = 'รอคู่เวลา BLINK ที่เทียบนาฬิกาได้'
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
                self.issues[key] = 'รอ Azimuth / Elevation ที่ใช้กับคู่เวลาได้'
                return
        pairs = sorted({(ref, aid) for _, _, ref, aid in links})
        if mode == 'tdoa':
            receivers = np.array([self.boards[a].position for a in sorted(used)])
            if (len(receivers) < 4 or len(pairs) < 3 or
                    np.linalg.matrix_rank(receivers - receivers.mean(axis=0), tol=1e-5) < 3):
                self.issues[key] = 'TDoA 3D รออย่างน้อย 4 Anchor ต่างระนาบและ 3 คู่เวลาอิสระ'
                return
        elif len(used) < 3:
            self.issues[key] = 'เวลา + AoA 3D รอข้อมูลจากอย่างน้อย 3 Anchor'
            return
        stamp = max(seen)
        if now - stamp > 2.5:
            self.issues[key] = 'ข้อมูลล่าสุดเก่าเกิน 2.5 วินาที'
            return
        signature = (tuple(sorted((k, v) for k, v in links.items())),
                     tuple(sorted((k, o.az, o.el) for k, o in angles.items())) if mode == 'hybrid' else ())
        if self.updated.get(key) == signature or (key in self.filtered and stamp <= self.filtered[key][0]):
            return
        self.updated[key] = signature
        cost = np.average(factors, axis=0, weights=weights)
        index = int(np.argmin(cost))

        # Refine all three coordinates inside the surveyed room. The view has
        # no influence on this solver or on the XYZ values sent to the cloud.
        time_terms = [(self.boards[aid].position, self.boards[ref].position, diff,
                       math.sqrt(math.exp(-(now - arrival) / 1.25)))
                      for (_, _, ref, aid), (diff, arrival) in links.items()]
        angle_terms = []
        if mode == 'hybrid':
            frames = {k[1] for k in links}
            for (aid, seq), o in angles.items():
                if seq not in frames:
                    continue
                anchor = self.boards[aid]
                direction = anchor.rotation() @ bearing(o.az, o.el) if anchor.aoa_verified else (
                    anchor.rotation() @ bearing(-o.az, -o.el))
                weight = math.sqrt((.3 if o.nlos else 1.) *
                                   math.exp(-(now - latest[aid, seq]) / 1.25))
                angle_terms.append((np.asarray(anchor.position), direction,
                                    .15 if anchor.aoa_verified else .38, weight))

        receivers = np.asarray([t[0] for t in time_terms], float)
        references = np.asarray([t[1] for t in time_terms], float)
        differences = np.asarray([t[2] for t in time_terms])
        time_weights = np.asarray([t[3] for t in time_terms])
        if angle_terms:
            angle_positions = np.asarray([a[0] for a in angle_terms])
            directions = np.asarray([a[1] for a in angle_terms])
            angle_weights = np.asarray([a[3] / a[2] for a in angle_terms])

        def residuals(point):
            values = time_weights * (np.linalg.norm(point - receivers, axis=1) -
                                     np.linalg.norm(point - references, axis=1) - differences) / .38
            if angle_terms:
                delta = point - angle_positions
                unit = delta / np.maximum(np.linalg.norm(delta, axis=1)[:, None], .02)
                angular = (unit - directions) * angle_weights[:, None]
                values = np.concatenate([values, angular.ravel()])
            return values

        def robust_cost(point):
            return float(np.sum(np.log1p(residuals(point) ** 2)))

        seeds = [self.grid[index]]
        old = self.filtered.get(key)
        if old and 0 < stamp - old[0] < 3.:
            seeds.append(old[1])
        epsilon = np.minimum((self.high - self.low) * 1e-6, 1e-5)
        fits = []
        for seed in seeds:
            try:
                result = least_squares(residuals, np.clip(seed, self.low + epsilon, self.high - epsilon),
                                       bounds=(self.low, self.high), loss='cauchy', max_nfev=35,
                                       ftol=1e-4, xtol=1e-4, gtol=1e-4)
            except (ValueError, FloatingPointError, np.linalg.LinAlgError):
                continue
            if np.all(np.isfinite(result.x)) and np.all(np.isfinite(result.fun)):
                fits.append(result)
        if not fits:
            self.issues[key] = 'รอข้อมูล XYZ ที่ตัวคำนวณแก้ได้'
            return
        fit = min(fits, key=lambda f: robust_cost(f.x))
        singular = np.linalg.svd(fit.jac, compute_uv=False)
        if len(singular) < 3 or singular[-1] < max(1e-6, singular[0] * 1e-5):
            self.issues[key] = 'ข้อมูลยังแยกความสูง Z ไม่ได้ รอเรขาคณิตและคู่เวลาที่เพียงพอ'
            return
        estimate = fit.x
        if old and 0 < stamp - old[0] < 3.:
            estimate = old[1] * .35 + estimate * .65
        self.filtered[key] = (stamp, estimate)
        cluster_ids = sorted({k[0] for k in links})
        residual = float(np.sqrt(np.mean((np.linalg.norm(estimate - receivers, axis=1) -
                                          np.linalg.norm(estimate - references, axis=1) - differences) ** 2)))
        wall = iso(self.fleet.clock.utc())
        source = 'TDoA + AoA' if aids else 'TDoA'
        warning = f'Approximate XYZ from {source} · 3D motion monitor'
        if any(not self.boards[a].aoa_verified for a in aids):
            warning += ' · nominal angle axes'
        fix = dict(tag_id=tid, algorithm=mode, cluster_id=' / '.join(cluster_ids), xyz=estimate.tolist(),
                   x_m=float(estimate[0]), y_m=float(estimate[1]), z_m=float(estimate[2]),
                   site_id=self.profile.site_id, floor_id=self.profile.floor_id, time=wall,
                   state_time_mono_ns=round(stamp * 1e9),
                   solution_id=f'{self.fleet.session_id}/{tid}/{mode}/{stamp:.6f}',
                   num_anchors_used=len(used), num_tdoa_pairs=len(links), aoa_anchors=sorted(aids),
                   accuracy_m=float(np.linalg.norm(self.high - self.low)), residual=residual,
                   quality='estimated', warning=warning, accepted=False, monitor_estimate=True,
                   position_dimension=3, z_source='tdoa_aoa' if aids else 'tdoa',
                   max_publish_queue_age_s=.9)
        self.issues.pop(key, None)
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
