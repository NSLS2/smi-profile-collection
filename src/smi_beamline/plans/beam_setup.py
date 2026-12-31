"""The worker side of the staff page "Beam setup" (contract: campaign/direct-beam/SETUP-PAGE.md).

Plans (staff, queue group ``primary``): ``setup_energy``, ``setup_shot``, ``setup_direct_beam``, ``setup_move``,
``setup_scan_beamstop``, ``setup_back``. Functions (``run_in_background=True``): ``setup_save_beamstop``,
``setup_save_center``, ``setup_waxs_beamstop_here``, ``setup_undo``.

The safety engine is ``direct_beam_shot`` (foils in before a beamstop goes out, the beamstop back and verified by position
before the foils come out, direct reads before every photon). This module binds it to the worker's devices, keeps the
status document and the last images in Redis (db 3), and does the three writes that can be taken back.

Nothing here opens a shutter. The detector's own exposure opens the fast shutter, as in every scan; the plans only read it
and close it.
"""

from collections.abc import Mapping, Sequence
import json
import logging
import math
import threading
import time
import zlib
from dataclasses import replace

import numpy as np
from bluesky import plan_stubs as bps
from bluesky import preprocessors as bpp

from smi_beamline.devices import _config
from smi_beamline.plans import direct_beam_shot as eng
from smi_beamline.plans.direct_beam_shot import DirectBeamRefused, Limits, Rig

log = logging.getLogger('bluesky')

STATUS_KEY = 'swaxsstatus:setup'
IMAGE_KEY = 'swaxsstatus:setup:image:'
KEEP_S = 2 * 3600                   # the last picture only, for the setup page; Tiled has them all
MAX_SAVED = 10
FEEDBACK_DWELL_S = 3.0              # the dwell of ``shclose`` and of ``restore_optics`` after the feedback goes off
MIN_FACTOR_BLIND = 1e6              # a setup shot with no earlier shot at this geometry
FEW_COUNTS = 10
MORE_BEAM = 2  # times the reading of beam monitor 3 at the last picture
MAX_STEP = 10.0                     # a setup shot may take away at most this factor of attenuation at once
STEP_SLACK = 1.25                   # the foils come in steps, so a decade may be a little more than 10
MOVE_MIN_FACTOR = 1e3               # a beamstop moves only with at least this attenuation
SAVE_SHIFT_MM = 3.0                 # a beamstop is saved only within this distance of its saved place
WAXS_HERE_MAX_ARC, WAXS_HERE_MAX_MM = 10.0, 5.0
SAXS_SIZE = (1475, 1679)            # Pilatus 2M, columns and rows
GEOMETRY_ENERGY_EV, GEOMETRY_MM, GEOMETRY_DEG = 100.0, 2.0, 0.5
AXES = ('rod_x', 'pin_x', 'pin_y', 'waxs_bs_x', 'waxs_bs_y')


def _json(o):
    if isinstance(o, np.generic):
        return o.item()
    if isinstance(o, np.ndarray):
        return o.tolist()
    if isinstance(o, Mapping):  # RE.md gives its own mappings and sequences, which are no dict or list
        return dict(o)
    if isinstance(o, Sequence):
        return list(o)
    return str(o)


def _check_det(det, allow_both=False):
    if det not in (('saxs', 'waxs', 'both') if allow_both else ('saxs', 'waxs')):
        raise ValueError("det is 'saxs' or 'waxs'" + (" or 'both'" if allow_both else ''))
    return det


def pva_image(det):
    """The present frame, as Phoebus shows it. Never from the data files: those are for Tiled, with a login."""
    from p4p.client.thread import Context
    with Context('pva') as context:
        return np.asarray(context.get(det.prefix + 'Pva1:Image', timeout=3))


def upright(values, shape, at, top):
    """The picture as the statistics see it. The waveform of the 900KW passes a plugin that turns it by 90 or 270 degrees; the
    brightest pixel, at ``(column, row)``, says which way."""
    values, (col, row) = np.asarray(values), (int(v) for v in at)
    turned = values.reshape(shape[::-1])
    found = [a for a in (values.reshape(shape), np.rot90(turned), np.rot90(turned, -1)) if a[row, col] == top]
    if len(found) != 1:
        raise ValueError('its brightest pixel is not where the statistics say' if not found else 'it is not clear which way it is turned')
    return found[0]


def ca_image(det):
    from epics import ca, caget
    ca.use_initial_context()
    values = caget(det.prefix + 'image1:ArrayData', as_string=False, timeout=5, connection_timeout=2)
    if values is None:
        raise RuntimeError('no answer')
    stats = det.stats5
    return upright(values, (int(stats.array_size.height.get()), int(stats.array_size.width.get())),
                   (stats.max_xy.x.get(), stats.max_xy.y.get()), stats.max_value.get())


SOURCES = (('PVA', pva_image), ('CA', ca_image))


def last_image(det, sources=SOURCES, tries=3):
    """The frame that the statistics of the detector describe, from the first source that has it. Else a RuntimeError with the reasons."""
    wanted, why, silent = float(det.stats5.max_value.get()), {}, set()
    for attempt in range(tries):  # the picture may be a little later than the statistics
        for name, read in sources:
            if name in silent:
                continue
            try:
                image = read(det)
                if image.ndim == 2 and float(np.max(image)) == wanted:
                    return image
                why[name] = 'an older picture' if image.ndim == 2 else f'an odd shape {image.shape}'
            except Exception as exc:
                why[name] = f'{type(exc).__name__}: {str(exc)[:120]}'
                if not isinstance(exc, ValueError):  # that one may only be the frame before
                    silent.add(name)
        if attempt < tries - 1:
            time.sleep(0.7)
    raise RuntimeError('; '.join(f'{name}: {reason}' for name, reason in why.items()))


