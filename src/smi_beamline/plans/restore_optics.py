"""QueueServer access to beam-position snapshots: restore, save and remove.

The operator reviews the saved values on a client screen; every check is repeated here, on the
worker, just before anything moves. The moves are those of
:func:`~smi_beamline.plans.beam_snapshot.restore_beam_position_snapshot`: DCM feedback goes off and
the photon shutter closes first, and both stay that way. Energy is restored on its real axes, so
the managed (feedback-following) energy move is never used.
"""

import math

from smi_beamline.plans.beam_snapshot import (
    SNAPSHOT_INDEX_KEY, _bimorph_registry, _motor_registry, _num, _restorable, _signal_registry,
    _snapshot_key, restore_beam_position_snapshot, save_beam_position_snapshot)

REMOVED_KEY = "removed_beam_position_snapshots:{}:{}"  # name, created


def _require(condition, reason):
    if not condition:
        raise ValueError(f"Nothing was moved. {reason}")


def _check_motor(label, motor, target):
    low, high = motor.limits
    _require(not motor.moving, f"{label} is moving")
    _require(low < high and low <= target <= high, f"{label}: {target:g} is outside {low:g} to {high:g}")


def reviewed_record(namespace, store, name, created, targets):
    """Return the snapshot limited to ``targets``; raise if anything differs from the review."""
    _require(isinstance(targets, dict) and targets, "No settings were selected")
    try:
        record = dict(store[_snapshot_key(name)])
    except KeyError:
        _require(False, f"Snapshot {name!r} no longer exists")
    _require(record.get("beamline") == "smi" and record.get("snapshot_name") == name
             and record.get("created") == created, f"Snapshot {name!r} was replaced after the review")
    items = [dict(item) for item in record["items"] if item["name"] in targets]
    _require(sorted(item["name"] for item in items) == sorted(targets),
             "Some selected settings are not in the snapshot")

    motors, bimorphs = _motor_registry(namespace), _bimorph_registry(namespace)
    signals = {row[0] for row in _signal_registry(namespace)}
    voltages = {}
    for item in items:
        label, target, saved = item["name"], targets[item["name"]], item["readback"]
        _require(_restorable(item), f"{label} is for comparison only")
        _require(all(type(v) in (int, float) and math.isfinite(v) for v in (target, saved))
                 and math.isclose(target, saved, rel_tol=1e-9, abs_tol=1e-12),
                 f"{label}: the saved value differs from the reviewed one")
        if label in motors:
            motor = motors[label]
            _require(item["pv"] == motor.prefix, f"{label}: saved from a different motor")
            _require(item["units"] == motor.motor_egu.get(), f"{label}: units have changed")
            _require(item["offset"] == motor.user_offset.get(),
                     f"{label}: the motor offset has changed since the snapshot")
            _check_motor(label, motor, target)
        elif label == "energy.energy":
            energy = namespace["energy"]
            real = energy.forward(energy.PseudoPosition(energy=float(target)))
            _check_motor("energy.bragg", energy.bragg, real.bragg)
            if energy.enabledcmgap.get():
                _check_motor("energy.dcmgap", energy.dcmgap, real.dcmgap)
        elif label not in signals:
            device, channel = label.split(".")
            _require(device in bimorphs and channel == f"ch{item['channel']}", f"{label} is unknown")
            voltages.setdefault(device, {})[item["channel"]] = float(target)
    for device, wanted in voltages.items():
        mirror = bimorphs[device]
        _require(all(str(s).casefold() == "on" for s in mirror.channel_states()),
                 f"{device}: all 16 channels must be On")
        outputs = list(mirror.read_outputs())
        for channel, target in wanted.items():
            outputs[channel] = target
        mirror.validate_voltages(outputs)
    record["items"] = items
    return record


def restore_optics_surface(namespace, store):
    """Bind the plan to the worker's devices and snapshot store."""
    def restore_optics(name: str, created: str, targets: dict):
        """Restore the reviewed ``targets`` (setting name: saved value) of one snapshot.

        Leaves DCM feedback off and the photon shutter closed, also after a failure.
        """
        record = reviewed_record(namespace, store, name, created, targets)
        rows = yield from restore_beam_position_snapshot(
            record, namespace=namespace, names=list(targets), dry_run=False)
        return rows

    return {"restore_optics": restore_optics}


def snapshot_functions(namespace, store):
    """Functions for ``function_execute(..., run_in_background=True)``; they move nothing."""
    def snapshot_save(name, note=""):
        """Save the current settings under a new name; report the ones that could not be read."""
        name = str(name).strip()
        if not 0 < len(name) <= 80 or not name.isprintable() or name == "index":
            raise ValueError("Use a name of 1 to 80 printable characters")
        if _snapshot_key(name) in store:
            raise ValueError(f"A snapshot named {name!r} already exists")
        saved = save_beam_position_snapshot(
            name, note=str(note).strip() or None, namespace=namespace, store=store)
        return {"name": name, "created": saved["created"],
                "unreadable": [i["name"] for i in saved["items"] if _num(i["readback"]) is None]}

    def snapshot_remove(name, created):
        """Take one snapshot off the list. A copy stays in the store for staff to recover."""
        key = _snapshot_key(name)
        if name == "index" or key not in store:
            raise ValueError(f"There is no snapshot named {name!r}")
        record = dict(store[key])
        if record.get("created") != created:
            raise ValueError(f"Snapshot {name!r} was replaced; reload the list")
        store[REMOVED_KEY.format(name, created)] = record
        store[SNAPSHOT_INDEX_KEY] = {k: v for k, v in dict(store.get(SNAPSHOT_INDEX_KEY, {})).items()
                                     if k != name}
        del store[key]
        return {"removed": name}

    return {"snapshot_save": snapshot_save, "snapshot_remove": snapshot_remove}
