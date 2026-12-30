"""Direct beam mode against a simulated shutter and Redis."""
import json
from types import SimpleNamespace

import pytest

pytest.importorskip('bluesky')
from bluesky import RunEngine  # noqa: E402
import bluesky.plans as bp  # noqa: E402
from ophyd.sim import SynGauss, motor  # noqa: E402

from smi_beamline.plans import direct_beam as db  # noqa: E402


class Redis:
    def __init__(self):
        self.data, self.down = {}, False

    def get(self, key):
        if self.down:
            raise ConnectionError
        return self.data.get(key)

    def set(self, key, value):
        if self.down:
            raise ConnectionError
        self.data[key] = value


class Shutter:
    """``stuck`` holds the commands that do nothing."""

    def __init__(self, log):
        self.state, self.stuck, self.log = 'NOT OPEN', set(), log
        self.open_cpt = SimpleNamespace(put=lambda v: self.go('OPEN'))
        self.close_cpt = SimpleNamespace(put=lambda v: self.go('NOT OPEN'))

    def go(self, state):
        self.log.append(state)
        if state not in self.stuck:
            self.state = state

    def read_state(self):
        return self.state


@pytest.fixture
def rig():
    log = []
    now = SimpleNamespace(t=1000.0)
    store, shutter, engine = Redis(), Shutter(log), SimpleNamespace(state='idle')
    control = db.DirectBeam(store, shutter, engine, clock=lambda: now.t, ticks=lambda: now.t, wait=.05)
    return SimpleNamespace(control=control, store=store, shutter=shutter, engine=engine, now=now, log=log)


def mode(rig):
    return json.loads(rig.store.data[db.KEY])


def test_opens_only_when_confirmed_and_idle(rig):
    with pytest.raises(RuntimeError, match='YAG'):
        rig.control.open()
    for state in ('running', 'paused'):
        rig.engine.state = state
        with pytest.raises(RuntimeError, match='Stop the scan'):
            rig.control.open(True)
    rig.engine.state = 'idle'
    rig.store.down = True
    with pytest.raises(ConnectionError):  # not recorded, so not opened
        rig.control.open(True)
    assert rig.log == []
    rig.store.down = False
    rig.control.open(True, 'finch')
    assert mode(rig) == dict(active=True, since=1000, until=2800, by='finch', problem='') and rig.shutter.state == 'OPEN'


def test_closes_when_the_time_is_up_unless_renewed(rig):
    rig.control.open(True)
    rig.now.t += 1700
    rig.control.check()
    rig.control.renew()
    rig.now.t += 1799
    rig.control.check()
    assert rig.shutter.state == 'OPEN'
    rig.now.t += 1
    rig.store.down = True  # still known from before
    with pytest.raises(ConnectionError):
        rig.control.check()
    assert rig.shutter.state == 'NOT OPEN'
    rig.store.down = False
    rig.control.check()  # the old record is still there; the closed shutter ends it
    rig.now.t += 11
    rig.control.check()
    assert mode(rig)['active'] is False
    with pytest.raises(RuntimeError):
        rig.control.renew()


def test_a_shutter_that_does_not_close_stays_recorded(rig):
    rig.control.open(True)
    rig.shutter.stuck.add('NOT OPEN')
    with pytest.raises(RuntimeError, match='reads OPEN'):
        rig.control.close()
    assert mode(rig)['active'] and 'did not close' in mode(rig)['problem']
    rig.shutter.stuck.clear()
    rig.control.close()
    assert mode(rig)['active'] is False


def test_a_shutter_that_does_not_open_ends_the_mode(rig):
    rig.shutter.stuck.add('OPEN')
    with pytest.raises(RuntimeError, match='not OPEN'):
        rig.control.open(True)
    assert mode(rig)['active'] is False and rig.log[-1] == 'NOT OPEN'


def test_closing_elsewhere_ends_the_mode_and_phoebus_is_honoured(rig):
    rig.control.check()
    # Phoebus on a computer whose clock is an hour behind.
    rig.store.set(db.KEY, json.dumps(dict(active=True, since=-2600, until=-800, by='phoebus', problem='')))
    rig.control.check()
    rig.now.t += 5
    rig.control.check()  # Phoebus records first and opens then
    assert rig.control.active
    rig.now.t += 6
    rig.control.check()
    assert not rig.control.active
    rig.store.set(db.KEY, json.dumps(dict(active=True, since=0)))  # no end: closed at once
    rig.shutter.state = 'OPEN'
    rig.control.check()
    assert rig.shutter.state == 'NOT OPEN'


