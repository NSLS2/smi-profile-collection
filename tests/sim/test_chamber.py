"""Tier-2 (sim) tests: background pump/vent and the experiment gate, against simulated valves."""
import json
import threading
import time

import pytest

pytest.importorskip("bluesky")
from bluesky import RunEngine  # noqa: E402
import bluesky.plan_stubs as bps  # noqa: E402
import bluesky.plans as bp  # noqa: E402
from ophyd.sim import SynGauss, make_fake_device, motor  # noqa: E402

from smi_beamline.devices.waxschamber import Sample_Chamber, gauge_torr  # noqa: E402
from smi_beamline.plans.chamber import (  # noqa: E402
    CHAMBER_KEY, ChamberControl, ChamberError, install_experiment_gate)

VALVES = ("svent_valve", "fvent_valve", "air_valve", "N2_valve", "turbo_valve",
          "turbo_cooling_valve", "waxs_saxs_valve", "upstream_valve")


class FakeRedis:
    def __init__(self):
        self.data, self.history = {}, []

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value):
        self.data[key] = value
        self.history.append(json.loads(value))

    def setex(self, key, ttl, value):
        self.set(key, value)


@pytest.fixture
def rig():
    chamber = make_fake_device(Sample_Chamber)("", name="chamber")
    log, stuck = [], set()
    for name in VALVES:
        valve = getattr(chamber, name)
        valve.status.sim_put("Not Open")
        for word, cmd, state in (("Open", valve.open_cmd, "Open"), ("Close", valve.close_cmd, "Not Open")):
            def pressed(value, valve=valve, name=name, word=word, state=state, **kw):
                log.append((name, word))
                if name not in stuck:
                    valve.status.sim_put(state)
            cmd.subscribe(pressed, run=False)
    chamber.fvent_valve.status.sim_put("Open")
    chamber.air_valve.status.sim_put("Open")
    chamber.turbo_enable.sim_put(0)
    chamber.turbo_enable.subscribe(lambda value, **kw: log.append(("turbo", value)), run=False)
    chamber.det_power.sim_put(0)
    chamber.det_power_on.sim_put(1)
    chamber.vent_safe.sim_put(0)
    chamber.maxs_latch.torr.sim_put(.01)
    chamber.waxs_latch.torr.sim_put(.009)

    def protection(value, **kw):  # the PLC: both gate valves are allowed while the gauge has latched
        try:
            low = int(gauge_torr(value) < chamber.maxs_latch.torr.get())
        except ValueError:
            low = 0
        for signal in (chamber.maxs_latch.status, *(getattr(getattr(chamber, v), s) for v in ("waxs_saxs_valve", "upstream_valve") for s in ("us_ok", "ds_ok"))):
            signal.sim_put(low)
    chamber.maxs.subscribe(protection, run=False)
    chamber.waxs.sim_put("7.50E+02")
    chamber.maxs.sim_put("7.50E+02")
    control = ChamberControl(chamber, start_detector=lambda: True, status_store=FakeRedis())
    control.poll, control.pause, control.publish_every, control.valve_timeout = .01, .01, .02, .3
    control.log, control.stuck = log, stuck
    return control


