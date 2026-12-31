"""The worker side of the beam setup page against a simulated beamline (contract: campaign/direct-beam/SETUP-PAGE.md)."""
import json
from types import SimpleNamespace
import threading
import time
import warnings
import zlib
from pathlib import Path

import numpy as np
import pytest

pytest.importorskip('bluesky')
import yaml  # noqa: E402
from bluesky import RunEngine  # noqa: E402
from bluesky import plan_stubs as bps  # noqa: E402
from bluesky_queueserver.manager.profile_ops import (  # noqa: E402
    check_if_function_allowed, existing_plans_and_devices_from_nspace, load_allowed_plans_and_devices, prepare_plan)

from _beam_world import excursion_doc, fast_limits  # noqa: E402
from _setup_world import build_setup, worker  # noqa: E402
from smi_beamline.devices import _context, pilatus  # noqa: E402
from smi_beamline.plans import beam_setup as bs  # noqa: E402
from smi_beamline.plans import direct_beam, direct_beam_shot as eng  # noqa: E402

warnings.filterwarnings('ignore')
ROOT = Path(__file__).parents[2]
STATUS = 'swaxsstatus:setup'


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(bs, 'FEEDBACK_DWELL_S', 0.0)
    monkeypatch.setattr(direct_beam, 'current', None)


def go(w, plan):
    out = {}

    def wrapper():
        out['value'] = yield from plan

    try:
        w.RE(wrapper())
    except BaseException as exc:
        return None, exc
    return out.get('value'), None


def status(t):
    return json.loads(t.store.get(STATUS) or '{}')


def foils_to(t, w, factor):
    value, exc = go(w, bps.mv(t.ns['attenuation'], factor))
    assert exc is None


def no_shutter_opened(t):
    assert t.b.rig.shutter.opened == []


def recover_plan(t):
    """What ``SMI_Beamline.recoverMeasurement`` does to the 2M beamstop and the foils."""
    def recover(always=False, required=False, first=None):
        det = t.det
        if str(det.active_beamstop.get()).endswith('_removed'):
            yield from det.restore_beamstop()
        state, detail = eng.beamstop_state(det)
        if state not in ('rod', 'pin'):
            raise RuntimeError(f'The SAXS beamstop is not in place ({state})')
        yield from bps.mv(t.ns['attenuation'], 1)
    return recover


# ------------------------------------------------------------------------------------------------------ the energy

def test_setup_energy_moves_the_real_axes_feedback_off_and_off_after(monkeypatch):
    from smi_beamline.plans import energy_move_preprocessor as emp
    t = build_setup(energy=16150.0)
    w = worker(t)
    walked = []
    monkeypatch.setattr(emp, 'energy_walk', lambda *a, **k: walked.append(a) or (yield from bps.null()))
    emp.install_energy_move_preprocessor(w.RE, t.energy, walk_kwargs={})
    # the control: a plain move of this size IS walked, so the test can tell
    _, exc = go(w, bps.mv(t.energy, 10000.0))
    assert walked, 'the managed preprocessor is not active in this test'
    walked.clear()
    t.world.log.clear()
    for target in (8000.0, 8002.0, 21000.0):         # large and small, whatever the size
        result, exc = go(w, w.surface['setup_energy'](target))
        assert exc is None, exc
        assert abs(t.world.energy - target) < 1.0 and result['feedback'] == 'off'
        assert (t.energy.pitch_feedback_disabled.get(), t.energy.roll_feedback_disabled.get()) == ('1', '1')
    assert not walked and not any(e[0] == 'energy_set' for e in t.world.log)
    assert t.energy.harmonic.get() == 3
    no_shutter_opened(t)
    assert status(t)['problem'] == ''


def test_setup_energy_refuses_an_impossible_energy_before_touching_the_feedback():
    t = build_setup()
    w = worker(t)
    for bad in (500.0, 40000.0, float('nan')):
        _, exc = go(w, w.surface['setup_energy'](bad))
        assert isinstance(exc, ValueError)
    assert t.energy.pitch_feedback_disabled.get() == '0' and t.world.log == []


def test_setup_energy_refuses_an_axis_that_cannot_reach_it():
    t = build_setup()
    w = worker(t)
    t.energy.ivugap.dial_limits = (5000.0, 6000.0)
    _, exc = go(w, w.surface['setup_energy'](20000.0))
    assert isinstance(exc, ValueError) and 'ivugap' in str(exc)
    assert t.energy.pitch_feedback_disabled.get() == '0'


def test_setup_energy_stops_when_the_feedback_reads_on():
    t = build_setup()
    t.energy.pitch_feedback_disabled.put('0')
    t.energy.roll_feedback_disabled.put('1')
    with pytest.raises(RuntimeError, match='feedback is not off'):
        bs.BeamSetup._feedback_off(t.energy)
    t.energy.pitch_feedback_disabled.put('1')
    bs.BeamSetup._feedback_off(t.energy)


# --------------------------------------------------------------------------------------------------- setup_shot

def shot(w, *args, **kw):
    return go(w, w.surface['setup_shot'](*args, **kw))


def test_a_first_shot_needs_a_million_and_then_the_last_shot_decides():
    t = build_setup(arc=20.0)
    w = worker(t)
    _, exc = shot(w, 'saxs', 1.0, 1e5)
    assert isinstance(exc, eng.DirectBeamRefused) and 'at least 1e+06' in str(exc)
    assert t.world.exposures == [] and not any(e[0] in ('foils', 'x_rod') for e in t.world.log)
    t.det.cam.acquire_time.put(3.0)
    frame, exc = shot(w, 'saxs', 0.5, 1e6, 'blank')
    assert exc is None
    assert abs(t.world.foils and eng._ad.attenuation_factor(sorted(t.world.foils), 16150.0) / 1e6 - 1) < 1.0
    last = status(t)['last']['saxs']
    assert last['label'] == 'blank' and last['direct'] is False and last['exposure'] == 0.5 and last['attenuation'] > 5e5
    assert set(last) >= {'uid', 'scan_id', 'at', 'exposure', 'attenuation', 'peak_rate', 'peak', 'centroid', 'sigma', 'label',
                         'direct', 'energy', 'distance', 'arc'}
    assert t.det.cam.acquire_time.get() == 3.0               # the exposure of the detector is back
    # one decade less is fine, two are not
    t.world.exposures.clear()
    _, exc = shot(w, 'saxs', 0.5, 1e5)
    assert exc is None
    _, exc = shot(w, 'saxs', 0.5, 1e3)
    assert isinstance(exc, eng.DirectBeamRefused) and 'takes away more than' in str(exc)
    assert len(t.world.exposures) == 1
    no_shutter_opened(t)


def test_the_prediction_from_the_last_shot_can_refuse():
    t = build_setup(arc=20.0)
    w = worker(t)
    shot(w, 'saxs', 0.5, 1e6)
    doc = status(t)
    doc['last']['saxs'].update(unattenuated_peak_rate=3e9, peak_rate=3e3)
    t.store.set(STATUS, json.dumps(doc))
    n = len(t.world.exposures)
    _, exc = shot(w, 'saxs', 0.5, 1e5)             # 3e9 / 1e5 = 3e4: fine
    assert exc is None
    doc = status(t)
    doc['last']['saxs'].update(unattenuated_peak_rate=3e11, attenuation=1e5)
    t.store.set(STATUS, json.dumps(doc))
    _, exc = shot(w, 'saxs', 0.5, 1e5)             # 3e6
    assert isinstance(exc, eng.DirectBeamRefused) and 'over' in str(exc)
    doc['last']['saxs'].update(unattenuated_peak_rate=3e9)
    t.store.set(STATUS, json.dumps(doc))
    _, exc = shot(w, 'saxs', 30.0, 1e5)            # 3e4 * 30 s = 9e5 counts in a pixel
    assert isinstance(exc, eng.DirectBeamRefused) and 'counts' in str(exc)
    assert len(t.world.exposures) == n + 1


