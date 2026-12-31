"""Direct beam on the Pilatus 2M: tools for staff who set the SAXS beamstop and for an automated transmission shot.

NOT WIRED. Nothing imports this module at startup and no name here is in the queue permissions, so nothing can run by
accident. Everything is built on a ``Rig`` (the devices and reads, handed in by the caller), never on
``smi_beamline.instances``, so it runs against fakes.

The one rule behind every plan: the foils go in before the beamstop comes out, and the beamstop goes back before the
foils come out. Between those two moments no plan is rewindable (a suspender then aborts it), every photon is preceded
by a check made on direct reads (never ``bps.rd``, which a suspension can answer with 0), and the finalizer puts the
beamstop back and verifies its position before it touches the foils. If the beamstop is not back, the foils stay in.

Plans:  ``find_direct_beam``, ``scan_beamstop``, ``check_leaks``, ``verify_beamstop`` (staff, setting up);
``measure_transmission`` (automated, rod or pin), ``pin_diode_transmission`` (pin diode is the chosen beamstop);
``recover_direct_beam_shot`` (after a worker died in the middle).
Pure functions (no devices): ``find_beam``, ``fit_beamstop_scan``, ``choose_attenuation``, ``ladder_next``,
``transmission_from_shots``, ``factor_rel_sigma``, ``leak_profile``.
"""

import json
import math
import time
from dataclasses import dataclass, field, replace

import numpy as np
from bluesky import plan_stubs as bps
from bluesky import preprocessors as bpp
from bluesky.utils import RunEngineControlException
from ophyd import Component as Cpt, Device, Signal
from scipy.optimize import curve_fit
from scipy.special import ndtr

from smi_beamline.devices import attenuator_data as _ad

__all__ = ['Limits', 'Rig', 'DirectBeamRefused', 'DirectBeamAborted', 'NotRestored', 'beamstop_state', 'load_record',
           'find_beam', 'fit_beamstop_scan', 'choose_attenuation', 'ladder_next', 'transmission_from_shots',
           'factor_rel_sigma', 'leak_profile', 'find_direct_beam', 'scan_beamstop', 'check_leaks', 'verify_beamstop',
           'apply_beamstop_record', 'measure_transmission', 'pin_diode_transmission', 'recover_direct_beam_shot']

KEY = 'swaxsstatus:direct_beam_shot'          # the excursion in progress, for a restarted worker and for the clients
RECORD_KEY = 'swaxsstatus:beamstop_record:'    # + 'rod' or 'pin'
COUNTER_BITS_MAX = 2 ** 20 - 1                 # Pilatus 3 counter, per pixel and frame (to be confirmed in the manual)
IN, OUT = 'in', 'out'


class DirectBeamRefused(RuntimeError):
    """Raised before anything moved and before any photon."""


class DirectBeamAborted(RuntimeError):
    """Raised after the foils moved. The finalizer has put the beamstop back and the foils as they were."""


class NotRestored(RuntimeError):
    """The beamstop or the foils could not be put back. With the beamstop out, the foils are never taken out."""


@dataclass(frozen=True)
class Limits:
    """Numbers to be confirmed by staff (DESIGN.md, D). Rates are counts per pixel per second."""
    target_peak_rate: float = 2e4        # what the attenuation is chosen for
    accept_band: tuple = (0.1, 3.0)      # the measured peak rate may be this many times the target before a new choice
    max_peak_rate: float = 2e5           # a pixel above this has more than 2 % rate loss: the shot is not used
    abort_peak_rate: float = 1e6         # the limit used in the attenuator commissioning: abort
    max_pixel_counts: float = 2e5        # per pixel and frame; the counter overflows at 1,048,575
    max_frame_total: float = 1e8         # whole frame, counts (proposal)
    max_run_total: float = 5e8           # all frames of one plan (proposal)
    worst_case_peak_rate: float = 1e11   # unattenuated peak, upper bound over energies at full ring current
    pilot_s: float = 0.2
    min_s: float = 0.5
    max_s: float = 5.0
    target_roi_counts: float = 1e6       # 0.1 % per shot
    min_roi_counts: float = 1e5
    min_pilot_counts: float = 100.0
    max_hops: int = 4
    max_step: float = 30.0               # the factor is never lowered by more than this between two shots
    remove_mm: float = 5.0               # what ``SAXS_Detector.remove_beamstop`` moves
    position_tol_mm: float = 0.3
    energy_tol_eV: float = 5.0           # between the shots of one plan
    record_energy_tol_eV: float = 100.0  # the record's flux can be used inside this
    distance_tol_mm: float = 2.0
    detector_energy_tol_eV: float = 100.0
    arc_clear_min: float = 15.0          # the WAXS arc must not shadow the 2M
    min_ring_mA: float = 100.0
    ring_tol: float = 0.03
    max_excursion_s: float = 600.0
    dead_time_s: float = 1.2e-7          # Pilatus 3, to be measured
    drift_rel: float = 0.003             # empty-to-sample drift when there is no second empty, to be measured
    sample_rel: float = 0.002            # repeatability of the sample stage, to be measured
    unmeasured_foil_sigma: float = 0.15  # relative thickness error of a foil with no accepted calibration
    max_foils: int = 4
    restore_tries: int = 3
    retry_wait_s: float = 2.0
    foil_tries: int = 3
    shutter_wait_s: float = 5.0
    waxs_direct_max_arc: float = 10.1    # the formula of ``WAXS_Motors`` holds up to here; 10.1 to 13 is forbidden there
    waxs_tol_mm: float = 6.0             # a WAXS beamstop this near the formula counts as "in" for a snapshot
    setup_tol_mm: float = 2.0            # a SAXS beamstop this near its saved place counts as "in" for a snapshot
    aside_mm: float = 10.0               # how far a WAXS beamstop moves aside for the direct beam (proposal)
    containment: float = 0.98            # the ROI must hold this part of the frame total with the beamstop out


@dataclass
class Rig:
    """What the plans act on. ``det`` is the SAXS detector (``beamstop``, ``active_beamstop``, the offsets,
    ``remove_beamstop``/``restore_beamstop``/``restore_rod``/``restore_pin``, ``cam``, ``stats1``, ``stats5``);
    ``attenuation`` an ``AttenuatorSet``; ``shutter`` the fast shutter (``read_state()``, ``close_cpt``); ``store`` a
    Redis-like ``get``/``set``. The callables are direct reads."""
    det: object
    attenuation: object
    shutter: object
    energy_eV: object
    waxs_arc: object
    ring_mA: object
    store: object
    monitor: object = None               # upstream of the sample; normalises the shots when given
    diode: object = None                 # the pin diode device, for ``pin_diode_transmission``
    diode_key: str = 'pin_diode_current2_mean_value'
    held_open: object = lambda: False    # direct beam mode of the staff
    limits: Limits = field(default_factory=Limits)
    by: str = 'agent'
    clock: object = time.monotonic
    which: str = 'saxs'                  # 'waxs': ``det`` is the 900KW and ``waxs`` its motors (arc, bs_x, bs_y)
    waxs: object = None
    beam_on: object = lambda: True       # ring, front end and photon shutter: could beam reach the fast shutter at all
    image: object = None                 # the last image of ``det`` or None, for a detector with hot pixels
    dark_ok: bool = False                # a direct beam shot may be tried out without beam
    scan_id: object = lambda: None       # the scan id of the run just opened, read from RE.md
    count_key: str = 'roi_total'         # 'full_total': count the whole frame, when the ROI may not hold the beam (setup)

    def stop(self):
        return WaxsStop(self) if self.which == 'waxs' else SaxsStop(self)


# ----------------------------------------------------------------------------------------------- pure analysis

