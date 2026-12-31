"""Run the Finch wire payload through real QS discovery, permissions and preparation."""

from pathlib import Path
from types import SimpleNamespace

from bluesky import RunEngine
from bluesky_queueserver.manager.profile_ops import (
    existing_plans_and_devices_from_nspace, load_allowed_plans_and_devices, prepare_plan,
)
from ophyd import Component, Signal
import time

import pytest

from smi_beamline.plans.workstation import sample_loading_surface, workstation_surface
from smi_beamline.devices.pilatus import WAXS_Motors


class SimWaxs(WAXS_Motors):
    arc = Component(Signal, value=0.)
    bs_x = Component(Signal, value=0.)
    bs_y = Component(Signal, value=0.)


@pytest.fixture
def worker():
    exposure = Signal(name='OAV_cam_acquire_time', value=1.)
    x = Signal(name='piezo_x', value=3.)
    ns = workstation_surface({'OAV': SimpleNamespace(cam=SimpleNamespace(acquire_time=exposure)),
                              'waxs': SimWaxs(name='pil900KW_motors'),
                              'energy': Signal(name='energy', value=10000.),
                              'attenuation': Signal(name='attenuation', value=1.),
                              'stage': SimpleNamespace(**{a: Signal(name=a, value=0.)
                                  for a in ('x', 'y', 'z', 'theta', 'chi', 'phi')}),
                              'piezo': SimpleNamespace(x=x, y=Signal(name='y', value=2.),
                                  **{k: Signal(name=k, value=0.) for k in ('z','th','ch')})})
    plans, devices, ps, ds = existing_plans_and_devices_from_nspace(nspace=ns, max_depth=1)
    ap, ad = load_allowed_plans_and_devices(existing_plans=plans, existing_devices=devices,
        path_user_group_permissions=str(Path(__file__).resolve().parents[2] / 'startup' /
                                        'user_group_permissions.yaml'))

    def prepare(group, name, *args):
        item = dict(item_type='plan', name=name, args=list(args), user_group=group,
                    meta={'smi_acquire_command': 'trial'})
        return prepare_plan(item, plans_in_nspace=ps, devices_in_nspace=ds, allowed_plans=ap,
                            allowed_devices=ad, nspace=ns)
    return exposure, x, ad, prepare


@pytest.mark.parametrize('group', ['primary', 'gui'])
def test_workstation_items(worker, group):
    exposure, x, devices, prepare = worker
    re = RunEngine({})
    for name, alias, value, target, expected in [
        ('mv', 'oav_acquire_time', .2, exposure, .2), ('mv', 'oav_acquire_time', 1., exposure, 1.),
        ('mvr', 'sample_piezo_x', -.1, x, 2.9),
    ]:
        assert devices[group][alias]['is_movable']
        p = prepare(group, name, alias, value)
        assert p['args'][0] is target
        re(p['callable'](*p['args'], **p['kwargs']))
        assert target.get() == pytest.approx(expected)
    with pytest.raises(RuntimeError):
        prepare(group, 'mvr', 'energy', .2)
    y = prepare(group, 'mvr', 'sample_piezo_y', .05)
    re(y['callable'](*y['args'], **y['kwargs']))
    assert y['args'][0].get() == pytest.approx(2.05)
    assert x.get() == pytest.approx(2.9)
    for alias, attr in [('z','z'), ('th','th'), ('chi','ch')]:
        p = prepare(group, 'mvr', 'sample_piezo_' + alias, -.025)
        motor = p['args'][0]
        assert motor.name == attr
        re(p['callable'](*p['args'], **p['kwargs']))
        assert motor.get() == pytest.approx(-.025)
        assert x.get() == pytest.approx(2.9)