class BeamSetup:
    def __init__(self, ns, RE, store, mdsave, *, recover=None, image=last_image, limits=None, clock=time.time):
        self.ns, self.RE, self.store, self.mdsave = ns, RE, store, mdsave
        self.recover, self.read_image, self.limits, self.clock = recover, image, limits or Limits(), clock
        self.no_picture = ''
        self.lock = threading.Lock()

    # ----------------------------------------------------------------------------------------------- the rigs

    def det(self, which):
        return self.ns['pil2M'] if which == 'saxs' else self.ns['pil900KW']

    def image(self, det):
        """The last image, or None; why there is none is published. A picture is never worth a failed plan."""
        try:
            found, self.no_picture = self.read_image(det), ''
            return found
        except Exception as exc:
            self.no_picture = f'The picture of {det.name} could not be read. {exc}'
            log.warning('setup: %s', self.no_picture)
            return None

    def picture(self, which):
        """The last image without the known hot pixels."""
        image = self.image(self.det(which))
        return None if image is None else eng.without_hot(which, image)

    def rig(self, which, **limits):
        from smi_beamline.plans import direct_beam

        ns = self.ns
        return Rig(det=self.det(which), attenuation=ns['attenuation'], shutter=ns['fs'],
                   energy_eV=lambda: float(ns['energy'].energy.readback.get()),
                   waxs_arc=lambda: float(ns['waxs'].arc.position), ring_mA=lambda: float(ns['ring'].current.get()),
                   store=self.store, held_open=lambda: direct_beam.current is not None and direct_beam.current.active,
                   limits=replace(self.limits, **limits) if limits else self.limits, by='staff', which=which,
                   waxs=ns['waxs'], beam_on=self.beam_on, image=lambda: self.image(self.det(which)), scan_id=lambda: self.RE.md.get('scan_id'))

    def beam_on(self):
        """Whether beam could reach the fast shutter. What cannot be read counts as no."""
        try:
            shutters = [self.ns['ph_shutter'], *([self.ns['fe_shutter']] if self.ns.get('fe_shutter') is not None else [])]
            return float(self.ns['ring'].current.get()) >= self.limits.min_ring_mA and all(s.read_state() == 'OPEN' for s in shutters)
        except Exception:
            return False

    def shut(self):
        """The photon shutter is known to be closed, so any attenuation can be tried out."""
        try:
            return self.ns['ph_shutter'].read_state() in ('NOT OPEN', 'CLOSED')
        except Exception:
            return False

    def flux(self):
        """Beam monitor 3, only to notice that much more beam arrives than at an earlier picture."""
        try:
            return abs(float(self.ns['xbpm3'].sumX.get()))
        except Exception:
            return None

    def idle(self):
        if self.RE.state != 'idle':
            raise RuntimeError('A plan is running. Stop it first')

    # --------------------------------------------------------------------------- the status document in Redis

    def read(self):
        try:
            return json.loads(self.store.get(STATUS_KEY) or '{}')
        except Exception:
            return {}

    def live(self):
        """What the devices say now. Each part on its own, so one dead device does not hide the others."""
        out, ns, lim = {}, self.ns, self.limits
        try:
            det = ns['pil2M']
            state, _ = eng.beamstop_state(det, lim)
            stem = state.removesuffix('_removed')
            kind = stem if stem in ('rod', 'pin') else str(det.active_beamstop.get()).removesuffix('_removed')
            motors = {'rod': (det.beamstop.x_rod, det.beamstop.y_rod, det.rod_offset_x_mm),
                      'pin': (det.beamstop.x_pin, det.beamstop.y_pin, det.pd_offset_x_mm)}.get(kind)
            out['beamstop'] = dict(kind=kind, state=state, x=float(motors[0].position) if motors else None,
                                   y=float(motors[1].position) if motors else None,
                                   saved_x=float(motors[2].get()) if motors else None)
        except Exception as exc:
            out['beamstop'] = dict(error=str(exc))
        try:
            w = ns['waxs']
            arc = float(w.arc.position)
            out['waxs_beamstop'] = dict(x=float(w.bs_x.position), y=float(w.bs_y.position), arc=arc,
                                        expected_x=float(w.calc_waxs_bsx(arc)) if arc <= lim.waxs_direct_max_arc else float(w.bsx_safe_pos))
        except Exception as exc:
            out['waxs_beamstop'] = dict(error=str(exc))
        centre, md = {}, {}
        for det_name, key in (('saxs', 'SAXS_setup'), ('waxs', 'WAXS_setup')):
            try:
                md[det_name] = dict(self.RE.md[key])
                centre[det_name] = list(self.RE.md[key]['beam_centre'])
            except Exception:
                pass
        out['beam'] = self.beam_on()
        out['centre'], out['md'] = centre, md  # as staff wrote them, also by hand
        return out

    def unreachable(self):
        """What this session has no connection to, although Phoebus may. Only a reload of the worker helps."""
        lost = []
        for label, (bank, name) in (getattr(self.ns['attenuation'], '_label_to_bank', None) or {}).items():
            if not getattr(getattr(bank, name), 'connected', True):
                lost.append('attenuator foil ' + label.replace('_', '-'))
        for name, device in (('SAXS beamstop', getattr(self.ns['pil2M'], 'beamstop', None)), ('WAXS arc or beamstop', self.ns['waxs'])):
            if not getattr(device, 'connected', True):
                lost.append(name)
        return lost

    def watch(self, every=5):
        """Keep the document true when something is moved from elsewhere."""
        while True:
            time.sleep(every)
            self.publish()

    def publish(self, **fields):
        """Write the status document. A dead Redis is no reason to fail a plan."""
        try:
            now = dict(self.live(), unreachable=self.unreachable(), no_picture=self.no_picture)
            with self.lock:
                doc = self.read()
                doc.setdefault('last', {})
                doc.setdefault('saved', [])
                doc.setdefault('problem', '')
                doc.update(now)
                doc.update(fields)
                self.store.set(STATUS_KEY, json.dumps(doc, default=_json))
        except Exception as exc:
            log.warning('setup: the status could not be written: %r', exc)

    def publish_image(self, which, array, uid):
        try:
            if array is None:
                return
            data = np.ascontiguousarray(np.asarray(array).astype('<i4'))
            key = IMAGE_KEY + which
            self.store.set(key, zlib.compress(data.tobytes(), 3), ex=KEEP_S)
            self.store.set(key + ':info', json.dumps(dict(shape=list(data.shape), dtype='<i4', uid=uid, at=self.clock())),
                           ex=KEEP_S)
        except Exception as exc:
            log.warning('setup: the image of %s could not be written: %r', which, exc)

    def remember(self, record):
        saved = (self.read().get('saved') or []) + [record]
        self.publish(saved=saved[-MAX_SAVED:])

    def last_of(self, which):
        return (self.read().get('last') or {}).get(which)

    def note_last(self, which, ctx, frame, *, exposure, label, direct, stop_x):
        # Few counts say little: up to 10 in a pixel could be chance. Without beam they say nothing.
        peak = max(frame['max_value'], FEW_COUNTS) / frame['exposure_s']
        arc = float(self.ns['waxs'].arc.position)
        record = dict(uid=ctx.uid, scan_id=ctx.scan_id, at=self.clock(), exposure=exposure, attenuation=ctx.factor,
                      peak_rate=frame['peak_rate'], peak=[frame.get('max_x'), frame.get('max_y')],
                      centroid=[frame['cx'], frame['cy']], sigma=[frame['sx'], frame['sy']], label=label, direct=direct,
                      energy=ctx.energy, distance=ctx.sdd, arc=arc, ring_mA=ctx.ring, stop_x=stop_x,
                      unattenuated_peak_rate=peak * ctx.factor, kind=ctx.kind,
                      dark=ctx.dark or not self.beam_on(), flux=self.flux())
        last = dict(self.read().get('last') or {})
        last[which] = record
        self.publish(last=last, problem='')

    def same_geometry(self, which, last, ctx, stop_x, need_stop=True):
        if not last or last.get('dark', True):  # one without beam says nothing about the beam
            return False
        flux = self.flux()
        if flux is not None and last.get('flux') is not None and flux > MORE_BEAM * last['flux']:
            return False
        if abs(last['energy'] - ctx.energy) > GEOMETRY_ENERGY_EV or last.get('kind') != ctx.kind:
            return False
        if abs(last['distance'] - ctx.sdd) > GEOMETRY_MM or abs(last['arc'] - ctx.arc) > GEOMETRY_DEG:
            return False
        if not need_stop:
            return True
        return last.get('stop_x') is not None and stop_x is not None and abs(last['stop_x'] - stop_x) <= 0.5

    @staticmethod
    def stop_position(ctx):
        try:
            return float(ctx.stop.motor(ctx.kind)[0].position)
        except Exception:
            return None

    # -------------------------------------------------------------------------------------------------- plans

    def setup_energy(self, energy_eV):
        ns = self.ns
        energy = ns['energy']
        target = float(energy_eV)
        energy._validate_energy(target)
        if not (math.isfinite(target) and 1000 < target < 30000):
            raise ValueError(f'{energy_eV} eV is not an energy of this beamline')
        real = energy.forward(energy.PseudoPosition(energy=target))
        harmonic, _ = energy._harmonic_and_gap(target)
        axes = [(energy.bragg, real.bragg)]
        if energy.enabledcmgap.get():
            axes.append((energy.dcmgap, real.dcmgap))
        if energy.enableivu.get():
            axes.append((energy.ivugap, real.ivugap))
        for motor, value in axes:
            low, high = motor.limits
            if motor.moving or not (low < high and low <= value <= high):
                raise ValueError(f'{motor.name}: {value:g} is outside {low:g} to {high:g}, or the motor is moving. Nothing moved')
        # Feedback off first and WAITED for, because there is no beam to follow. ``Energy.move`` would switch it on again at the
        # end and the managed preprocessor would walk the move, so the real axes move, as ``restore_optics`` does.
        yield from bps.mv(energy.pitch_feedback_disabled, '1', energy.roll_feedback_disabled, '1')
        yield from bps.sleep(FEEDBACK_DWELL_S)
        self._feedback_off(energy)
        args = [a for pair in axes for a in pair]
        yield from bps.mv(*args)
        if energy.enableivu.get():
            yield from bps.mv(energy.harmonic, harmonic)
        self._feedback_off(energy)
        now = float(energy.energy.readback.get())
        self.publish(problem='' if abs(now - target) < 5 else f'the energy reads {now:.1f} eV, not {target:.1f} eV')
        return dict(energy_eV=now, feedback='off')

    @staticmethod
    def _feedback_off(energy):
        if not (str(energy.pitch_feedback_disabled.get()).strip() == '1' and
                str(energy.roll_feedback_disabled.get()).strip() == '1'):
            raise RuntimeError('The DCM feedback is not off')

    def _predict(self, which, ctx, stop_x, factor, exposure, ring):
        """The refusals of ``setup_shot`` for one factor. Returns the estimate of the unattenuated peak rate it used."""
        lim = self.limits
        last = self.last_of(which)
        if ctx.dark and self.shut():
            return 0.0
        if not ctx.dark and self.same_geometry(which, last, ctx, stop_x):
            est = last['unattenuated_peak_rate'] * ring / last['ring_mA']
            if est / factor > lim.max_peak_rate:
                raise DirectBeamRefused(f'the peak predicted from the last shot, {est / factor:.3g} counts/pixel/s, is over '
                                        f'{lim.max_peak_rate:.3g}')
            if est / factor * exposure > lim.max_pixel_counts:
                raise DirectBeamRefused(f'the peak predicted from the last shot would be {est / factor * exposure:.3g} counts '
                                        f'in a pixel, over {lim.max_pixel_counts:.3g}')
            if factor * MAX_STEP * STEP_SLACK < last['attenuation']:
                raise DirectBeamRefused(f'a step from {last["attenuation"]:.3g} to {factor:.3g} takes away more than '
                                        f'{MAX_STEP:g} times of attenuation')
            return est
        if factor < MIN_FACTOR_BLIND:
            why = ('there is no beam now, and it could come back during the picture' if ctx.dark else
                   'the last shot was taken without beam' if last and last.get('dark', True) else
                   'there is no earlier shot with this beam and geometry')
            raise DirectBeamRefused(f'{why}, so the attenuation must be at least {MIN_FACTOR_BLIND:.0e} (it is {factor:.3g})')
        return lim.worst_case_peak_rate

    def setup_shot(self, det, exposure, attenuation=None, label=''):
        if not (isinstance(exposure, (int, float)) and math.isfinite(exposure) and 0.001 <= exposure <= 60):
            raise ValueError('The exposure must be between 0.001 and 60 s')
        if attenuation is not None and not (math.isfinite(attenuation) and attenuation >= 1):
            raise ValueError('The attenuation is a factor of 1 or more')
        which = _check_det(det, allow_both=True)
        done = {}
        for one in (('saxs', 'waxs') if which == 'both' else (which,)):
            done[one] = yield from self._shot_one(one, float(exposure), attenuation, str(label)[:80])
        return done

    def _shot_one(self, which, exposure, attenuation, label):
        rig = self.rig(which)
        ctx = eng._preflight(rig, None, need_record=False, shot=True)
        lim = rig.limits
        ring = ctx.ring
        stop_x = self.stop_position(ctx)
        ctx.expect = (ctx.stop.motor(ctx.kind)[0], stop_x)
        factor_now = ctx.factor
        wanted = factor_now if attenuation is None else float(attenuation)
        ctx.est = self._predict(which, ctx, stop_x, wanted, exposure, ring)

        def body():
            if attenuation is not None and abs(wanted / factor_now - 1) > 0.02:
                ctx.labels, ctx.factor = yield from eng._set_foils(rig, ctx, wanted if wanted > 1.0 else 1)
                ctx.factor = eng._ad.attenuation_factor(ctx.labels, ctx.energy)
                ctx.est = self._predict(which, ctx, stop_x, ctx.factor, exposure, ring)   # again, for what the foils really are
            yield from eng._set_exposure(rig, ctx, exposure)
            frame = yield from eng._shot(rig, ctx, 'setup_shot', seconds=exposure)
            return frame

        def restore_exposure():
            cam, before = rig.det.cam, ctx.exposure_before
            try:
                yield from bps.mv(cam.acquire_time, before[0], cam.acquire_period, before[1], cam.num_images, before[2])
            except Exception:
                pass

        md = dict(purpose='setup_shot', det=which, label=label, plan_name='setup_shot', energy_eV=ctx.energy)
        try:
            frame = yield from eng._in_run(bpp.stage_wrapper(bpp.finalize_wrapper(body(), restore_exposure()), [rig.det]),
                                           md, ctx, rig)
        except Exception as exc:
            self.publish(problem=f'setup_shot {which}: {exc}')
            raise
        self.note_last(which, ctx, frame, exposure=exposure, label=label, direct=False, stop_x=stop_x)
        self.publish_image(which, self.picture(which), ctx.uid)
        self.publish()
        return self.last_of(which) or frame

    def setup_direct_beam(self, det, exposure, aside_mm=None):
        which = _check_det(det)
        if not (isinstance(exposure, (int, float)) and math.isfinite(exposure) and 0.001 <= exposure <= 60):
            raise ValueError('The exposure must be between 0.001 and 60 s')
        extra = {} if aside_mm is None else dict(aside_mm=float(aside_mm))
        rig = replace(self.rig(which, **extra), dark_ok=self.shut())
        ctx = eng._preflight(rig, None, need_record=False)
        stop_x = self.stop_position(ctx)
        last = self.last_of(which)
        est = None
        if last and last.get('direct') and self.same_geometry(which, last, ctx, stop_x, need_stop=False):
            est = last['unattenuated_peak_rate'] * ctx.ring / last['ring_mA']
        try:
            beam = yield from eng.find_direct_beam(rig, exposure_s=float(exposure), est=est, require_roi=False,
                                                   md=dict(det=which, plan_name='setup_direct_beam'))
        except Exception as exc:
            self.publish(problem=f'setup_direct_beam {which}: {exc}')
            raise
        picture = self.picture(which)
        frame = dict(peak_rate=beam['peak_rate'], cx=beam['centre_x_px'], cy=beam['centre_y_px'], sx=beam['sigma_x_px'],
                     sy=beam['sigma_y_px'], max_x=beam['max_xy_px'][0], max_y=beam['max_xy_px'][1],
                     max_value=beam['max_pixel_counts'], exposure_s=beam['exposure_s'])
        analysis = None
        if picture is not None:
            # The statistics plugin counts inside the region of interest, which is not on the beam the first day: the image says where it is.
            try:
                analysis = eng.find_beam(picture, exposure_s=beam['exposure_s'])
                frame.update(cx=analysis['centre_x'], cy=analysis['centre_y'], sx=analysis['sigma_x'], sy=analysis['sigma_y'])
            except Exception as exc:
                log.warning('setup: the direct beam could not be found in the image: %r', exc)
        ctx.uid, ctx.scan_id, ctx.factor, ctx.energy, ctx.sdd, ctx.ring = (
            beam['uid'], beam['scan_id'], beam['factor'], beam['energy_eV'], beam['sdd_mm'], beam['ring_mA'])
        self.note_last(which, ctx, frame, exposure=beam['exposure_s'], label='direct beam', direct=True, stop_x=stop_x)
        if analysis is not None:
            last = dict(self.read().get('last') or {})
            last[which] = dict(last[which], analysis=dict(analysis, roi_holds_beam=beam['roi_holds_beam']))
            self.publish(last=last)
        if not beam['ok']:
            self.publish(problem='; '.join(beam['reasons']))
        self.publish_image(which, picture, beam['uid'])
        self.publish()
        return dict(beam, analysis=analysis)

    def _motor(self, axis):
        ns = self.ns
        det, waxs = ns['pil2M'], ns['waxs']
        return {'rod_x': det.beamstop.x_rod, 'pin_x': det.beamstop.x_pin, 'pin_y': det.beamstop.y_pin,
                'waxs_bs_x': waxs.bs_x, 'waxs_bs_y': waxs.bs_y}[axis]

    def setup_move(self, axis, value):
        if axis not in AXES:
            raise ValueError(f'axis is one of {", ".join(AXES)}')
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError('The value must be a finite number')
        rig = self.rig('saxs')
        motor = self._motor(axis)
        problems = []
        if rig.shutter.read_state() != 'NOT OPEN':
            problems.append(f'the fast shutter reads {rig.shutter.read_state()}')
        try:
            _, factor = eng._read_state(rig)
            if factor < MOVE_MIN_FACTOR:
                problems.append(f'the attenuation is {factor:.3g}, a beamstop moves with at least {MOVE_MIN_FACTOR:.0e}')
        except Exception as exc:
            problems.append(f'the foils cannot be read: {exc}')
        left = eng._interrupted(rig)
        if left:
            problems.append(f'a direct beam shot was interrupted (step {left.get("step")}): run setup_back first')
        if axis in ('rod_x', 'pin_x', 'pin_y'):
            active = str(self.ns['pil2M'].active_beamstop.get()).removesuffix('_removed')
            if active != axis.split('_')[0]:
                problems.append(f'the active SAXS beamstop is {active}, not the {axis.split("_")[0]}')
        if motor.moving:
            problems.append(f'{axis} is moving')
        try:
            motor.check_value(float(value))
        except Exception as exc:
            problems.append(f'{axis}: {exc}')
        if problems:
            raise DirectBeamRefused('; '.join(problems))
        yield from bps.mv(motor, float(value))
        here = float(motor.position)
        self.publish()
        if not abs(here - float(value)) <= 0.05:
            self.publish(problem=f'{axis} is at {here:.3f}, not {value:.3f}')
            raise RuntimeError(f'{axis} is at {here:.3f} mm instead of {value:.3f} mm')
        return dict(axis=axis, position=here)

    def setup_scan_beamstop(self, det):
        if _check_det(det) != 'saxs':
            raise ValueError('Only the SAXS beamstop is scanned (rod or pin, in X)')
        rig = self.rig('saxs')
        last = self.last_of('saxs')
        ctx = eng._preflight(rig, None, need_record=False)
        if not (last and last.get('direct') and self.same_geometry('saxs', last, ctx, None, need_stop=False)):
            raise DirectBeamRefused('Take a direct beam shot at this energy and distance first (setup_direct_beam)')
        beam = dict(unattenuated_peak_rate=last['unattenuated_peak_rate'], ring_mA=last['ring_mA'],
                    energy_eV=last['energy'], sdd_mm=last['distance'])
        try:
            proposal = yield from eng.scan_beamstop(rig, beam, count_key='full_total',
                                                    md=dict(det='saxs', plan_name='setup_scan_beamstop'))
        except Exception as exc:
            self.publish(problem=f'setup_scan_beamstop: {exc}')
            raise
        scan = dict(det='saxs', kind=proposal['kind'], fit=proposal['fit'], positions=proposal['positions'],
                    intensities=proposal['intensities'], saved_mm=proposal['saved_mm'], energy=proposal['energy_eV'],
                    distance=proposal['sdd_mm'], attenuation=proposal['factor'], at=self.clock())
        self.publish(scan=scan, problem='')
        return proposal

    def setup_back(self, keep_foils=False):
        """Beamstop in and checked by position, then the foils out. After a worker restart in the middle, from the record.

        With ``keep_foils`` only the beamstop goes in and the attenuation stays, to go on with the setup.
        """
        ns = self.ns
        left = eng._interrupted(self.rig('saxs'))
        if left:
            rig = self.rig('waxs' if left.get('kind') == 'waxs' else 'saxs')
            yield from eng.recover_direct_beam_shot(rig)
        rig = self.rig('saxs')
        if keep_foils:
            if str(rig.det.active_beamstop.get()).endswith('_removed'):
                yield from rig.det.restore_beamstop()
            state, detail = eng.beamstop_state(rig.det, self.limits)
            if state not in ('rod', 'pin'):
                self.publish(problem=f'the SAXS beamstop is not in place: {detail}')
                raise RuntimeError(f'The SAXS beamstop is not in place ({state}: {detail}). Check it by hand')
            self.publish(problem='')
            return 'in'
        arc, lim = float(ns['waxs'].arc.position), self.limits
        if arc <= lim.waxs_direct_max_arc:
            expected, here = float(ns['waxs'].calc_waxs_bsx(arc)), float(ns['waxs'].bs_x.position)
            if abs(here - expected) > lim.waxs_tol_mm:
                self.publish(problem='the WAXS beamstop is away from its place; the foils stay in')
                raise RuntimeError(f'The WAXS beamstop is at {here:.1f} mm, the formula says {expected:.1f} mm at {arc:.1f} deg. '
                                   'The foils were NOT taken out. Move it (setup_move) or set its offset first')
        if self.recover is not None:
            yield from self.recover(always=True, required=True)
        else:
            state, detail = eng.beamstop_state(rig.det, lim)
            if state not in ('rod', 'pin'):
                raise RuntimeError(f'The SAXS beamstop is not in place ({state}). Check it by hand')
            yield from eng._set_foils(rig, None, 1)
        self.publish(problem='')
        return 'back'

    # ----------------------------------------------------------------------------------- functions, three undoable

    def _cal_entry(self, z):
        key = f'{float(z):.6f}'
        cal = dict(self.mdsave.get('distance_calibration') or {})
        return key, cal, (dict(cal[key]) if key in cal else None)

    def _write_cal(self, key, entry):
        """The whole key is assigned: a change inside the nested dict would not reach Redis."""
        cal = dict(self.mdsave.get('distance_calibration') or {})
        if entry is None:
            cal.pop(key, None)
        else:
            cal[key] = entry
        self.mdsave['distance_calibration'] = cal

    def setup_save_beamstop(self):
        self.idle()
        det = self.ns['pil2M']
        state, detail = eng.beamstop_state(det, replace(self.limits, position_tol_mm=SAVE_SHIFT_MM))
        if state not in ('rod', 'pin'):
            raise DirectBeamRefused(f'Nothing was saved: the SAXS beamstop is not in the beam ({state}: {detail})')
        kind = state
        z = float(det.motor.z.position)
        key, _, old_entry = self._cal_entry(z)
        old = dict(x=float(det.rod_offset_x_mm.get()), pd_x=float(det.pd_offset_x_mm.get()), pd_y=float(det.pd_offset_y_mm.get()))
        # ``save_beamstop`` writes the signal with ``Signal.set``, which ophyd runs in a thread, and reads it back at once to
        # persist it: the old value can be the one that is stored. The same steps are taken here with ``put``.
        if kind == 'rod':
            det.rod_offset_x_mm.put(float(det.beamstop.x_rod.position))
            keys = {'saxs_rod_offset_x_mm': 'rod_offset_x_mm'}
        else:
            det.pd_offset_x_mm.put(float(det.beamstop.x_pin.position))
            det.pd_offset_y_mm.put(float(det.beamstop.y_pin.position))
            keys = {'saxs_pd_offset_x_mm': 'pd_offset_x_mm', 'saxs_pd_offset_y_mm': 'pd_offset_y_mm'}
        _config.persist_from_signals(det, keys)
        new = dict(x=float(det.rod_offset_x_mm.get()), pd_x=float(det.pd_offset_x_mm.get()), pd_y=float(det.pd_offset_y_mm.get()))
        wanted = {'rod': {'saxs_rod_offset_x_mm': new['x']},
                  'pin': {'saxs_pd_offset_x_mm': new['pd_x'], 'saxs_pd_offset_y_mm': new['pd_y']}}[kind]
        stored = {k: self.mdsave.get(k) for k in wanted}
        if any(stored[k] is None or abs(float(stored[k]) - v) > 1e-9 for k, v in wanted.items()):
            raise RuntimeError(f'The saved position did not reach the configuration ({stored}); undo it with setup_undo')
        self._write_cal(key, dict(det.get_current_offset_dict()))     # as ``add_calibration_point``, but the whole key is assigned
        record = dict(what='beamstop', kind=kind, at=self.clock(), by='staff', energy=float(self.ns['energy'].energy.readback.get()),
                      distance=float(det.sample_distance_mm.get()), z=z, old=old, new=new, cal_key=key,
                      old_cal=old_entry, new_cal=dict((self.mdsave.get('distance_calibration') or {}).get(key) or {}),
                      undone=False)
        self.remember(record)
        return dict(kind=kind, old=old, new=new)

    def setup_save_center(self, det, x, y):
        """Write where the direct beam is.

        Always: ``RE.md['SAXS_setup']`` or ``['WAXS_setup']`` (``sdd``, ``beam_centre``, ``bs``, ``energy``, ``bs_x``, ``when``).
        For SAXS also the calibration that the regions of interest of the alignment follow. The profile finds the direct beam in
        ``SAXS_Detector.update_beam_center`` (``SMI_SAXS_Det.getPositions`` calls it): ``beam_center_x_mm = -motor.x -
        beam_offset_x_mm`` and the pixel is its size over the pixel size, with ``beam_offset_x/y_mm`` interpolated from
        ``mdsave['distance_calibration']`` at the Z of the detector. So the offsets of this Z are set to ``px * pixel - motor``;
        the same pixel must then come back from ``update_beam_center``, or the write is taken back and only ``SAXS_setup`` stays.
        Detector X and Y do not matter (they are in the formula). WAXS: the beam centre of the 900KW is a constant of the class, not
        a calibration, so only ``WAXS_setup`` is written.
        """
        self.idle()
        which = _check_det(det)
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in (x, y)):
            raise ValueError('x and y are pixels')
        ns = self.ns
        d = self.det(which)
        if which == 'saxs' and not (0 <= x < SAXS_SIZE[0] and 0 <= y < SAXS_SIZE[1]):
            raise ValueError(f'The pixel ({x:g}, {y:g}) is outside the 2M ({SAXS_SIZE[0]} x {SAXS_SIZE[1]})')
        if which == 'waxs' and not (x >= 0 and y >= 0):
            raise ValueError('x and y are pixels, not negative')
        energy = float(ns['energy'].energy.readback.get())
        if which == 'saxs':
            stem = str(ns['pil2M'].active_beamstop.get()).removesuffix('_removed')
            bs_x = {'rod': float(ns['pil2M'].beamstop.x_rod.position), 'pin': float(ns['pil2M'].beamstop.x_pin.position)}.get(stem)
            sdd = float(d.sample_distance_mm.get())
            key_md = 'SAXS_setup'
        else:
            stem, bs_x, sdd, key_md = 'waxs', float(ns['waxs'].bs_x.position), float(d.sdd_mm.get()), 'WAXS_setup'
        old_md = self.RE.md.get(key_md)
        record = dict(what='center', det=which, at=self.clock(), by='staff', x=float(x), y=float(y), energy=energy,
                      distance=sdd, old_md=old_md, undone=False, calibration=False)
        problem = ''
        if which == 'saxs':
            z = float(d.motor.z.position)
            key, _, old_entry = self._cal_entry(z)
            pixel = float(d.pixel_size_mm.get())
            new_entry = dict(old_entry or {}, beam_offset_x=x * pixel - float(d.motor.x.position),
                             beam_offset_y=y * pixel - float(d.motor.y.position))
            if self.mdsave.get('distance_calibration') is None:
                problem = 'there is no distance calibration to write into; only SAXS_setup was written'
            else:
                self._write_cal(key, new_entry)
                d.update_beam_center()
                got = (float(d.beam_center_x_px.get()), float(d.beam_center_y_px.get()))
                if abs(got[0] - x) <= 0.5 and abs(got[1] - y) <= 0.5:
                    record.update(calibration=True, cal_key=key, old_cal=old_entry, new_cal=new_entry)
                else:
                    self._write_cal(key, old_entry)
                    d.update_beam_center()
                    problem = (f'the profile would put the beam at {got[0]:.1f}, {got[1]:.1f} instead of {x:g}, {y:g}: '
                               'the calibration was not changed, only SAXS_setup was written')
        self.RE.md[key_md] = dict(sdd=sdd, beam_centre=[float(x), float(y)], bs=stem, energy=energy, bs_x=bs_x,
                                  when=time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(self.clock())))
        self.remember(record)
        if problem:
            self.publish(problem=problem)
        return dict(det=which, beam_centre=[x, y], calibration=record['calibration'], problem=problem)

    def setup_waxs_beamstop_here(self):
        """Set the offset of ``waxs.bs_x`` so that its readback is what the formula says at this arc angle.

        The offset field (``user_offset``, the motor record's OFF) is written, which moves nothing and lets the record keep its
        limits; the SET-mode of ``set_current_position`` would leave the motor in set mode if it failed halfway. The old offset is
        kept for ``setup_undo``. The beam snapshots (``restore_optics``) compare offsets only of the slits, DCM, XBPMs, mirrors and
        CRL, never ``waxs.bs_x``, so no snapshot is affected.
        """
        self.idle()
        w = self.ns['waxs']
        arc = float(w.arc.position)
        if not arc <= WAXS_HERE_MAX_ARC:
            raise ValueError(f'The formula holds up to {WAXS_HERE_MAX_ARC:g} degrees; the arc is at {arc:.2f}')
        if w.bs_x.moving or w.arc.moving:
            raise RuntimeError('The WAXS arc or its beamstop is moving')
        expected, here = float(w.calc_waxs_bsx(arc)), float(w.bs_x.position)
        delta = expected - here
        if abs(delta) > WAXS_HERE_MAX_MM:
            raise ValueError(f'The beamstop is {abs(delta):.1f} mm from the formula; more than {WAXS_HERE_MAX_MM:g} mm is not changed '
                             'by an offset. Move it first')
        old = float(w.bs_x.user_offset.get())
        if abs(delta) < 0.01:
            return dict(old_offset=old, new_offset=old, arc=arc, expected_x=expected, readback=here, changed=False)
        new = old + delta
        w.bs_x.user_offset.put(new, wait=True)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not abs(float(w.bs_x.position) - expected) <= 0.05:
            time.sleep(0.1)
        after = float(w.bs_x.position)
        if not abs(after - expected) <= 0.05:
            w.bs_x.user_offset.put(old, wait=True)
            raise RuntimeError(f'The readback is {after:.3f} mm after the change, not {expected:.3f} mm. The old offset was put back')
        record = dict(what='waxs_offset', at=self.clock(), by='staff', arc=arc, old=old, new=new, expected_x=expected,
                      undone=False)
        self.remember(record)
        return dict(old_offset=old, new_offset=new, arc=arc, expected_x=expected, readback=after, changed=True)

    def setup_undo(self):
        """Take the last of the three saves back, once."""
        self.idle()
        saved = list(self.read().get('saved') or [])
        todo = saved[-1] if saved else None
        if todo is None or todo.get('undone'):
            raise DirectBeamRefused('There is nothing to undo: only the last save can be taken back, and only once')
        what = todo['what']
        if what == 'waxs_offset':
            motor = self.ns['waxs'].bs_x
            if abs(float(motor.user_offset.get()) - todo['new']) > 1e-9:
                raise DirectBeamRefused('The offset of the WAXS beamstop was changed since; nothing was undone')
            motor.user_offset.put(todo['old'], wait=True)
        elif what == 'beamstop':
            det = self.ns['pil2M']
            signals = {'rod': {'x': det.rod_offset_x_mm}, 'pin': {'pd_x': det.pd_offset_x_mm, 'pd_y': det.pd_offset_y_mm}}[todo['kind']]
            keys = {'rod': {'saxs_rod_offset_x_mm': 'rod_offset_x_mm'},
                    'pin': {'saxs_pd_offset_x_mm': 'pd_offset_x_mm', 'saxs_pd_offset_y_mm': 'pd_offset_y_mm'}}[todo['kind']]
            for k, sig in signals.items():
                sig.put(todo['old'][k])
            _config.persist_from_signals(det, keys)
            self._write_cal(todo['cal_key'], todo.get('old_cal'))
        elif what == 'center':
            if isinstance(todo.get('old_md'), str):
                raise DirectBeamRefused('The earlier values were recorded as text by an older version; nothing was undone. '
                                        'Save the direct beam again instead')
            key_md = 'SAXS_setup' if todo['det'] == 'saxs' else 'WAXS_setup'
            if todo.get('old_md') is None:
                self.RE.md.pop(key_md, None)
            else:
                self.RE.md[key_md] = todo['old_md']
            if todo.get('calibration'):
                self._write_cal(todo['cal_key'], todo.get('old_cal'))
                self.det('saxs').update_beam_center()
        todo['undone'] = True
        self.publish(saved=saved, problem='')
        return dict(undone=what, at=todo['at'])