def find_beam(image, exposure_s=1.0, *, saturated_at=COUNTER_BITS_MAX, margin_sigma=3.0):
    """The direct beam in one image: centroid, size, total, peak rate, saturation. Pixels below 0 are masked."""
    img = np.asarray(image, dtype=float)
    good = img >= 0
    if not good.any():
        raise ValueError('no valid pixel')
    background = float(np.median(img[good]))
    work = np.where(good, img - background, 0.0)
    work[work < 0] = 0.0
    cy, cx = np.unravel_index(int(np.argmax(work)), work.shape)
    sx = sy = 3.0
    for _ in range(4):                       # moments in a window of 5 sigma, a few passes
        x0, x1 = max(0, int(cx - 5 * sx)), min(work.shape[1], int(cx + 5 * sx) + 1)
        y0, y1 = max(0, int(cy - 5 * sy)), min(work.shape[0], int(cy + 5 * sy) + 1)
        win = work[y0:y1, x0:x1]
        total = win.sum()
        if total <= 0:
            raise ValueError('no beam above the background')
        yy, xx = np.mgrid[y0:y1, x0:x1]
        cx, cy = (win * xx).sum() / total, (win * yy).sum() / total
        sx = max(0.5, math.sqrt((win * (xx - cx) ** 2).sum() / total))
        sy = max(0.5, math.sqrt((win * (yy - cy) ** 2).sum() / total))
    peak = float(img[good].max())
    return dict(centre_x=float(cx), centre_y=float(cy), sigma_x=float(sx), sigma_y=float(sy),
                fwhm_x=2.3548 * float(sx), fwhm_y=2.3548 * float(sy), total=float(total), background=background,
                peak=peak, peak_rate=peak / exposure_s, n_saturated=int((img[good] >= saturated_at).sum()),
                contained=bool(margin_sigma * sx < cx < img.shape[1] - margin_sigma * sx
                               and margin_sigma * sy < cy < img.shape[0] - margin_sigma * sy))


def _shadow(c, i0, b, sigma, width, leak):
    """Counts in a window round the beam when a stop of ``width`` centred at ``c`` hides part of a gaussian beam at ``b``."""
    blocked = ndtr((c + width / 2 - b) / sigma) - ndtr((c - width / 2 - b) / sigma)
    return i0 * ((1 - blocked) * (1 - leak) + leak)


def fit_beamstop_scan(position, intensity, *, fixed=None, reference=None):
    """Fit a scan of a beamstop across the beam (window counts against stop position).

    ``fixed`` may hold ``sigma``, ``width`` (mm) and ``i0``, as a verification uses them from the saved record.
    ``reference`` is the counts of the unhidden beam measured apart from the scan: both ends of the scan must be near it. Returns
    the best centre (the position that hides the middle of the beam), ``sigma`` of the beam and ``width`` of the stop
    in mm, ``i0``, ``leak`` (counts left behind the stop as a part of ``i0``), the 50 % edges, how far a removed stop
    must be moved (``clearance_mm``, where less than 0.1 % of the beam is hidden), how much the stop covers beyond
    3.1 sigma (``cover_margin_mm``; negative: it cannot hide the beam), and ``ok`` with the ``reasons`` if not.
    """
    x, y = np.asarray(position, float), np.asarray(intensity, float)
    fixed = dict(fixed or {})
    order = np.argsort(x)
    x, y = x[order], y[order]
    reasons = []
    if len(x) < 5 or not np.isfinite(y).all() or (y < 0).any():
        raise ValueError('need at least 5 finite, non-negative points')
    i0 = float(fixed.get('i0') or np.mean(np.sort(y)[-3:]))
    half = i0 / 2
    below = np.flatnonzero(y < half)

    def crossing(a, b):
        return x[a] + (half - y[a]) * (x[b] - x[a]) / (y[b] - y[a])

    clear_ends = reference is None or min(y[0], y[-1]) >= 0.9 * reference
    if len(below) == 0 or below[0] == 0 or below[-1] == len(x) - 1 or not clear_ends:
        reasons.append('the scan does not cross both edges of the beamstop')
        return dict(ok=False, reasons=reasons, i0=i0)
    left, right = crossing(below[0] - 1, below[0]), crossing(below[-1], below[-1] + 1)
    b0, w0 = (left + right) / 2, right - left
    free = [k for k in ('i0', 'b', 'sigma', 'width', 'leak') if k not in fixed]
    start = dict(i0=i0, b=b0, sigma=max(0.05, 0.1 * w0), width=w0, leak=1e-4)
    start.update({k: v for k, v in fixed.items() if k in start})
    lower = dict(i0=0.5 * i0, b=x[0], sigma=0.02, width=0.1, leak=0.0)
    upper = dict(i0=1.5 * i0, b=x[-1], sigma=0.5 * (x[-1] - x[0]), width=x[-1] - x[0], leak=0.2)

    def model(c, *args):
        p = dict(start, **dict(zip(free, args)))
        return _shadow(c, p['i0'], p['b'], p['sigma'], p['width'], p['leak'])

    weight = np.maximum(0.01 * y, 0.002 * i0)
    try:
        popt, _ = curve_fit(model, x, y, p0=[start[k] for k in free], sigma=weight,
                            bounds=([lower[k] for k in free], [upper[k] for k in free]), maxfev=4000)
    except Exception as exc:
        reasons.append(f'the fit failed: {exc}')
        return dict(ok=False, reasons=reasons, i0=i0)
    p = dict(start, **dict(zip(free, popt)))
    resid = float(np.sqrt(np.mean(((y - model(x, *popt)) / i0) ** 2)))
    cover = p['width'] / 2 - 3.1 * p['sigma']
    if cover <= 0:
        reasons.append('the beamstop is not wider than the beam: it cannot hide it')
    if resid > 0.03:
        reasons.append(f'the fit leaves {100 * resid:.1f} % of the beam (rms): check the scan')
    return dict(ok=not reasons, reasons=reasons, centre=float(p['b']), sigma=float(p['sigma']), width=float(p['width']),
                i0=float(p['i0']), leak=float(p['leak']), edges=(float(left), float(right)), rms_resid=resid,
                clearance_mm=float(p['width'] / 2 + 3.1 * p['sigma']), cover_margin_mm=float(cover))


def leak_profile(image, centre, exposure_s, direct_peak_rate, *, radii=(2, 5, 10, 20, 40)):
    """Mean and maximum rate in rings round the beamstop shadow, as a part of the direct beam's peak rate."""
    img = np.asarray(image, float)
    yy, xx = np.indices(img.shape)
    r = np.hypot(xx - centre[0], yy - centre[1])
    out, inner = [], 0
    for outer in radii:
        ring = (r >= inner) & (r < outer) & (img >= 0)
        if ring.any():
            out.append(dict(r_in=inner, r_out=outer, mean=float(img[ring].mean() / exposure_s / direct_peak_rate),
                            max=float(img[ring].max() / exposure_s / direct_peak_rate)))
        inner = outer
    return out


def factor_rel_sigma(labels, energy_eV, *, unmeasured=0.15):
    """Relative 1-sigma of the modelled factor of a stack. It scales the absolute flux, not a ratio of two shots with the same foils."""
    from smi_beamline.devices import attenuator_calibration as cal
    var = 0.0
    for label in labels:
        od = _ad.foil_optical_depth(label, energy_eV)
        got = cal.ACCEPTED.get(label)
        rel = got['thickness_sigma_um'] / got['effective_thickness_um'] if got else unmeasured
        var += (od * rel) ** 2
    return math.sqrt(var)


