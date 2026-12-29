"""Reviewed camera moves on the real Huber transform, with simulated motors."""

import pytest
from bluesky import RunEngine
from ophyd.sim import make_fake_device

from smi_beamline.devices.manipulators import STG_pseudo
from smi_beamline.plans.workstation import workstation_surface


@pytest.fixture
def huber():
    stage = make_fake_device(STG_pseudo)('FAKE:', name='stage')
    for motor in stage.real_positioners:
        motor.user_setpoint.sim_set_limits((-60, 60))

    def place(**positions):
        for axis, value in positions.items():
            motor = getattr(stage, axis + '_real')
            motor.user_readback.sim_put(value)
            motor.readback.sim_put(value)
    place(x=2.86125, y=1.89645, z=2., theta=3.96e-5, chi=3.06e-5, phi=-7.5e-4)
    return stage, place


def requested(stage, plan):
    """Collect what the plan would set, without moving the fake motors."""
    asked = {}
    engine = RunEngine({})

    async def record(msg):
        asked.update(msg.args[0])  # both axes go to the stage in one request
    engine.register_command('set', record)

    async def done(msg):
        return None
    engine.register_command('wait', done)
    engine(plan)
    return asked


@pytest.mark.parametrize('theta', [3.96e-5, .2, 1.])
@pytest.mark.parametrize('name, second', [('move_huber_xy', 'y'), ('move_huber_xz', 'z')])
def test_raw_origin_is_accepted_on_a_tilted_stage(huber, theta, name, second):
    stage, place = huber
    place(theta=theta)
    raw = [2.86125, dict(y=1.89645, z=2.)[second]]
    lab = {axis: getattr(stage, axis).position for axis in ('x', second)}
    jitter = 5e-5
    asked = requested(stage, workstation_surface({'stage': stage})[name](raw[0] + jitter, raw[1] - jitter, .5, -.25))
    assert asked == pytest.approx({'x': lab['x'] + .5, second: lab[second] - .25}, abs=1e-9)


def test_a_real_move_since_the_preview_is_still_refused(huber):
    stage, _ = huber
    with pytest.raises(ValueError, match='moved since preview'):
        requested(stage, workstation_surface({'stage': stage})['move_huber_xz'](2.86125, 2.005, .5, 0.))
