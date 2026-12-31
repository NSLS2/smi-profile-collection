"""The direct beam shot and the staff tools against the simulated beamline in ``_beam_world``.

Every failure of the failure table (DESIGN.md, C) is simulated here. The rules that each test checks, one way or another:
no pixel ever gets more than the allowed rate; no photon after a check failed; the foils are in before the beamstop comes
out and out only after the beamstop is verified back; if the beamstop is not back, the foils stay in.
"""
import re
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

pytest.importorskip('bluesky')
from bluesky import RunEngine  # noqa: E402
from bluesky import plan_stubs as bps  # noqa: E402
from bluesky.suspenders import SuspendFloor  # noqa: E402

from _beam_world import build, excursion_doc, fast_limits, good_record  # noqa: E402
from smi_beamline.plans import direct_beam_shot as d  # noqa: E402

warnings.filterwarnings('ignore', message='beamstop will be removed')
ROOT = Path(__file__).parents[2]


def run(b, plan, *, suspenders=()):
    """Run a plan; returns (return value, exception, documents)."""
    RE = RunEngine({})
    docs = []
    RE.subscribe(lambda name, doc: docs.append((name, doc)))
    for s in suspenders:
        RE.install_suspender(s)
    out = {}

    def wrapper():
        out['value'] = yield from plan

    try:
        RE(wrapper())
    except BaseException as exc:
        return None, exc, docs
    return out.get('value'), None, docs


def exposures_ok(b):
    """The rule the whole design stands on: no pixel got more than the allowed rate."""
    lim = b.rig.limits
    assert all(e['peak_rate'] <= lim.max_peak_rate for e in b.world.exposures), [e['peak_rate'] for e in b.world.exposures]


def at_rest(b, *, factor_out=True):
    w = b.world
    assert w.shutter == 'NOT OPEN'
    assert b.det.active_beamstop.get() == 'rod'
    assert abs(b.det.beamstop.x_rod.position - 6.8) < 1e-9
    if factor_out:
        assert not w.foils
    doc = excursion_doc(b.store)
    assert doc and doc['active'] is False


def first(log, key):
    return next(i for i, e in enumerate(log) if e[0] == key[0] and (len(key) < 2 or e[1] == key[1]))


# ------------------------------------------------------------------------------------------------ nominal path

def test_nominal_order_result_and_state_back():
    b = build()
    b.det.cam.acquire_time.put(3.0)
    b.det.cam.acquire_period.put(3.001)
    result, exc, docs = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert exc is None and result['ok'] and result['reasons'] == []
    assert result['transmission'] == pytest.approx(0.4, rel=1e-9)
    log = b.world.log
    foils_in = next(i for i, e in enumerate(log) if e[0] == 'foils' and e[1] > 1)
    rod_out = first(log, ('x_rod', 11.8))
    shots = [i for i, e in enumerate(log) if e[0] == 'shot']
    sample_in = first(log, ('sample', 'in'))
    rod_back = first(log, ('x_rod', 6.8))
    foils_out = max(i for i, e in enumerate(log) if e[0] == 'foils')
    assert first(log, ('sample', 'out')) < foils_in < rod_out < shots[0] < shots[1] < sample_in < shots[2] < rod_back < foils_out
    assert [e['sample_in'] for e in b.world.exposures] == [False, False, True]
    exposures_ok(b)
    at_rest(b)
    assert (b.det.cam.acquire_time.get(), b.det.cam.acquire_period.get()) == (3.0, 3.001)   # the user's exposure is back
    names = [doc['name'] for name, doc in docs if name == 'descriptor']
    assert names == ['pilot', 'empty', 'sample', 'result']
    stop = [doc for name, doc in docs if name == 'stop'][0]
    assert stop['exit_status'] == 'success'
    assert result['beamstop'] == 'rod' and result['labels'] and result['factor'] > 1e4


def test_same_foils_for_both_shots_so_the_factor_cancels():
    answers = {}
    for est in (5e9, 2e10):                       # different record flux: different foils
        b = build()
        result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(unattenuated_peak_rate=est), b.out, b.into))
        assert exc is None
        labels = {tuple(e['labels']) for e in b.world.exposures}
        assert len(labels) == 1                    # one stack for every shot of the plan
        answers[est] = (result['transmission'], labels.pop())
    assert answers[5e9][1] != answers[2e10][1]
    assert answers[5e9][0] == pytest.approx(answers[2e10][0], rel=1e-9)