def choose_attenuation(est_unattenuated_peak, energy_eV, limits=Limits(), exposure_s=None):
    """The foils for a peak rate near the target, from the best known unattenuated peak rate. (labels, modelled factor).

    With ``exposure_s`` the target is lowered so that the peak pixel stays at half the counter cap in that time.
    """
    if not (math.isfinite(est_unattenuated_peak) and est_unattenuated_peak > 0):
        raise DirectBeamRefused('no usable estimate of the beam rate')
    target = limits.target_peak_rate
    if exposure_s:
        target = min(target, 0.5 * limits.max_pixel_counts / exposure_s)
    wanted = max(1.0, est_unattenuated_peak / target)
    labels, factor, ok = _ad.select_foils(wanted, energy_eV, max_foils=limits.max_foils, mode='atleast')
    if not ok or factor < wanted:
        raise DirectBeamRefused(f'the foils cannot reach a factor of {wanted:.3g} at {energy_eV:.0f} eV '
                                f'(strongest allowed {factor:.3g})')
    return labels, factor


def ladder_next(factor_now, peak_rate_now, limits=Limits()):
    """The factor for the next hop: what puts the peak at the target, never more than ``max_step`` below the present one."""
    if not (math.isfinite(peak_rate_now) and peak_rate_now > 0):
        raise DirectBeamRefused('no beam seen, so no attenuation can be chosen')
    needed = peak_rate_now * factor_now / limits.target_peak_rate
    return max(needed, factor_now / limits.max_step, 1.0)


def transmission_from_shots(empties, sample, limits=Limits()):
    """T = I(sample) / I(empty), both per exposure time and per monitor, with its uncertainty.

    Each shot is a dict with ``roi_total``, ``exposure_s``, ``peak_rate`` and ``monitor`` (or None). Both shots use the same
    foils, so the factor does not enter. Two empties (before and after) give the drift; one empty gets ``drift_rel``.
    """
    def per(shot):
        m = shot.get('monitor') or 1.0
        return shot['roi_total'] / shot['exposure_s'] / m

    e = [per(s) for s in empties]
    if min(e) <= 0 or per(sample) <= 0:
        raise ValueError('a shot has no counts')
    empty = float(np.mean(e))
    t = per(sample) / empty
    n_e = sum(s['roi_total'] for s in empties)
    parts = dict(statistics=math.sqrt(1 / n_e + 1 / sample['roi_total']),
                 drift=abs(e[0] - e[1]) / (e[0] + e[1]) if len(e) > 1 else limits.drift_rel,
                 rate=limits.dead_time_s * abs(max(s['peak_rate'] for s in empties) - sample['peak_rate']),
                 sample_position=limits.sample_rel)
    rel = math.sqrt(sum(v * v for v in parts.values()))
    return dict(transmission=t, sigma=t * rel, rel_sigma=rel, parts=parts, empty_per_s=empty,
                sample_per_s=per(sample))


# ------------------------------------------------------------------------------------------- direct reads, state

def beamstop_state(det, limits=Limits()):
    """('rod' | 'pin' | 'rod_removed' | 'pin_removed' | 'displaced' | 'none', detail). Read directly, never by a message."""
    label = str(det.active_beamstop.get())
    stem = label.removesuffix('_removed')
    axis = {'rod': (det.beamstop.x_rod, det.rod_offset_x_mm, det.beamstop.x_pin, det.pd_safe_pos),
            'pin': (det.beamstop.x_pin, det.pd_offset_x_mm, det.beamstop.x_rod, det.rod_safe_pos)}.get(stem)
    if axis is None:
        return 'none', label
    motor, saved, other, other_safe = axis
    here, there = float(motor.position), float(saved.get())
    parked = abs(float(other.position) - float(other_safe.get())) <= 1
    if label.endswith('_removed'):
        return label, f'{stem} at {here:.2f} mm, saved {there:.2f} mm'
    if abs(here - there) > limits.position_tol_mm or not parked:
        return 'displaced', f'{stem} is at {here:.2f} mm instead of {there:.2f} mm' + ('' if parked else ', other stop not parked')
    return label, f'{stem} at {here:.2f} mm'


class SaxsStop:
    """The rod or the pin of the 2M, by the existing plans of ``SAXS_Detector``."""

    def __init__(self, rig):
        self.rig = rig

    def state(self, tol=None):
        lim = self.rig.limits
        return beamstop_state(self.rig.det, lim if tol is None else replace(lim, position_tol_mm=tol))

    def kind_of(self, state):
        return state if state in ('rod', 'pin') else None

    def arc_problem(self):
        arc, lim = float(self.rig.waxs_arc()), self.rig.limits
        if not arc >= lim.arc_clear_min:
            return f'the WAXS arc is at {arc} deg and shadows the 2M (needs at least {lim.arc_clear_min})'

    def motor(self, kind):
        return _stop_motors(self.rig.det, kind)

    def out(self, ctx):
        det, lim = self.rig.det, self.rig.limits
        yield from det.remove_beamstop()
        motor, saved = self.motor(ctx.kind)
        target = float(saved.get()) + lim.remove_mm
        if not abs(float(motor.position) - target) <= lim.position_tol_mm:
            raise DirectBeamAborted(f'the {ctx.kind} is at {float(motor.position):.2f} mm, it should be at {target:.2f} mm')
        ctx.expect = (motor, target)

    def back(self, kind):
        yield from (self.rig.det.restore_rod() if kind == 'rod' else self.rig.det.restore_pin())


class WaxsStop:
    """The WAXS beamstop: X follows the arc by the formula of ``WAXS_Motors``; out of the direct beam it is parked at 15 mm.

    It moves aside by ``aside_mm`` in X. The arc is never moved while it is aside.
    """
    kind = 'waxs'

    def __init__(self, rig, aside_mm=None):
        self.rig = rig
        self.aside_mm = rig.limits.aside_mm if aside_mm is None else aside_mm

    def expected(self):
        w, arc = self.rig.waxs, float(self.rig.waxs_arc())
        if arc <= self.rig.limits.waxs_direct_max_arc:
            return float(w.calc_waxs_bsx(arc))
        if arc <= 13:
            raise DirectBeamRefused(f'the WAXS arc is at {arc} deg, where its beamstop cannot protect the detector')
        return float(w.bsx_safe_pos)

    def state(self, tol=None):
        tol = self.rig.limits.position_tol_mm if tol is None else tol
        here, there = float(self.rig.waxs.bs_x.position), self.expected()
        if abs(here - there) <= tol:
            return 'waxs', f'waxs beamstop at {here:.2f} mm, formula {there:.2f} mm'
        return 'displaced', f'the WAXS beamstop is at {here:.2f} mm instead of {there:.2f} mm'

    def kind_of(self, state):
        return 'waxs' if state == 'waxs' else None

    def arc_problem(self):
        arc, lim = float(self.rig.waxs_arc()), self.rig.limits
        if not arc <= lim.waxs_direct_max_arc:
            return f'the WAXS arc is at {arc} deg: the direct beam does not hit the 900KW (needs at most {lim.waxs_direct_max_arc})'

    def motor(self, kind):
        return self.rig.waxs.bs_x, None

    def out(self, ctx):
        bs_x = self.rig.waxs.bs_x
        if not 0 < self.aside_mm <= 60:
            raise DirectBeamRefused('the WAXS beamstop can move aside by 0 to 60 mm')
        target = self.expected() + self.aside_mm
        bs_x.check_value(target)
        yield from bps.mv(bs_x, target)
        if not abs(float(bs_x.position) - target) <= self.rig.limits.position_tol_mm:
            raise DirectBeamAborted(f'the WAXS beamstop is at {float(bs_x.position):.2f} mm, it should be at {target:.2f} mm')
        ctx.expect = (bs_x, target)

    def back(self, kind):
        yield from bps.mv(self.rig.waxs.bs_x, self.expected())


def _stop_for(rig, kind):
    """The stop that a recorded excursion left behind, whichever detector it was."""
    return WaxsStop(rig) if kind == 'waxs' else SaxsStop(rig)


