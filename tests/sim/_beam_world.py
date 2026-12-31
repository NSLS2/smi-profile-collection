"""A simulated SAXS beamline for the direct beam tools: one ``World`` that the fake devices share.

The world knows the energy, the ring, which foils are in, where the rod and the pin are, whether the sample is in the
beam and whether the fast shutter is open. Every exposure is computed from that state (a gaussian beam hidden by a
beamstop of finite width, foils whose true factor is 30 % off the model, a sample of transmission 0.4) and logged with the
rate each pixel really got, so a test can check what the detector would have seen.

The beamstop is a state machine: ``remove_beamstop`` and ``restore_beamstop`` are the REAL plans of
``SAXS_Detector`` run on fake motors that can stick (the status says done, the position stays: what ``EpicsMotor`` does
when only a limit switch is checked), fail, or move and then fail. Foils can fail to arrive, arrive in part, or fail to leave.
"""
import json
from types import SimpleNamespace

import numpy as np
from ophyd import Component as Cpt, Device, Signal
from ophyd.sim import SynAxis
from ophyd.status import DeviceStatus, Status
from scipy.special import ndtr

from smi_beamline.devices import attenuator_data as ad
from smi_beamline.devices.pilatus import SAXS_Detector
from smi_beamline.plans.direct_beam_shot import Limits, Rig


def sorted_labels(labels):
    return sorted(labels, key=ad._foil_sort_key)


class Store:
    def __init__(self):
        self.data = {}

    def get(self, key):
        if getattr(self, 'down', False):
            raise ConnectionError('redis is gone')
        return self.data.get(key)

    def set(self, key, value, ex=None):
        if getattr(self, 'down', False):
            raise ConnectionError('redis is gone')
        self.data[key] = value
        self.expires = getattr(self, 'expires', {})
        self.expires[key] = ex


class World:
    def __init__(self, energy=16000.0, ring=400.0, noise=False, seed=1):
        self.energy, self.noise, self.rng = energy, noise, np.random.default_rng(seed)
        self.ring_sig = Signal(name='ring', value=ring)
        self.arc = 20.0
        self.foils = set()
        self.foil_error = 1.3                  # the real foils against the model
        self.foil_fail = {'in': None, 'out': None}   # None | 'raise' | 'silent' | 'partial'
        self.shutter, self.shutter_stuck_open = 'NOT OPEN', False
        self.rod_b, self.pin_b = 6.8, -227.0   # stop position that hides the middle of the beam
        self.sigma_mm, self.width_mm, self.leak = 0.35, 4.0, 2e-6
        self.peak_unatt = 5e9                  # counts per pixel per second, unattenuated, at 400 mA
        self.area_px = 60.0
        self.roi_scale = 1.0                   # the part of the beam that the region of interest holds
        self.sample_T, self.sample_in = 0.4, True
        self.sample_fail = None
        self.hooks, self.shot_no = {}, 0
        self.log, self.exposures = [], []
        self.zero_reads = set()                # names of reads that answer 0, as a suspended rd does

    @property
    def ring(self):
        return float(self.ring_sig.get())

    def blocked_pass(self, pos, b):
        c, w, s = pos, self.width_mm, self.sigma_mm
        blocked = ndtr((c + w / 2 - b) / s) - ndtr((c - w / 2 - b) / s)
        return (1 - blocked) * (1 - self.leak) + self.leak

    def factor_true(self):
        if not self.foils:
            return 1.0
        return ad.attenuation_factor(sorted_labels(self.foils), self.energy) * self.foil_error

    def peak_rate(self, det):
        stop = self.blocked_pass(float(det.beamstop.x_rod.position), self.rod_b) * \
            self.blocked_pass(float(det.beamstop.x_pin.position), self.pin_b)
        return (self.peak_unatt * self.ring / 400.0 / self.factor_true() * stop
                * (self.sample_T if self.sample_in else 1.0))

    def expose(self, det, status):
        self.shot_no += 1
        if self.shot_no in self.hooks:
            self.hooks[self.shot_no](self)
        t = float(det.cam.acquire_time.get())
        self.shutter = 'OPEN'
        peak = self.peak_rate(det)
        counts_peak, roi = peak * t, peak * t * self.area_px
        if self.noise:
            counts_peak, roi = self.rng.poisson(counts_peak), self.rng.poisson(roi)
        full = roi * 1.02
        self.exposures.append(dict(shot=self.shot_no, t=t, peak_rate=peak, labels=sorted_labels(self.foils),
                                   rod=float(det.beamstop.x_rod.position), pin=float(det.beamstop.x_pin.position),
                                   sample_in=self.sample_in, energy=self.energy, total=full, name=None))
        self.log.append(('shot', self.shot_no, round(peak, 3)))
        for plugin, total in ((det.stats1, roi * self.roi_scale), (det.stats5, full)):
            plugin.total.put(float(total))
        det.stats5.max_value.put(float(counts_peak))
        det.cam.array_counter.put(det.cam.array_counter.get() + 1)
        if not self.shutter_stuck_open:
            self.shutter = 'NOT OPEN'
        status.set_finished()