@pytest.mark.parametrize('group', ['primary', 'gui'])
def test_absolute_and_relative_targets(worker, group):
    exposure, _, _, prepare = worker
    engine = RunEngine({})

    def run(plan, alias, value):
        item = prepare(group, plan, alias, value)
        engine(item['callable'](*item['args'], **item['kwargs']))
        return item['args'][0].get()

    for axis in ('x', 'y', 'z', 'theta', 'chi', 'phi'):
        assert run('mv', 'stage_' + axis, 3.) == 3.
        assert run('mvr', 'stage_' + axis, -1.) == 2.
    for axis in ('x', 'y', 'z', 'th', 'chi'):
        assert run('mv', 'sample_piezo_' + axis, 3.) == 3.
    assert run('mv', 'waxs_arc', 7.) == 7.
    assert run('mv', 'energy', 11000.) == 11000.
    assert run('mv', 'attenuation', 100.) == 100.
    with pytest.raises(ValueError, match='attenuation factor'):
        run('mv', 'attenuation', .5)
    assert prepare(group, 'mv', 'attenuation', 1.)['args'][0].get() == 100.
    with pytest.raises(RuntimeError):
        prepare(group, 'mvr', 'attenuation', 2.)
    with pytest.raises(RuntimeError):
        prepare(group, 'mvr', 'waxs_arc', 1.)
    with pytest.raises(ValueError):
        run('mv', 'oav_acquire_time', 3.)
    assert exposure.get() == 1.


@pytest.mark.parametrize('group', ['primary', 'gui'])
def test_coordinated_waxs_target(worker, group):
    _, _, _, prepare = worker
    engine = RunEngine({})
    item = prepare(group, 'mv', 'waxs', 7.)
    waxs = item['args'][0]
    engine(item['callable'](*item['args']))
    assert waxs.arc.get() == 7.
    assert waxs.bs_x.get() == pytest.approx(waxs.calc_waxs_bsx(7.))
    rejected = prepare(group, 'mv', 'waxs', 12.)
    with pytest.raises(ValueError, match='beamstop'):
        engine(rejected['callable'](*rejected['args']))
    assert waxs.arc.get() == 7.
    assert waxs.bs_x.get() == pytest.approx(waxs.calc_waxs_bsx(7.))
    with pytest.raises(RuntimeError):
        prepare(group, 'mvr', 'waxs', 1.)


def test_missing_targets_not_advertised():
    assert not workstation_surface({})
    assert set(workstation_surface({'piezo': SimpleNamespace(x=Signal(name='x'))})) == {
        'sample_piezo_x', 'mv', 'mvr'}


@pytest.mark.parametrize('group', ['primary','gui'])
def test_reviewed_pair_moves_xy_only_and_rejects_stale_or_excessive_moves(worker, group):
    _, x, _, prepare = worker
    y = prepare(group, 'mvr', 'sample_piezo_y', .1)['args'][0]
    engine = RunEngine({})
    def run(*args):
        item = prepare(group, 'move_piezo_xy', *args)
        engine(item['callable'](*item['args']))
    run(3., 2., -1., 4.)
    assert (x.get(),y.get()) == (2.,6.)
    for args in [(2., 2., 1., 2.), (2., 6., 0., 10_001.), (2., 6., -10_001., 0.)]:
        with pytest.raises(ValueError):
            run(*args)
        assert (x.get(),y.get()) == (2.,6.)
    run(2., 6., -10_000., 10_000.)
    assert (x.get(),y.get()) == (-9_998., 10_006.)


@pytest.mark.parametrize('group', ['primary', 'gui'])
def test_reviewed_huber_xy_uses_mm_and_only_moves_huber(worker, group):
    _, piezo_x, _, prepare = worker
    engine = RunEngine({})
    def run(*args):
        item = prepare(group, 'move_huber_xy', *args)
        engine(item['callable'](*item['args']))
    run(0., 0., -10., 10.)
    for args in [(-10., 10., 0., 10.001), (-10., 10.01, 1., 1.)]:
        with pytest.raises(ValueError):
            run(*args)
    for axis, expected in [('stage_x', -10.), ('stage_y', 10.)]:
        assert prepare(group, 'mvr', axis, .1)['args'][0].get() == expected
    assert piezo_x.get() == 3.