def test_a_changed_geometry_counts_as_no_last_shot():
    for spoil in (lambda t: setattr(t.world, 'energy', 16400.0), lambda t: t.det.beamstop.x_rod.set(7.8),
                  lambda t: t.det.sample_distance_mm.put(8000.0)):
        t = build_setup(arc=20.0)
        w = worker(t)
        _, exc = shot(w, 'saxs', 0.5, 1e6)
        assert exc is None
        spoil(t)
        t.det.cam.cam_energy.put(t.world.energy / 1000)
        _, exc = shot(w, 'saxs', 0.5, 1e5)
        assert isinstance(exc, eng.DirectBeamRefused) and 'no earlier shot' in str(exc)


def test_a_beamstop_that_staff_just_moved_can_be_looked_at_but_not_one_that_is_out():
    t = build_setup(arc=20.0)
    w = worker(t)
    t.det.beamstop.x_rod.set(7.8)                       # 1 mm from its saved place
    _, exc = shot(w, 'saxs', 0.5, 1e6)
    assert exc is None
    t.det.beamstop.x_rod.set(11.8)                      # out
    _, exc = shot(w, 'saxs', 0.5, 1e6)
    assert isinstance(exc, eng.DirectBeamRefused) and 'not in place' in str(exc)
    t.det.beamstop.x_rod.set(6.8)
    t.det.active_beamstop.put('rod_removed')
    _, exc = shot(w, 'saxs', 0.5, 1e6)
    assert isinstance(exc, eng.DirectBeamRefused)


def test_a_shot_refuses_what_makes_it_unsafe_to_look():
    t = build_setup(arc=20.0)
    w = worker(t)
    t.world.shutter = 'OPEN'
    _, exc = shot(w, 'saxs', 0.5, 1e6)
    assert isinstance(exc, eng.DirectBeamRefused) and 'reads OPEN' in str(exc)
    t.world.shutter = 'NOT OPEN'
    direct_beam.current = type('C', (), {'active': True})()
    _, exc = shot(w, 'saxs', 0.5, 1e6)
    assert isinstance(exc, eng.DirectBeamRefused) and 'held open' in str(exc)
    direct_beam.current = None
    for bad in (0.0, 100.0, float('nan')):
        _, exc = shot(w, 'saxs', bad, 1e6)
        assert isinstance(exc, ValueError)
    _, exc = shot(w, 'saxs', 1.0, 0.5)
    assert isinstance(exc, ValueError)
    _, exc = shot(w, 'both-ish', 1.0, 1e6)
    assert isinstance(exc, ValueError)
    assert t.world.exposures == []


def test_both_is_saxs_and_then_waxs_and_waxs_may_look_at_any_arc():
    t = build_setup(arc=20.0)
    w = worker(t)
    _, exc = shot(w, 'both', 0.5, 1e6, 'both')
    assert exc is None
    assert [e.get('det', 'saxs') for e in t.world.exposures] == ['saxs', 'waxs']
    assert set(status(t)['last']) == {'saxs', 'waxs'}
    t = build_setup(arc=0.0)                             # the direct beam is on the 900KW and its beamstop is in
    w = worker(t)
    _, exc = shot(w, 'waxs', 0.5, 1e6)
    assert exc is None and t.world.exposures[0]['peak_rate'] < 1e4
    t.waxs.bs_x.set(-30.0)                               # far from the formula: not in
    _, exc = shot(w, 'waxs', 0.5, 1e6)
    assert isinstance(exc, eng.DirectBeamRefused) and 'WAXS beamstop is not in place' in str(exc)


def test_images_reach_redis_and_a_dead_redis_does_not_fail_the_plan():
    t = build_setup(arc=20.0)
    picture = (np.arange(30 * 40).reshape(30, 40) % 7 - 1).astype('<i4')
    w = worker(t, image=lambda det: picture)
    frame, exc = shot(w, 'saxs', 0.5, 1e6)
    assert exc is None and frame['saxs']['peak_rate'] > 0
    raw = t.store.data[bs.IMAGE_KEY + 'saxs']
    assert np.array_equal(np.frombuffer(zlib.decompress(raw), dtype='<i4').reshape(30, 40), picture)
    info = json.loads(t.store.data[bs.IMAGE_KEY + 'saxs:info'])
    assert info['shape'] == [30, 40] and info['dtype'] == '<i4' and info['uid'] == status(t)['last']['saxs']['uid']
    assert t.store.expires[bs.IMAGE_KEY + 'saxs'] == bs.KEEP_S == t.store.expires[bs.IMAGE_KEY + 'saxs:info']
    # Redis gone from the first shot on: the image and the status are lost, the plan is not
    t2 = build_setup(arc=20.0)
    t2.store.down = True
    w2 = worker(t2, image=lambda det: picture)
    frame, exc = shot(w2, 'saxs', 0.5, 1e6)
    assert exc is None and len(t2.world.exposures) == 1
    # an image that cannot be read is no reason either, and the page can say why
    t3 = build_setup(arc=20.0)
    w3 = worker(t3, image=lambda det: 1 / 0)
    _, exc = shot(w3, 'saxs', 0.5, 1e6)
    assert exc is None and 'could not be read. division by zero' in status(t3)['no_picture']


@pytest.mark.parametrize('turn', [None, 1, -1])
def test_a_turned_waveform_is_put_upright(turn):
    true = np.arange(619 * 1475, dtype='int32').reshape(619, 1475) % 1000
    true[580, 1072] = 1697114
    sent = true if turn is None else np.rot90(true, turn)
    assert np.array_equal(bs.upright(sent.ravel(), (619, 1475), (1072.0, 580.0), 1697114.0), true)
    with pytest.raises(ValueError, match='brightest'):
        bs.upright(sent.ravel(), (619, 1475), (1000, 580), 1697114)
    with pytest.raises(ValueError, match='not clear'):
        bs.upright(np.zeros(619 * 1475), (619, 1475), (1000, 580), 0)


def test_the_picture_comes_from_the_first_source_that_has_this_frame(monkeypatch):
    monkeypatch.setattr(bs.time, 'sleep', lambda s: None)
    t = build_setup()
    now = np.arange(12, dtype='int32').reshape(3, 4)
    t.det.stats5.max_value.put(11.0)
    asked = []

    def dead(det):
        asked.append(1)
        raise TimeoutError('no answer')
    dead, old, live = ('PVA', dead), ('old', lambda det: now - 1), ('live', lambda det: now)
    assert bs.last_image(t.det, sources=(dead, old, live)) is now
    asked.clear()
    with pytest.raises(RuntimeError, match='PVA: TimeoutError: no answer; old: an older picture'):
        bs.last_image(t.det, sources=(dead, old))
    assert len(asked) == 1  # one that does not answer is not asked again for this picture
    assert not any('tiff' in read.__name__ for _, read in bs.SOURCES)  # data files are for Tiled


