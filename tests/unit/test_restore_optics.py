"""The queued snapshot restore repeats every review check before anything moves."""
from types import SimpleNamespace

import pytest
from bluesky import RunEngine

from smi_beamline.plans import beam_snapshot
from smi_beamline.plans.energy_move_preprocessor import install_energy_move_preprocessor
from smi_beamline.plans.restore_optics import restore_optics_surface, snapshot_functions
from test_beam_snapshot import _namespace


@pytest.fixture
def rig():
    ns = _namespace()
    for motor in beam_snapshot._motor_registry(ns).values():
        motor.limits, motor.moving = (-1000.0, 1000.0), False
    for dev in ("hfm_voltage", "vfm_voltage"):
        ns[dev].channel_states = lambda dev=ns[dev]: [getattr(dev, f"ch{i}_status").get() for i in range(16)]
        ns[dev].validate_voltages = lambda v: v
    store = ns["mdsave"]
    saved = beam_snapshot.save_beam_position_snapshot("good", namespace=ns, store=store)
    plan = restore_optics_surface(ns, store)["restore_optics"]
    ns["hfm"].x.user_readback.put(9.0)
    ns["hfm"].x.user_setpoint.put(9.0)

    def restore(names=("hfm.x",), created=saved["created"], **changed):
        values = {i["name"]: i["readback"] for i in saved["items"]}
        return RunEngine({})(plan("good", created, {**{n: values[n] for n in names}, **changed}))

    return SimpleNamespace(ns=ns, store=store, saved=saved, restore=restore, plan=plan)


def untouched(ns):
    return ns["hfm"].x.user_setpoint.get() == 9.0 and ns["ph_shutter"].get() == "Open"


def test_restores_only_the_selected_setting_and_leaves_beam_off(rig):
    rig.ns["vfm"].x.user_setpoint.put(7.0)
    rig.restore()
    assert rig.ns["hfm"].x.user_setpoint.get() == 0 and rig.ns["vfm"].x.user_setpoint.get() == 7.0
    assert rig.ns["ph_shutter"].get() == "Close"
    assert rig.ns["energy"].pitch_feedback_disabled.get() == "1"


@pytest.mark.parametrize("change,reason", [
    (lambda m: m.user_offset.put(.1), "offset has changed"),
    (lambda m: m.motor_egu.put("um"), "units have changed"),
    (lambda m: setattr(m, "moving", True), "is moving"),
    (lambda m: setattr(m, "limits", (1.0, 5.0)), "outside"),
    (lambda m: setattr(m, "limits", (0.0, 0.0)), "outside"),
    (lambda m: setattr(m, "prefix", "OTHER"), "different motor"),
])
def test_a_changed_motor_is_refused_before_the_shutter_closes(rig, change, reason):
    change(rig.ns["hfm"].x)
    with pytest.raises(ValueError, match=reason):
        rig.restore()
    assert untouched(rig.ns)


def test_changed_review_is_refused(rig):
    for call, reason in ((lambda: rig.restore(created="earlier"), "replaced"),
                         (lambda: rig.restore(**{"hfm.x": 1.0}), "differs from the reviewed"),
                         (lambda: rig.restore(**{"hfm.x": float("nan")}), "differs"),
                         (lambda: rig.restore(names=(), **{"nope.x": 1.0}), "not in the snapshot"),
                         (lambda: rig.restore(names=("energy.bragg",)), "comparison only"),
                         (lambda: rig.restore(names=()), "No settings")):
        with pytest.raises(ValueError, match=reason):
            call()
    rig.store.clear()
    with pytest.raises(ValueError, match="no longer exists"):
        rig.restore()
    assert untouched(rig.ns)


def test_one_bad_setting_stops_the_whole_selection(rig):
    rig.ns["vfm"].x.moving = True
    with pytest.raises(ValueError, match="vfm.x is moving"):
        rig.restore(names=("hfm.x", "vfm.x"))
    assert untouched(rig.ns)


def test_bimorph_needs_all_channels_on(rig):
    mirror = rig.ns["hfm_voltage"]
    mirror.ch2.put(50.0)
    mirror.ch9_status.put("Busy")
    with pytest.raises(ValueError, match="all 16 channels"):
        rig.restore(names=("hfm_voltage.ch2",))
    mirror.ch9_status.put("On")
    rig.restore(names=("hfm_voltage.ch2",))
    assert mirror.ch2.get() == 2.0


def test_energy_uses_real_axes_not_the_feedback_following_move(rig):
    energy = rig.ns["energy"]
    from ophyd import Signal
    energy.enabledcmgap, energy.enableivu = Signal(name="g", value=True), Signal(name="i", value=True)
    energy.harmonic = Signal(name="harmonic", value=1)
    energy.PseudoPosition = lambda energy: SimpleNamespace(energy=energy)
    energy.forward = lambda p: SimpleNamespace(bragg=11.0, dcmgap=12.0, ivugap=13.0)
    energy._harmonic_and_gap = lambda e: (5, 13.0)
    energy.energy.readback.put(5000.0)
    RE = RunEngine({})
    install_energy_move_preprocessor(RE, energy)
    messages = []
    RE.msg_hook = messages.append
    values = {i["name"]: i["readback"] for i in rig.saved["items"]}
    RE(rig.plan("good", rig.saved["created"], {"energy.energy": values["energy.energy"]}))
    moved = [m.obj for m in messages if m.command == "set"]
    assert energy not in moved and energy.bragg in moved and energy.ivugap in moved
    assert energy.pitch_feedback_disabled.get() == "1" and energy.bragg.user_setpoint.get() == 11.0


def test_save_reports_unreadable_settings_and_never_replaces(rig):
    class Offline:
        def get(self):
            raise TimeoutError
    rig.ns["wbs"].h.user_readback = Offline()
    save = snapshot_functions(rig.ns, rig.store)["snapshot_save"]
    result = save("  new focus ", " 16.1 keV ")
    assert result["name"] == "new focus" and result["unreadable"] == ["wbs.h"]
    index = rig.store[beam_snapshot.SNAPSHOT_INDEX_KEY]
    assert index["new focus"]["note"] == "16.1 keV" and index["new focus"]["created"] == result["created"]
    before = dict(rig.store)
    for name in ("new focus", "good", "", "index", "a\nb", "x" * 81):
        with pytest.raises(ValueError):
            save(name)
    assert rig.store == before


def test_remove_needs_the_reviewed_snapshot_and_keeps_a_copy(rig):
    remove = snapshot_functions(rig.ns, rig.store)["snapshot_remove"]
    for name, created in (("good", "earlier"), ("nope", "x"), ("index", "x")):
        with pytest.raises(ValueError):
            remove(name, created)
    record = rig.store["beam_position_snapshots:good"]
    remove("good", rig.saved["created"])
    assert "good" not in rig.store[beam_snapshot.SNAPSHOT_INDEX_KEY]
    assert "beam_position_snapshots:good" not in rig.store
    assert rig.store["removed_beam_position_snapshots:good:" + rig.saved["created"]] == record