def test_load_sample_resolves_shared_refined_version_at_execution():
    from smi_plans import Holder, Position, Sample, SampleStore
    def axes(names):
        return SimpleNamespace(**{a: Signal(name=a, value=0.) for a in names.split()})
    p, h = axes('x y z th'), axes('x y z theta chi phi')
    mapping = {}
    store = SampleStore(mapping)
    holder = Holder(name='bar')
    sample = Sample(name='film', holder_id=holder.id, nominal=Position(frame='holder', piezo_x=200),
                    refined=Position(frame='lab', piezo_x=1, piezo_y=2, piezo_z=3, stage_x=90))
    store.put_sample(sample)
    holder.sample_ids.append(sample.id)
    store.put_holder(holder)
    mag = store.magazine()
    mag.holder_ids.append(holder.id)
    store._put_magazine(mag)
    store.set_measurement_holder(holder.id)
    store.set_active_sample(None)
    ns = sample_loading_surface({'piezo':p, 'stage':h}, mapping)
    plans, devices, ps, ds = existing_plans_and_devices_from_nspace(nspace=ns)
    ap, ad = load_allowed_plans_and_devices(existing_plans=plans, existing_devices=devices,
        path_user_group_permissions=str(Path(__file__).resolve().parents[2] / 'startup/user_group_permissions.yaml'))
    args = [holder.id, sample.id, sample.updated, 4.]
    prepared = prepare_plan({'name':'load_sample','item_type':'plan','args':args,'user_group':'gui'},
                            plans_in_nspace=ps, devices_in_nspace=ds, allowed_plans=ap, allowed_devices=ad)
    engine = RunEngine({})
    engine(prepared['callable'](*prepared['args']))
    assert (p.x.get(),p.y.get(),p.z.get(),h.x.get(),h.y.get()) == (1,2,3,90,0)  # the axes that were saved, of both stages
    assert store.magazine().active_sample_id is None
    p.x.set(10).wait()
    with pytest.raises(ValueError, match='no move issued'):
        engine(ns['load_sample'](*args))
    assert p.x.get() == 10
    sample.md['notes'] = 'changed after review'
    store.put_sample(sample)
    with pytest.raises(ValueError, match='changed'):
        engine(ns['load_sample'](*args))
    store.set_measurement_holder(None)
    with pytest.raises(ValueError, match='measurement holder'):
        engine(ns['load_sample'](*args))


@pytest.fixture
def two_proposals():
    from smi_plans import Holder, Position, Sample, SampleStore
    store = SampleStore({})
    holder = Holder(name='bar')
    samples = {}
    for name, proposal in (('a', 'pass-111111'), ('b', 'pass-222222'), ('c', None)):
        samples[name] = Sample(name=name, holder_id=holder.id, md={'proposal': proposal} if proposal else {},
                               nominal=Position(frame='lab', piezo_x=1, piezo_y=2, piezo_z=3))
        store.put_sample(samples[name])
        holder.sample_ids.append(samples[name].id)
    store.put_holder(holder)
    mag = store.magazine()
    mag.holder_ids.append(holder.id)
    store._put_magazine(mag)
    store.set_measurement_holder(holder.id)
    p = SimpleNamespace(**{a: Signal(name=a, value=0.) for a in ('x', 'y', 'z', 'th')})
    h = SimpleNamespace(**{a: Signal(name=a, value=0.) for a in ('x', 'y', 'z', 'theta', 'chi', 'phi')})
    engine = RunEngine({'data_session': 'pass-111111', 'username': 'someone', 'cycle': '2026-3',
                        'proposal': {'proposal_id': '111111'}})
    swaps, failures = [], []

    def swap(number):
        """As proposal_swap: a new mapping, written one key at a time."""
        swaps.append(number)
        if failures and isinstance(failures[0], PermissionError):
            raise type('AuthorizationError', (Exception,), {})('not allowed')
        engine.md = dict(engine.md, data_session=f'pass-{number}', tiled_access_tags=[f'pass-{number}'])
        if failures:
            raise failures.pop()
        engine.md['proposal'] = {'proposal_id': number}

    load = sample_loading_surface({'piezo': p, 'stage': h}, store.backend, engine, swap)['load_sample']

    def go(name, *more):
        s = samples[name]
        engine(load(holder.id, s.id, s.updated, 100., *more))
    return SimpleNamespace(go=go, engine=engine, swaps=swaps, failures=failures, x=p.x, y=p.y)


def test_load_sample_switches_to_the_proposal_of_the_sample(two_proposals, monkeypatch):
    t = two_proposals
    monkeypatch.setattr('smi_beamline.plans.workstation.time.sleep', lambda s: None)
    t.go('a', 'pass-111111')
    t.go('c')
    assert not t.swaps
    t.failures.append(OSError('API unavailable'))
    t.go('b', 'pass-222222')
    assert t.swaps == ['222222'] * 2 and t.engine.md['data_session'] == 'pass-222222'
    assert t.engine.md['proposal'] == {'proposal_id': '222222'}
    t.go('a')
    assert t.engine.md['data_session'] == 'pass-111111'
    with pytest.raises(ValueError, match='changed'):
        t.go('a', 'pass-222222')