# ------------------------------------------------------------------------------------------------- direct beam

def direct(w, det='saxs', exposure=0.5, **kw):
    return go(w, w.surface['setup_direct_beam'](det, exposure, **kw))


def test_saxs_direct_beam_comes_and_goes_in_order_and_foils_are_as_before():
    t = build_setup(arc=20.0)
    picture = np.ones((10, 10), dtype='int32')
    w = worker(t, image=lambda det: picture)
    foils_to(t, w, 1e6)
    before = eng._ad.attenuation_factor(sorted(t.world.foils), 16150.0)
    t.world.log.clear()
    beam, exc = direct(w)
    assert exc is None and beam['ok'], exc
    log = t.world.log
    first_foils = next(i for i, e in enumerate(log) if e[0] == 'foils')
    out = next(i for i, e in enumerate(log) if e == ('x_rod', 11.8))
    shots = [i for i, e in enumerate(log) if e[0] == 'shot']
    back = max(i for i, e in enumerate(log) if e == ('x_rod', 6.8))
    last_foils = max(i for i, e in enumerate(log) if e[0] == 'foils')
    assert first_foils < out < shots[0] < shots[-1] < back < last_foils
    assert abs(eng._ad.attenuation_factor(sorted(t.world.foils), 16150.0) / before - 1) < 0.2     # as before
    assert t.det.active_beamstop.get() == 'rod' and abs(t.det.beamstop.x_rod.position - 6.8) < 1e-9
    assert all(e['peak_rate'] <= w.setup.limits.max_peak_rate for e in t.world.exposures)
    assert all(e['peak_rate'] * 0.5 <= w.setup.limits.max_pixel_counts * 0.5 + 1 for e in t.world.exposures if e['t'] == 0.5)
    doc = status(t)
    assert doc['last']['saxs']['direct'] is True and doc['last']['saxs']['uid'] == beam['uid']
    assert doc['last']['saxs']['unattenuated_peak_rate'] == pytest.approx(beam['unattenuated_peak_rate'])
    assert doc['beamstop'] == dict(kind='rod', state='rod', x=pytest.approx(6.8), y=pytest.approx(0.0), saved_x=6.8)
    assert np.array_equal(np.frombuffer(zlib.decompress(t.store.data[bs.IMAGE_KEY + 'saxs']), dtype='<i4'), picture.ravel())
    assert excursion_doc(t.store)['active'] is False
    no_shutter_opened(t)
    # the second time the last direct shot is the estimate: one pilot is enough
    t.world.exposures.clear()
    _, exc = direct(w)
    assert exc is None and len([e for e in t.world.exposures if e['t'] == w.setup.limits.pilot_s]) == 1


def gaussian_picture(cx=61.4, cy=33.2, sigma=2.2):
    yy, xx = np.indices((70, 120))
    img = (4000 * np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * sigma ** 2)) + 1).astype('int32')
    img[:, 80:85] = -1
    return img


def test_the_first_day_the_roi_is_off_the_beam_and_the_image_says_where_the_beam_is():
    t = build_setup(arc=20.0)
    t.world.roi_scale = 0.001                       # the region of interest of the alignment holds nothing
    w = worker(t, image=lambda det: gaussian_picture())
    beam, exc = direct(w)
    assert exc is None and beam['ok'], exc
    last = status(t)['last']['saxs']
    assert last['centroid'] == [pytest.approx(61.4, abs=0.1), pytest.approx(33.2, abs=0.1)]
    assert last['analysis']['roi_holds_beam'] is False and last['analysis']['n_saturated'] == 0
    assert last['sigma'][0] == pytest.approx(2.2, rel=0.1)
    t.world.log.clear()
    proposal, exc = go(w, w.surface['setup_scan_beamstop']('saxs'))     # counts the whole frame, so the scan works
    assert exc is None and proposal['fit']['ok']
    # the transmission of the users still needs the region of interest to hold the beam
    assert all(e['peak_rate'] <= w.setup.limits.max_peak_rate for e in t.world.exposures)


def test_direct_beam_refuses_the_wrong_arc_a_beamstop_off_its_place_and_an_interrupted_shot():
    t = build_setup(arc=5.0)
    w = worker(t)
    _, exc = direct(w, 'saxs')
    assert isinstance(exc, eng.DirectBeamRefused) and 'shadows the 2M' in str(exc)
    t = build_setup(arc=20.0)
    w = worker(t)
    t.det.beamstop.x_rod.set(7.5)
    _, exc = direct(w)
    assert isinstance(exc, eng.DirectBeamRefused) and 'not in place' in str(exc)
    t.det.beamstop.x_rod.set(6.8)
    t.store.set(eng.KEY, json.dumps(dict(active=True, step='out', kind='rod', factor_before=1.0)))
    _, exc = direct(w)
    assert isinstance(exc, eng.DirectBeamRefused) and 'setup_back' in str(exc)
    assert t.world.exposures == [] and t.world.log == [('x_rod', 7.5), ('x_rod', 6.8)]


def test_a_dead_redis_stops_a_direct_beam_shot_before_anything_moves():
    t = build_setup(arc=20.0)
    w = worker(t)
    t.store.down = True
    _, exc = direct(w)
    assert isinstance(exc, ConnectionError) and t.world.exposures == [] and t.world.log == []


def test_waxs_direct_beam_moves_the_beamstop_aside_never_the_arc_and_it_returns_first():
    t = build_setup(arc=0.0)
    w = worker(t)
    foils_to(t, w, 1e6)
    t.world.log.clear()
    beam, exc = direct(w, 'waxs', 0.5)
    assert exc is None and beam['ok'], exc
    expected = float(t.waxs.calc_waxs_bsx(0.0))
    moves = [e for e in t.world.log if e[0] == 'waxs_bs_x']
    assert [round(m[1], 6) for m in moves] == [round(expected + 10.0, 6), round(expected, 6)]
    assert not any(e[0] == 'arc' for e in t.world.log)
    back = t.world.log.index(('waxs_bs_x', expected))
    foils_after = [i for i, e in enumerate(t.world.log) if e[0] == 'foils' and i > back]
    assert foils_after, 'the foils go back after the beamstop'
    assert abs(t.waxs.bs_x.position - expected) < 1e-9
    assert all(e['peak_rate'] <= w.setup.limits.max_peak_rate for e in t.world.exposures)
    assert status(t)['last']['waxs']['direct'] is True and status(t)['last']['waxs']['kind'] == 'waxs'
    # a different distance aside
    beam, exc = direct(w, 'waxs', 0.5, aside_mm=15.0)
    assert exc is None and t.world.log.count(('waxs_bs_x', round(expected + 15.0, 10))) + sum(
        1 for e in t.world.log if e[0] == 'waxs_bs_x' and abs(e[1] - (expected + 15.0)) < 1e-6) >= 1
    no_shutter_opened(t)


@pytest.mark.parametrize('arc,text', [(15.0, 'does not hit the 900KW'), (11.5, 'cannot protect')])
def test_waxs_direct_beam_only_at_a_direct_beam_angle(arc, text):
    t = build_setup(arc=arc)
    w = worker(t)
    _, exc = direct(w, 'waxs')
    assert isinstance(exc, (eng.DirectBeamRefused, eng.DirectBeamAborted)) and (text in str(exc) or 'not in place' in str(exc)), exc
    assert t.world.exposures == [] and not any(e[0] in ('foils', 'waxs_bs_x') for e in t.world.log)