class FakeMotor(SynAxis):
    """``stuck``: the status finishes and the position does not change. ``fail``: the status fails.
    ``move_then_fail``: it moves and then the status fails."""

    moving = False

    def __init__(self, *, world, tag, **kwargs):
        super().__init__(**kwargs)
        self.world, self.tag = world, tag
        self.stuck = self.fail = self.move_then_fail = False

    @property
    def position(self):
        return 0.0 if 'position' in self.world.zero_reads else super().position

    def set(self, value):
        self.world.log.append((self.tag, float(value)))
        if self.stuck:
            st = Status()
            st.set_finished()
            return st
        if self.fail:
            st = DeviceStatus(self)
            st.set_exception(RuntimeError(f'{self.tag}: motor fault'))
            return st
        st = super().set(value)
        if self.move_then_fail:
            bad = DeviceStatus(self)
            bad.set_exception(RuntimeError(f'{self.tag}: following error'))
            return bad
        return st


def make_det(world):
    class Cam(Device):
        acquire_time = Cpt(Signal, value=1.0, kind='config')
        acquire_period = Cpt(Signal, value=1.001, kind='config')
        num_images = Cpt(Signal, value=1, kind='config')
        array_counter = Cpt(Signal, value=0, kind='config')
        cam_energy = Cpt(Signal, value=world.energy / 1000, kind='config')

    class Xy(Device):
        x = Cpt(Signal, value=100.0)
        y = Cpt(Signal, value=200.0)

    class Stats(Device):
        max_xy = Cpt(Xy, kind='config')
        total = Cpt(Signal, value=0.0, kind='normal')
        max_value = Cpt(Signal, value=0.0, kind='config')
        centroid = Cpt(Xy, kind='config')
        sigma_x = Cpt(Signal, value=3.0, kind='config')
        sigma_y = Cpt(Signal, value=3.0, kind='config')

    class Det3(Device):
        x = Cpt(FakeMotor, world=world, tag='det_x', value=0.0, kind='config')
        y = Cpt(FakeMotor, world=world, tag='det_y', value=0.0, kind='config')
        z = Cpt(FakeMotor, world=world, tag='det_z', value=5000.0, kind='config')

    class Tiff(Device):
        full_file_name = Cpt(Signal, value='', kind='config')

    class Stops(Device):
        x_rod = Cpt(FakeMotor, world=world, tag='x_rod', value=6.8, kind='config')
        y_rod = Cpt(FakeMotor, world=world, tag='y_rod', value=0.0, kind='config')
        x_pin = Cpt(FakeMotor, world=world, tag='x_pin', value=0.0, kind='config')
        y_pin = Cpt(FakeMotor, world=world, tag='y_pin', value=6.8, kind='config')

    class FakeSAXS(Device):
        cam = Cpt(Cam, kind='config')
        stats1 = Cpt(Stats, kind='normal')
        stats5 = Cpt(Stats, kind='normal')
        beamstop = Cpt(Stops, kind='config')
        active_beamstop = Cpt(Signal, value='rod', kind='config')
        rod_offset_x_mm = Cpt(Signal, value=6.8, kind='config')
        rod_safe_pos = Cpt(Signal, value=-200.0, kind='config')
        pd_offset_x_mm = Cpt(Signal, value=-227.0, kind='config')
        pd_offset_y_mm = Cpt(Signal, value=6.8, kind='config')
        pd_safe_pos = Cpt(Signal, value=0.0, kind='config')
        sample_distance_mm = Cpt(Signal, value=5000.0, kind='config')
        rod_offset_y_mm = Cpt(Signal, value=0.0, kind='config')
        pixel_size_mm = Cpt(Signal, value=0.172, kind='config')
        beam_offset_x_mm = Cpt(Signal, value=0.0, kind='config')
        beam_offset_y_mm = Cpt(Signal, value=0.0, kind='config')
        sample_offset_z_mm = Cpt(Signal, value=0.0, kind='config')
        beam_center_x_mm = Cpt(Signal, value=0.0, kind='config')
        beam_center_y_mm = Cpt(Signal, value=0.0, kind='config')
        beam_center_x_px = Cpt(Signal, value=0.0, kind='config')
        beam_center_y_px = Cpt(Signal, value=0.0, kind='config')
        motor = Cpt(Det3, kind='config')
        tiff = Cpt(Tiff, kind='config')

        # the real state machine of the detector, on fake motors
        insert_beamstop = SAXS_Detector.insert_beamstop
        remove_beamstop = SAXS_Detector.remove_beamstop
        remove_rod = SAXS_Detector.remove_rod
        remove_pin = SAXS_Detector.remove_pin
        restore_beamstop = SAXS_Detector.restore_beamstop
        restore_rod = SAXS_Detector.restore_rod
        restore_pin = SAXS_Detector.restore_pin
        save_beamstop = SAXS_Detector.save_beamstop
        save_rod_position = SAXS_Detector.save_rod_position
        save_pd_position = SAXS_Detector.save_pd_position
        update_beam_center = SAXS_Detector.update_beam_center
        calc_offsets = SAXS_Detector.calc_offsets
        _interpolate_offset = SAXS_Detector._interpolate_offset
        _distance_key = SAXS_Detector._distance_key
        add_calibration_point = SAXS_Detector.add_calibration_point
        get_current_offset_dict = SAXS_Detector.get_current_offset_dict

        def trigger(self):
            st = DeviceStatus(self)
            world.expose(self, st)
            return st

    det = FakeSAXS(name='pil2M')
    det.save_calls = []
    return det