def start(function, **kwargs):
    out = {}

    def run():
        try:
            out["result"] = function(**kwargs)
        except Exception as exc:
            out["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(.005)


def waiting_for_pressure(control):
    return "waiting" in ((control.status() or {}).get("step") or "")


@pytest.mark.parametrize("text,torr", [("5.20E-03", 5.2e-3), ("LO<E-03", 1e-3), (">1.0E+03", 1e3)])
def test_gauge_text(text, torr):
    assert gauge_torr(text) == pytest.approx(torr)


@pytest.mark.parametrize("text", ["OFF", "NO GAUGE", "nan", ""])
def test_unreadable_gauge_is_an_error(text):
    with pytest.raises(ValueError):
        gauge_torr(text)


@pytest.mark.parametrize("raw,text", [("3.40E-03", "0.0034 torr"), ("LO<E-03", "< 0.001 torr"),
                                      (">1.0E+03", "> 1e+03 torr"), ("OFF", "unreadable")])
def test_pressure_is_shown_as_the_gauge_means_it(rig, raw, text):
    rig.chamber.maxs.sim_put(raw)
    assert rig._pressure_text() == text


def test_gauge_switched_off_never_counts_as_pumped(rig):
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    rig.chamber.maxs.sim_put("OFF")
    time.sleep(.2)
    assert thread.is_alive() and ("waxs_saxs_valve", "Open") not in rig.log
    rig.cancel_pump()
    thread.join(5)


def test_pump_order_and_completion(rig):
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    assert ("waxs_saxs_valve", "Open") not in rig.log and rig.status()["can_cancel"]
    rig.chamber.maxs.sim_put("LO<E-03")
    thread.join(5)
    assert out == {"result": "pumped"}
    order = [e for e in rig.log if e[0] != "turbo" or e[1] == 1]
    assert set(order[:2]) == {("fvent_valve", "Close"), ("air_valve", "Close")}
    assert order[2:] == [("turbo_cooling_valve", "Open"), ("turbo", 1), ("turbo_valve", "Open"),
                         ("waxs_saxs_valve", "Open"), ("upstream_valve", "Open")]
    assert rig.status()["state"] == "pumped" and rig.status()["warning"] is None


@pytest.mark.parametrize("pressure", ["5.0E-01", "OFF"])
def test_pump_refuses_unless_vented(rig, pressure):
    rig.chamber.maxs.sim_put(pressure)
    with pytest.raises((ChamberError, ValueError)):
        rig.pump()
    assert rig.log == [] and rig.status() is None


def test_overdue_reports_changes_nothing_and_can_still_finish(rig):
    rig.limit = .1
    thread, out = start(rig.pump)
    until(lambda: (rig.status() or {}).get("overdue"))
    before = list(rig.log)
    time.sleep(.1)
    assert rig.log == before and "Still waiting" in rig.status()["error"]
    with pytest.raises(ChamberError, match="blocked"):
        rig.begin_experiment()
    rig.chamber.maxs.sim_put("6.0E-03")
    thread.join(5)
    assert out == {"result": "pumped"} and rig.status()["error"] is None


def test_stuck_valve_fails_and_blocks_until_cleared(rig):
    rig.stuck.add("turbo_cooling_valve")
    with pytest.raises(ChamberError, match="turbo_cooling_valve did not open"):
        rig.pump()
    assert ("turbo", 1) not in rig.log and rig.status()["state"] == "failed"
    with pytest.raises(ChamberError, match="blocked"):
        rig.begin_experiment()
    rig.clear()
    rig.begin_experiment()


@pytest.mark.parametrize("stuck", [False, True])
def test_cancel_valves_off_and_stops_the_turbo(rig, stuck):
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    if stuck:
        rig.stuck.add("turbo_valve")
    rig.cancel_pump()
    thread.join(5)
    assert isinstance(out["error"], ChamberError)
    assert ("turbo_valve", "Close") in rig.log and rig.log[-1] == ("turbo", 0)
    status = rig.status()
    assert status["state"] == "cancelled" and bool(status["error"]) is stuck
    assert int(rig.chamber.vent_safe.get()) == 0
    with pytest.raises(ChamberError):
        rig.cancel_pump()


def test_cancel_is_refused_once_pumped(rig):
    release = threading.Event()
    rig._start_detector = lambda: release.wait(5)
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    rig.chamber.maxs.sim_put("6.0E-03")
    until(lambda: "detector" in rig.status()["step"])
    with pytest.raises(ChamberError, match="Too late"):
        rig.cancel_pump()
    release.set()
    thread.join(5)
    assert out == {"result": "pumped"}


@pytest.mark.parametrize("detector", [lambda: False, lambda: 1 / 0])
def test_detector_failure_only_warns(rig, detector, capsys):
    rig._start_detector = detector
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    rig.chamber.maxs.sim_put("6.0E-03")
    thread.join(5)
    assert out == {"result": "pumped"}
    assert "DID NOT START" in rig.status()["warning"] and "DID NOT START" in capsys.readouterr().out
    rig.detector_started()  # by hand, afterwards
    assert rig.status()["warning"] is None and rig.status()["state"] == "pumped"
    rig.begin_experiment()


@pytest.mark.parametrize("valve", ["waxs_saxs_valve", "upstream_valve"])
@pytest.mark.parametrize("side", ["us_ok", "ds_ok"])
def test_the_valves_open_only_when_the_protection_allows_both_sides_of_both(rig, valve, side):
    signal = getattr(getattr(rig.chamber, valve), side)
    rig.limit = .2
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    rig.chamber.maxs.sim_put("2.0E-03")
    signal.sim_put(0)
    until(lambda: (rig.status() or {}).get("overdue"))
    assert thread.is_alive() and ("waxs_saxs_valve", "Open") not in rig.log
    assert f"Interlocked: {valve} {side[:2].upper()}." in rig.status()["error"]
    signal.sim_put(1)
    thread.join(5)
    assert out == {"result": "pumped"}


def test_a_bypassed_interlock_does_not_open_a_vented_chamber(rig):
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    for valve in ("waxs_saxs_valve", "upstream_valve"):
        for side in ("us_ok", "ds_ok"):
            getattr(getattr(rig.chamber, valve), side).sim_put(1)
    time.sleep(.1)
    assert thread.is_alive() and ("waxs_saxs_valve", "Open") not in rig.log
    rig.cancel_pump()
    thread.join(5)


def test_the_second_valve_waits_until_the_pressure_has_settled(rig):
    def burst(value, **kw):
        if value == 1:
            rig.chamber.upstream_valve.ds_ok.sim_put(0)
            threading.Timer(.3, lambda: rig.chamber.upstream_valve.ds_ok.sim_put(1)).start()
    rig.chamber.waxs_saxs_valve.open_cmd.subscribe(burst, run=False)
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    rig.chamber.maxs.sim_put("2.0E-03")
    until(lambda: ("waxs_saxs_valve", "Open") in rig.log)
    time.sleep(.15)
    assert ("upstream_valve", "Open") not in rig.log
    thread.join(5)
    assert out == {"result": "pumped"}


def test_a_release_that_does_not_last_opens_nothing(rig):
    rig.enable_pause = 30  # times pause: 0.3 s
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    rig.chamber.maxs.sim_put("2.0E-03")
    time.sleep(.1)
    rig.chamber.waxs_saxs_valve.us_ok.sim_put(0)
    time.sleep(.4)
    assert thread.is_alive() and ("waxs_saxs_valve", "Open") not in rig.log
    rig.chamber.waxs_saxs_valve.us_ok.sim_put(1)
    thread.join(5)
    assert out == {"result": "pumped"}


def test_the_detector_starts_only_when_the_safety_system_has_switched_it_on(rig):
    started = []
    rig._start_detector = lambda: started.append(1) or True
    rig.chamber.det_power_on.sim_put(0)
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    rig.chamber.maxs.sim_put("2.0E-03")
    until(lambda: "switches the WAXS detector on" in rig.status()["step"])
    with pytest.raises(ChamberError, match="switched the power"):
        rig.require_detector_power()
    time.sleep(.1)
    assert not started and rig.chamber.det_power.get() == 1
    rig.chamber.det_power_on.sim_put(1)
    thread.join(5)
    assert out == {"result": "pumped"} and started == [1] and rig.status()["warning"] is None
    rig.require_detector_power()


def test_a_detector_that_gets_no_power_is_reported_and_not_started(rig):
    started = []
    rig._start_detector, rig.settle_timeout = lambda: started.append(1), .1
    rig.chamber.det_power_on.sim_put(0)
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    rig.chamber.maxs.sim_put("2.0E-03")
    thread.join(5)
    assert out == {"result": "pumped"} and not started and "did not switch its power on" in rig.status()["warning"]


def test_staff_change_the_latch_point_in_the_vacuum_ioc(rig):
    latches = (rig.chamber.waxs_latch, rig.chamber.maxs_latch)
    assert rig.set_latch(.005) == .005  # in air nothing is latched
    assert [latch.torr.get() for latch in latches] == [.005, .01]  # gauge 9 keeps its own
    rig.chamber.waxs.sim_put("3.0E-03")
    rig.chamber.waxs_latch.status.sim_put(1)
    with pytest.raises(ChamberError, match="close the valves"):
        rig.set_latch(.0025)
    for wrong in (.001, .02, float("nan")):
        with pytest.raises(ChamberError, match="Choose"):
            rig.set_latch(wrong)
    rig.begin_experiment()
    with pytest.raises(ChamberError, match="Wait"):
        rig.set_latch(.007)
    rig.end_experiment()
    assert rig.set_latch(.007) == .007
    rig._store.data[CHAMBER_KEY] = json.dumps(dict(state="pumping"))
    with pytest.raises(ChamberError, match="Wait"):
        rig.set_latch(.005)
    assert [latch.torr.get() for latch in latches] == [.007, .01]


def test_a_latch_point_that_is_not_taken_is_reported(rig, monkeypatch):
    monkeypatch.setattr(rig.chamber.waxs_latch.torr, "put", lambda value: None)
    with pytest.raises(ChamberError, match="did not take"):
        rig.set_latch(.005)


def test_vent_returns_only_at_atmosphere(rig):
    rig.chamber.maxs.sim_put("5.0E-03")
    thread, out = start(rig.vent)
    until(lambda: waiting_for_pressure(rig))
    assert int(rig.chamber.vent_safe.get()) == 1 and thread.is_alive()
    with pytest.raises(ChamberError):
        rig.cancel_pump()
    with pytest.raises(ChamberError, match="already venting"):
        rig.pump()
    rig.chamber.maxs.sim_put(">1.0E+03")
    thread.join(5)
    assert out == {"result": "vented"} and rig.status()["state"] == "vented"


def test_gate_blocks_the_detector_but_not_other_plans(rig):
    RE = RunEngine({})
    pilatus = SynGauss("pilatus", motor, "motor", center=0, Imax=1, sigma=1)
    camera = SynGauss("camera", motor, "motor", center=0, Imax=1, sigma=1)
    install_experiment_gate(RE, rig, [pilatus])
    install_experiment_gate(RE, rig, [pilatus])
    assert len(RE.preprocessors) == 1
    thread, out = start(rig.pump)
    until(lambda: waiting_for_pressure(rig))
    cleaned, documents = [], []

    def experiment():
        try:
            yield from bp.count([pilatus])
        finally:
            cleaned.append(True)

    with pytest.raises(ChamberError, match="Experiments are blocked"):
        RE(experiment(), lambda name, doc: documents.append(name))
    assert cleaned == [True] and documents == []
    RE(bps.mv(motor, 1))
    RE(bp.count([camera]))
    rig.chamber.maxs.sim_put("6.0E-03")
    thread.join(5)
    RE(bp.count([pilatus]))


def test_pump_refuses_during_an_experiment(rig):
    RE = RunEngine({})
    pilatus = SynGauss("pilatus", motor, "motor", center=0, Imax=1, sigma=1)
    install_experiment_gate(RE, rig, [pilatus])
    refused = []

    def experiment():
        yield from bps.stage(pilatus)
        try:
            rig.pump()
        except ChamberError as exc:
            refused.append(str(exc))
        yield from bps.unstage(pilatus)

    RE(experiment())
    assert "using the Pilatus" in refused[0] and rig.log == [] and rig._experiment is False


def test_console_plan_waits_and_reports_errors(rig):
    RE = RunEngine({})
    threading.Timer(.3, lambda: rig.chamber.maxs.sim_put("6.0E-03")).start()
    RE(rig.as_plan(rig.pump))
    assert rig.status()["state"] == "pumped"
    with pytest.raises(ChamberError, match="Vent the chamber"):
        RE(rig.as_plan(rig.pump))


def test_another_session_is_seen_through_redis(rig):
    rig._store.data[CHAMBER_KEY] = json.dumps(dict(state="pumping", step="elsewhere"))
    for call in (rig.pump, rig.vent, rig.begin_experiment, rig.clear):
        with pytest.raises(ChamberError):
            call()
    with pytest.raises(ChamberError, match="this session"):
        rig.cancel_pump()


def test_status_survives_without_redis(rig):
    class Broken:
        def __getattr__(self, name):
            raise ConnectionError

    rig._store = Broken()
    rig.stuck.add("fvent_valve")
    with pytest.raises(ChamberError):
        rig.pump()
    assert rig.status()["state"] == "failed"
    with pytest.raises(ChamberError):
        rig.begin_experiment()


def test_stopping_the_console_plan_shuts_off_a_pump(rig):
    """What %stop does after Ctrl-C has paused %pump."""
    from bluesky.utils import RequestStop
    plan = rig.as_plan(rig.pump)
    next(plan)
    until(lambda: waiting_for_pressure(rig))
    with pytest.raises(RequestStop):
        plan.throw(RequestStop())
    until(lambda: rig.status()["state"] == "cancelled")
    assert ("turbo_valve", "Close") in rig.log and rig.log[-1] == ("turbo", 0)


def test_stopping_the_console_plan_does_not_interrupt_a_vent(rig):
    from bluesky.utils import RequestStop
    rig.chamber.maxs.sim_put("5.0E-03")
    plan = rig.as_plan(rig.vent)
    next(plan)
    until(lambda: waiting_for_pressure(rig))
    with pytest.raises(RequestStop):
        plan.throw(RequestStop())
    assert rig.status()["state"] == "venting"
    rig.chamber.maxs.sim_put("7.5E+02")
    until(lambda: rig.status()["state"] == "vented")


def test_queued_pump_returns_at_once_and_leaves_the_engine_free(rig):
    engine = RunEngine({})
    engine(rig.start_plan(rig.pump))
    assert engine.state == "idle" and rig.status()["state"] == "pumping"
    engine(bps.mv(motor, 1))
    rig.chamber.maxs.sim_put("1.0E-03")
    until(lambda: rig.status()["state"] == "pumped")


def test_queued_pump_reports_a_refusal(rig):
    rig.chamber.maxs.sim_put("1.0E-03")
    with pytest.raises(ChamberError, match="Vent the chamber"):
        RunEngine({})(rig.start_plan(rig.pump))