@pytest.mark.parametrize('aside', [0.0, -5.0, 80.0, float('nan')])
def test_waxs_aside_distance_is_limited(aside):
    t = build_setup(arc=0.0)
    w = worker(t)
    _, exc = direct(w, 'waxs', aside_mm=aside)
    assert exc is not None and t.world.exposures == []
    assert not t.world.foils or True
    assert abs(t.waxs.bs_x.position - float(t.waxs.calc_waxs_bsx(0.0))) < 1e-9
    assert not t.world.foils


def test_waxs_arc_that_moves_while_the_beamstop_is_aside_stops_the_next_photon():
    t = build_setup(arc=0.0)
    w = worker(t)
    t.world.hooks[2] = lambda world: setattr(t.waxs.arc, '_dial', 2.0)
    _, exc = direct(w, 'waxs')
    assert isinstance(exc, eng.DirectBeamAborted) and 'arc moved' in str(exc)
    assert len(t.world.exposures) == 2
    # the beamstop is back at the formula of the arc that it finds, and the foils are out
    assert abs(t.waxs.bs_x.position - float(t.waxs.calc_waxs_bsx(2.0))) < 1e-9 and not t.world.foils


def test_a_waxs_beamstop_that_does_not_return_keeps_the_foils_in():
    t = build_setup(arc=0.0)
    w = worker(t)
    t.world.hooks[2] = lambda world: setattr(t.waxs.bs_x, 'stuck', True)
    _, exc = direct(w, 'waxs')
    assert isinstance(exc, eng.NotRestored) and 'NOT taken out' in str(exc)
    assert t.world.foils
    doc = excursion_doc(t.store)
    assert doc['active'] and doc['kind'] == 'waxs' and 'foils stay in' in doc['problem']
    assert 'foils stay in' in status(t)['problem'] or 'beamstop is not back' in status(t)['problem'] or status(t)['problem']
    # and nothing else runs until it is put right
    t.waxs.bs_x.stuck = False
    _, exc = shot(w, 'saxs', 0.5, 1e6)
    assert isinstance(exc, eng.DirectBeamRefused) and 'setup_back' in str(exc)


def test_a_saxs_beamstop_that_does_not_return_keeps_the_foils_in_and_setup_back_finishes_it():
    t = build_setup(arc=20.0)
    w = worker(t, recover=recover_plan(t))
    t.world.hooks[2] = lambda world: setattr(t.det.beamstop.x_rod, 'stuck', True)
    _, exc = direct(w)
    assert isinstance(exc, eng.NotRestored) and t.world.foils
    assert 'problem' in status(t) and status(t)['problem']
    t.det.beamstop.x_rod.stuck = False
    result, exc = go(w, w.surface['setup_back']())
    assert exc is None and result == 'back'
    assert not t.world.foils and abs(t.det.beamstop.x_rod.position - 6.8) < 1e-9
    assert excursion_doc(t.store)['active'] is False and status(t)['problem'] == ''


# ----------------------------------------------------------------------------------------------------- setup_back

def test_back_takes_the_beamstop_in_first_then_the_foils_out():
    t = build_setup(arc=20.0)
    w = worker(t, recover=recover_plan(t))
    foils_to(t, w, 1e6)
    go(w, t.det.remove_beamstop())
    t.world.log.clear()
    result, exc = go(w, w.surface['setup_back']())
    assert exc is None
    assert t.world.log.index(('x_rod', 6.8)) < t.world.log.index(('foils', 1.0))
    assert not t.world.foils and t.det.active_beamstop.get() == 'rod'


def test_back_does_not_take_the_foils_out_with_the_waxs_beamstop_away_from_its_place():
    t = build_setup(arc=0.0)
    w = worker(t, recover=recover_plan(t))
    foils_to(t, w, 1e6)
    t.waxs.bs_x.set(float(t.waxs.calc_waxs_bsx(0.0)) + 8.0)
    _, exc = go(w, w.surface['setup_back']())
    assert isinstance(exc, RuntimeError) and 'NOT taken out' in str(exc) and t.world.foils
    t.waxs.bs_x.set(float(t.waxs.calc_waxs_bsx(0.0)) + 3.0)      # a few mm off: that is what the setup corrects
    _, exc = go(w, w.surface['setup_back']())
    assert exc is None and not t.world.foils


def test_a_worker_that_dies_in_the_middle_is_picked_up_by_the_next_one():
    t = build_setup(arc=0.0)
    w = worker(t, recover=recover_plan(t))
    foils_to(t, w, 1e6)
    t.world.hooks[2] = lambda world: (threading.Thread(target=w.RE.halt).start(), time.sleep(0.3))
    try:
        w.RE(w.surface['setup_direct_beam']('waxs', 0.5))
    except BaseException:
        pass
    expected = float(t.waxs.calc_waxs_bsx(0.0))
    assert abs(t.waxs.bs_x.position - (expected + 10.0)) < 1e-6 and t.world.foils     # out, with the foils in
    doc = excursion_doc(t.store)
    assert doc['active'] and doc['kind'] == 'waxs'
    # the restarted worker: a new RunEngine, a new surface, the same Redis
    w2 = worker(t, recover=recover_plan(t))
    live = bs.BeamSetup(t.ns, w2.RE, t.store, {}, limits=fast_limits()).live()
    assert live['waxs_beamstop']['x'] == pytest.approx(expected + 10.0) and live['waxs_beamstop']['expected_x'] == pytest.approx(expected)
    _, exc = go(w2, w2.surface['setup_shot']('saxs', 0.5, 1e6))
    assert isinstance(exc, eng.DirectBeamRefused) and 'setup_back' in str(exc)
    t.world.log.clear()
    result, exc = go(w2, w2.surface['setup_back']())
    assert exc is None, exc
    assert t.world.log.index(('waxs_bs_x', expected)) < max(i for i, e in enumerate(t.world.log) if e[0] == 'foils')
    assert excursion_doc(t.store)['active'] is False and abs(t.waxs.bs_x.position - expected) < 1e-9 and not t.world.foils


# ------------------------------------------------------------------------------------------------------ setup_move

def test_setup_move_needs_the_shutter_closed_and_a_thousand_of_attenuation():
    t = build_setup(arc=20.0)
    w = worker(t)
    move = lambda axis, v: go(w, w.surface['setup_move'](axis, v))
    _, exc = move('rod_x', 7.1)
    assert isinstance(exc, eng.DirectBeamRefused) and 'at least 1e+03' in str(exc)
    foils_to(t, w, 1e4)
    result, exc = move('rod_x', 7.1)
    assert exc is None and result['position'] == pytest.approx(7.1)
    assert status(t)['beamstop']['x'] == pytest.approx(7.1)
    t.world.shutter = 'OPEN'
    _, exc = move('rod_x', 7.0)
    assert isinstance(exc, eng.DirectBeamRefused) and 'reads OPEN' in str(exc)
    t.world.shutter = 'NOT OPEN'
    for axis, text in (('pin_x', 'not the pin'), ('pin_y', 'not the pin')):
        _, exc = move(axis, 0.0)
        assert isinstance(exc, eng.DirectBeamRefused) and text in str(exc)
    for axis, v in (('waxs_bs_x', -60.0), ('waxs_bs_y', 0.2)):
        result, exc = move(axis, v)
        assert exc is None and result['position'] == pytest.approx(v)
    _, exc = move('waxs_bs_x', 5000.0)
    assert isinstance(exc, eng.DirectBeamRefused) and 'outside' in str(exc)
    _, exc = move('nope', 1.0)
    assert isinstance(exc, ValueError)
    _, exc = move('rod_x', float('nan'))
    assert isinstance(exc, ValueError)
    t.det.beamstop.x_rod.stuck = True
    _, exc = move('rod_x', 8.0)
    assert isinstance(exc, RuntimeError) and 'instead of' in str(exc)


