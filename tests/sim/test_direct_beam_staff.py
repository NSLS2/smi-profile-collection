"""Staff tools (find the beam, scan the beamstop, check leaks, verify, apply) and the pure analysis behind them."""
import json
import warnings

import numpy as np
import pytest

pytest.importorskip('bluesky')

from _beam_world import build, good_record  # noqa: E402
from smi_beamline.devices import attenuator_data as ad  # noqa: E402
from smi_beamline.plans import direct_beam_shot as d  # noqa: E402
from test_direct_beam_shot import at_rest, exposures_ok, run  # noqa: E402

warnings.filterwarnings('ignore', message='beamstop will be removed')


# ------------------------------------------------------------------------------------------------ pure functions

def gaussian_image(cx=100.3, cy=60.7, sigma=2.5, peak=5000.0, shape=(120, 200), gaps=True, saturate=0):
    yy, xx = np.indices(shape)
    img = peak * np.exp(-((xx - cx) ** 2 + (yy - cy) ** 2) / (2 * sigma ** 2)) + 2.0
    if gaps:
        img[:, 150:157] = -1
    if saturate:
        img[int(cy), int(cx):int(cx) + saturate] = d.COUNTER_BITS_MAX
    return img


def test_find_beam_centre_size_and_saturation():
    got = d.find_beam(gaussian_image(), exposure_s=0.5, saturated_at=d.COUNTER_BITS_MAX)
    assert got['centre_x'] == pytest.approx(100.3, abs=0.05) and got['centre_y'] == pytest.approx(60.7, abs=0.05)
    assert got['sigma_x'] == pytest.approx(2.5, rel=0.08) and got['fwhm_x'] == pytest.approx(2.355 * 2.5, rel=0.08)
    assert got['peak_rate'] == pytest.approx(5002 / 0.5, rel=0.03) and got['n_saturated'] == 0 and got['contained']
    assert d.find_beam(gaussian_image(saturate=3))['n_saturated'] == 3
    assert not d.find_beam(gaussian_image(cx=3.0, gaps=False))['contained']
    with pytest.raises(ValueError):
        d.find_beam(np.full((10, 10), -1.0))


def scan(centre=6.8, sigma=0.35, width=3.0, leak=2e-5, n=41, half=6.0, noise=0.0, seed=0, i0=1e6):
    x = np.linspace(6.8 - half, 6.8 + half, n)
    y = d._shadow(x, i0, centre, sigma, width, leak)
    if noise:
        y = np.random.default_rng(seed).poisson(y * noise) / noise
    return x, y


def test_the_scan_gives_centre_width_sigma_and_clearance():
    x, y = scan(centre=7.15)
    fit = d.fit_beamstop_scan(x, y)
    assert fit['ok'] and fit['centre'] == pytest.approx(7.15, abs=0.02)
    assert fit['width'] == pytest.approx(3.0, abs=0.05) and fit['sigma'] == pytest.approx(0.35, abs=0.05)
    assert fit['leak'] == pytest.approx(2e-5, abs=5e-5)
    assert fit['clearance_mm'] == pytest.approx(1.5 + 3.1 * 0.35, abs=0.15)
    assert fit['cover_margin_mm'] == pytest.approx(1.5 - 3.1 * 0.35, abs=0.15)
    left, right = fit['edges']
    assert (left + right) / 2 == pytest.approx(7.15, abs=0.1)


def test_the_scan_with_counting_noise_is_still_good_to_a_fraction_of_a_sigma():
    x, y = scan(centre=7.0, noise=1e-3, seed=3, i0=1e6)
    fit = d.fit_beamstop_scan(x, y)
    assert fit['ok'] and abs(fit['centre'] - 7.0) < 0.05


def test_a_scan_that_misses_an_edge_makes_no_proposal():
    x, y = scan(half=1.0)
    fit = d.fit_beamstop_scan(x, y, reference=1e6)
    assert not fit['ok'] and 'both edges' in fit['reasons'][0]


def test_a_beamstop_narrower_than_the_beam_is_flagged():
    x, y = scan(width=0.8, sigma=0.4)
    fit = d.fit_beamstop_scan(x, y)
    assert not fit['ok'] and any('cannot hide' in r or 'rms' in r for r in fit['reasons'])


def test_a_scan_needs_good_numbers():
    with pytest.raises(ValueError):
        d.fit_beamstop_scan([1, 2, 3], [1, 1, 1])
    with pytest.raises(ValueError):
        d.fit_beamstop_scan(np.arange(6.0), [1, 1, -1, 1, 1, 1])


def test_the_offset_from_two_edge_readings():
    sigma, width = 0.35, 3.0
    for shift in (-0.4, 0.0, 0.25):
        left = d._shadow(-width / 2, 1.0, shift, sigma, width, 0.0)
        right = d._shadow(width / 2, 1.0, shift, sigma, width, 0.0)
        assert d._offset_from_edges(left, right, sigma, width) == pytest.approx(shift, abs=0.01)