def test_noise_gives_an_honest_uncertainty():
    b = build(noise=True, seed=7)
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert exc is None
    assert abs(result['transmission'] - 0.4) < 4 * result['sigma']
    assert 0.002 < result['rel_sigma'] < 0.02
    assert set(result['parts']) == {'statistics', 'drift', 'rate', 'sample_position'}


def test_bracket_takes_an_empty_after_and_leaves_the_sample_in():
    b = build()
    result, exc, docs = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into, bracket=True))
    assert exc is None and result['bracket']
    assert [doc['name'] for name, doc in docs if name == 'descriptor'] == ['pilot', 'empty', 'sample', 'empty_after', 'result']
    assert b.world.sample_in is True
    assert result['parts']['drift'] == pytest.approx(0, abs=1e-12)


def test_monitor_normalises_the_shots():
    b = build()
    seen = []
    b.rig.monitor = lambda: (seen.append(1), 2.0)[1]
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert exc is None and len(seen) == 3 and result['transmission'] == pytest.approx(0.4, rel=1e-9)


def test_other_energy_than_the_record_starts_from_the_worst_case_and_steps_down():
    b = build(energy=16000.0, noise=False)
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(energy_eV=12000.0), b.out, b.into))
    assert exc is None and result['ladder'] is True and result['ok']
    pilots = [e for e in b.world.exposures if e['t'] == b.rig.limits.pilot_s]
    assert len(pilots) >= 2                       # at least one hop
    assert pilots[0]['peak_rate'] < pilots[-1]['peak_rate']
    exposures_ok(b)
    assert result['transmission'] == pytest.approx(0.4, rel=1e-9)
    at_rest(b)


def test_a_beam_ten_times_stronger_than_the_record_is_found_by_the_pilot():
    b = build()
    b.world.peak_unatt = 5e10
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert exc is None and result['ok']
    pilots = [e for e in b.world.exposures if e['t'] == b.rig.limits.pilot_s]
    assert len(pilots) == 2 and pilots[0]['peak_rate'] > b.rig.limits.accept_band[1] * b.rig.limits.target_peak_rate
    assert pilots[-1]['peak_rate'] < 3 * b.rig.limits.target_peak_rate
    exposures_ok(b)


# ------------------------------------------------------------------------------------- the pin diode as the beamstop

def pin_in(b):
    RE = RunEngine({})
    RE(b.det.insert_beamstop('pin'))
    b.world.log.clear()


def test_pin_diode_is_used_when_it_is_the_chosen_beamstop():
    from _beam_world import FakeDiode
    b = build()
    pin_in(b)
    b.rig.diode = FakeDiode('', name='pin_diode', world=b.world, det=b.det)
    record = good_record(kind='pin', saved_mm=-227.0)
    result, exc, docs = run(b, d.pin_diode_transmission(b.rig, record, b.out, b.into, dark=2e-9))
    assert exc is None and result['ok']
    assert result['transmission'] == pytest.approx(0.4, rel=1e-6)
    assert not any(e[0] in ('foils', 'x_rod', 'x_pin', 'y_pin') for e in b.world.log)   # nothing but the sample moved
    assert [doc['name'] for name, doc in docs if name == 'descriptor'] == ['empty', 'sample']
    exposures_ok(b)


def test_pin_diode_is_not_interpreted_with_the_rod_in():
    from _beam_world import FakeDiode
    b = build()
    b.rig.diode = FakeDiode('', name='pin_diode', world=b.world, det=b.det)
    result, exc, _ = run(b, d.pin_diode_transmission(b.rig, good_record(kind='pin'), b.out, b.into))
    assert isinstance(exc, d.DirectBeamRefused) and 'only reads something useful' in str(exc)
    assert b.world.log == [] and b.world.exposures == []


def test_pin_diode_without_a_leak_check_is_refused():
    from _beam_world import FakeDiode
    b = build()
    pin_in(b)
    b.rig.diode = FakeDiode('', name='pin_diode', world=b.world, det=b.det)
    _, exc, _ = run(b, d.pin_diode_transmission(b.rig, good_record(kind='pin', leak_ok=False), b.out, b.into))
    assert isinstance(exc, d.DirectBeamRefused) and 'leak check' in str(exc)
    assert b.world.exposures == []


# -------------------------------------------------------------------------------------------- refusals before any move