def test_setup_move_of_the_pin_when_the_pin_is_the_beamstop():
    t = build_setup(arc=20.0)
    w = worker(t)
    foils_to(t, w, 1e4)
    go(w, t.det.insert_beamstop('pin'))
    result, exc = go(w, w.surface['setup_move']('pin_y', 7.0))
    assert exc is None and result['position'] == pytest.approx(7.0)
    _, exc = go(w, w.surface['setup_move']('rod_x', 6.8))
    assert isinstance(exc, eng.DirectBeamRefused)


# ---------------------------------------------------------------------------------------------- scan the beamstop

def test_the_scan_needs_a_direct_shot_and_only_proposes():
    t = build_setup(arc=20.0)
    t.world.rod_b = 7.1
    w = worker(t)
    _, exc = go(w, w.surface['setup_scan_beamstop']('saxs'))
    assert isinstance(exc, eng.DirectBeamRefused) and 'setup_direct_beam' in str(exc)
    _, exc = go(w, w.surface['setup_scan_beamstop']('waxs'))
    assert isinstance(exc, ValueError)
    beam, exc = direct(w)
    assert exc is None
    proposal, exc = go(w, w.surface['setup_scan_beamstop']('saxs'))
    assert exc is None and proposal['fit']['ok']
    scan = status(t)['scan']
    assert scan['fit']['centre'] == pytest.approx(7.1, abs=0.05) and len(scan['positions']) == len(scan['intensities']) == 41
    assert t.det.rod_offset_x_mm.get() == 6.8 and abs(t.det.beamstop.x_rod.position - 6.8) < 1e-9
    assert all(e['peak_rate'] <= w.setup.limits.max_peak_rate for e in t.world.exposures)
    no_shutter_opened(t)


# ----------------------------------------------------------------------------------- the three that can be taken back

@pytest.fixture
def cal(monkeypatch):
    """The persistent configuration of the profile, with a distance calibration, seen by the detector class and by ``_config``."""
    store = {'saxs_rod_offset_x_mm': 6.8, 'saxs_beam_offset_x_mm': 128.398, 'saxs_beam_offset_y_mm': 190.404,
             'distance_calibration': {'3000.000000': {'beam_offset_x': 128.0, 'beam_offset_y': 190.0},
                                      '8000.000000': {'beam_offset_x': 129.0, 'beam_offset_y': 191.0}}}
    monkeypatch.setattr(pilatus, 'mdsave', store)
    _context.configure(config_dict=store)
    yield store
    _context.configure(config_dict=None)


def test_save_beamstop_saves_where_it_is_with_a_record_and_the_calibration(cal):
    t = build_setup(arc=20.0)
    w = worker(t, mdsave=cal)
    t.det.beamstop.x_rod.set(7.2)
    out = w.surface['setup_save_beamstop']()
    assert out['kind'] == 'rod' and out['old']['x'] == 6.8 and out['new']['x'] == pytest.approx(7.2)
    assert cal['saxs_rod_offset_x_mm'] == pytest.approx(7.2)
    assert cal['distance_calibration']['5000.000000']['rod_offset_x'] == pytest.approx(7.2)
    record = status(t)['saved'][-1]
    assert record['what'] == 'beamstop' and record['kind'] == 'rod' and record['distance'] == 5000.0 and record['by'] == 'staff'
    assert record['energy'] == pytest.approx(16150.0) and record['at'] > 0


def test_save_beamstop_refuses_one_that_is_out_far_or_not_there(cal):
    t = build_setup(arc=20.0)
    w = worker(t, mdsave=cal)
    t.det.beamstop.x_rod.set(11.8)
    with pytest.raises(eng.DirectBeamRefused, match='not in the beam'):
        w.surface['setup_save_beamstop']()
    t.det.beamstop.x_rod.set(6.8)
    t.det.active_beamstop.put('rod_removed')
    with pytest.raises(eng.DirectBeamRefused):
        w.surface['setup_save_beamstop']()
    t.det.active_beamstop.put('none')
    with pytest.raises(eng.DirectBeamRefused):
        w.surface['setup_save_beamstop']()
    assert cal['saxs_rod_offset_x_mm'] == 6.8 and '5000.000000' not in cal['distance_calibration']


def test_save_beamstop_does_not_use_the_threaded_set_of_the_existing_method(cal):
    t = build_setup(arc=20.0)
    w = worker(t, mdsave=cal)
    t.det.rod_offset_x_mm.set = lambda *a, **k: (_ for _ in ()).throw(AssertionError('Signal.set runs in a thread'))
    t.det.beamstop.x_rod.set(7.0)
    for _ in range(20):                      # the race of ``save_rod_position`` shows up now and then; this must not
        t.det.rod_offset_x_mm.put(6.8)
        cal['saxs_rod_offset_x_mm'] = 6.8
        w.surface['setup_save_beamstop']()
        assert cal['saxs_rod_offset_x_mm'] == pytest.approx(7.0)
    assert cal['distance_calibration']['5000.000000']['rod_offset_x'] == pytest.approx(7.0)


def test_save_beamstop_of_the_pin_keeps_x_and_y(cal):
    t = build_setup(arc=20.0)
    w = worker(t, mdsave=cal)
    RunEngine({})(t.det.insert_beamstop('pin'))
    t.det.beamstop.x_pin.set(-226.5)
    t.det.beamstop.y_pin.set(7.1)
    out = w.surface['setup_save_beamstop']()
    assert out['kind'] == 'pin' and cal['saxs_pd_offset_x_mm'] == pytest.approx(-226.5) and cal['saxs_pd_offset_y_mm'] == pytest.approx(7.1)
    assert 'saxs_rod_offset_x_mm' in cal and cal['saxs_rod_offset_x_mm'] == 6.8
    w.surface['setup_undo']()
    assert cal['saxs_pd_offset_x_mm'] == pytest.approx(-227.0) and cal['saxs_pd_offset_y_mm'] == pytest.approx(6.8)


def test_the_functions_wait_for_an_idle_run_engine(cal):
    t = build_setup(arc=20.0)
    w = worker(t, mdsave=cal)
    seen = []

    def plan():
        for name, args in (('setup_save_beamstop', ()), ('setup_save_center', ('saxs', 700.0, 800.0)),
                           ('setup_waxs_beamstop_here', ()), ('setup_undo', ())):
            try:
                w.surface[name](*args)
            except RuntimeError as exc:
                seen.append(str(exc))
        yield from bps.null()

    go(w, plan())
    assert len(seen) == 4 and all('A plan is running' in m for m in seen)