def load_record(store, kind):
    raw = store.get(RECORD_KEY + kind)
    return json.loads(raw) if raw else None


def _stop_motors(det, kind):
    return (det.beamstop.x_rod, det.rod_offset_x_mm) if kind == 'rod' else (det.beamstop.x_pin, det.pd_offset_x_mm)


def _read_state(rig, strict=True):
    state = rig.attenuation.read_state(strict=strict)
    return tuple(state['inserted']), float(state['attenuation_factor'])


def _close_shutter(rig):
    if rig.shutter.read_state() != 'NOT OPEN':
        rig.shutter.close_cpt.put(1)
        deadline = time.monotonic() + rig.limits.shutter_wait_s
        while rig.shutter.read_state() != 'NOT OPEN' and time.monotonic() < deadline:
            time.sleep(.05)
    return rig.shutter.read_state() == 'NOT OPEN'


@dataclass
class Context:
    kind: str
    energy: float
    ring: float
    sdd: float
    factor_before: float
    exposure_before: tuple
    labels: tuple = ()
    factor: float = 1.0
    est: float = 0.0                 # best known unattenuated peak rate
    exposure_s: float = None         # what the detector was last set to by this plan
    expect: tuple = None             # (motor, target) where the beamstop must be for the next photon
    total: float = 0.0
    started: float = 0.0
    started_wall: float = 0.0
    arc: float = None
    stop: object = None
    dark: bool = False               # a snapshot without beam, for which the ring does not matter
    uid: str = None
    scan_id: object = None
    frames: list = field(default_factory=list)


def _note(rig, ctx, step, **more):
    doc = dict(active=True, since=ctx.started_wall, by=rig.by, step=step, kind=ctx.kind,
               factor_before=ctx.factor_before, exposure_before=list(ctx.exposure_before), **more)
    rig.store.set(KEY, json.dumps(doc))


def _distance(det):
    return float((det.sample_distance_mm if hasattr(det, 'sample_distance_mm') else det.sdd_mm).get())


def _interrupted(rig):
    """The excursion that a worker left open, or None."""
    try:
        doc = json.loads(rig.store.get(KEY) or '{}')
    except Exception:
        return None
    return doc if doc.get('active') else None


def _preflight(rig, record=None, *, need_record=True, kind=None, removal=True, shot=False):
    """Everything that can be known with the beamline untouched. All problems at once, before any move or photon.

    ``shot``: a snapshot with the beamstop in. Its place may be a little off its saved one (staff are moving it), and the arc
    may be anywhere.
    """
    lim, det, problems = rig.limits, rig.det, []
    stop = rig.stop()
    if rig.held_open():
        problems.append('the fast shutter is held open by hand (direct beam mode)')
    if rig.shutter.read_state() != 'NOT OPEN':
        problems.append(f'the fast shutter reads {rig.shutter.read_state()}')
    left = _interrupted(rig)
    if left:
        problems.append(f'a direct beam shot was interrupted (step {left.get("step")}): run setup_back first')
    state, detail = stop.state(tol=(lim.waxs_tol_mm if rig.which == 'waxs' else lim.setup_tol_mm) if shot else None)
    if stop.kind_of(state) is None:
        problems.append(f'the {rig.which.upper()} beamstop is not in place ({state}: {detail})')
    kind = kind or stop.kind_of(state)
    energy = float(rig.energy_eV())
    if not (math.isfinite(energy) and _ad.ENERGY_MIN_EV <= energy <= _ad.ENERGY_MAX_EV):
        problems.append(f'energy {energy} eV is outside the foil tables')
    arc = float(rig.waxs_arc())
    if not shot and stop.arc_problem():
        problems.append(stop.arc_problem())
    ring = float(rig.ring_mA())
    dark = (shot or rig.dark_ok) and not rig.beam_on()
    if not dark and not ring >= lim.min_ring_mA:
        problems.append(f'there is no beam: ring current {ring:.0f} mA')
    cam = float(det.cam.cam_energy.get()) * 1000
    if abs(cam - energy) > lim.detector_energy_tol_eV:
        problems.append(f'the detector is set for {cam:.0f} eV, the beam is {energy:.0f} eV')
    sdd = _distance(det)
    labels, factor = _read_state(rig)
    if need_record:
        if not record:
            problems.append('no beamstop record: run the staff setup first')
        else:
            if record.get('kind') != kind:
                problems.append(f'the record is for the {record.get("kind")}, the {kind} is in')
            if abs(record['sdd_mm'] - sdd) > lim.distance_tol_mm:
                problems.append(f'the record is for a distance of {record["sdd_mm"]:.0f} mm, it is {sdd:.0f} mm')
            if removal and record.get('clearance_mm', math.inf) * 1.5 > lim.remove_mm:
                problems.append(f'a removed beamstop (+{lim.remove_mm} mm) may not clear the beam '
                                f'(record: {record.get("clearance_mm")} mm)')
            if not record.get('leak_ok'):
                problems.append('the record has no passed leak check')
    if problems:
        raise DirectBeamRefused('; '.join(problems))
    exposure = (float(det.cam.acquire_time.get()), float(det.cam.acquire_period.get()), int(det.cam.num_images.get()))
    ctx = Context(kind=kind, energy=energy, ring=ring, sdd=sdd, factor_before=factor, exposure_before=exposure,
                  labels=labels, factor=factor, arc=arc, stop=stop, dark=dark)
    ctx.started = rig.clock()
    ctx.started_wall = time.time()
    return ctx


def _check_before_photon(rig, ctx, *, photon=True):
    """Direct reads. Any difference from the start of the plan stops it, before the next photon or after the last."""
    lim, det, problems = rig.limits, rig.det, []
    if rig.held_open():
        problems.append('direct beam mode was switched on')
    if photon and rig.shutter.read_state() != 'NOT OPEN':
        problems.append('the fast shutter is not closed')
    if ctx.dark and rig.beam_on() and _read_state(rig)[1] < 1e6:
        problems.append('the beam came back')
    energy = float(rig.energy_eV())
    if not abs(energy - ctx.energy) <= lim.energy_tol_eV:
        problems.append(f'the energy moved from {ctx.energy:.1f} to {energy:.1f} eV')
    ring = float(rig.ring_mA())
    if not ctx.dark and not (ring >= lim.min_ring_mA and abs(ring - ctx.ring) <= lim.ring_tol * ctx.ring):
        problems.append(f'the ring current went from {ctx.ring:.1f} to {ring:.1f} mA')
    if ctx.kind == 'waxs':
        if not abs(float(rig.waxs_arc()) - ctx.arc) <= 0.05:
            problems.append('the WAXS arc moved while its beamstop is aside')
    elif ctx.stop is None or ctx.stop.arc_problem():
        problems.append('the WAXS arc moved into the 2M')
    try:
        labels, factor = _read_state(rig)
    except Exception as exc:
        problems.append(f'the foils cannot be read: {exc}')
        labels, factor = ctx.labels, ctx.factor
    if labels != ctx.labels:
        problems.append(f'the foils changed from {list(ctx.labels)} to {list(labels)}')
    elif photon and ctx.est / factor > lim.max_peak_rate:
        problems.append(f'predicted peak rate {ctx.est / factor:.3g} /px/s is above {lim.max_peak_rate:.3g}')
    if ctx.expect is not None:
        motor, target = ctx.expect
        if not abs(float(motor.position) - target) <= lim.position_tol_mm:
            problems.append(f'the beamstop is at {float(motor.position):.2f} mm, not {target:.2f} mm')
    if ctx.total > lim.max_run_total:
        problems.append('the run has taken more counts than allowed')
    if rig.clock() - ctx.started > lim.max_excursion_s:
        problems.append('the beam has been on the detector for too long')
    if problems:
        raise DirectBeamAborted('; '.join(problems))


