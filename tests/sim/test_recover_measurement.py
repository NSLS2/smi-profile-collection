"""Beamstop in before attenuators out. beam.py connects to the beamline when imported, so its two methods run here on their own."""
import ast
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from bluesky import RunEngine, plan_stubs as bps
from ophyd import Signal

SOURCE = Path(__file__).resolve().parents[2] / 'src/smi_beamline/instances/beam.py'


class Axis(Signal):
    @property
    def position(self):
        return self.get()


@pytest.fixture
def beamline():
    """recover(state, ...) from a beamstop in that state, and the order of what moved."""
    log = []
    active, rod, offset, bs_y = Signal(name='active', value='rod'), Axis(name='rod', value=5.), Signal(name='offset', value=0.), Signal(name='bs_y', value=0.)

    def restore():
        log.append('stop in')
        yield from bps.mv(rod, 0. if not stuck else 5.)
        yield from bps.mv(active, 'rod')
    stuck, factor = [], [1e6]

    class SMIBeam:
        waxs_bs_y_target = staticmethod(lambda method: 1.)

        def insertFoils(self, which):
            log.append('light')
            yield from bps.null()
    names = dict(bps=bps, SMIBeam=SMIBeam, waxs=NS(bs_y=bs_y), attenuation=NS(read_state=lambda: dict(attenuation_factor=factor[0])),
                 pil2M=NS(active_beamstop=active, beamstop=NS(x_rod=rod, x_pin=rod), rod_offset_x_mm=offset, pd_offset_x_mm=offset, restore_beamstop=restore))
    cls = next(n for n in ast.parse(SOURCE.read_text()).body if isinstance(n, ast.ClassDef) and n.name == 'SMI_Beamline')
    cls.bases, cls.body = [], [n for n in cls.body if getattr(n, 'name', '') in ('beamstopState', 'recoverMeasurement')]
    assert len(cls.body) == 2
    exec(compile(ast.Module([cls], []), str(SOURCE), 'exec'), names)

    def recover(state, x, **more):
        log.clear()
        active.put(state)
        rod.put(x)
        RunEngine({})(names['SMI_Beamline']().recoverMeasurement(**more))
        return list(log)
    return NS(recover=recover, stuck=stuck, factor=factor, log=log)


def test_the_stop_goes_in_before_the_light(beamline):
    def arm():
        beamline.log.append('arm')
        yield from bps.null()
    assert beamline.recover('rod_removed', 5., always=True, first=arm) == ['stop in', 'arm', 'light']
    assert beamline.recover('rod_removed', 5.) == ['stop in', 'light']  # the worker died in an alignment
    assert beamline.recover('rod', 0.) == [] and beamline.recover('rod', 0., required=True) == []
    beamline.factor[0] = 100.  # attenuated by staff, who also took the stop out
    assert beamline.recover('rod_removed', 5.) == ['stop in']


@pytest.mark.parametrize('state, x', [('none', 0.), ('rod', 5.)])
def test_an_unknown_or_misplaced_stop_never_gets_light(beamline, state, x):
    for more in (dict(always=True), dict(required=True)):
        with pytest.raises(RuntimeError, match='not in place'):
            beamline.recover(state, x, **more)
        assert 'light' not in beamline.log


def test_a_stop_that_did_not_arrive_never_gets_light(beamline):
    beamline.stuck.append(1)
    with pytest.raises(RuntimeError, match='5.00 mm instead of 0.00 mm'):
        beamline.recover('rod_removed', 5.)
    assert beamline.log == ['stop in']