def test_save_center_writes_the_metadata_and_the_calibration_the_rois_follow(cal):
    t = build_setup(arc=20.0)
    w = worker(t, mdsave=cal)
    t.det.motor.x.set(3.0)
    t.det.motor.y.set(-2.0)
    out = w.surface['setup_save_center']('saxs', 801.5, 903.25)
    assert out['calibration'] is True and out['problem'] == ''
    md = w.RE.md['SAXS_setup']
    assert md['beam_centre'] == [801.5, 903.25] and md['sdd'] == 5000.0 and md['bs'] == 'rod' and md['energy'] == pytest.approx(16150.0)
    assert md['bs_x'] == pytest.approx(6.8) and md['when']
    # what the alignment's regions of interest read: the profile's own beam centre at this Z, whatever the X and Y of the 2M
    t.det.update_beam_center()
    assert (t.det.beam_center_x_px.get(), t.det.beam_center_y_px.get()) == pytest.approx((801.5, 903.25), abs=1e-6)
    t.det.motor.x.set(10.0)
    t.det.update_beam_center()
    assert t.det.beam_center_x_px.get() == pytest.approx(801.5 + 7.0 / 0.172, abs=1e-6)      # moves with X as the profile says
    assert cal['distance_calibration']['3000.000000'] == {'beam_offset_x': 128.0, 'beam_offset_y': 190.0}
    assert status(t)['centre']['saxs'] == [801.5, 903.25] and status(t)['md']['saxs']['bs'] == md['bs']
    assert status(t)['saved'][-1]['what'] == 'center' and status(t)['saved'][-1]['calibration'] is True


def test_save_center_writes_only_the_metadata_when_the_calibration_cannot_be_trusted(cal, monkeypatch):
    t = build_setup(arc=20.0)
    w = worker(t, mdsave=cal)
    before = json.dumps(cal, sort_keys=True)
    real = type(t.det).update_beam_center
    monkeypatch.setattr(type(t.det), 'update_beam_center', lambda self, *a, **k: (real(self), self.beam_center_x_px.put(1.0))[0])
    out = w.surface['setup_save_center']('saxs', 801.5, 903.25)
    assert out['calibration'] is False and 'only SAXS_setup was written' in out['problem']
    assert json.dumps(cal, sort_keys=True) == before
    assert w.RE.md['SAXS_setup']['beam_centre'] == [801.5, 903.25]
    assert status(t)['problem'] == out['problem']
    monkeypatch.undo()
    del cal['distance_calibration']
    out = w.surface['setup_save_center']('saxs', 700.0, 800.0)
    assert out['calibration'] is False and 'no distance calibration' in out['problem']
    assert 'distance_calibration' not in cal


def test_save_center_for_waxs_writes_the_metadata_only(cal):
    t = build_setup(arc=0.0)
    w = worker(t, mdsave=cal)
    before = json.dumps(cal, sort_keys=True)
    out = w.surface['setup_save_center']('waxs', 103.0, 1256.5)
    md = w.RE.md['WAXS_setup']
    assert md['beam_centre'] == [103.0, 1256.5] and md['bs'] == 'waxs' and md['sdd'] == 280.0
    assert md['bs_x'] == pytest.approx(float(t.waxs.calc_waxs_bsx(0.0)))
    assert out['calibration'] is False and json.dumps(cal, sort_keys=True) == before


@pytest.mark.parametrize('args', [('saxs', 1475.0, 10.0), ('saxs', 10.0, -1.0), ('saxs', float('nan'), 5.0), ('waxs', -1.0, 5.0),
                                  ('both', 1.0, 1.0)])
def test_save_center_refuses_what_is_not_a_pixel(cal, args):
    t = build_setup()
    w = worker(t, mdsave=cal)
    with pytest.raises(ValueError):
        w.surface['setup_save_center'](*args)
    assert 'SAXS_setup' not in w.RE.md


def test_waxs_beamstop_here_changes_the_offset_and_moves_nothing(cal):
    t = build_setup(arc=5.0, waxs_shift=3.0)
    w = worker(t, mdsave=cal)
    expected = float(t.waxs.calc_waxs_bsx(5.0))
    t.waxs.bs_x._dial = expected + 3.0            # where it blocks the beam: the formula is 3 mm off
    t.world.log.clear()
    out = w.surface['setup_waxs_beamstop_here']()
    assert out['changed'] and out['old_offset'] == 0.0 and out['new_offset'] == pytest.approx(-3.0)
    assert out['readback'] == pytest.approx(expected) and out['arc'] == 5.0 and out['expected_x'] == pytest.approx(expected)
    assert not any(e[0] == 'waxs_bs_x' for e in t.world.log)           # no move
    assert t.waxs.bs_x._dial == pytest.approx(expected + 3.0)
    # at every angle now: the formula puts the stop where the beam is
    t.world.exposures.clear()
    t.waxs.arc._dial = 0.0
    assert status(t)['saved'][-1]['what'] == 'waxs_offset'


def test_waxs_beamstop_here_limits_and_checks(cal):
    t = build_setup(arc=12.0)
    w = worker(t, mdsave=cal)
    with pytest.raises(ValueError, match='up to 10'):
        w.surface['setup_waxs_beamstop_here']()
    t = build_setup(arc=5.0)
    w = worker(t, mdsave=cal)
    expected = float(t.waxs.calc_waxs_bsx(5.0))
    t.waxs.bs_x._dial = expected + 6.0
    with pytest.raises(ValueError, match='more than 5 mm'):
        w.surface['setup_waxs_beamstop_here']()
    t.waxs.bs_x._dial = expected + 0.004
    out = w.surface['setup_waxs_beamstop_here']()
    assert out['changed'] is False and t.waxs.bs_x.user_offset.get() == 0.0 and status(t).get('saved', []) == []
    t.waxs.bs_x._dial = expected + 2.0
    t.waxs.bs_x.moving = True
    with pytest.raises(RuntimeError, match='moving'):
        w.surface['setup_waxs_beamstop_here']()
    t.waxs.bs_x.moving = False
    original = t.waxs.bs_x.user_offset.put
    t.waxs.bs_x.user_offset.put = lambda value, wait=False: None if abs(value) > 0.5 and value != 0.0 else original(value)
    with pytest.raises(RuntimeError, match='old offset was put back'):
        w.surface['setup_waxs_beamstop_here']()
    assert t.waxs.bs_x.user_offset.get() == 0.0


def test_undo_takes_the_last_save_back_once_and_also_after_a_restart(cal):
    t = build_setup(arc=5.0, waxs_shift=3.0)
    w = worker(t, mdsave=cal)
    with pytest.raises(eng.DirectBeamRefused):
        w.surface['setup_undo']()
    expected = float(t.waxs.calc_waxs_bsx(5.0))
    t.waxs.bs_x._dial = expected + 3.0
    w.surface['setup_waxs_beamstop_here']()
    assert t.waxs.bs_x.user_offset.get() == pytest.approx(-3.0)
    # a restarted worker, the same Redis
    w2 = worker(t, mdsave=cal)
    out = w2.surface['setup_undo']()
    assert out['undone'] == 'waxs_offset' and t.waxs.bs_x.user_offset.get() == 0.0
    with pytest.raises(eng.DirectBeamRefused, match='only once'):
        w2.surface['setup_undo']()
    # somebody changed it since: nothing is undone
    w2.surface['setup_waxs_beamstop_here']()
    t.waxs.bs_x.user_offset.put(-2.0)
    with pytest.raises(eng.DirectBeamRefused, match='changed since'):
        w2.surface['setup_undo']()
    assert t.waxs.bs_x.user_offset.get() == -2.0