def test_choose_attenuation_reaches_the_target_or_refuses():
    lim = d.Limits()
    labels, factor = d.choose_attenuation(5e9, 16000.0, lim)
    assert factor >= 5e9 / lim.target_peak_rate and len(labels) <= lim.max_foils
    assert factor == pytest.approx(ad.attenuation_factor(labels, 16000.0))
    with pytest.raises(d.DirectBeamRefused, match='cannot reach'):
        d.choose_attenuation(1e40, 16000.0, lim)
    with pytest.raises(d.DirectBeamRefused):
        d.choose_attenuation(float('nan'), 16000.0, lim)


def test_the_ladder_never_lowers_the_factor_by_more_than_a_step():
    lim = d.Limits()
    assert d.ladder_next(1e6, 20.0, lim) == pytest.approx(1e6 / lim.max_step)     # a weak beam: one step at most
    assert d.ladder_next(1e6, 2e4, lim) == pytest.approx(1e6)                     # on target: unchanged
    assert d.ladder_next(1e6, 2e5, lim) == pytest.approx(1e7)                     # too strong: all the way up
    assert d.ladder_next(2.0, 1.0, lim) >= 1.0
    with pytest.raises(d.DirectBeamRefused):
        d.ladder_next(1e6, 0.0, lim)


def test_transmission_and_its_uncertainty():
    lim = d.Limits()
    empty = dict(roi_total=1e6, exposure_s=1.0, peak_rate=2e4, monitor=None)
    sample = dict(roi_total=4e5, exposure_s=1.0, peak_rate=8e3, monitor=None)
    got = d.transmission_from_shots([empty], sample, lim)
    assert got['transmission'] == pytest.approx(0.4)
    assert got['parts']['statistics'] == pytest.approx(np.sqrt(1 / 1e6 + 1 / 4e5))
    assert got['parts']['drift'] == lim.drift_rel
    two = d.transmission_from_shots([empty, dict(empty, roi_total=1.01e6)], sample, lim)
    assert two['parts']['drift'] == pytest.approx(0.01 / 2.01)
    normed = d.transmission_from_shots([dict(empty, monitor=2.0)], dict(sample, monitor=1.0), lim)
    assert normed['transmission'] == pytest.approx(0.8)
    with pytest.raises(ValueError):
        d.transmission_from_shots([empty], dict(sample, roi_total=0.0), lim)


def test_foil_uncertainty_is_larger_for_foils_without_an_accepted_calibration():
    measured = d.factor_rel_sigma(('1_5', '1_6'), 16000.0)
    unmeasured = d.factor_rel_sigma(('1_4', '2_3'), 16000.0)
    assert 0 < measured < unmeasured


def test_leak_profile_in_rings():
    img = np.zeros((101, 101))
    img[50, 55] = 10.0
    rings = d.leak_profile(img, (50, 50), exposure_s=2.0, direct_peak_rate=1000.0, radii=(3, 10))
    assert rings[0]['max'] == 0 and rings[1]['max'] == pytest.approx(10 / 2 / 1000)


# ------------------------------------------------------------------------------------------------------ staff plans

def found(b):
    beam, exc, _ = run(b, d.find_direct_beam(b.rig, sample_out=b.out))
    assert exc is None, exc
    return beam


def test_find_the_direct_beam_from_the_worst_case_in_steps_and_come_back():
    b = build()
    beam = found(b)
    assert beam['ok'] and beam['contained']
    assert beam['unattenuated_peak_rate'] == pytest.approx(b.world.peak_unatt / b.world.foil_error, rel=0.03)
    assert beam['saturation_margin'] > 5
    assert beam['centre_x_px'] == 100.0 and beam['energy_eV'] == 16000.0 and beam['sdd_mm'] == 5000.0
    pilots = [e for e in b.world.exposures if e['t'] == b.rig.limits.pilot_s]
    assert len(pilots) >= 2
    exposures_ok(b)
    at_rest(b)


def test_the_scan_finds_a_beamstop_that_is_off_by_four_tenths_of_a_millimetre():
    b = build()
    beam = found(b)
    b.world.rod_b = 7.2
    b.world.log.clear()
    b.world.exposures.clear()
    proposal, exc, _ = run(b, d.scan_beamstop(b.rig, beam, n=41))
    assert exc is None and proposal['fit']['ok'], proposal
    fit = proposal['fit']
    assert fit['centre'] == pytest.approx(7.2, abs=0.05)
    assert fit['width'] == pytest.approx(4.0, abs=0.1) and fit['clearance_mm'] == pytest.approx(2.0 + 3.1 * 0.35, abs=0.2)
    moves = [e[1] for e in b.world.log if e[0] == 'x_rod']
    assert moves[0] == 11.8 and moves[-1] == 6.8         # out by 5 mm, across the beam, back at the SAVED position
    assert len([e for e in b.world.exposures if e['t'] != b.rig.limits.pilot_s]) == 41
    exposures_ok(b)
    at_rest(b)
    assert b.det.rod_offset_x_mm.get() == 6.8             # nothing saved by a scan


