"""Independent-window constant-velocity TDOA estimation from partial BLINKs.

Only receivers of the same emission form a range difference. Old solutions
are initial guesses, never extra measurements or a duplicated posterior prior.
"""
import math
import time
from itertools import product
import numpy as np
from scipy.optimize import least_squares

from .models import C_M_S, TICK_S
from .positioning import bearing


class WindowSolveError(ValueError):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


class TrajectorySolver:
    def __init__(self, profile, config, budget_timer=None, *, with_aoa=False, stationary=False):
        self.profile = profile
        self.config = config
        self.previous = None
        self.last_diagnostic = {}
        self.budget_timer = budget_timer or time.perf_counter
        self.with_aoa = with_aoa
        self.stationary = stationary

    def solve(self, groups, state_ticks):
        deadline=self.budget_timer()+self.config.solver_time_budget_s
        p, cfg = self.profile, self.config
        anchors = {a.id: a for a in p.anchors}
        positions = {a.id: np.array(a.position, float) for a in p.anchors}
        master = next(a.id for a in p.anchors if a.role == 'master')
        factors = []
        angles = []
        unique_anchors = set()
        for group in groups:
            times, obs = group['times'], group['observations']
            if len(times) < 2:
                continue
            ref = master if master in times else min(times)
            ids = sorted(aid for aid in times if aid != ref)
            dt = (group['event_ticks'] - state_ticks) * TICK_S
            # Model mismatch is carried as extra uncertainty, not a hard claim
            # that the Tag was stationary or followed exactly constant velocity.
            motion_sigma = 0. if self.stationary else .5 * cfg.motion_acceleration_sigma_m_s2 * dt * dt
            variance = {aid: (p.tdoa_sigma_m / math.sqrt(2) * (4 if obs[aid].nlos else 1)) ** 2
                             + group['clock_sigmas_m'].get(aid, 0) ** 2
                             + motion_sigma ** 2 for aid in times}
            covariance = np.full((len(ids), len(ids)), variance[ref])
            for index, aid in enumerate(ids):
                covariance[index, index] += variance[aid]
            differences = np.array([(times[aid] - times[ref]) * TICK_S * C_M_S for aid in ids])
            for aid, difference in zip(ids, differences):
                if abs(difference) > np.linalg.norm(positions[aid] - positions[ref]) + 3 * p.tdoa_sigma_m:
                    raise WindowSolveError('physical_baseline', 'TDoA violates physical anchor baseline')
            factors.append((dt, ref, ids, differences, np.linalg.cholesky(covariance)))
            unique_anchors.update(times)
            if self.with_aoa:
                for aid in sorted(times):
                    sample = obs[aid]
                    fom = min(sample.az_fom, sample.el_fom)
                    if (anchors[aid].aoa_verified and sample.az is not None
                            and sample.el is not None and fom >= p.min_fom):
                        sigma = math.radians(p.aoa_sigma_deg) * max(1., 80 / max(1, fom))
                        if sample.nlos:
                            sigma *= 4
                        direction = anchors[aid].rotation() @ bearing(sample.az, sample.el)
                        angles.append((dt, aid, direction, sigma, sample.frame_number))
        count = sum(len(f[2]) for f in factors)
        details = dict(num_unique_blinks_used=len(factors), num_unique_anchors_used=len(unique_anchors),
                       num_independent_tdoa_used=count, motion_model='static_reference' if self.stationary else 'constant_velocity',
                       max_z_uncertainty_m=p.max_z_uncertainty_m,
                       max_horizontal_uncertainty_m=p.max_horizontal_uncertainty_m,
                       motion_acceleration_sigma_m_s2=cfg.motion_acceleration_sigma_m_s2)
        self.last_diagnostic = details
        if self.with_aoa:
            details['aoa_used'] = [dict(anchor_id=aid, blink=blink) for _, aid, _, _, blink in angles]
            if not angles:
                raise WindowSolveError('insufficient_aoa', 'No calibrated AoA passed the FoM threshold', details)
        if count + 2 * len(angles) < 6 or len(factors) < 2:
            message = ('Need sufficient TDoA and AoA across multiple BLINKs' if self.with_aoa else
                       'Need at least 6 independent TDoA constraints across multiple BLINKs')
            raise WindowSolveError('insufficient_constraints', message, details)
        if max(f[0] for f in factors) - min(f[0] for f in factors) < .2:
            raise WindowSolveError('insufficient_time_span', 'BLINK time span is too short to estimate velocity', details)

        lo, hi = np.asarray(p.bounds, float)
        lower = np.r_[lo + 1e-6, [-cfg.max_speed_m_s] * 3]
        upper = np.r_[hi - 1e-6, [cfg.max_speed_m_s] * 3]

        # Constant matrices and (anchor, time) indices are shared by every
        # iteration and every starting point. Whiten per BLINK, never across
        # clocks. In particular keep the covariance of a shared reference.
        anchors_xyz = np.asarray(list(positions.values()))
        slot = {name: i for i, name in enumerate(positions)}
        offsets = np.array([dt for dt, *_ in factors])
        times = np.repeat(offsets, [len(ids) for _, _, ids, _, _ in factors])
        ref_idx = [slot[ref] for _, ref, ids, _, _ in factors for _ in ids]
        rx_idx = [slot[aid] for _, _, ids, _, _ in factors for aid in ids]
        observed = np.concatenate([f[3] for f in factors])
        weights = np.zeros((count,count))
        row = 0
        for _, _, ids, _, chol in factors:
            block = slice(row,row+len(ids))
            weights[block,block] = np.linalg.solve(chol,np.eye(len(ids)))
            row += len(ids)
        if angles:
            at = np.array([dt for dt,*_ in angles])[:,None]
            sites = np.array([positions[aid] for _,aid,*_ in angles])
            measured = np.array([entry[2] for entry in angles])
            sigma = np.array([entry[3] for entry in angles])[:,None]

        def projected(state, offset):
            return state[:3] if self.stationary else state[:3] + offset * state[3:]

        def rays(offset, receivers, state):
            delta = projected(state, offset) - receivers
            norm = np.maximum(np.linalg.norm(delta,axis=1,keepdims=True),1e-12)
            return delta / norm, norm

        ref_xyz = anchors_xyz[ref_idx]
        rx_xyz = anchors_xyz[rx_idx]
        def residual(state, whiten=True):
            if self.budget_timer()>deadline:
                raise WindowSolveError('compute_budget','Window solve exceeded its time budget',details)
            point = projected(state, times[:,None])
            delta = (np.linalg.norm(point-rx_xyz,axis=1)
                     -np.linalg.norm(point-ref_xyz,axis=1)-observed)
            if not whiten:
                return delta
            result = weights @ delta
            if angles:
                angle, _ = rays(at, sites, state)
                return np.concatenate((result, ((angle-measured)/sigma).ravel()))
            return result

        def jacobian(state):
            ref, _ = rays(times[:,None],ref_xyz,state)
            direction, _ = rays(times[:,None],rx_xyz,state)
            diff = direction-ref
            result = weights @ np.concatenate((diff,times[:,None]*diff),axis=1)
            if angles:
                unit, length = rays(at,sites,state)
                deriv = (np.eye(3)-unit[:,:,None]*unit[:,None,:])/(length*sigma)[:,:,None]
                angle_rows = np.concatenate((deriv,at[:,:,None]*deriv),axis=2)
                result = np.vstack((result,angle_rows.reshape(-1,6)))
            return result[:, :3] if self.stationary else result

        starts = [np.r_[(lo + hi) / 2, [0., 0., 0.]]]
        starts.extend(np.r_[lo + (hi - lo) * np.array(f), [0., 0., 0.]]
                      for f in product((.2, .8), repeat=3))
        if self.previous is not None:
            starts.insert(0, self.previous)
        dimension = 3 if self.stationary else 6
        lower,upper = lower[:dimension],upper[:dimension]
        fits = []
        for start in starts:
            start = start[:dimension]
            fit = least_squares(residual, np.clip(start, lower, upper), bounds=(lower, upper),
                                jac=jacobian,loss='huber', f_scale=1.5, max_nfev=100)
            if not fit.success or not np.all(np.isfinite(fit.x)):
                continue
            if np.linalg.norm(fit.x[3:]) > cfg.max_speed_m_s:
                continue
            path = projected(fit.x, offsets[:,None])
            if np.any(path < lo - .02) or np.any(path > hi + .02):
                continue
            error = residual(fit.x)
            fits.append((float(error @ error),fit))
        if not fits:
            raise WindowSolveError('no_convergence', 'Window trajectory solver did not converge inside workspace', details)
        fits.sort(key=lambda pair:pair[0])
        score,fit = fits[0]
        rms = math.sqrt(score / (count + 2 * len(angles)))
        singular = np.linalg.svd(fit.jac, compute_uv=False)
        condition = float(singular[0] / singular[-1]) if singular[-1] > 0 else float('inf')
        details.update(model_rank=int(np.linalg.matrix_rank(fit.jac)),
                       jacobian_condition=condition if math.isfinite(condition) else None,
                       normalized_rms=rms)
        if details['model_rank'] != dimension or condition > 1e4:
            raise WindowSolveError('poor_geometry', 'Window trajectory geometry is poorly conditioned', details)
        if rms > 3:
            raise WindowSolveError('high_residual', 'Measurements disagree with window motion model', details)
        for other_score,other in fits[1:]:
            if np.linalg.norm(other.x[:3] - fit.x[:3]) > .5 and other_score - score < 1:
                raise WindowSolveError('ambiguous_trajectory', 'Ambiguous window trajectory', details)
        covariance = np.linalg.inv(fit.jac.T @ fit.jac) * max(1, rms * rms)
        h95 = 2.448 * math.sqrt(max(np.linalg.eigvalsh(covariance[:2, :2])))
        z95 = 1.96 * math.sqrt(covariance[2, 2])
        details.update(horizontal_uncertainty_m=h95, z_uncertainty_m=z95)
        if h95 > p.max_horizontal_uncertainty_m or z95 > p.max_z_uncertainty_m:
            raise WindowSolveError('high_uncertainty', 'Window fix uncertainty exceeds threshold', details)
        self.previous = fit.x.copy()
        complete = all(len(group['times']) == len(anchors) for group in groups)
        return dict(x_m=float(fit.x[0]), y_m=float(fit.x[1]), z_m=float(fit.x[2]),
                    velocity_m_s=None if self.stationary else fit.x[3:].tolist(), accuracy_m=h95,
                    covariance_position_m2=covariance[:3, :3].tolist(),
                    residual=float(np.sqrt(np.mean(residual(fit.x, False) ** 2))),
                    num_anchors_used=len(unique_anchors), solution_status='measured' if complete else 'fused',
                    **details)
