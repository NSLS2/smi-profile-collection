"""The published peak analysis and the slit move of the Alignment page."""
import json
from pathlib import Path

import pytest

pytest.importorskip('bluesky')
from bluesky import RunEngine  # noqa: E402
import bluesky.plans as bp  # noqa: E402
from ophyd import Component, Device, Signal  # noqa: E402
from ophyd.sim import SynAxis, SynGauss, SynSignal  # noqa: E402

from smi_beamline.plans.live_peak import PeakPublisher  # noqa: E402
from smi_beamline.plans.workstation import slit_surface  # noqa: E402


def run(plan, publisher):
    engine = RunEngine({})
    engine.subscribe(publisher)
    engine(plan)
    if publisher.thread:
        publisher.thread.join(10)


def test_a_finished_scan_is_analysed_and_published():
    pytest.importorskip('smi_plans.analysis')
    sent, motor = {}, SynAxis(name='piezo_y')
    diode = SynGauss('pil2M_stats1_total', motor, 'piezo_y', center=2, Imax=1000, sigma=3)
    diode.name = 'pil2M'
    publisher = PeakPublisher(type('Redis', (), {'set': staticmethod(sent.__setitem__)}))
    run(bp.rel_scan([diode], motor, -10, 10, 21), publisher)
    result = json.loads(sent['swaxsconfig:alignment.pf.live'])
    assert result['final'] and result['num_points'] == 21 and result['result']['motor'] == 'piezo_y'
    assert result['result']['cen'] == pytest.approx(2, abs=.2)


def test_other_plans_are_left_alone_and_errors_do_not_reach_the_scan(capsys):
    made = []

    def broken(**options):
        made.append(options)
        raise RuntimeError('no')
    x, y = SynAxis(name='x'), SynAxis(name='y')
    d = SynSignal(name='xbpm3', func=lambda: 1.)
    publisher = PeakPublisher(None, make=broken)
    run(bp.count([d], 5), publisher)
    run(bp.grid_scan([d], x, 0, 1, 3, y, 0, 1, 3), publisher)
    run(bp.scan([d], x, 0, 1, 3), publisher)
    run(bp.scan([d], SynAxis(name='energy'), 0, 1, 9), publisher)
    assert made == []
    run(bp.scan([d], x, 0, 1, 5), publisher)
    assert made[0]['suffix'] == '_sumX' and 'no peak analysis' in capsys.readouterr().out


class Slit(Device):
    h = Component(Signal, value=0.)
    hg = Component(Signal, value=0.)


def test_staff_move_a_slit_through_the_queue():
    from bluesky_queueserver.manager.profile_ops import (
        existing_plans_and_devices_from_nspace, load_allowed_plans_and_devices, prepare_plan)

    slit = Slit(name='wbs')
    ns = dict(wbs=slit, other=Signal(name='other', value=0.), **slit_surface(dict(wbs=slit)))
    plans, found, ps, ds = existing_plans_and_devices_from_nspace(nspace=ns, max_depth=5)
    ap, ad = load_allowed_plans_and_devices(existing_plans=plans, existing_devices=found, path_user_group_permissions=str(
        Path(__file__).resolve().parents[2] / 'startup' / 'user_group_permissions.yaml'))

    def move(device, value, group='primary'):
        item = prepare_plan(dict(item_type='plan', name='move_slit', args=[device, value], user_group=group),
                            plans_in_nspace=ps, devices_in_nspace=ds, allowed_plans=ap, allowed_devices=ad, nspace=ns)
        RunEngine({})(item['callable'](*item['args'], **item['kwargs']))
    move('wbs.hg', .25)
    assert slit.hg.get() == .25 and slit.h.get() == 0
    for bad in ('other', 'wbs'):
        with pytest.raises(Exception):
            move(bad, 1.)
    assert 'move_slit' not in ap['gui'] and slit_surface({}) == {}