def test_a_scan_refuses_a_beam_found_at_another_energy():
    b = build()
    beam = found(b)
    b.world.energy = 12000.0
    b.det.cam.cam_energy.put(12.0)
    b.world.log.clear()
    _, exc, _ = run(b, d.scan_beamstop(b.rig, beam))
    assert isinstance(exc, d.DirectBeamRefused) and b.world.log == []


def test_a_good_beamstop_has_a_small_leak_and_the_attenuation_goes_down_to_none():
    b = build()
    beam = found(b)
    b.world.log.clear()
    b.world.exposures.clear()
    leaks, exc, _ = run(b, d.check_leaks(rig=b.rig, beam=beam))
    assert exc is None and leaks['leak_ok'] and leaks['lowest_factor'] == pytest.approx(1.0)
    # the ratio mixes two foil stacks, so it carries the foil model error (here 30 %)
    assert leaks['leak_ratio'] == pytest.approx(b.world.leak * b.world.foil_error, rel=0.1)
    assert not any(e[0] == 'x_rod' for e in b.world.log)           # the beamstop never moves
    factors = [s['factor'] for s in leaks['steps']]
    assert factors == sorted(factors, reverse=True)
    exposures_ok(b)
    at_rest(b)


def test_a_leaky_beamstop_stops_the_ladder_where_the_measured_leak_says():
    b = build()
    beam = found(b)
    b.world.leak = 1e-3                                      # a hole next to the stop
    b.world.exposures.clear()
    leaks, exc, _ = run(b, d.check_leaks(b.rig, beam))
    assert exc is None and not leaks['leak_ok'] and leaks['lowest_factor'] > 100
    exposures_ok(b)
    at_rest(b)


def test_verify_says_ok_and_then_finds_a_beam_that_moved():
    b = build()
    beam = found(b)
    proposal, _, _ = run(b, d.scan_beamstop(b.rig, beam))
    fit = proposal['fit']
    saved = []
    record, exc, _ = run(b, d.apply_beamstop_record(b.rig, proposal, beam, dict(leak_ok=True, leak_ratio=2e-6),
                                                    save=lambda: saved.append(b.det.beamstop.x_rod.position),
                                                    confirmed=True))
    assert exc is None and saved == [pytest.approx(fit['centre'], abs=1e-9)]
    b.world.log.clear()
    b.world.exposures.clear()
    verdict, exc, _ = run(b, d.verify_beamstop(b.rig, record))
    assert exc is None and verdict['ok'] and abs(verdict['offset_mm']) < 0.1
    at_rest_rod = abs(b.det.beamstop.x_rod.position - record['saved_mm']) < 1e-9
    assert at_rest_rod and not b.world.foils
    b.world.rod_b += 0.5
    verdict, exc, _ = run(b, d.verify_beamstop(b.rig, record))
    assert exc is None and not verdict['ok'] and verdict['offset_mm'] == pytest.approx(0.5, abs=0.12)
    exposures_ok(b)


def test_apply_needs_confirmation_a_good_fit_and_a_passed_leak_check():
    b = build()
    beam = found(b)
    proposal, _, _ = run(b, d.scan_beamstop(b.rig, beam))
    leaks = dict(leak_ok=True, leak_ratio=2e-6)
    b.world.log.clear()
    for args, kwargs, text in [((proposal, beam, leaks), dict(confirmed=False), 'Confirm'),
                               ((proposal, beam, dict(leaks, leak_ok=False)), dict(confirmed=True), 'not applied'),
                               ((dict(fit=dict(ok=False, reasons=['x'])), beam, leaks), dict(confirmed=True), 'not applied')]:
        _, exc, _ = run(b, d.apply_beamstop_record(b.rig, *args, save=lambda: pytest.fail('saved'), **kwargs))
        assert isinstance(exc, d.DirectBeamRefused) and text in str(exc)
    assert b.world.log == [] and b.store.get(d.RECORD_KEY + 'rod') is None


def test_the_record_written_by_the_staff_tools_is_accepted_by_the_user_plan():
    b = build()
    beam = found(b)
    proposal, _, _ = run(b, d.scan_beamstop(b.rig, beam))
    record, exc, _ = run(b, d.apply_beamstop_record(b.rig, proposal, beam, dict(leak_ok=True, leak_ratio=2e-6),
                                                    save=lambda: None, confirmed=True))
    assert exc is None
    stored = d.load_record(b.store, 'rod')
    assert stored == json.loads(json.dumps(record)) and stored['sdd_mm'] == 5000.0 and stored['energy_eV'] == 16000.0
    b.det.rod_offset_x_mm.put(stored['saved_mm'])
    b.world.log.clear()
    result, exc, _ = run(b, d.measure_transmission(b.rig, stored, b.out, b.into))
    assert exc is None and result['ok'] and result['transmission'] == pytest.approx(0.4, rel=1e-9)
    assert not result['ladder']