def beam_setup_surface(namespace, RE, store, mdsave, *, recover=None, image=last_image, limits=None, watch=False):
    """The plans and functions of the contract. Nothing without the devices and Redis they need."""
    needed = ('pil2M', 'pil900KW', 'waxs', 'attenuation', 'energy', 'fs', 'ring')
    if store is None or any(namespace.get(n) is None for n in needed):
        return {}
    setup = BeamSetup(namespace, RE, store, mdsave, recover=recover, image=image, limits=limits)
    setup.publish()  # so that the page shows what is stored before anything was done
    if watch:
        threading.Thread(target=setup.watch, name='beam-setup', daemon=True).start()

    def setup_energy(energy_eV: float):
        """Staff: both DCM feedbacks off, then the energy moved directly (not by the managed walk), whatever the size. The feedback stays off."""
        return (yield from setup.setup_energy(energy_eV))

    def setup_shot(det: str, exposure: float, attenuation: float = None, label: str = ''):
        """Staff: set the foils and read them back, then one image of ``saxs``, ``waxs`` or ``both``. The beamstop must be in; refused if the predicted peak is too high or the attenuation drops more than 10 times."""
        return (yield from setup.setup_shot(det, exposure, attenuation, label))

    def setup_direct_beam(det: str, exposure: float, aside_mm: float = None):
        """Staff: foils in, the beamstop out (WAXS: aside in X), one direct beam image, the beamstop back and checked, the foils as before."""
        return (yield from setup.setup_direct_beam(det, exposure, aside_mm))

    def setup_move(axis: str, value: float):
        """Staff: one beamstop axis (rod_x, pin_x, pin_y, waxs_bs_x, waxs_bs_y) to an absolute position, with the shutter closed and at least 1e3 of attenuation."""
        return (yield from setup.setup_move(axis, value))

    def setup_scan_beamstop(det: str):
        """Staff: scan the SAXS beamstop across the direct beam and propose its middle. Saves nothing."""
        return (yield from setup.setup_scan_beamstop(det))

    def setup_back(keep_foils: bool = False):
        """Staff: the beamstop in and checked by position, then the foils out. With keep_foils only the beamstop."""
        return (yield from setup.setup_back(keep_foils))

    def setup_save_beamstop():
        """Staff: save the active SAXS beamstop where it is now (only if it is in the beam) with a record. Run with run_in_background=True."""
        return setup.setup_save_beamstop()

    def setup_save_center(det: str, x: float, y: float):
        """Staff: write the direct beam (pixels) into SAXS_setup or WAXS_setup and, for SAXS, the calibration of the regions of interest."""
        return setup.setup_save_center(det, x, y)

    def setup_waxs_beamstop_here():
        """Staff: set the offset of the WAXS beamstop X so that it is where the formula says at this arc (up to 10 degrees, up to 5 mm)."""
        return setup.setup_waxs_beamstop_here()

    def setup_undo():
        """Staff: take the last of setup_save_beamstop, setup_save_center and setup_waxs_beamstop_here back, once."""
        return setup.setup_undo()

    return dict(setup_energy=setup_energy, setup_shot=setup_shot, setup_direct_beam=setup_direct_beam, setup_move=setup_move,
                setup_scan_beamstop=setup_scan_beamstop, setup_back=setup_back, setup_save_beamstop=setup_save_beamstop,
                setup_save_center=setup_save_center, setup_waxs_beamstop_here=setup_waxs_beamstop_here, setup_undo=setup_undo)