@pytest.mark.parametrize('error, tries', [(PermissionError(), 1), (OSError('API unavailable'), 3)])
def test_a_refused_switch_moves_nothing_and_keeps_the_old_proposal(two_proposals, monkeypatch, error, tries):
    t = two_proposals
    monkeypatch.setattr('smi_beamline.plans.workstation.time.sleep', lambda s: None)
    t.failures.extend([error] * 3)
    before = dict(t.engine.md)
    with pytest.raises(ValueError, match='Could not switch to pass-222222'):
        t.go('b')
    assert dict(t.engine.md) == before and len(t.swaps) == tries and t.x.get() == 0


def test_a_position_is_both_stages_and_all_limits_come_first():
    from ophyd import Signal
    from smi_plans import Position, Sample
    from smi_beamline.plans.workstation import saved_axes

    class Motor(Signal):
        limit = 50

        def check_value(self, value):
            if abs(value) > self.limit:
                raise ValueError(f'{self.name} beyond its limit')
    axis = lambda *names: SimpleNamespace(**{n: Motor(name=n, value=0.) for n in names})
    piezo, stage = axis('x', 'y', 'z', 'th', 'ch'), axis('x', 'x_real', 'y', 'y_real', 'z', 'z_real', 'theta', 'theta_real', 'chi', 'chi_real', 'phi', 'phi_real')
    pos = Position(frame='lab', piezo_x=1, piezo_y=2, piezo_z=3, piezo_th=.5, stage_x=4, stage_y=5, stage_z=6, stage_theta=1, stage_chi=2, stage_phi=30)
    sample = Sample(name='film', md={'capture_piezo_chi': .25})
    found = {name: (motor, target) for motor, target, name in saved_axes(piezo, stage, sample, pos)}
    assert found['stage_x'] == (stage.x_real, 4) and found['stage_phi'] == (stage.phi_real, 30)  # never the lab axes
    assert found['piezo_chi'] == (piezo.ch, .25) and len(found) == 11
    alone = saved_axes(piezo, stage, Sample(name='old'), Position(frame='lab', piezo_x=1, piezo_y=2, piezo_z=3))
    assert [name for *_, name in alone] == ['piezo_x', 'piezo_y', 'piezo_z']


def test_nothing_moves_when_one_axis_is_beyond_its_limit(two_proposals, monkeypatch):
    t = two_proposals

    def refuse(value):
        if value > 1.5:
            raise ValueError('beyond its limit')
    monkeypatch.setattr(t.y, 'check_value', refuse)
    with pytest.raises(ValueError, match='beyond its limit'):
        t.go('a')
    assert t.x.get() == 0


@pytest.mark.parametrize('group', ['primary', 'gui'])
def test_both_stages_move_together_through_the_queue(group):
    axis = lambda *names: SimpleNamespace(**{n: Signal(name=n, value=0.) for n in names})
    piezo, stage = axis('x', 'y', 'z', 'th', 'ch'), axis('x', 'x_real', 'y', 'z', 'theta', 'chi', 'phi')
    ns = sample_loading_surface({'piezo': piezo, 'stage': stage}, {})
    plans, devices, ps, ds = existing_plans_and_devices_from_nspace(nspace=ns)
    ap, ad = load_allowed_plans_and_devices(existing_plans=plans, existing_devices=devices,
        path_user_group_permissions=str(Path(__file__).resolve().parents[2] / 'startup/user_group_permissions.yaml'))

    def move(positions):
        p = prepare_plan({'name': 'move_stages', 'item_type': 'plan', 'args': [positions], 'user_group': group},
                         plans_in_nspace=ps, devices_in_nspace=ds, allowed_plans=ap, allowed_devices=ad)
        RunEngine({})(p['callable'](*p['args'], **p['kwargs']))
    move({'piezo_x': 5, 'piezo_y': 6., 'stage_x': 1.5})
    assert (piezo.x.get(), piezo.y.get(), stage.x_real.get(), stage.x.get()) == (5, 6, 1.5, 0)
    for bad in ({}, {'piezo_x': float('nan')}, {'energy': 1.}, {'piezo_x': True}):
        with pytest.raises(ValueError):
            move(bad)