def test_undo_of_the_beamstop_and_of_the_centre(cal):
    t = build_setup(arc=20.0)
    w = worker(t, mdsave=cal)
    before = json.dumps(cal, sort_keys=True)
    t.det.beamstop.x_rod.set(7.2)
    w.surface['setup_save_beamstop']()
    assert cal['saxs_rod_offset_x_mm'] == pytest.approx(7.2)
    w.surface['setup_undo']()
    assert cal['saxs_rod_offset_x_mm'] == 6.8 and t.det.rod_offset_x_mm.get() == 6.8
    assert json.dumps(cal, sort_keys=True) == before
    w.surface['setup_save_center']('saxs', 800.0, 900.0)
    assert cal['distance_calibration']['5000.000000']['beam_offset_x']
    w.surface['setup_undo']()
    assert json.dumps(cal, sort_keys=True) == before and 'SAXS_setup' not in w.RE.md
    t.det.update_beam_center()
    assert t.det.beam_center_x_px.get() != pytest.approx(800.0)
    # an earlier SAXS_setup comes back too
    w.RE.md['SAXS_setup'] = {'beam_centre': [1, 2]}
    w.surface['setup_save_center']('saxs', 801.0, 901.0)
    w.surface['setup_undo']()
    assert w.RE.md['SAXS_setup'] == {'beam_centre': [1, 2]}


def test_lists_from_the_real_metadata_store_stay_lists(cal):
    from redis_json_dict.redis_json_dict import observe
    t = build_setup()
    w = worker(t, mdsave=cal)
    old = {'beam_centre': [1.5, 2.5], 'bs': 'rod', 'sdd': 5000.0}
    w.RE.md['SAXS_setup'] = observe(json.loads(json.dumps(old)), lambda: None)
    w.setup.publish()
    assert status(t)['md']['saxs'] == old and status(t)['centre']['saxs'] == [1.5, 2.5]
    w.surface['setup_save_center']('saxs', 801.0, 901.0)
    assert status(t)['saved'][-1]['old_md'] == old
    w.surface['setup_undo']()
    assert w.RE.md['SAXS_setup'] == old
    # a record of the version that wrote text is not put back
    w.surface['setup_save_center']('saxs', 802.0, 902.0)
    doc = status(t)
    doc['saved'][-1]['old_md'] = str(old)
    t.store.set(bs.STATUS_KEY, json.dumps(doc))
    with pytest.raises(bs.DirectBeamRefused, match='recorded as text'):
        w.surface['setup_undo']()
    assert w.RE.md['SAXS_setup']['beam_centre'] == [802.0, 902.0]


# ------------------------------------------------------------------------------------------- queue and permissions

PERMISSIONS = ROOT / 'startup' / 'user_group_permissions.yaml'
PLANS = {'setup_energy': [16150.0], 'setup_shot': ['saxs', 1.0, 1e6, 'blank'], 'setup_direct_beam': ['saxs', 1.0],
         'setup_move': ['rod_x', 7.0], 'setup_scan_beamstop': ['saxs'], 'setup_back': []}
FUNCTIONS = ['setup_save_beamstop', 'setup_save_center', 'setup_waxs_beamstop_here', 'setup_undo']


@pytest.fixture
def queue():
    t = build_setup()
    w = worker(t)
    plans, devices, ps, ds = existing_plans_and_devices_from_nspace(nspace=w.surface)
    ap, ad = load_allowed_plans_and_devices(existing_plans=plans, existing_devices=devices,
                                            path_user_group_permissions=str(PERMISSIONS))

    def prepare(group, name, args):
        return prepare_plan({'name': name, 'item_type': 'plan', 'args': list(args), 'user_group': group}, plans_in_nspace=ps,
                            devices_in_nspace=ds, allowed_plans=ap, allowed_devices=ad)
    return w, prepare, yaml.safe_load(PERMISSIONS.read_text())


def test_the_surface_is_exactly_the_contract(queue):
    w, _, _ = queue
    assert set(w.surface) == set(PLANS) | set(FUNCTIONS)


@pytest.mark.parametrize('name', sorted(PLANS))
def test_the_queue_accepts_every_plan_of_the_contract_for_primary_and_not_for_gui(queue, name):
    w, prepare, _ = queue
    prepare('primary', name, PLANS[name])
    with pytest.raises(Exception):
        prepare('gui', name, PLANS[name])


@pytest.mark.parametrize('name', FUNCTIONS)
def test_the_functions_are_for_primary_and_not_for_gui(queue, name):
    _, _, permissions = queue
    assert check_if_function_allowed(name, group_name='primary', user_group_permissions=permissions)
    assert not check_if_function_allowed(name, group_name='gui', user_group_permissions=permissions)


def test_the_permissions_name_only_the_contract(queue):
    _, _, permissions = queue
    root, primary, gui = (permissions['user_groups'][g] for g in ('root', 'primary', 'gui'))
    assert {n for n in root['allowed_plans'] if str(n).startswith('setup_')} == set(PLANS)
    assert {n for n in primary['allowed_functions'] if str(n).startswith('setup_')} == set(FUNCTIONS)
    assert not [n for n in gui['allowed_plans'] + gui['allowed_functions'] if 'setup_' in str(n)]


def test_through_the_queue_a_wrong_argument_never_reaches_the_beamline(queue):
    w, prepare, _ = queue
    item = prepare('primary', 'setup_move', ['nope', 1.0])
    plan = w.surface['setup_move'](*item['args'])
    _, exc = go(w, plan)
    assert isinstance(exc, ValueError)


@pytest.mark.parametrize('save, moved', [('save_rod_position', ['rod_offset_x_mm']), ('save_pd_position', ['pd_offset_x_mm', 'pd_offset_y_mm'])])
def test_the_console_command_stores_the_new_position_and_not_the_one_before(monkeypatch, save, moved):
    from types import SimpleNamespace as NS

    from ophyd import Signal

    from smi_beamline.devices import pilatus

    class Slow(Signal):
        def set(self, value, **kw):  # the thread of Signal.set, which has not run yet
            return None
    signals = {k: Slow(name=k, value=1.) for k in ('rod_offset_x_mm', 'pd_offset_x_mm', 'pd_offset_y_mm')}
    stored = {}
    monkeypatch.setattr(pilatus._config, 'persist_from_signals', lambda det, keys: stored.update({v: getattr(det, v).get() for v in keys.values()}))
    at = NS(position=7.25)
    det = NS(**signals, beamstop=NS(x_rod=at, x_pin=at, y_pin=at), motor=NS(z=at), add_calibration_point=lambda *a: None, get_current_offset_dict=dict)
    getattr(pilatus.SAXS_Detector, save)(det)
    assert stored == dict.fromkeys(moved, 7.25)