def test_the_gate_stops_detectors_but_not_diodes_or_motors(rig):
    saxs, diode = (SynGauss(n, motor, 'motor', center=0, Imax=1, sigma=1) for n in ('saxs', 'diode'))
    RE = RunEngine({})
    db.install_gate(RE, rig.control, [saxs])
    db.install_gate(RE, rig.control, [saxs])
    assert len(RE.preprocessors) == 1
    RE(bp.count([saxs]))
    rig.control.open(True)
    RE(bp.scan([diode], motor, -1, 1, 3))
    with pytest.raises(RuntimeError, match='held open by hand'):
        RE(bp.count([saxs, diode]))
    rig.control.close()
    RE(bp.count([saxs]))


def test_load_sample_is_refused_and_the_functions_are_exposed(rig, monkeypatch):
    monkeypatch.setattr(db, 'current', None)
    RE = RunEngine({})
    assert db.direct_beam_surface({}, RE, rig.store, []) == {}
    RE(db.refuse_sample_move())
    functions = db.direct_beam_surface({'fs': rig.shutter}, RE, rig.store, [])
    try:
        functions['direct_beam_open'](confirmed=True, by='finch')
        with pytest.raises(RuntimeError, match='held open'):
            RE(db.refuse_sample_move())
        assert functions['direct_beam_close']() == 'closed'
        RE(db.refuse_sample_move())
    finally:
        db.current.stop.set()


def test_a_lost_or_hanging_redis_does_not_keep_the_shutter_open(rig):
    rig.control.open(True)
    del rig.store.data[db.KEY]
    assert rig.control.active
    rig.control.check()
    assert mode(rig)['active']  # written back
    rig.store.down = True
    rig.now.t += 1801
    with pytest.raises(ConnectionError):
        rig.control.check()
    assert rig.shutter.state == 'NOT OPEN'


def test_another_clock_gives_no_longer_and_a_restart_no_new_time(rig):
    rig.control.check()
    rig.shutter.state = 'OPEN'
    rig.store.set(db.KEY, json.dumps(dict(active=True, since=9000, until=99000, by='phoebus', problem='')))
    rig.control.check()
    rig.now.t += 1799
    rig.control.check()
    assert rig.shutter.state == 'OPEN'
    rig.now.t += 1
    rig.control.check()
    assert rig.shutter.state == 'NOT OPEN'
    rig.shutter.state = 'OPEN'
    rig.store.set(db.KEY, json.dumps(dict(active=True, since=0, until=rig.now.t + 60, by='finch', problem='')))
    after = db.DirectBeam(rig.store, rig.shutter, rig.engine, clock=lambda: rig.now.t, ticks=lambda: rig.now.t, wait=.05)
    after.check()
    rig.now.t += 60
    after.check()
    assert rig.shutter.state == 'NOT OPEN'


def test_a_dead_readback_can_be_cleared_by_someone_who_looked(rig):
    rig.control.open(True)
    rig.shutter.go = lambda state: rig.log.append(state)
    rig.shutter.state = 'UNKNOWN(3.0)'
    with pytest.raises(RuntimeError):
        rig.control.close()
    with pytest.raises(RuntimeError, match='Look'):
        rig.control.clear()
    rig.control.clear(True)
    assert mode(rig)['active'] is False
    rig.shutter.state = 'OPEN'
    with pytest.raises(RuntimeError, match='reads open'):
        rig.control.clear(True)


@pytest.mark.parametrize('volts, state', [(0, 'OPEN'), (.02, 'OPEN'), (7.002, 'NOT OPEN'), (6.95, 'NOT OPEN'), (3., 'UNKNOWN(3.0)')])
def test_the_readback_is_analogue(volts, state):
    from smi_beamline.devices.shutter import SMIFastShutter

    fake = SimpleNamespace(status_pv=None, status_values=SMIFastShutter.status_values)
    assert SMIFastShutter.read_state(fake, read_signal=lambda _: volts) == state


def test_the_gate_sees_a_camera_started_without_a_trigger(rig):
    from bluesky import plan_stubs as bps
    from ophyd import Component, Device, Signal

    class Camera(Device):
        acquire = Component(Signal, value=0)
        gain = Component(Signal, value=0)
    saxs, RE = Camera(name='pil2M'), RunEngine({})
    db.install_gate(RE, rig.control, [saxs])
    rig.control.open(True)
    RE(bps.mv(saxs.gain, 2))
    with pytest.raises(RuntimeError, match='held open'):
        RE(bps.mv(saxs.acquire, 1))
    assert saxs.acquire.get() == 0