# Pixels of the 900KW that always count, up to 1.8 million: (column, row), as hot_1 to hot_6 of smi-tiled's mask.
HOT = {'saxs': (), 'waxs': ((178, 8), (220, 35), (1, 105), (372, 292), (220, 316), (1072, 580))}


def without_hot(which, image):
    """A copy with the known hot pixels, and the ones beside them, marked as gaps (-1)."""
    out = np.array(image)
    for col, row in HOT[which]:
        out[max(row - 2, 0):row + 3, max(col - 2, 0):col + 3] = -1
    return out


def gap_pixels(det):
    """Each pixel between the modules of a Pilatus reads -1, which makes its sums too small. 0 if the size cannot be read."""
    try:
        cols, rows = int(det.stats5.array_size.width.get()), int(det.stats5.array_size.height.get())
        across, down = (cols + 7) / 494, (rows + 17) / 212
        return cols * rows - int(across * down) * 487 * 195 if across.is_integer() and down.is_integer() else 0
    except Exception:
        return 0


def _true_counts(rig, ctx, f):
    """Sums without the gaps, and without the known hot pixels, which would pass for a beam."""
    f['roi_total'], f['full_total'] = max(f['roi_total'], 0.0), max(f['full_total'] + gap_pixels(rig.det), 0.0)
    if not HOT[rig.which]:
        return
    for _ in range(6):
        image = rig.image() if rig.image is not None else None
        if image is not None and float(np.max(image)) == f['max_value']:  # else it is not this frame yet
            clean = without_hot(rig.which, image)
            good = np.where(clean > 0, clean, 0)
            row, col = np.unravel_index(int(np.argmax(good)), good.shape)
            f.update(max_value=float(good[row, col]), max_x=float(col), max_y=float(row), full_total=float(good.sum(dtype=float)))
            return
        time.sleep(rig.limits.retry_wait_s / 4)
    if f['max_x'] is not None and any(abs(f['max_x'] - c) <= 2 and abs(f['max_y'] - r) <= 2 for c, r in HOT[rig.which]):
        if not ctx.dark:
            raise DirectBeamAborted('a known hot pixel is the brightest, and the image could not be read to look past it')
        f['max_value'] = 0.0


def _read_frame(rig, ctx, counter_before, exposure_s):
    det, lim = rig.det, rig.limits
    f = dict(roi_total=float(det.stats1.total.get()), full_total=float(det.stats5.total.get()),
             max_value=float(det.stats5.max_value.get()), cx=float(det.stats1.centroid.x.get()),
             cy=float(det.stats1.centroid.y.get()), sx=float(det.stats1.sigma_x.get()),
             sy=float(det.stats1.sigma_y.get()), counter=int(det.cam.array_counter.get()), exposure_s=exposure_s,
             factor=ctx.factor, labels=list(ctx.labels), monitor=float(rig.monitor()) if rig.monitor else None)
    try:
        f['max_x'], f['max_y'] = float(det.stats5.max_xy.x.get()), float(det.stats5.max_xy.y.get())
    except Exception:
        f['max_x'] = f['max_y'] = None
    if ctx.dark:  # an empty image has no centre
        f.update({k: 0.0 for k, v in f.items() if isinstance(v, float) and not math.isfinite(v)})
    if not all(math.isfinite(v) for k, v in f.items() if isinstance(v, float)):
        raise DirectBeamAborted('the detector returned a value that is not a number')
    if f['counter'] != counter_before + 1:
        raise DirectBeamAborted('the detector did not make exactly one new frame')
    _true_counts(rig, ctx, f)
    if f['max_value'] < 0:
        raise DirectBeamAborted('the detector returned a negative count')
    f['peak_rate'] = f['max_value'] / exposure_s
    ctx.total += f['full_total']
    if f['peak_rate'] >= lim.abort_peak_rate or f['max_value'] >= lim.max_pixel_counts \
            or f['full_total'] > lim.max_frame_total:
        raise DirectBeamAborted(f'the frame is over the detector limits (peak {f["peak_rate"]:.3g} /px/s, '
                                f'{f["max_value"]:.3g} counts in a pixel, {f["full_total"]:.3g} in the frame)')
    return f


def _set_exposure(rig, ctx, seconds):
    cam = rig.det.cam
    for _ in range(2):                  # the Pilatus drops the first acquire-time write now and then
        yield from bps.mv(cam.acquire_time, seconds, cam.acquire_period, seconds + 0.001, cam.num_images, 1)
    if not (abs(float(cam.acquire_time.get()) - seconds) < 1e-6 and int(cam.num_images.get()) == 1):
        raise DirectBeamAborted('the exposure time did not take')
    ctx.exposure_s = seconds


def _shot(rig, ctx, name, *, extra=(), seconds=None):
    """One exposure: checks, trigger, checks, one frame. Returns the frame's numbers."""
    if seconds is not None and seconds != ctx.exposure_s:
        yield from _set_exposure(rig, ctx, seconds)
    _check_before_photon(rig, ctx)
    counter = int(rig.det.cam.array_counter.get())
    yield from bps.trigger_and_read([rig.det, rig.attenuation, *extra], name=name)
    if rig.shutter.read_state() != 'NOT OPEN':
        _close_shutter(rig)
        raise DirectBeamAborted('the fast shutter did not close after the exposure')
    frame = _read_frame(rig, ctx, counter, ctx.exposure_s)
    _check_before_photon(rig, ctx, photon=False)
    frame['name'] = name
    ctx.frames.append(frame)
    return frame


# -------------------------------------------------------------------------------------- the excursion and its way back

def _set_foils(rig, ctx, request):
    """Move the foils to a factor, confirm by direct read. Retries a few times; what it cannot do it reports."""
    lim, last = rig.limits, None
    for attempt in range(lim.foil_tries):
        try:
            yield from bps.mv(rig.attenuation, request)
            last = None
        except Exception as exc:
            last = exc
        try:
            labels, factor = _read_state(rig)
        except Exception as exc:
            last = last or exc
            labels, factor = None, None
        if last is None and labels is not None and (request <= 1 and not labels or request > 1 and factor >= request / 2):
            return labels, factor
        yield from bps.sleep(lim.retry_wait_s)
    raise DirectBeamAborted(f'the foils did not reach a factor of {request:.3g}: {last or "wrong stack read back"}')


def _restore(rig, saved):
    """The beamstop first, verified; the foils only after that. Raises NotRestored and leaves the foils in if the beamstop is not back."""
    det, lim = rig.det, rig.limits
    shut = _close_shutter(rig)
    kind, problem = saved['kind'], None
    stop = _stop_for(rig, kind)

    def where():
        try:
            return stop.state()
        except Exception as exc:
            return 'none', f'the place of the beamstop cannot be worked out: {exc}'

    for _ in range(lim.restore_tries):
        state, detail = where()
        if state == kind:
            break
        if state == 'none':
            problem = f'the beamstop state is unknown ({detail})'
            break
        try:
            yield from stop.back(kind)
        except Exception as exc:
            problem = f'moving the {kind} back failed: {exc}'
        yield from bps.sleep(lim.retry_wait_s)
    state, detail = where()
    if state != kind:
        problem = problem or detail
        _set_problem(rig, f'the beamstop is not back ({problem}); the foils stay in')
        raise NotRestored(f'The {kind} beamstop is not back in place ({problem}). The foils were NOT taken out. Check it by hand')
    exposure = saved.get('exposure_before')
    if exposure:
        cam = det.cam
        try:
            yield from bps.mv(cam.acquire_time, exposure[0], cam.acquire_period, exposure[1], cam.num_images, exposure[2])
        except Exception:
            pass                        # not a safety matter; the check below reports it
    if not shut:
        _set_problem(rig, 'the fast shutter did not close; the foils stay in')
        raise NotRestored('The fast shutter did not close and the foils were NOT taken out. Close it by hand')
    request = saved['factor_before']
    try:
        yield from _set_foils(rig, None, request if request > 1.001 else 1)
    except DirectBeamAborted as exc:
        _set_problem(rig, f'the foils did not return: {exc}')
        raise NotRestored(f'The beamstop is back but the foils are not as before: {exc}') from exc
    rig.store.set(KEY, json.dumps(dict(active=False, since=time.time(), by='', step='done')))