def refuse_cases():
    def held(b):
        b.rig.held_open = lambda: True

    def shutter_open(b):
        b.world.shutter = 'OPEN'

    def displaced(b):
        b.det.beamstop.x_rod.set(9.0)

    def removed(b):
        b.det.active_beamstop.put('rod_removed')

    def no_stop(b):
        b.det.active_beamstop.put('none')

    def arc(b):
        b.world.arc = 8.0

    def ring(b):
        b.world.ring_sig.put(20.0)

    def detector_energy(b):
        b.det.cam.cam_energy.put(12.0)

    def energy_range(b):
        b.world.energy = 40000.0

    def distance(b):
        b.det.sample_distance_mm.put(2000.0)

    return [('direct beam mode', held, 'held open'), ('shutter open', shutter_open, 'reads OPEN'),
            ('displaced', displaced, 'displaced'), ('removed', removed, 'not in place'),
            ('no stop', no_stop, 'not in place'), ('arc', arc, 'shadows'), ('ring', ring, 'ring current'),
            ('detector energy', detector_energy, 'detector is set'), ('energy range', energy_range, 'foil tables'),
            ('distance', distance, 'distance')]


@pytest.mark.parametrize('label,spoil,text', refuse_cases(), ids=[c[0] for c in refuse_cases()])
def test_nothing_moves_when_a_check_fails(label, spoil, text):
    b = build()
    spoil(b)
    b.world.log.clear()
    _, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamRefused) and text in str(exc), exc
    assert [e for e in b.world.log if e[0] != 'sample'] == [] and b.world.exposures == []
    assert b.world.log == []                       # not even the sample stage


@pytest.mark.parametrize('record,text', [
    (None, 'no beamstop record'), (good_record(kind='pin'), 'the record is for the pin'),
    (good_record(sdd_mm=3000.0), 'distance of 3000'), (good_record(clearance_mm=4.0), 'may not clear'),
    (good_record(leak_ok=False), 'leak check')])
def test_the_record_must_fit_the_setup(record, text):
    b = build()
    _, exc, _ = run(b, d.measure_transmission(b.rig, record, b.out, b.into))
    assert isinstance(exc, d.DirectBeamRefused) and text in str(exc)
    assert b.world.log == []


def test_all_problems_are_listed_at_once():
    b = build()
    b.world.arc = 8.0
    b.world.ring_sig.put(20.0)
    _, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert 'shadows' in str(exc) and 'ring current' in str(exc)


# ------------------------------------------------------------------------------ the failure table, one row at a time

@pytest.mark.parametrize('mode', ['raise', 'silent', 'partial'])
def test_C1_foils_do_not_arrive_so_the_beamstop_never_moves(mode):
    b = build()
    b.world.foil_fail['in'] = mode
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamAborted) and 'foils did not reach' in str(exc)
    assert not any(e[0] == 'x_rod' for e in b.world.log) and b.world.exposures == []
    b.world.foil_fail['in'] = None
    assert sum(1 for e in b.world.log if e[0] == 'foils' and e[1] > 1) == b.rig.limits.foil_tries
    at_rest(b, factor_out=False)
    assert not b.world.foils or mode == 'partial'      # a part that did arrive is taken out again
    assert excursion_doc(b.store)['active'] is False


def test_C1_a_partial_stack_is_taken_out_again():
    b = build()
    b.world.foil_fail['in'] = 'partial'
    run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert not b.world.foils and b.world.log[-1] == ('foils', 1.0)


def test_C1_foils_that_do_not_leave_are_reported_and_the_beamstop_is_back():
    b = build()
    b.world.hooks[3] = lambda w: w.foil_fail.update(out='raise')   # during the sample shot
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.NotRestored) and 'foils are not as before' in str(exc)
    assert b.world.foils                                   # still attenuated: the safe side
    assert b.det.active_beamstop.get() == 'rod' and abs(b.det.beamstop.x_rod.position - 6.8) < 1e-9
    doc = excursion_doc(b.store)
    assert doc['active'] and 'foils did not return' in doc['problem']
    exposures_ok(b)


def test_C1_a_foil_that_falls_out_between_shots_stops_the_next_photon():
    b = build()

    def drop(w):
        w.foils.discard(sorted(w.foils)[0])

    def into_after_drop():
        drop(b.world)
        yield from b.into()

    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, into_after_drop))
    assert isinstance(exc, d.DirectBeamAborted) and 'foils changed' in str(exc)
    assert len(b.world.exposures) == 2                     # pilot and empty; no sample shot
    at_rest(b)


