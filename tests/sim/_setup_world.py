"""The beam setup worker against a simulated beamline: the SAXS and WAXS detectors, the WAXS arc and beamstop on their formula,
the energy and its feedback, all in one ``World``. Built on ``_beam_world``."""
import math
from types import SimpleNamespace

import numpy as np
from bluesky import RunEngine
from ophyd import Component as Cpt, Device, Signal
from ophyd.status import DeviceStatus, Status
from ophyd.utils import LimitError

from _beam_world import FakeAttenuation, FakeMotor, FakeShutter, Store, World, fast_limits, make_det
from smi_beamline.devices.pilatus import WAXS_Motors
from smi_beamline.plans.beam_setup import BeamSetup, beam_setup_surface


class OffsetMotor(FakeMotor):
    """Readback = dial + offset (the OFF field of a motor record); writing the offset moves nothing."""

    def __init__(self, *, world, tag, value=0.0, dial_limits=(-1000.0, 1000.0), **kwargs):
        super().__init__(world=world, tag=tag, value=value, **kwargs)
        self.user_offset = Signal(name=tag + '_offset', value=0.0)
        self._dial, self.dial_limits, self.moving = float(value), dial_limits, False

    @property
    def position(self):
        return 0.0 if 'position' in self.world.zero_reads else self._dial + float(self.user_offset.get())

    @property
    def limits(self):
        off = float(self.user_offset.get())
        return (self.dial_limits[0] + off, self.dial_limits[1] + off)

    def check_value(self, value):
        low, high = self.limits
        if not low <= value <= high:
            raise LimitError(f'{self.tag}: {value} outside {low} to {high}')

    def set(self, value):
        self.world.log.append((self.tag, float(value)))
        st = Status()
        if self.stuck:
            st.set_finished()
            return st
        if self.fail:
            bad = DeviceStatus(self)
            bad.set_exception(RuntimeError(f'{self.tag}: motor fault'))
            return bad
        self.check_value(float(value))
        self._dial = float(value) - float(self.user_offset.get())
        st.set_finished()
        return st


def make_waxs(world):
    class WaxsMotors(Device):
        arc = Cpt(OffsetMotor, world=world, tag='arc', value=0.0, dial_limits=(-5.0, 40.0), kind='config')
        bs_x = Cpt(OffsetMotor, world=world, tag='waxs_bs_x', value=-58.0, kind='config')
        bs_y = Cpt(OffsetMotor, world=world, tag='waxs_bs_y', value=0.0, kind='config')
        bsx_offset = WAXS_Motors.bsx_offset
        bsz_offset = WAXS_Motors.bsz_offset
        bsx_safe_pos = WAXS_Motors.bsx_safe_pos
        calc_waxs_bsx = WAXS_Motors.calc_waxs_bsx
        set = WAXS_Motors.set
        stop = WAXS_Motors.stop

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

    class Tiff(Device):
        full_file_name = Cpt(Signal, value='', kind='config')

    class FakeWAXS(Device):
        cam = Cpt(Cam, kind='config')
        stats1 = Cpt(Stats, kind='normal')
        stats5 = Cpt(Stats, kind='normal')
        motors = Cpt(WaxsMotors, kind='config')
        tiff = Cpt(Tiff, kind='config')
        sdd_mm = Cpt(Signal, value=280.0, kind='config')
        pixel_size_mm = Cpt(Signal, value=0.172, kind='config')

        def trigger(self):
            st = DeviceStatus(self)
            world.expose_waxs(self, st)
            return st

    return FakeWAXS(name='pil900KW')


def waxs_expose(world):
    """The 900KW sees the direct beam only at arcs up to 10 degrees, where the formula puts the stop in it."""
    def expose(det, status):
        world.shot_no += 1
        if world.shot_no in world.hooks:
            world.hooks[world.shot_no](world)
        t = float(det.cam.acquire_time.get())
        world.shutter = 'OPEN'
        arc = float(det.motors.arc.position)
        beam = world.peak_unatt_waxs * world.ring / 400.0 / world.factor_true() if arc <= 10.1 else 0.0
        b_dial = float(det.motors.calc_waxs_bsx(arc)) + world.waxs_shift
        stop = world.blocked_pass(det.motors.bs_x._dial, b_dial)
        peak = beam * stop
        roi = peak * t * world.area_px
        det.stats1.total.put(float(roi))
        det.stats5.total.put(float(roi * 1.02))
        det.stats5.max_value.put(float(peak * t))
        det.cam.array_counter.put(det.cam.array_counter.get() + 1)
        world.exposures.append(dict(shot=world.shot_no, det='waxs', t=t, peak_rate=peak, labels=sorted(world.foils), arc=arc,
                                    bs_x=float(det.motors.bs_x.position), total=roi * 1.02))
        world.log.append(('shot', world.shot_no, round(float(peak), 3)))
        if not world.shutter_stuck_open:
            world.shutter = 'NOT OPEN'
        status.set_finished()
    return expose