def test_an_alignment_is_kept_with_the_sample_until_its_position_changes(two_proposals):
    from bluesky import plan_stubs as bps
    from smi_plans import SampleStore
    calls, fail, beamstop, heated = [], [], [], []

    def quickalign_gisaxs(angle):
        calls.append(angle)
        beamstop.append('out')
        yield from bps.mv(piezo.y, 7., piezo.th, .3)
        if fail:
            raise RuntimeError('no usable feature')

    def back(always=False, required=False, first=None):
        if always or beamstop:
            calls.append('beamstop in')
            beamstop.clear()
        yield from bps.null()

    def heating(t, soak, heater):
        heated.append((t, soak))
        yield from bps.null()

    store = SampleStore({})
    from smi_plans import Holder, Position, Sample
    holder, s = Holder(name='bar'), Sample(name='film', nominal=Position(frame='lab', piezo_x=1, piezo_y=2, piezo_z=3))
    s.holder_id = holder.id
    store.put_sample(s)
    holder.sample_ids.append(s.id)
    store.put_holder(holder)
    mag = store.magazine()
    mag.holder_ids.append(holder.id)
    store._put_magazine(mag)
    store.set_measurement_holder(holder.id)
    axis = lambda *names: SimpleNamespace(**{n: Signal(name=n, value=0.) for n in names})
    piezo, stage = axis('x', 'y', 'z', 'th'), axis('x', 'y', 'z', 'theta', 'chi', 'phi')
    ns = sample_loading_surface({'piezo': piezo, 'stage': stage}, store.backend, routines=dict(
        quickalign_gisaxs=quickalign_gisaxs, shclose=back), recover=back,
        heat=heating)
    engine, args = RunEngine({}), (holder.id, s.id, s.updated, 100.)
    engine(ns['align_sample'](*args, 'quickalign_gisaxs', .15))
    piezo.y.set(0).wait()
    piezo.th.set(0).wait()
    engine(ns['load_sample'](*args))  # the queue item from before still works, and uses the alignment
    assert calls == [.15, 'beamstop in'] and not beamstop and (piezo.y.get(), piezo.th.get()) == (7, .3)

    fail.append(1)
    piezo.y.set(50).wait()
    engine(ns['align_sample'](*args, 'quickalign_gisaxs', .1))  # goes on, at the last good alignment
    kept = store.backend['aligned:' + s.id]
    assert calls[-1] == 'beamstop in' and not beamstop and piezo.y.get() == 7 and kept['ok'] is False and 'feature' in kept['problem']
    with pytest.raises(RuntimeError, match='feature'):
        engine(ns['align_sample'](*args, 'quickalign_gisaxs', .1, go_on=False))
    for bad in (('shclose', .1), ('quickalign_gisaxs', 9.)):
        with pytest.raises(ValueError):
            engine(ns['align_sample'](*args, *bad))

    s.name = 'renamed'
    store.put_sample(s)
    engine(ns['load_sample'](holder.id, s.id, s.updated, 100.))
    assert piezo.y.get() == 7
    s.nominal.piezo_x = 2
    store.put_sample(s)  # a new position: the old alignment is no longer its own
    engine(ns['load_sample'](holder.id, s.id, s.updated, 100.))
    assert piezo.y.get() == 2
    assert [x.id for x in store.list_samples()] == [s.id]


def aligning(plan, **more):
    """One sample on a simulated stage and `plan` as the alignment."""
    from bluesky import plan_stubs as bps
    from smi_plans import Holder, Position, Sample, SampleStore
    store, holder = SampleStore({}), Holder(name='bar')
    s = Sample(name='film', holder_id=holder.id, nominal=Position(frame='lab', piezo_x=1, piezo_y=2, piezo_z=3))
    store.put_sample(s)
    holder.sample_ids.append(s.id)
    store.put_holder(holder)
    mag = store.magazine()
    mag.holder_ids.append(holder.id)
    store._put_magazine(mag)
    store.set_measurement_holder(holder.id)
    axis = lambda *names: SimpleNamespace(**{n: Signal(name=n, value=0.) for n in names})
    piezo, stage = axis('x', 'y', 'z', 'th'), axis('x', 'y', 'z', 'theta', 'chi', 'phi')
    waxs = Signal(name='waxs', value=0.)
    waxs.arc = waxs
    factor = Signal(name='attenuation', value=12.5)
    factor.read_state = lambda: dict(attenuation_factor=factor.get())
    out, order = [], []

    def recover(always=False, required=False, first=None):
        if out or always:
            out.clear()
            if first is not None:
                yield from first()
                order.append(('arm back at', factor.get()))
            yield from bps.mv(factor, 1.)
    ns = sample_loading_surface({'piezo': piezo, 'stage': stage, 'waxs': waxs, 'attenuation': factor}, store.backend,
                                routines=dict(quickalign_gisaxs=lambda angle: plan(piezo, waxs, factor, out)), recover=recover, **more)
    return SimpleNamespace(ns=ns, store=store, holder=holder, s=s, piezo=piezo, waxs=waxs, factor=factor, out=out, order=order,
                           args=(holder.id, s.id, s.updated, 100., 'quickalign_gisaxs', .15))