@pytest.mark.parametrize('how', ['stuck', 'fail'])
def test_C2_a_beamstop_that_does_not_return_keeps_the_foils_in(how):
    b = build()
    b.world.hooks[3] = lambda w: setattr(b.det.beamstop.x_rod, how, True)
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.NotRestored) and 'NOT taken out' in str(exc)
    assert b.world.foils, 'the foils must stay in while the beamstop is out'
    # the real restore_rod writes the label 'rod' whatever the motor did: only the position tells the truth
    assert d.beamstop_state(b.det, b.rig.limits)[0] in ('displaced', 'rod_removed')
    assert sum(1 for e in b.world.log if e == ('x_rod', 6.8)) == b.rig.limits.restore_tries
    doc = excursion_doc(b.store)
    assert doc['active'] and 'foils stay in' in doc['problem']
    exposures_ok(b)


def test_C2_a_beamstop_that_comes_back_on_the_second_try_is_accepted():
    b = build()
    stop = b.det.beamstop.x_rod
    b.world.hooks[3] = lambda w: setattr(stop, 'stuck', True)
    original = stop.set
    calls = []

    def flaky(value):
        calls.append(value)
        if len(calls) == 2:
            stop.stuck = False
        return original(value)

    stop.set = flaky
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert exc is None and result['ok']
    at_rest(b)


def test_C2_a_beamstop_that_cannot_be_moved_out_ends_the_plan_with_the_foils_back():
    b = build()
    b.det.beamstop.x_rod.fail = True
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert 'FailedStatus' in type(exc).__name__ and 'x_rod' in str(exc)
    assert b.world.exposures == []
    b.det.beamstop.x_rod.fail = False
    at_rest(b, factor_out=False)
    assert not b.world.foils


def test_C2_a_beamstop_that_moves_and_then_reports_an_error_is_brought_back():
    b = build()
    b.det.beamstop.x_rod.move_then_fail = True
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert 'FailedStatus' in type(exc).__name__
    b.det.beamstop.x_rod.move_then_fail = False
    assert b.world.exposures == []
    assert not b.world.foils


def test_C3_the_energy_moves_during_the_empty_shot():
    b = build()
    b.world.hooks[2] = lambda w: setattr(w, 'energy', w.energy + 60)
    result, exc, docs = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamAborted) and 'energy moved' in str(exc)
    assert len(b.world.exposures) == 2 and not any(n == 'event' and doc['descriptor'] for n, doc in docs if False)
    assert not [1 for n, doc in docs if n == 'descriptor' and doc['name'] in ('sample', 'result')]
    b.world.energy = 16000.0
    at_rest(b)


def test_C3_the_energy_moves_between_the_shots():
    b = build()

    def into_after_move():
        b.world.energy += 30
        yield from b.into()

    _, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, into_after_move))
    assert isinstance(exc, d.DirectBeamAborted) and 'energy moved' in str(exc)
    assert len(b.world.exposures) == 2


def test_C4_the_worker_dies_and_the_beam_is_left_attenuated_until_it_is_recovered():
    """A halt runs no cleanup. The state it leaves is the safe one: foils in, beamstop out, shutter closed."""
    b = build()
    RE = RunEngine({})

    def die(w):
        import threading
        threading.Thread(target=RE.halt).start()
        import time
        time.sleep(0.3)

    b.world.hooks[2] = die
    try:
        RE(d.measure_transmission(b.rig, good_record(), b.out, b.into))
    except BaseException:
        pass
    log = b.world.log
    assert b.world.foils and b.det.active_beamstop.get() == 'rod_removed' and b.world.shutter == 'NOT OPEN'
    # never the dangerous order: the beamstop out while the foils were not in
    out_at = first(log, ('x_rod', 11.8))
    assert any(e[0] == 'foils' and e[1] > 1 for e in log[:out_at])
    doc = excursion_doc(b.store)
    assert doc['active'] and doc['step'] == 'out' and doc['kind'] == 'rod' and doc['factor_before'] == 1.0
    exposures_ok(b)
    # the restarted worker: beamstop back first, then the foils
    log.clear()
    result, exc, _ = run(b, d.recover_direct_beam_shot(b.rig))
    assert exc is None and result == 'recovered'
    assert log.index(('x_rod', 6.8)) < log.index(('foils', 1.0))
    at_rest(b)
    result, exc, _ = run(b, d.recover_direct_beam_shot(b.rig))
    assert result == 'nothing to recover'


def test_C5_the_ring_is_lost_and_comes_back_at_another_current():
    b = build()
    b.world.hooks[2] = lambda w: w.ring_sig.put(380.0)       # 5 % lower after the refill
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamAborted) and 'ring current went from' in str(exc)
    assert len(b.world.exposures) == 2
    at_rest(b)