class FakeEnergy(Device):
    """The pseudo-positioner as far as the setup plan uses it: real axes, harmonic, feedback switches."""
    ANG = 12398.42
    D = 3.1293

    def __init__(self, *args, world, **kwargs):
        super().__init__(*args, **kwargs)
        self.world = world
        self.bragg = OffsetMotor(world=world, tag='bragg', value=self._bragg(world.energy), dial_limits=(3.0, 40.0), name='bragg')
        self.dcmgap = OffsetMotor(world=world, tag='dcmgap', value=10.0, dial_limits=(0.0, 30.0), name='dcmgap')
        self.ivugap = OffsetMotor(world=world, tag='ivugap', value=6000.0, dial_limits=(5000.0, 40000.0), name='ivugap')
        self.enabledcmgap, self.enableivu = Signal(name='edcm', value=1), Signal(name='eivu', value=1)
        self.harmonic = Signal(name='harmonic', value=1)
        self.pitch_feedback_disabled = Signal(name='pitch_fb', value='0')
        self.roll_feedback_disabled = Signal(name='roll_fb', value='0')
        self.energy = SimpleNamespace(readback=SimpleNamespace(get=lambda: self.world.energy))
        self.PseudoPosition = lambda energy: SimpleNamespace(energy=energy)
        self.walked = []
        original = self.bragg.set

        def set_and_sync(value):
            st = original(value)
            self.sync()
            return st

        self.bragg.set = set_and_sync

    def _bragg(self, e):
        return math.degrees(math.asin(self.ANG / (2 * self.D * e)))

    def forward(self, p):
        e = p.energy
        return SimpleNamespace(bragg=self._bragg(e), dcmgap=12.5 / math.cos(math.radians(self._bragg(e))),
                               ivugap=5000.0 + e / 4)

    def _harmonic_and_gap(self, e):
        return (1 if e < 14000 else 3), 5000.0 + e / 4

    @staticmethod
    def _validate_energy(v):
        if not 2000 <= v <= 25000:
            raise ValueError('energy out of range')

    @property
    def position(self):
        return float(self.world.energy)

    def set(self, e):            # what the managed preprocessor would intercept
        self.world.log.append(('energy_set', e))
        st = Status()
        st.set_finished()
        return st

    def sync(self):
        self.world.energy = self.ANG / (2 * self.D * math.sin(math.radians(self.bragg.position)))


def build_setup(*, arc=0.0, energy=16150.0, waxs_shift=0.0):
    from _beam_world import build
    b = build(energy=energy)
    world, det = b.world, b.det
    world.peak_unatt_waxs, world.waxs_shift = 5e9, waxs_shift
    waxs_det = make_waxs(world)
    world.expose_waxs = waxs_expose(world)
    waxs_det.motors.arc._dial = arc
    waxs_det.motors.bs_x._dial = float(waxs_det.motors.calc_waxs_bsx(arc)) if arc <= 10.1 else 15.0
    det.cam.cam_energy.put(energy / 1000)
    waxs_det.cam.cam_energy.put(energy / 1000)
    world.energy, world.photon = energy, 'OPEN'
    energy_dev = FakeEnergy('', name='energy', world=world)
    energy_dev.sync()
    b.rig.waxs_arc = lambda: float(waxs_det.motors.arc.position)
    ns = dict(pil2M=det, pil900KW=waxs_det, waxs=waxs_det.motors, attenuation=b.att, energy=energy_dev, fs=b.rig.shutter,
              ring=SimpleNamespace(current=world.ring_sig),
              ph_shutter=SimpleNamespace(read_state=lambda: world.photon, set=lambda v: (_ for _ in ()).throw(AssertionError('the photon shutter was used'))))
    b.world.arc_motor = waxs_det.motors.arc
    return SimpleNamespace(b=b, world=world, det=det, waxs_det=waxs_det, waxs=waxs_det.motors, energy=energy_dev, ns=ns,
                           store=b.store)


def worker(t, *, mdsave=None, recover=None, image=None, **kw):
    """The surface of the contract on a simulated beamline, run by a real RunEngine."""
    RE = RunEngine({})
    mdsave = {} if mdsave is None else mdsave
    surface = beam_setup_surface(t.ns, RE, t.store, mdsave, recover=recover, image=image or (lambda det: None),
                                 limits=fast_limits())
    setup = BeamSetup(t.ns, RE, t.store, mdsave, recover=recover, image=image or (lambda det: None))
    setup.limits = fast_limits()
    return SimpleNamespace(RE=RE, surface=surface, setup=setup, mdsave=mdsave)