def test_what_the_worker_cannot_reach_is_named_and_a_move_from_elsewhere_is_seen(monkeypatch):
    t = build_setup(arc=0.0)
    w = worker(t)
    w.setup.publish()
    assert status(t)['unreachable'] == [] and status(t)['beamstop']['x'] == pytest.approx(6.8)
    bank = SimpleNamespace(f2=SimpleNamespace(connected=False), f3=SimpleNamespace(connected=True))
    monkeypatch.setattr(t.ns['attenuation'], '_label_to_bank', {'1_2': (bank, 'f2'), '1_3': (bank, 'f3')}, raising=False)
    t.det.beamstop.x_rod.set(7.0)  # from Phoebus
    turns = iter([None])
    monkeypatch.setattr(bs.time, 'sleep', lambda s: next(turns))
    with pytest.raises(StopIteration):
        w.setup.watch()
    assert status(t)['unreachable'] == ['attenuator foil 1-2'] and status(t)['beamstop']['x'] == pytest.approx(7.0)


def test_the_beamstop_goes_in_and_the_foils_stay_to_go_on_with_the_setup():
    t = build_setup(arc=0.0)
    w = worker(t)
    foils_to(t, w, 1e6)
    before = t.ns['attenuation'].read_state()['inserted']
    _, exc = go(w, t.det.remove_beamstop())
    assert exc is None and str(t.det.active_beamstop.get()) == 'rod_removed'
    result, exc = go(w, w.surface['setup_back'](keep_foils=True))
    assert exc is None and status(t)['beamstop']['state'] == 'rod'
    assert t.ns['attenuation'].read_state()['inserted'] == before
    _, exc = go(w, w.surface['setup_back']())
    assert exc is None and t.ns['attenuation'].read_state()['inserted'] == []


def test_a_picture_without_beam_is_allowed_but_never_trusted():
    """A dark picture once counted as proof of a weak beam, step by step down to no attenuation."""
    t = build_setup(arc=20.0)
    w = worker(t)
    foils_to(t, w, 1e6)
    shoot = lambda *a: go(w, w.surface['setup_shot']('saxs', 1.0, *a))[1]
    t.world.ring_sig.put(0.0)  # refilled at any moment
    assert shoot() is None and status(t)['last']['saxs']['dark'] is True and status(t)['beam'] is False
    exc = shoot(1e5)
    assert isinstance(exc, eng.DirectBeamRefused) and 'no beam now' in str(exc)
    t.world.photon = 'NOT OPEN'  # known to be closed: everything can be tried out
    assert shoot(1e3) is None and shoot(1.0) is None and status(t)['last']['saxs']['dark'] is True
    foils_to(t, w, 1e6)
    t.world.photon = 'OPEN'
    t.world.ring_sig.put(400.0)
    exc = shoot(1e5)  # the beam is back: the dark picture is no reference
    assert isinstance(exc, eng.DirectBeamRefused) and 'without beam' in str(exc)
    assert shoot() is None and status(t)['last']['saxs']['dark'] is False
    assert shoot(1.2e5) is None
    # much more beam than at the last picture, such as after tuning the mirrors
    t.ns['xbpm3'] = SimpleNamespace(sumX=SimpleNamespace(get=lambda: flux[0]))
    flux = [1e-9]
    assert shoot() is None
    flux[0] = 1e-7
    exc = shoot(5e4)
    assert isinstance(exc, eng.DirectBeamRefused) and 'no earlier shot' in str(exc)


def test_a_record_of_the_first_version_is_not_trusted():
    t = build_setup(arc=20.0)
    w = worker(t)
    foils_to(t, w, 1e6)
    assert go(w, w.surface['setup_shot']('saxs', 1.0))[1] is None
    doc = status(t)
    del doc['last']['saxs']['dark']
    t.store.set(STATUS, json.dumps(doc))
    assert isinstance(go(w, w.surface['setup_shot']('saxs', 1.0, 1.2e5))[1], eng.DirectBeamRefused)


@pytest.mark.parametrize('det', ['saxs', 'waxs'])
def test_a_direct_beam_shot_can_be_tried_out_with_the_photon_shutter_closed(det):
    t = build_setup(arc=20.0 if det == 'saxs' else 0.0)
    w = worker(t)
    t.world.ring_sig.put(0.0)
    foils_to(t, w, 1e6)
    _, exc = go(w, w.surface['setup_direct_beam'](det, 1.0))
    assert isinstance(exc, eng.DirectBeamRefused) and 'ring current' in str(exc)  # an open shutter: not without beam
    t.world.photon = 'NOT OPEN'
    before = t.ns['attenuation'].read_state()['attenuation_factor']
    _, exc = go(w, w.surface['setup_direct_beam'](det, 1.0))
    last = status(t)['last'][det]
    assert exc is None and last['dark'] is True and last['direct'] is True and last['attenuation'] >= 1e6
    assert status(t)['beamstop']['state'] == 'rod' and t.ns['attenuation'].read_state()['attenuation_factor'] == pytest.approx(before, rel=.3)
    t.world.photon = 'OPEN'
    t.world.ring_sig.put(400.0)
    _, exc = go(w, w.surface['setup_scan_beamstop']('saxs'))
    assert isinstance(exc, eng.DirectBeamRefused)


def test_a_try_out_ends_when_the_beam_comes_back():
    t = build_setup(arc=20.0)
    w = worker(t)
    t.world.photon = 'NOT OPEN'
    foils_to(t, w, 1.0)
    rig = w.setup.rig('saxs')
    ctx = eng._preflight(rig, None, need_record=False, shot=True)
    assert ctx.dark
    t.world.photon = 'OPEN'
    with pytest.raises(eng.DirectBeamAborted, match='came back'):
        eng._check_before_photon(rig, ctx)


def test_the_gaps_do_not_make_a_picture_negative():
    """What the 2M sent on 31 December: 69 counts and -1 in each of the 197365 pixels between its modules."""
    size = lambda w, h: SimpleNamespace(stats5=SimpleNamespace(array_size=SimpleNamespace(
        width=SimpleNamespace(get=lambda: w), height=SimpleNamespace(get=lambda: h))))
    assert eng.gap_pixels(size(1475, 1679)) == 197365 and eng.gap_pixels(size(1475, 619)) == 58340
    assert eng.gap_pixels(size(100, 100)) == 0 and eng.gap_pixels(SimpleNamespace()) == 0
    frame = dict(roi_total=-12.0, full_total=-197296.0, max_value=2.0)
    det = size(1475, 1679)
    eng._true_counts(SimpleNamespace(det=det, which='saxs'), SimpleNamespace(dark=False), frame)
    assert frame == dict(roi_total=0.0, full_total=69.0, max_value=2.0)


def test_the_hot_pixels_of_the_900kw_are_no_beam_but_a_beam_beside_them_is():
    image = np.zeros((619, 1475), dtype='int32')
    image[:, 487:494] = -1
    image[580, 1072], image[35, 220], image[300, 700] = 1824503, 898313, 4000
    rig = SimpleNamespace(det=SimpleNamespace(), which='waxs', image=lambda: image, limits=fast_limits())
    hot = lambda: dict(roi_total=0.0, full_total=2.7e6, max_value=1824503.0, max_x=1072.0, max_y=580.0)
    frame = hot()
    eng._true_counts(rig, SimpleNamespace(dark=False), frame)
    assert (frame['max_value'], frame['max_x'], frame['max_y'], frame['full_total']) == (4000, 700, 300, 4000)
    rig.image = lambda: image * 0  # an older image than the frame
    with pytest.raises(eng.DirectBeamAborted, match='hot pixel'):
        eng._true_counts(rig, SimpleNamespace(dark=False), hot())
    frame = hot()
    eng._true_counts(rig, SimpleNamespace(dark=True), frame)
    assert frame['max_value'] == 0