class FakeAttenuation(Device):
    attenuation_factor = Cpt(Signal, value=1.0, kind='hinted')
    inserted = Cpt(Signal, value='', kind='normal')

    def __init__(self, *args, world, **kwargs):
        super().__init__(*args, **kwargs)
        self.world = world

    def read_state(self, *, strict=False):
        w = self.world
        if 'foils' in w.zero_reads:
            return dict(inserted=[], attenuation_factor=1.0, transmission=1.0, energy_eV=w.energy)
        labels = sorted_labels(w.foils)
        factor = ad.attenuation_factor(labels, w.energy) if labels else 1.0
        return dict(inserted=labels, attenuation_factor=factor, transmission=1 / factor, energy_eV=w.energy)

    def trigger(self):
        state = self.read_state()
        self.attenuation_factor.put(state['attenuation_factor'])
        self.inserted.put(','.join(state['inserted']))
        st = DeviceStatus(self)
        st.set_finished()
        return st

    def set(self, target):
        w = self.world
        w.log.append(('foils', float(target)))
        direction = 'in' if target > 1 else 'out'
        mode = w.foil_fail[direction]
        st = DeviceStatus(self)
        if mode == 'raise':
            st.set_exception(TimeoutError('att: attenuator did not reach Open'))
            return st
        new = set() if target <= 1 else set(ad.select_foils(float(target), w.energy, max_foils=4, mode='atleast')[0])
        if mode == 'silent':
            new = set(w.foils)
        elif mode == 'partial' and new:
            new = set(sorted_labels(new)[:-1])
        w.foils = new
        st.set_finished()
        return st


