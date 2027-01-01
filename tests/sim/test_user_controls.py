"""The user controls through QueueServer discovery and permissions, on simulated signals."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from bluesky import RunEngine
from bluesky_queueserver.manager.profile_ops import (
    existing_plans_and_devices_from_nspace, load_allowed_plans_and_devices, load_user_group_permissions,
    check_if_function_allowed, prepare_plan,
)
from ophyd import Signal
from ophyd.sim import make_fake_device

from smi_beamline.devices.linkam import LinkamThermal
from smi_beamline.plans import user_controls
from smi_beamline.plans.workstation import workstation_surface

PERMISSIONS = str(Path(__file__).resolve().parents[2] / 'startup' / 'user_group_permissions.yaml')


class Shutter:
    """Closes or opens after a set number of presses; records what was written, in order."""

    open_val, close_val, cmd_actuate_val = 'Open', 'Not Open', 1

    def __init__(self, log, state='Open', presses=1):
        self.status = Signal(name='status', value=state)
        self.open_cmd, self.close_cmd = Signal(name='open', value=0), Signal(name='close', value=0)
        self.presses = presses
        for signal, word in ((self.open_cmd, 'Open'), (self.close_cmd, 'Not Open')):
            signal.put = lambda value, word=word: self.press(log, word)

    def press(self, log, word):
        log.append(word)
        if len([x for x in log if x == word]) >= self.presses:
            self.status.put(word)


def shutter_rig(monkeypatch, state='idle', **kw):
    log, now = [], [0.]
    monkeypatch.setattr(user_controls, 'time', SimpleNamespace(
        monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)))
    signal = lambda name: SimpleNamespace(put=lambda value: log.append((name, value)))
    energy = SimpleNamespace(pitch_feedback_disabled=signal('pitch'), roll_feedback_disabled=signal('roll'))
    shutter = Shutter(log, **kw)
    functions = user_controls.shutter_functions(dict(ph_shutter=shutter, energy=energy), SimpleNamespace(state=state))
    return functions, shutter, energy, log


@pytest.mark.parametrize('state', ['idle', 'running', 'paused'])
def test_close_works_in_any_state_with_feedback_off_first(monkeypatch, state):
    functions, _, _, log = shutter_rig(monkeypatch, state, presses=2)
    assert functions['shutter_close_now']() == 'closed'
    assert log == [('pitch', '1'), ('roll', '1'), 'Not Open', 'Not Open']


def test_close_happens_even_if_feedback_fails_and_reports_both(monkeypatch):
    functions, shutter, energy, _ = shutter_rig(monkeypatch)
    energy.pitch_feedback_disabled.put = lambda value: (_ for _ in ()).throw(TimeoutError('feedback'))
    with pytest.raises(TimeoutError):
        functions['shutter_close_now']()
    assert shutter.status.get() == 'Not Open'


def test_a_shutter_that_does_not_move_is_an_error(monkeypatch):
    functions, _, _, log = shutter_rig(monkeypatch, presses=99)
    with pytest.raises(RuntimeError, match='did not close'):
        functions['shutter_close_now']()
    assert log[-1] == 'Not Open'


def test_open_is_refused_during_a_scan_and_feedback_follows_opening(monkeypatch):
    functions, shutter, _, log = shutter_rig(monkeypatch, 'running')
    shutter.status.put('Not Open')
    with pytest.raises(RuntimeError, match='Pause'):
        functions['shutter_open_now']()
    assert not log
    functions, shutter, _, log = shutter_rig(monkeypatch, 'paused')
    shutter.status.put('Not Open')
    assert functions['shutter_open_now']() == 'open'
    assert log == ['Open', ('pitch', '0'), ('roll', '0')]


@pytest.fixture
def linkam():
    device = make_fake_device(LinkamThermal)('', name='LThermal')
    device.temperature_current.sim_put(25.)
    for signal in (device.cmd, device.temperature_setpoint, device.temperature_rate_setpoint):
        signal.sim_put(0)
    return device


def test_linkam(linkam):
    plans, engine = user_controls.linkam_plans({'LThermal': linkam}), RunEngine({})
    engine(plans['linkam_set'](80., 10.))
    assert (linkam.temperature_setpoint.get(), linkam.temperature_rate_setpoint.get(), linkam.cmd.get()) == (80, 10, 1)
    engine(plans['linkam_off']())
    assert linkam.cmd.get() == 0
    for temperature, rate in ((float('nan'), 10.), (80., 0.), (80., -1.)):
        with pytest.raises(ValueError):
            engine(plans['linkam_set'](temperature, rate))
    linkam.temperature_current.sim_put(float('nan'))
    with pytest.raises(ValueError, match='does not report'):
        engine(plans['linkam_set'](90., 10.))
    assert linkam.temperature_setpoint.get() == 80 and linkam.cmd.get() == 0


@pytest.fixture
def prepare(linkam):
    camera = lambda name: SimpleNamespace(cam=SimpleNamespace(acquire_time=Signal(name=name, value=1.)))
    axes = lambda *names: SimpleNamespace(**{n: Signal(name=n, value=0.) for n in names})
    devices = dict(OAV=camera('side'), OAV2=camera('top'), energy=Signal(name='energy', value=12000.),
                   piezo=axes('x', 'y', 'z', 'th', 'ch'), stage=axes('x', 'y', 'z', 'theta', 'chi', 'phi'))
    for stage in (devices['piezo'], devices['stage']):
        for motor in vars(stage).values():
            motor.check_value = lambda value: None
    ns = {**workstation_surface(devices), **user_controls.linkam_plans({'LThermal': linkam}),
          **user_controls.snapshot_plan({'OAV_writing': camera('w')})}
    plans, found, ps, ds = existing_plans_and_devices_from_nspace(nspace=ns, max_depth=1)
    ap, ad = load_allowed_plans_and_devices(existing_plans=plans, existing_devices=found,
                                            path_user_group_permissions=PERMISSIONS)

    def run(group, name, *args, **kwargs):
        item = prepare_plan(dict(item_type='plan', name=name, args=list(args), kwargs=kwargs, user_group=group),
                            plans_in_nspace=ps, devices_in_nspace=ds, allowed_plans=ap, allowed_devices=ad, nspace=ns)
        RunEngine({})(item['callable'](*item['args'], **item['kwargs']))
    run.devices, run.allowed = devices, ap
    return run


@pytest.mark.parametrize('group', ['primary', 'gui'])
def test_plans_through_the_queue(prepare, linkam, group):
    prepare(group, 'mv', 'oav2_acquire_time', .05)
    assert prepare.devices['OAV2'].cam.acquire_time.get() == .05
    with pytest.raises(ValueError):
        prepare(group, 'mv', 'oav2_acquire_time', 3.)
    prepare(group, 'move_piezo_xz', 0., 0., 5., -7.)
    assert [prepare.devices['piezo'].x.get(), prepare.devices['piezo'].y.get(), prepare.devices['piezo'].z.get()] == [5, 0, -7]
    with pytest.raises(ValueError, match='XZ move issued'):
        prepare(group, 'move_huber_xz', 1., 0., 1., 1.)
    prepare(group, 'linkam_set', 60., 5.)
    assert linkam.temperature_setpoint.get() == 60
    assert 'camera_snapshot' in prepare.allowed[group]


@pytest.mark.parametrize('group', ['primary', 'gui'])
@pytest.mark.parametrize('start, target, allowed', [
    (12000., 16000., True), (2500., 3900., True), (12000., 3000., False), (2500., 12000., False), (12000., 4000., False)])
def test_energy_stays_on_its_side(prepare, group, start, target, allowed):
    energy = prepare.devices['energy']
    energy.put(start)
    if allowed:
        prepare(group, 'mv', 'energy', target)
        assert energy.get() == target
    else:
        with pytest.raises(ValueError, match='4 keV'):
            prepare(group, 'mv', 'energy', target)
        assert energy.get() == start


def test_function_permissions():
    permissions = load_user_group_permissions(PERMISSIONS)

    def allowed(name, group):
        return check_if_function_allowed(name, group_name=group, user_group_permissions=permissions)
    for name in ('shutter_close_now', 'shutter_open_now', 'project_set'):
        assert allowed(name, 'gui') and allowed(name, 'primary')
    for name in ('proposal_swap', 'chamber_clear', 'chamber_set_latch', 'turn_off_suspenders'):
        assert not allowed(name, 'gui')


def test_waiting_for_go_can_end_by_itself():
    import time
    t, engine = user_controls.go_signal(), RunEngine({}, context_managers=[])
    began = time.monotonic()
    engine(t['wait_for_go']('Look at the first film', timeout_s=.3))
    assert .2 < time.monotonic() - began < 3
    with pytest.raises(RuntimeError, match='Nothing is waiting'):
        t['go_now']()
    for wrong in (-1, float('nan')):
        with pytest.raises(ValueError, match='time limit'):
            engine(t['wait_for_go'](timeout_s=wrong))


def test_a_plan_waits_until_somebody_presses_go():
    import threading
    import time
    from bluesky import RunEngine
    from bluesky.utils import RunEngineInterrupted
    from smi_beamline.plans.user_controls import go_signal
    t, engine = go_signal(), RunEngine({}, context_managers=[])
    with pytest.raises(RuntimeError, match='Nothing is waiting'):
        t['go_now']()
    begun = time.monotonic()
    threading.Timer(.4, t['go_now']).start()
    engine(t['wait_for_go']('Start the pump'))
    assert .3 < time.monotonic() - begun < 3
    threading.Timer(.3, engine.request_pause).start()
    with pytest.raises(RunEngineInterrupted):
        engine(t['wait_for_go']())
    with pytest.raises(RuntimeError, match='waits again'):
        engine.stop()
    with pytest.raises(RuntimeError, match='Nothing is waiting'):
        t['go_now']()


def test_the_lakeshore_is_set_in_kelvin_and_refused_without_a_sensor():
    from bluesky import RunEngine
    from ophyd.sim import make_fake_device
    from smi_beamline.devices.electrometers import new_LakeShore
    from smi_beamline.plans.user_controls import lakeshore_plans
    ls = make_fake_device(new_LakeShore)('ls', name='ls')
    plans, engine = lakeshore_plans(dict(ls=ls)), RunEngine({})
    ls.input_A_celsius.sim_put(-273.15)
    with pytest.raises(ValueError, match='sensor'):
        engine(plans['lakeshore_set'](60.))
    ls.input_A_celsius.sim_put(25.)
    engine(plans['lakeshore_set'](60.))
    assert ls.output1.temp_set_point.get() == pytest.approx(333.15) and ls.output1.status.get() == 3
    engine(plans['lakeshore_off']())
    assert ls.output1.status.get() == 0 and lakeshore_plans({}) == {}