@pytest.mark.parametrize('end', ['stop', 'abort'])
def test_an_alignment_that_somebody_stops_leaves_the_beamstop_in(end):
    from bluesky import plan_stubs as bps
    from bluesky.utils import RunEngineInterrupted

    def plan(piezo, waxs, factor, out):
        out.append(1)
        yield from bps.mv(factor, 1e6, waxs, 15.)
        yield from bps.pause()
    t = aligning(plan)
    engine = RunEngine({})
    with pytest.raises(RunEngineInterrupted):
        engine(t.ns['align_sample'](*t.args))
    assert t.out
    if end == 'stop':  # not counted as done, so the queue runs it again
        with pytest.raises(RuntimeError, match='runs again'):
            engine.stop()
    else:
        engine.abort()
    assert t.order == [('arm back at', 1e6)]
    assert not t.out and t.factor.get() == 12.5 and t.waxs.get() == 0  # as the user had them
    assert t.store.backend['aligned:' + t.s.id]['problem'] == 'stopped'


def test_a_removed_beamstop_goes_back_before_the_next_sample():
    from bluesky import plan_stubs as bps
    t = aligning(lambda *a: bps.null())
    t.out.append(1)  # the worker died in an alignment
    RunEngine({})(t.ns['load_sample'](*t.args[:4]))
    assert not t.out


def test_nothing_starts_with_an_unknown_beamstop():
    ran = []
    t = aligning(lambda *a: iter(()))
    t.ns = sample_loading_surface({k: v for k, v in dict(piezo=t.piezo, stage=SimpleNamespace(**{a: Signal(name=a, value=0.) for a in ('x', 'y', 'z', 'theta', 'chi', 'phi')})).items()},
                                  t.store.backend, routines=dict(quickalign_gisaxs=lambda a: iter(ran.append(1) or ())), recover=refusing)
    with pytest.raises(RuntimeError, match='not in place'):
        RunEngine({})(t.ns['align_sample'](*t.args))
    assert not ran


def refusing(always=False, required=False, first=None):
    from bluesky import plan_stubs as bps
    if required:
        raise RuntimeError('The beamstop is not in place')
    yield from bps.null()


def test_an_alignment_lasts_until_a_new_one_is_asked_for_and_can_heat_first():
    from bluesky import plan_stubs as bps
    order = []

    def plan(piezo, waxs, factor, out):
        order.append('align')
        yield from bps.mv(piezo.y, 7., waxs, 15.)

    def heat(temperature, soak, heater):
        order.append((temperature, soak))
        yield from bps.null()
    t = aligning(plan, heat=heat)
    engine = RunEngine({})
    engine(t.ns['align_sample'](*t.args, temperature=60., soak=5., keep_arc=False))
    assert order == [(60., 5.), 'align'] and t.waxs.get() == 15
    kept = t.store.backend['aligned:' + t.s.id]['axes']
    assert kept == dict(piezo_y=7)  # only what moved
    t.store.set_measurement_holder(None)
    t.store.set_measurement_holder(t.holder.id)  # off and on again: the mount is kinematic
    engine(t.ns['load_sample'](*t.args[:4]))
    assert t.piezo.y.get() == 7
    for key in (t.holder.id, t.s.id):
        t.store.backend['align_again:' + key] = time.time() + 1
        engine(t.ns['load_sample'](*t.args[:4]))
        assert t.piezo.y.get() == 2
        del t.store.backend['align_again:' + key]