def _set_problem(rig, text):
    try:
        doc = json.loads(rig.store.get(KEY) or '{}')
        rig.store.set(KEY, json.dumps(dict(doc, problem=text)))
    except Exception:
        pass


def _excursion(rig, ctx, est, body, *, name, stop=OUT, md=None):
    """A run that takes the foils in, then (stop='out') the beamstop out, runs ``body(ctx)``, and always comes back."""
    lim = rig.limits
    ctx.est = est
    _, expected = choose_attenuation(est, ctx.energy, lim)
    saved = dict(kind=ctx.kind, factor_before=ctx.factor_before, exposure_before=list(ctx.exposure_before))
    md = dict(md or {}, purpose=name, beamstop=ctx.kind, energy_eV=ctx.energy, plan_name=name)
    _note(rig, ctx, 'foils')            # recorded before anything moves; without Redis nothing starts

    def inner():
        yield from bps.clear_checkpoint()   # from here a suspension aborts the plan instead of resuming it
        ctx.labels, ctx.factor = yield from _set_foils(rig, ctx, expected)
        ctx.factor = _ad.attenuation_factor(ctx.labels, ctx.energy)
        if stop == OUT:
            _note(rig, ctx, 'stop')
            yield from ctx.stop.out(ctx)
            _note(rig, ctx, 'out')
        return (yield from body(ctx))

    def run():
        return (yield from bpp.finalize_wrapper(inner(), _restore(rig, saved)))

    return (yield from _in_run(bpp.stage_wrapper(run(), [rig.det]), md, ctx, rig))


def _in_run(plan, md, ctx=None, rig=None):
    """``run_wrapper`` returns the run's uid; the plans return their result, and the context learns the uid and scan id."""
    box = []

    def keep():
        box.append((yield from plan))

    uid = yield from bps.open_run(md)
    if ctx is not None:
        ctx.uid = uid
        try:
            ctx.scan_id = rig.scan_id()
        except Exception:
            ctx.scan_id = None

    def except_plan(e):
        if isinstance(e, RunEngineControlException):
            yield from bps.close_run(exit_status=e.exit_status)
        else:
            yield from bps.close_run(exit_status='fail', reason=str(e))

    yield from bpp.contingency_wrapper(keep(), except_plan=except_plan, else_plan=bps.close_run)
    return box[0]


def _ladder(rig, ctx):
    """Shots at the empty beam until the peak rate is near the target. The first one is a short pilot. Returns the last frame."""
    lim = rig.limits
    for hop in range(lim.max_hops + 1):
        frame = yield from _shot(rig, ctx, 'pilot', seconds=lim.pilot_s)
        if ctx.dark:
            return frame  # a try-out, with the foils for the strongest beam
        if frame[rig.count_key] < lim.min_pilot_counts:
            raise DirectBeamAborted(f'no beam seen (pilot: {frame[rig.count_key]:.0f} counts, factor {ctx.factor:.3g})')
        peak = max(frame['peak_rate'], 1.0 / frame['exposure_s'])
        ctx.est = peak * ctx.factor      # the empty beam, stop out: the only shots that set the estimate
        low, high = (b * lim.target_peak_rate for b in lim.accept_band)
        if low <= peak <= high:
            return frame
        if hop == lim.max_hops:
            break
        ctx.labels, ctx.factor = yield from _set_foils(rig, ctx, ladder_next(ctx.factor, peak, lim))
        ctx.factor = _ad.attenuation_factor(ctx.labels, ctx.energy)
    raise DirectBeamAborted(f'the peak rate did not settle near {lim.target_peak_rate:.3g} /px/s in {lim.max_hops} hops')


def _exposure_for(rig, frame):
    lim = rig.limits
    cap = 0.5 * lim.max_pixel_counts / max(frame['peak_rate'], 1e-9)
    t = min(lim.target_roi_counts / max(frame[rig.count_key] / frame['exposure_s'], 1e-9), cap, lim.max_s)
    return max(t, min(lim.min_s, cap))


def _contained(rig, frame):
    if rig.count_key == 'full_total':
        return True
    return frame['roi_total'] >= rig.limits.containment * frame['full_total']


# ---------------------------------------------------------------------------------------------- B, the user's shot

def measure_transmission(rig, record, sample_out, sample_in, *, bracket=False, md=None):
    """Transmission of the sample in the beam, from the attenuated direct beam on the 2M. Rod or pin.

    ``sample_out()`` and ``sample_in()`` are plans that only move the sample stage (no exposure). Order: checks (nothing
    moves) -> sample out -> foils in -> beamstop out -> pilot (ladder) -> empty -> sample in -> sample [-> sample out
    -> empty again -> sample in] -> beamstop back, verified -> foils back. The sample ends in the beam. Returns a dict
    (also written as the event of stream ``result``); ``ok`` is False, with ``reasons``, when it is not to be used.
    """
    ctx = _preflight(rig, record)
    lim = rig.limits
    est = record['unattenuated_peak_rate'] * (ctx.ring / record['ring_mA']) \
        if abs(ctx.energy - record['energy_eV']) <= lim.record_energy_tol_eV else lim.worst_case_peak_rate
    ladder = est == lim.worst_case_peak_rate
    yield from sample_out()

    def body(ctx):
        frame = yield from _ladder(rig, ctx)
        if not _contained(rig, frame):
            raise DirectBeamAborted('the ROI does not hold the whole beam')
        seconds = _exposure_for(rig, frame)
        monitors = ()
        empties = [(yield from _shot(rig, ctx, 'empty', seconds=seconds))]
        yield from sample_in()
        sample = yield from _shot(rig, ctx, 'sample')
        if bracket:
            yield from sample_out()
            empties.append((yield from _shot(rig, ctx, 'empty_after')))
            yield from sample_in()
        reasons = []
        for s in empties + [sample]:
            if s['peak_rate'] > lim.max_peak_rate:
                reasons.append(f'peak rate {s["peak_rate"]:.3g} /px/s in shot {s["name"]}: rate loss too large')
        if empties[0]['roi_total'] < lim.min_roi_counts:
            reasons.append(f'only {empties[0]["roi_total"]:.3g} counts in the empty shot')
        result = transmission_from_shots(empties, sample, lim)
        result.update(ok=not reasons, reasons=reasons, labels=list(ctx.labels), factor=ctx.factor,
                      factor_rel_sigma=factor_rel_sigma(ctx.labels, ctx.energy, unmeasured=lim.unmeasured_foil_sigma),
                      energy_eV=ctx.energy, exposure_s=seconds, ladder=ladder, bracket=bracket,
                      beamstop=ctx.kind, unattenuated_peak_rate=ctx.est, ring_mA=ctx.ring)
        yield from _emit(result)
        return result

    return (yield from _excursion(rig, ctx, est, body, name='direct_beam_transmission', md=md))


class _Result(Device):
    transmission = Cpt(Signal, kind='hinted')
    sigma = Cpt(Signal, kind='normal')
    ok = Cpt(Signal, kind='normal')
    factor = Cpt(Signal, kind='normal')
    labels = Cpt(Signal, kind='normal')
    reasons = Cpt(Signal, kind='normal')