def test_C5_the_ring_is_lost_and_nothing_is_measured_after():
    b = build()
    b.world.hooks[2] = lambda w: w.ring_sig.put(2.0)
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamAborted)
    assert len(b.world.exposures) == 2
    b.world.ring_sig.put(400.0)
    at_rest(b)


def test_C5_a_suspender_cannot_resume_the_plan_in_the_middle_of_an_excursion():
    """Without a checkpoint the RunEngine aborts instead of suspending: the finalizer runs, the plan does not go on."""
    b = build()
    ring = b.world.ring_sig
    b.world.hooks[2] = lambda w: w.ring_sig.put(5.0)
    suspender = SuspendFloor(ring, 100.0, resume_thresh=300.0, sleep=0.1)
    result, exc, docs = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into), suspenders=[suspender])
    assert exc is not None
    assert len(b.world.exposures) == 2                       # nothing after the loss, whatever stopped the plan
    ring.put(400.0)
    at_rest(b)
    assert not [1 for n, doc in docs if n == 'descriptor' and doc['name'] == 'sample']


def test_C5_a_suspension_before_the_excursion_resumes_and_still_measures():
    b = build()
    ring = b.world.ring_sig
    suspender = SuspendFloor(ring, 100.0, resume_thresh=300.0, sleep=0.1)

    import threading
    threading.Timer(0.2, lambda: ring.put(5.0)).start()
    threading.Timer(0.8, lambda: ring.put(400.0)).start()

    def out_during_a_dip():
        yield from bps.checkpoint()
        yield from b.out()
        yield from bps.sleep(1.5)

    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), out_during_a_dip, b.into), suspenders=[suspender])
    assert exc is None and result['ok']


@pytest.mark.parametrize('what', ['energy', 'ring', 'position'])
def test_C6_a_read_that_answers_zero_is_never_taken_for_a_good_value(what):
    """What a suspension does to ``bps.rd``. Here the direct reads answer 0 from the second shot on."""
    b = build()
    b.world.hooks[2] = lambda w: w.zero_reads.add(what)
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, (d.DirectBeamAborted, d.NotRestored))
    assert len(b.world.exposures) == 2
    if what == 'position':
        # the position cannot be verified back either: the foils stay in
        assert isinstance(exc, d.NotRestored) and b.world.foils
    else:
        b.world.zero_reads.clear()
        b.world.energy = 16000.0
        at_rest(b)


def test_C6_foils_that_read_as_none_while_they_are_in_stop_the_next_photon():
    b = build()
    b.world.hooks[2] = lambda w: w.zero_reads.add('foils')
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamAborted) and 'foils changed' in str(exc)
    assert len(b.world.exposures) == 2


def test_C6_a_total_that_answers_zero_is_no_beam():
    b = build()
    b.world.peak_unatt = 0.0
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamAborted) and 'no beam seen' in str(exc)
    assert len(b.world.exposures) == 1
    at_rest(b)


def test_the_plans_never_use_a_message_read():
    import ast
    tree = ast.parse((ROOT / 'src/smi_beamline/plans/direct_beam_shot.py').read_text())
    reads = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr in ('rd', 'read_wrapper')]
    assert not reads


def test_C7_a_fast_shutter_that_stays_open_is_closed_and_the_foils_stay_in():
    b = build()
    b.world.shutter_stuck_open = True
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.NotRestored) and 'shutter' in str(exc)
    assert b.world.foils and len(b.world.exposures) == 1        # nothing after the first one
    assert b.det.active_beamstop.get() == 'rod'                 # the beamstop is back


def test_C8_the_sample_stage_fails_and_everything_is_put_back():
    b = build()
    b.world.sample_fail = 'in'
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert 'FailedStatus' in type(exc).__name__ and 'sample_stage' in str(exc)
    assert len(b.world.exposures) == 2
    b.world.sample_fail = None
    at_rest(b)


def test_C9_a_beam_that_is_not_where_it_should_be_is_no_result():
    b = build()
    b.world.peak_unatt = 5e10
    b.world.area_px = 5.0       # the ROI holds only a part of the beam: no, the beam is narrow; the containment fails
    original = b.world.expose

    def expose(det, status):
        original(det, status)
        det.stats5.total.put(det.stats1.total.get() * 3)       # three times the ROI total is outside the ROI

    b.world.expose = expose
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamAborted) and 'ROI' in str(exc)
    at_rest(b)