def test_a_film_that_cannot_be_aligned_is_left_out_and_its_scans_are_named():
    from bluesky import plan_stubs as bps, plans as bp
    from ophyd.sim import det, motor
    fail, took = [1], []

    def plan(piezo, waxs, factor, out):
        yield from bp.rel_scan([det], motor, -1, 1, 3)
        if fail:
            raise RuntimeError('no usable feature')

    def acquire_from_spec(spec):
        """First line.

        More."""
        took.append(spec['name'])
        yield from bps.null()
    t = aligning(plan, acquire=acquire_from_spec)
    engine, film = RunEngine({}), dict(name='film', if_aligned=True, md=dict(sample_id=t.s.id))
    measure = t.ns['acquire_from_spec']
    assert measure.__doc__.startswith('First line. Skips with ``if_aligned``.\n') and 'More.' in measure.__doc__
    engine(measure(film))
    engine(t.ns['align_sample'](*t.args))
    engine(measure(film))
    assert not took  # never aligned, then failed: its angle is unknown
    kept = t.store.backend['aligned:' + t.s.id]
    assert kept['ok'] is False and kept['runs'][0]['motors'] == ['motor'] and kept['runs'][0]['uid']
    engine(measure(dict(film, if_aligned=False)))
    fail.clear()
    engine(t.ns['align_sample'](*t.args))
    engine(measure(film))
    assert took == ['film', 'film']


@pytest.mark.parametrize('group', ['primary', 'gui'])
def test_the_queue_accepts_an_alignment(group):
    def quickalign_gisaxs(angle):
        yield from ()
    ns = sample_loading_surface({'piezo': SimpleNamespace(), 'stage': SimpleNamespace()}, {},
                                routines=dict(quickalign_gisaxs=quickalign_gisaxs), recover=quickalign_gisaxs)
    plans, devices, ps, ds = existing_plans_and_devices_from_nspace(nspace=ns)
    ap, ad = load_allowed_plans_and_devices(existing_plans=plans, existing_devices=devices,
        path_user_group_permissions=str(Path(__file__).resolve().parents[2] / 'startup/user_group_permissions.yaml'))
    prepare_plan({'name': 'align_sample', 'item_type': 'plan', 'args': ['h', 's', 1., 100., 'quickalign_gisaxs', .15], 'user_group': group},
                 plans_in_nspace=ps, devices_in_nspace=ds, allowed_plans=ap, allowed_devices=ad)


def test_several_films_in_one_go_with_the_beamstop_out_between_them():
    from bluesky import plan_stubs as bps
    from bluesky.utils import RunEngineInterrupted
    from smi_plans import Position, Sample
    stays, seen, bad, pause = [], [], ['b'], ['c']

    def plan(piezo, waxs, factor, out):
        name = {1.: 'a', 11.: 'b', 21.: 'c'}[piezo.x.get()]
        seen.append((name, bool(out), stays[-1]))
        out.append(1)
        yield from bps.mv(factor, 1e6, piezo.y, 7.)
        if name in pause:
            pause.clear()
            yield from bps.pause()
        if name in bad:
            raise RuntimeError('no usable feature')
    t = aligning(plan, stay=stays.append)
    films = [t.s]
    for name, x in (('b', 11), ('c', 21)):
        s = Sample(name=name, holder_id=t.holder.id, nominal=Position(frame='lab', piezo_x=x, piezo_y=2, piezo_z=3))
        t.store.put_sample(s)
        t.holder.sample_ids.append(s.id)
        films.append(s)
    t.store.put_holder(t.holder)
    films = [[s.id, t.store.get_sample(s.id).updated, ''] for s in films]
    args, engine = (t.holder.id, films, 100., 'quickalign_gisaxs', .15), RunEngine({})
    kept = lambda k: t.store.backend['aligned:' + films[k][0]]
    with pytest.raises(RunEngineInterrupted):
        engine(t.ns['align_samples'](*args))
    with pytest.raises(RuntimeError, match='runs again'):
        engine.stop()
    assert seen == [('a', False, True), ('b', True, True), ('c', True, True)]  # out from the first to the last
    assert not t.out and t.factor.get() == 12.5 and stays[-1] is False
    assert [kept(k)['ok'] for k in range(3)] == [True, False, False] and kept(2)['problem'] == 'stopped'
    seen.clear()
    bad.clear()
    engine(t.ns['align_samples'](*args))
    assert [n for n, *_ in seen] == ['b', 'c'] and all(kept(k)['ok'] for k in range(3)) and not t.out
    seen.clear()
    engine(t.ns['align_samples'](*args))  # asked again: all of them
    assert len(seen) == 3
    seen.clear()
    with pytest.raises(ValueError, match='changed'):
        engine(t.ns['align_samples'](t.holder.id, [films[0], [films[1][0], 1., '']], *args[2:]))
    assert not seen and not t.out