def _emit(result):
    dev = _Result(name='direct_beam')
    dev.transmission.put(result['transmission'])
    dev.sigma.put(result['sigma'])
    dev.ok.put(bool(result['ok']))
    dev.factor.put(result['factor'])
    dev.labels.put(','.join(result['labels']))
    dev.reasons.put('; '.join(result['reasons']))
    yield from bps.trigger_and_read([dev], name='result')


def pin_diode_transmission(rig, record, sample_out, sample_in, *, dark=0.0, md=None):
    """Transmission from the pin diode, when the pin diode is the chosen beamstop. No foils, no beamstop move.

    Refused with the rod in: the diode then reads nothing useful. Reads the diode with the 2M in an ordinary exposure,
    as ``count([pil2M, pin_diode])`` does, so it needs the leak check of the record.
    """
    lim = rig.limits
    state, detail = beamstop_state(rig.det, lim)
    if state != 'pin':
        raise DirectBeamRefused(f'the pin diode only reads something useful when it is the chosen beamstop ({state}: {detail})')
    ctx = _preflight(rig, record, kind='pin', removal=False)
    if rig.diode is None:
        raise DirectBeamRefused('no pin diode in the rig')

    ctx.expect = _stop_motors(rig.det, 'pin')
    ctx.expect = (ctx.expect[0], float(ctx.expect[1].get()))

    def shot(name):
        _check_before_photon(rig, ctx)
        before = int(rig.det.cam.array_counter.get())
        reading = yield from bps.trigger_and_read([rig.det, rig.diode], name=name)
        if rig.shutter.read_state() != 'NOT OPEN':
            _close_shutter(rig)
            raise DirectBeamAborted('the fast shutter did not close after the exposure')
        if int(rig.det.cam.array_counter.get()) != before + 1:
            raise DirectBeamAborted('the detector did not make exactly one new frame')
        _check_before_photon(rig, ctx, photon=False)
        return float(reading[rig.diode_key]['value']) - dark

    def body():
        yield from sample_out()
        empty = yield from shot('empty')
        yield from sample_in()
        sample = yield from shot('sample')
        if not (math.isfinite(empty) and empty > 0 and math.isfinite(sample) and sample > 0):
            return dict(ok=False, reasons=['the diode read nothing above its dark level'], transmission=None)
        t = sample / empty
        return dict(ok=True, reasons=[], transmission=t, sigma=t * math.hypot(lim.drift_rel, lim.sample_rel),
                    beamstop='pin', energy_eV=ctx.energy)

    def run():
        return (yield from _in_run(bpp.stage_wrapper(body(), [rig.det]), dict(md or {}, purpose='pin_diode_transmission'), ctx, rig))

    return (yield from run())


# ------------------------------------------------------------------------------------------ A, staff, setting up

def find_direct_beam(rig, *, sample_out=None, exposure_s=None, est=None, require_roi=True, md=None):
    """Find the direct beam on the detector under safe attenuation: centre, size, rate, the unattenuated peak rate, saturation.

    Starts from ``est`` (the unattenuated peak rate of an earlier direct shot at this geometry) or else from the worst-case
    flux, so the first foils are very strong, and steps down by measured rates. With ``exposure_s`` the last image has that
    exposure and the attenuation is chosen so that no pixel gets more than half the counter cap in it.
    With ``require_roi=False`` the whole frame is counted, so a beam outside the region of interest is still found (the first day).
    Returns the beam dict (the input of ``scan_beamstop`` and ``check_leaks``).
    """
    ctx = _preflight(rig, None, need_record=False)
    if not require_roi:
        rig = replace(rig, count_key='full_total')
    lim = rig.limits
    if exposure_s:
        rig = replace(rig, limits=replace(lim, target_peak_rate=min(lim.target_peak_rate, 0.5 * lim.max_pixel_counts / exposure_s)))
    if sample_out is not None:
        yield from sample_out()

    def body(ctx):
        frame = yield from _ladder(rig, ctx)
        seconds = exposure_s or _exposure_for(rig, frame)
        main = yield from _shot(rig, ctx, 'beam', seconds=seconds)
        beam = dict(centre_x_px=main['cx'], centre_y_px=main['cy'], sigma_x_px=main['sx'], sigma_y_px=main['sy'],
                    fwhm_x_px=2.3548 * main['sx'], fwhm_y_px=2.3548 * main['sy'], roi_rate=main['roi_total'] / seconds,
                    full_rate=main['full_total'] / seconds, roi_holds_beam=main['roi_total'] >= lim.containment * main['full_total'],
                    peak_rate=main['peak_rate'], max_pixel_counts=main['max_value'], max_xy_px=[main['max_x'], main['max_y']],
                    saturation_margin=lim.max_pixel_counts / max(main['max_value'], 1.0),
                    unattenuated_peak_rate=main['peak_rate'] * ctx.factor, factor=ctx.factor, labels=list(ctx.labels),
                    factor_rel_sigma=factor_rel_sigma(ctx.labels, ctx.energy, unmeasured=lim.unmeasured_foil_sigma),
                    energy_eV=ctx.energy, sdd_mm=ctx.sdd, ring_mA=ctx.ring, exposure_s=seconds, arc=ctx.arc,
                    contained=_contained(rig, main), kind=ctx.kind, uid=ctx.uid, scan_id=ctx.scan_id, at=time.time())
        ok = beam['contained'] and beam['peak_rate'] < lim.max_peak_rate
        beam['ok'] = ok
        beam['reasons'] = [] if ok else ['the ROI does not hold the whole beam or the peak rate is too high']
        return beam

    return (yield from _excursion(rig, ctx, est or lim.worst_case_peak_rate, body, name='find_direct_beam', md=md))


def _positions(centre, half_span, n):
    if n < 5 or half_span <= 0:
        raise DirectBeamRefused('a scan needs at least 5 points and a positive span')
    return [float(v) for v in np.linspace(centre - half_span, centre + half_span, n)]


def scan_beamstop(rig, beam, *, half_span_mm=6.0, n=41, count_key=None, md=None):
    """Scan the saved beamstop (rod: x; pin: x) across the attenuated beam and fit the shadow.

    The factor comes from ``beam`` (``find_direct_beam``). Returns ``dict(fit=..., positions, intensities)``: the proposal
    is only a proposal, ``apply_beamstop_record`` makes it the saved position. Every position is checked on a direct
    read before its photon; the finalizer puts the beamstop back at the SAVED position.
    """
    ctx = _preflight(rig, None, need_record=False)
    if count_key:
        rig = replace(rig, count_key=count_key)
    if abs(ctx.energy - beam['energy_eV']) > rig.limits.record_energy_tol_eV or abs(ctx.sdd - beam['sdd_mm']) > rig.limits.distance_tol_mm:
        raise DirectBeamRefused('the beam was found at another energy or distance')
    motor, saved = _stop_motors(rig.det, ctx.kind)
    centre = float(saved.get())
    grid = _positions(centre, half_span_mm, n)

    def body(ctx):
        frame = yield from _ladder(rig, ctx)
        if not _contained(rig, frame):
            raise DirectBeamAborted('the ROI does not hold the whole beam')
        seconds = min(_exposure_for(rig, frame), rig.limits.max_s)
        intensity, got = [], []
        for pos in grid:
            ctx.expect = (motor, pos)
            yield from bps.mv(motor, pos)
            shot = yield from _shot(rig, ctx, 'scan', seconds=seconds)
            got.append(pos)
            intensity.append(shot[rig.count_key] / seconds / (shot['monitor'] or 1.0))
        reference = frame[rig.count_key] / frame['exposure_s'] / (frame['monitor'] or 1.0)
        fit = fit_beamstop_scan(got, intensity, reference=reference)
        return dict(kind=ctx.kind, fit=fit, positions=got, intensities=intensity, saved_mm=centre,
                    energy_eV=ctx.energy, sdd_mm=ctx.sdd, factor=ctx.factor, labels=list(ctx.labels))

    return (yield from _excursion(rig, ctx, beam['unattenuated_peak_rate'] * (ctx.ring / beam['ring_mA']),
                                  body, name='scan_beamstop', md=md))