def test_C10_a_beam_a_hundred_times_the_record_trips_the_limit_on_the_pilot_and_nothing_follows():
    b = build()
    b.world.peak_unatt = 5e11
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamAborted) and 'over the detector limits' in str(exc)
    assert len(b.world.exposures) == 1 and b.world.exposures[0]['t'] == b.rig.limits.pilot_s
    at_rest(b)


def test_C11_the_beam_may_not_stay_on_the_detector_for_longer_than_allowed():
    b = build()
    clock = {'t': 0.0}
    b.rig.clock = lambda: clock['t']
    b.world.hooks[2] = lambda w: clock.update(t=10_000.0)
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamAborted) and 'too long' in str(exc)
    assert len(b.world.exposures) == 2
    at_rest(b)


def test_C12_the_run_may_not_take_more_counts_than_allowed():
    b = build()
    b.rig.limits = fast_limits(max_run_total=1e5)
    result, exc, _ = run(b, d.measure_transmission(b.rig, good_record(), b.out, b.into))
    assert isinstance(exc, d.DirectBeamAborted) and 'more counts than allowed' in str(exc)
    at_rest(b)


def test_a_stopped_plan_ends_with_the_beamstop_in_and_the_foils_out():
    """RE.abort() while the beam is on the detector: the finalizer runs."""
    b = build()
    RE = RunEngine({})

    def abort(w):
        import threading
        import time
        threading.Thread(target=RE.abort).start()
        time.sleep(0.3)

    b.world.hooks[2] = abort
    try:
        RE(d.measure_transmission(b.rig, good_record(), b.out, b.into))
    except BaseException:
        pass
    assert RE.state == 'idle'
    at_rest(b)
    exposures_ok(b)


# -------------------------------------------------------------------------------------------- state machine details

def test_beamstop_state_reads_the_motors_directly():
    b = build()
    det, lim = b.det, b.rig.limits
    assert d.beamstop_state(det, lim)[0] == 'rod'
    det.beamstop.x_rod.set(7.5)
    assert d.beamstop_state(det, lim)[0] == 'displaced'
    det.beamstop.x_rod.set(6.8)
    det.beamstop.x_pin.set(-100.0)
    assert d.beamstop_state(det, lim)[0] == 'displaced'          # the other stop is not parked
    det.beamstop.x_pin.set(0.0)
    det.active_beamstop.put('rod_removed')
    assert d.beamstop_state(det, lim)[0] == 'rod_removed'
    det.active_beamstop.put('none')
    assert d.beamstop_state(det, lim)[0] == 'none'
    b.world.zero_reads.add('position')
    det.active_beamstop.put('rod')
    assert d.beamstop_state(det, lim)[0] == 'displaced'          # a motor that reads 0 is not 6.8


def test_the_real_restore_refuses_a_beamstop_that_is_not_removed():
    b = build()
    _, exc, _ = run(b, b.det.restore_beamstop())
    assert isinstance(exc, ValueError)


# --------------------------------------------------------------------------------------- not wired, not importable by accident

def test_nothing_imports_the_instances_and_only_the_setup_surface_is_wired():
    code = ('import sys; import smi_beamline.plans.direct_beam_shot, smi_beamline.plans.beam_setup; '
            'bad = [m for m in sys.modules if m.startswith("smi_beamline.instances")]; '
            'assert not bad, bad')
    done = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True,
                          env={**__import__('os').environ, 'PYTHONPATH': str(ROOT / 'src')})
    assert done.returncode == 0, done.stderr
    # Wired only through the beam setup surface: the queue sees the plans and functions of the contract, never the engine.
    for path in [*(ROOT / 'startup').rglob('*.py'), *(ROOT / 'startup').rglob('*.yaml'), *(ROOT / 'src').rglob('*.py')]:
        if path.name in ('direct_beam_shot.py', 'beam_setup.py'):
            continue
        text = path.read_text(errors='ignore')
        for name in ('direct_beam_shot', 'measure_transmission', 'find_direct_beam', r'\bscan_beamstop\b', 'check_leaks',
                     'verify_beamstop', 'pin_diode_transmission', 'recover_direct_beam_shot'):
            assert not re.search(name, text), f'{name} appears in {path}'


def test_nothing_in_the_modules_opens_a_shutter():
    import ast
    for name in ('direct_beam_shot.py', 'beam_setup.py'):
        tree = ast.parse((ROOT / 'src/smi_beamline/plans' / name).read_text())
        called = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        assert not called & {'open_cpt', 'shopen', 'shutter_open_now', 'direct_beam_open', 'open'}, (name, called)