class FakeStage(Device):
    """The sample stage: 'in' and 'out' of the beam."""

    def __init__(self, *args, world, **kwargs):
        super().__init__(*args, **kwargs)
        self.world = world

    def set(self, where):
        w = self.world
        w.log.append(('sample', where))
        st = DeviceStatus(self)
        if w.sample_fail == where:
            st.set_exception(RuntimeError('sample stage fault'))
            return st
        w.sample_in = where == 'in'
        st.set_finished()
        return st


class FakeShutter:
    def __init__(self, world):
        self.world = world
        self.close_cpt = SimpleNamespace(put=self._close)
        self.open_cpt = SimpleNamespace(put=self._open)
        self.opened = []

    def _open(self, value):
        self.opened.append(value)
        raise AssertionError('a shutter was opened')

    def _close(self, value):
        if not self.world.shutter_stuck_open:
            self.world.shutter = 'NOT OPEN'

    def read_state(self):
        return self.world.shutter


class FakeDiode(Device):
    current2_mean_value = Cpt(Signal, value=0.0, kind='hinted')

    def __init__(self, *args, world, det, **kwargs):
        super().__init__(*args, **kwargs)
        self.world, self.det = world, det

    def trigger(self):
        w = self.world
        stop_pin = w.blocked_pass(float(self.det.beamstop.x_pin.position), w.pin_b)
        # the diode sits behind the pin: it reads what the pin does not hide, the rod not at all
        collected = 1e-6 * (1 - stop_pin) / (1 - w.leak) * (w.ring / 400) * (w.sample_T if w.sample_in else 1)
        self.current2_mean_value.put(collected + 2e-9)
        st = DeviceStatus(self)
        st.set_finished()
        return st


def fast_limits(**kw):
    return Limits(retry_wait_s=0.0, shutter_wait_s=0.2, **kw)


def build(limits=None, **world_kw):
    world = World(**world_kw)
    det = make_det(world)
    att = FakeAttenuation('', name='attenuation', world=world)
    stage = FakeStage('', name='sample_stage', world=world)
    store = Store()

    def reads(name, value):
        return (lambda: 0.0) if name in world.zero_reads else value

    rig = Rig(det=det, attenuation=att, shutter=FakeShutter(world),
              energy_eV=lambda: 0.0 if 'energy' in world.zero_reads else world.energy,
              waxs_arc=lambda: world.arc,
              ring_mA=lambda: 0.0 if 'ring' in world.zero_reads else world.ring,
              store=store, limits=limits or fast_limits(), by='test')

    def sample_out():
        from bluesky import plan_stubs as bps
        yield from bps.mv(stage, 'out')

    def sample_in():
        from bluesky import plan_stubs as bps
        yield from bps.mv(stage, 'in')

    return SimpleNamespace(world=world, det=det, att=att, stage=stage, store=store, rig=rig, out=sample_out,
                           into=sample_in)


def good_record(**kw):
    record = dict(version=1, kind='rod', saved_mm=6.8, energy_eV=16000.0, sdd_mm=5000.0, width_mm=4.0, sigma_mm=0.35,
                  clearance_mm=3.1, cover_margin_mm=0.4, leak_ratio=2e-6, leak_ok=True, unattenuated_peak_rate=5e9,
                  ring_mA=400.0, tolerance_mm=0.15)
    record.update(kw)
    return record


def excursion_doc(store):
    raw = store.get('swaxsstatus:direct_beam_shot')
    return json.loads(raw) if raw else None