def check_leaks(rig, beam, *, md=None):
    """With the beamstop IN, lower the attenuation in steps while the measured leak allows, up to no attenuation.

    The beamstop does not move. A step is only taken when the rate measured behind the stop, times the step, stays below
    the target. Returns the leak as a part of the direct beam (``leak_ratio``), what it would be at full flux, and
    ``leak_ok`` (below the target rate at factor 1 with the sample out).
    """
    ctx = _preflight(rig, None, need_record=False)
    lim = rig.limits
    motor, saved = _stop_motors(rig.det, ctx.kind)
    est = beam['unattenuated_peak_rate'] * (ctx.ring / beam['ring_mA'])

    def body(ctx):
        ctx.expect = (motor, float(saved.get()))
        steps = []
        # With the stop in, the rate measured behind it lets the factor go down hop by hop; the stop is checked in place
        # on a direct read before every photon.
        for _ in range(lim.max_hops + 3):
            shot = yield from _shot(rig, ctx, 'leak', seconds=lim.min_s)
            peak = max(shot['peak_rate'], 1.0 / shot['exposure_s'])
            steps.append(dict(factor=ctx.factor, peak_rate=shot['peak_rate'], full_total=shot['full_total']))
            ctx.est = peak * ctx.factor
            if ctx.factor <= 1.001:
                break
            want = ladder_next(ctx.factor, peak, lim)
            if want >= ctx.factor / 1.5:
                break
            ctx.labels, ctx.factor = yield from _set_foils(rig, ctx, want if want > 1.0 else 1)
            ctx.factor = _ad.attenuation_factor(ctx.labels, ctx.energy)
        last = steps[-1]
        at_full = last['peak_rate'] * last['factor']
        return dict(kind=ctx.kind, steps=steps, leak_ratio=at_full / est, leak_peak_rate_at_full_flux=at_full,
                    leak_ok=bool(at_full <= lim.target_peak_rate and last['factor'] <= 1.001), lowest_factor=last['factor'])

    return (yield from _excursion(rig, ctx, est, body, name='check_leaks', md=md, stop=IN))


def verify_beamstop(rig, record, *, md=None):
    """"Is the beamstop still right?" Four shots under attenuation: clear of the beam, on both edges, in the middle.

    The record's beam width and stop width fix the model; the two edge readings give how far the beam has moved from
    the middle of the stop. Returns ``offset_mm`` (positive: the beam is on the high side), ``leak_ratio`` and ``ok``.
    """
    ctx = _preflight(rig, record)
    lim = rig.limits
    motor, saved = _stop_motors(rig.det, ctx.kind)
    c0, half = float(saved.get()), record['width_mm'] / 2
    est = record['unattenuated_peak_rate'] * (ctx.ring / record['ring_mA'])

    def body(ctx):
        frame = yield from _ladder(rig, ctx)
        seconds = _exposure_for(rig, frame)
        out = {}
        for tag, pos in (('clear', c0 + lim.remove_mm), ('left', c0 - half), ('right', c0 + half), ('middle', c0)):
            ctx.expect = (motor, pos)
            yield from bps.mv(motor, pos)
            shot = yield from _shot(rig, ctx, 'verify_' + tag, seconds=seconds)
            out[tag] = shot['roi_total'] / seconds / (shot['monitor'] or 1.0)
        i0 = out['clear']
        offset = _offset_from_edges(out['left'] / i0, out['right'] / i0, record['sigma_mm'], record['width_mm'])
        leak = out['middle'] / i0
        reasons = []
        if abs(offset) > record.get('tolerance_mm', 0.15):
            reasons.append(f'the beam is {offset:+.2f} mm from the middle of the beamstop')
        if leak > record['leak_ratio'] * 3 + 1e-4:
            reasons.append(f'the leak is {leak:.2e} of the beam, was {record["leak_ratio"]:.2e}')
        return dict(ok=not reasons, reasons=reasons, offset_mm=offset, leak_ratio=leak, readings=out,
                    saved_mm=c0, energy_eV=ctx.energy, sdd_mm=ctx.sdd)

    return (yield from _excursion(rig, ctx, est, body, name='verify_beamstop', md=md))


def _offset_from_edges(left, right, sigma, width):
    """Beam offset from the stop middle, given the relative readings on the two nominal edges (c0 -/+ width/2)."""
    grid = np.linspace(-width, width, 4001)
    expect_l = np.array([_shadow(-width / 2, 1.0, b, sigma, width, 0.0) for b in grid])
    expect_r = np.array([_shadow(width / 2, 1.0, b, sigma, width, 0.0) for b in grid])
    return float(grid[int(np.argmin((expect_l - left) ** 2 + (expect_r - right) ** 2))])


def apply_beamstop_record(rig, proposal, beam, leaks, *, save, confirmed=False, tolerance_mm=0.15):
    """Staff: put the stop at the fitted position, save it with energy and distance, and write the record the user plans need.

    Nothing happens without ``confirmed=True``, and without a passed fit and leak check. ``save`` is the existing
    ``save_beamstop`` of the detector; it stores the position of the motor, so the motor is moved there first (no beam
    is on the detector: the shutter is closed and the foils are not touched).
    """
    fit = proposal['fit']
    if confirmed is not True:
        raise DirectBeamRefused('Confirm that the proposed position was looked at')
    if not fit.get('ok') or not leaks.get('leak_ok'):
        raise DirectBeamRefused(f'not applied: fit {fit.get("reasons")}, leak ok: {leaks.get("leak_ok")}')
    ctx = _preflight(rig, None, need_record=False)
    motor, saved = _stop_motors(rig.det, ctx.kind)
    if abs(fit['centre'] - float(saved.get())) > 2.0:
        raise DirectBeamRefused('the fitted position is more than 2 mm from the saved one: look at the scan')
    yield from bps.mv(motor, fit['centre'])
    if not abs(float(motor.position) - fit['centre']) <= rig.limits.position_tol_mm:
        raise DirectBeamRefused('the beamstop did not reach the fitted position; nothing was saved')
    saved.put(float(motor.position))
    save()
    record = dict(version=1, kind=ctx.kind, saved_mm=float(motor.position), energy_eV=ctx.energy, sdd_mm=ctx.sdd,
                  width_mm=fit['width'], sigma_mm=fit['sigma'], clearance_mm=fit['clearance_mm'],
                  cover_margin_mm=fit['cover_margin_mm'], leak_ratio=leaks['leak_ratio'], leak_ok=leaks['leak_ok'],
                  unattenuated_peak_rate=beam['unattenuated_peak_rate'], ring_mA=beam['ring_mA'],
                  beam_centre_px=[beam['centre_x_px'], beam['centre_y_px']], tolerance_mm=tolerance_mm,
                  saved_at=time.time(), by=rig.by)
    rig.store.set(RECORD_KEY + ctx.kind, json.dumps(record))
    return record


def recover_direct_beam_shot(rig):
    """After a worker died in an excursion: beamstop back and verified, then the foils as they were. Staff, at the console."""
    raw = rig.store.get(KEY)
    doc = json.loads(raw) if raw else {}
    if not doc.get('active'):
        return 'nothing to recover'
    saved = dict(kind=doc['kind'], factor_before=doc['factor_before'], exposure_before=doc.get('exposure_before'))
    yield from _restore(rig, saved)
    return 'recovered'
