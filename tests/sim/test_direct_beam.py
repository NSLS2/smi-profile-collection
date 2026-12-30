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
    control = db.DirectBeam(store, shutter, engine, clock=lambda: now.t, wait=.05)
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
    rig.store.set(db.KEY, json.dumps(dict(active=True, since=1000, until=2800, by='phoebus', problem='')))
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
