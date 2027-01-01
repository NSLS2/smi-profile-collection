"""Pump and vent the WAXS chamber without holding the RunEngine.

:class:`ChamberControl` runs the sequence in ordinary blocking code, so QueueServer can start it with
``function_execute(..., run_in_background=True)`` and keep running sample moves and camera
snapshots meanwhile. :func:`install_experiment_gate` refuses plans that use the Pilatus detectors
until the chamber is ready. Progress is published to Redis (``swaxsstatus:chamber``, db 3) for
Finch; see ``docs/GUI_REDIS_FLAGS.md``.
"""

import datetime
import json
import os
import socket
import threading
import time

import bluesky.plan_stubs as bps
import bluesky.preprocessors as bpp

from smi_beamline.devices import _context as _seam
from smi_beamline.devices.waxschamber import gauge_torr

CHAMBER_KEY = "swaxsstatus:chamber"
ACTIVE = ("pumping", "venting")
BLOCKING = (*ACTIVE, "cancelled", "failed")
LATCH_TORR = (2e-3, 9.9e-3)
GATE_VALVES = ("waxs_saxs_valve", "upstream_valve")


class ChamberError(RuntimeError):
    """The chamber request was refused, or the sequence failed."""


class _Cancelled(Exception):
    pass


class ChamberControl:
    """Pump, vent, cancel and report. One sequence at a time."""

    limit = 20 * 60  # s until a sequence is reported as overdue; it is still watched after that
    vented_torr = 700
    must_be_vented_torr = 500
    valve_timeout = 15
    settle_timeout = 300
    enable_pause = 3.0  # s from a release by the equipment protection to the first command
    poll = 1.0
    publish_every = 5
    ttl = 30
    pause = 1.0  # multiplies the settling times; tests shorten it

    def __init__(self, chamber, *, start_detector=None, status_store=None):
        self.chamber = chamber
        self._start_detector = start_detector
        self._store = status_store
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._cancellable = False
        self._doc = None
        self._began = None
        self._experiment = False

    # --- status -----------------------------------------------------------------------------
    def _client(self):
        return self._store if self._store is not None else _seam.get_status_store()

    def status(self):
        """Return the last published state, or ``None``. Includes other sessions' sequences."""
        try:
            raw = self._client().get(CHAMBER_KEY)
            if raw is not None:
                return json.loads(raw)
        except Exception:
            pass  # no Redis: this session's own record is the best available
        with self._lock:
            return dict(self._doc) if self._doc else None

    def _interlocked(self, *names):
        """The sides of these gate valves that the equipment protection does not allow to open. Unreadable counts as not."""
        found = []
        for name in names:
            for side in ("us", "ds"):
                try:
                    ok = getattr(getattr(self.chamber, name), side + "_ok").get() == 1
                except Exception:
                    ok = False
                if not ok:
                    found.append(f"{name} {side.upper()}")
        return found

    def _may_open(self, pressure):
        # The gauge as well: a bypassed interlock must not open a vented chamber to the beamline.
        return not self._interlocked(*GATE_VALVES) and pressure <= self.chamber.maxs_latch.torr.get()

    def _pressure_text(self):
        """The gauge as shown to people: a below-range reading is a limit, not a value."""
        try:
            text = str(self.chamber.maxs.get()).strip()
            value = gauge_torr(text)
        except Exception:
            return "unreadable"
        limit = "< " if text.startswith("LO") else "> " if text.startswith(">") else ""
        return f"{limit}{value:.3g} torr"

    def _pressure(self):
        try:
            return gauge_torr(self.chamber.maxs.get())
        except Exception:
            return None

    def _publish(self, **changes):
        with self._lock:
            self._doc.update(changes, updated=datetime.datetime.now().isoformat())
            active = self._doc["state"] in ACTIVE
            if active:
                self._doc.update(pressure_torr=self._pressure(), pressure_text=self._pressure_text(),
                                 elapsed_s=round(time.monotonic() - self._began))
            self._doc["can_cancel"] = active and self._cancellable
            text = json.dumps(self._doc)
            try:
                if active:
                    self._client().setex(CHAMBER_KEY, self.ttl, text)
                else:
                    self._client().set(CHAMBER_KEY, text)
            except Exception:
                pass  # display only; the gate falls back to this session's record

    def _step(self, text):
        print(f"Chamber: {text}")
        self._publish(step=text)

    # --- experiments and sequences exclude each other -----------------------------------------
    def begin_experiment(self):
        """Called before a Pilatus detector is used; raise unless the chamber is ready."""
        with self._lock:
            now = self.status() or {}
            if now.get("state") in BLOCKING:
                raise ChamberError(
                    f"Experiments are blocked: chamber {now['state']} ({now.get('step')}). "
                    + (now.get("error") or "Sample moves and camera snapshots still work."))
            self._experiment = True

    def end_experiment(self):
        self._experiment = False

    def _run(self, state, ready_state, sequence):
        with self._lock:
            now = self.status() or {}
            if now.get("state") in ACTIVE:
                raise ChamberError(f"The chamber is already {now['state']}")
            if self._experiment:
                raise ChamberError(f"Not {state}: a plan is using the Pilatus detectors")
            if state == "pumping":
                pressure = gauge_torr(self.chamber.maxs.get())
                if pressure < self.must_be_vented_torr:
                    raise ChamberError(f"Vent the chamber completely before pumping "
                                       f"(now {pressure:.3g} torr)")
            self._cancel.clear()
            self._cancellable = state == "pumping"
            self._began = time.monotonic()
            self._doc = dict(state=state, step="starting", overdue=False, error=None, warning=None,
                             started=datetime.datetime.now().isoformat(), limit_s=self.limit,
                             host=socket.gethostname(), pid=os.getpid())
            self._publish()
        done = threading.Event()

        def heartbeat():
            while not done.wait(self.publish_every):
                self._publish()

        beat = threading.Thread(target=heartbeat, name="chamber-status", daemon=True)
        beat.start()
        try:
            warning = sequence()
        except _Cancelled:
            final = self._shut_off_turbo()
        except Exception as exc:
            final = dict(state="failed", error=f"{type(exc).__name__}: {exc}")
        else:
            final = dict(state=ready_state, step="done", overdue=False, error=None, warning=warning)
        done.set()
        beat.join()
        self._publish(**final)
        if final["state"] != ready_state:
            raise ChamberError(f"Chamber {final['state']}: {final.get('error') or final['step']}")
        return final["state"]

    # --- building blocks --------------------------------------------------------------------
    def _wait(self, seconds):
        if self._cancellable:
            if self._cancel.wait(seconds):
                raise _Cancelled
        else:
            time.sleep(seconds)

    def _move(self, word, *names):
        """Open or close valves together, pressing again until each one confirms."""
        self._step(f"{'opening' if word == 'Open' else 'closing'} {', '.join(names)}")
        valves = {n: getattr(self.chamber, n) for n in names}
        opening = word == "Open"
        deadline, press_at = time.monotonic() + self.valve_timeout, 0
        while True:
            waiting = {n: v for n, v in valves.items()
                       if v.status.get() != (v.open_val if opening else v.close_val)}
            if not waiting:
                return
            now = time.monotonic()
            if now > deadline:
                raise ChamberError(f"{', '.join(waiting)} did not {word.lower()} "
                                   f"within {self.valve_timeout:g} s")
            if now >= press_at:
                for v in waiting.values():
                    (v.open_cmd if opening else v.close_cmd).put(v.cmd_actuate_val)
                press_at = now + 2
            self._wait(min(0.2, self.poll))

    def _wait_for_pressure(self, reached, goal):
        self._step(f"waiting for {goal}")
        while True:
            pressure = self._pressure()  # None while the gauge is unreadable: keep waiting
            if pressure is not None and reached(pressure):
                return
            if not self._doc["overdue"] and time.monotonic() - self._began > self.limit:
                shut = self._interlocked(*GATE_VALVES) if reached == self._may_open else []
                error = (f"Still waiting for {goal} after {self.limit / 60:.0f} min "
                         f"(now {'unreadable' if pressure is None else f'{pressure:.3g} torr'}). "
                         f"{'Interlocked: ' + ', '.join(shut) + '. ' if shut else ''}Nothing was changed; still watching.")
                print(f"\n*** CHAMBER OVERDUE: {error} ***\n")
                self._publish(overdue=True, error=error)
            self._wait(self.poll)

    def _shut_off_turbo(self):
        """Cancelled pump: valve off the turbo and stop it, even if the valve does not confirm."""
        self._cancellable = False
        error = None
        try:
            self._move("Close", "turbo_valve")
        except Exception as exc:
            error = f"Turbo stopped, but its valve is not confirmed closed: {exc}"
        self.chamber.turbo_enable.put(0)
        return dict(state="cancelled", step="turbo off", error=error)

    # --- the sequences ------------------------------------------------------------------------
    def pump(self, start_waxs=True):
        """Pump the vented chamber, open it to the beamline and start the WAXS detector."""
        c = self.chamber

        def sequence():
            self._move("Close", "fvent_valve", "air_valve", "N2_valve")
            self._move("Close", "svent_valve")
            self._wait(1 * self.pause)
            self._move("Open", "turbo_cooling_valve")
            self._wait(0.5 * self.pause)
            self._step("starting the turbo and detector power")
            c.turbo_enable.put(1)
            c.det_power.put(1)
            self._wait(5 * self.pause)
            self._move("Open", "turbo_valve")
            while True:
                self._wait_for_pressure(self._may_open, "both gate valves to be allowed to open")
                self._wait(self.enable_pause * self.pause)
                if not self._interlocked(*GATE_VALVES):
                    break
            with self._lock:  # a cancel either lands before this or is refused
                if self._cancel.is_set():
                    raise _Cancelled
                self._cancellable = False
            self._move("Open", "waxs_saxs_valve")
            self._wait(5 * self.pause)
            deadline = time.monotonic() + self.settle_timeout  # opening the first one can lift the pressure for a while
            while self._interlocked("upstream_valve") and time.monotonic() < deadline:
                self._wait(self.poll)
                if not self._interlocked("upstream_valve"):
                    self._wait(self.enable_pause * self.pause)
            self._move("Open", "upstream_valve")
            return self._start_waxs() if start_waxs and self._start_detector else None

        return self._run("pumping", "pumped", sequence)

    def _start_waxs(self):
        try:
            self._wait_for_detector_power()
            self._step("starting the WAXS detector")
            if self._start_detector():
                return None
            reason = "it did not report ready"
        except Exception as exc:
            reason = f"{type(exc).__name__}: {exc}"
        warning = f"WAXS DETECTOR DID NOT START ({reason}). Start it again before using it: button in Finch, or startWAXS."
        print(f"\n{'*' * 70}\n*** {warning}\n{'*' * 70}\n")
        return warning

    def _wait_for_detector_power(self):
        power = self.chamber.det_power_on
        if power.get() != 1:
            self._step("waiting until the safety system switches the WAXS detector on")
            self.chamber.det_power.put(1)  # the command at the start of the pump-down came while it was not allowed
            deadline = time.monotonic() + self.settle_timeout
            while power.get() != 1:
                if time.monotonic() > deadline:
                    raise ChamberError(f"the safety system did not switch its power on within {self.settle_timeout:g} s")
                self._wait(self.poll)
        self._wait(self.enable_pause * self.pause)

    def require_detector_power(self):
        """Before the detector is started by hand."""
        if self.chamber.det_power_on.get() != 1:
            raise ChamberError("The safety system has switched the power of the WAXS detector off. It comes on with the vacuum")

    def vent(self):
        """Start the automatic bleed and return once the chamber is at atmosphere."""
        def sequence():
            self._step("starting the automatic bleed")
            self.chamber.vent_safe.put(1)
            self._wait_for_pressure(lambda p: p >= self.vented_torr, f"{self.vented_torr} torr")

        return self._run("venting", "vented", sequence)

    def cancel_pump(self):
        """Ask the running pump to valve off and stop the turbo. It does not vent."""
        with self._lock:
            if not (self._doc and self._doc["state"] == "pumping"):
                raise ChamberError("No pump started from this session is running")
            if not self._cancellable:
                raise ChamberError("Too late to cancel: the chamber is pumped and being opened to "
                                   "the beamline")
            self._cancel.set()
        return "Cancelling: closing the turbo valve and stopping the turbo"

    def clear(self):
        """Staff: allow experiments again after a failed or cancelled sequence."""
        with self._lock:
            if (self.status() or {}).get("state") in ACTIVE:
                raise ChamberError("A chamber sequence is running")
            self._doc = dict(state="cleared", step="cleared by staff", error=None)
            self._publish()

    def detector_started(self):
        """The WAXS detector was started by hand: the warning of the pump-down is settled."""
        with self._lock:
            now = self.status() or {}
            if now.get("warning") and now.get("state") not in ACTIVE:
                self._doc = dict(now, warning=None)
                self._publish()

    def set_latch(self, torr):
        """Staff: the pressure below which the WAXS gauge (7) latches, in the vacuum IOC. The valves depend on this latch too."""
        torr = float(torr)
        if not LATCH_TORR[0] <= torr <= LATCH_TORR[1]:
            raise ChamberError(f"Choose {LATCH_TORR[0]:g} to {LATCH_TORR[1]:g} torr")
        with self._lock:
            if self._experiment or (self.status() or {}).get("state") in ACTIVE:
                raise ChamberError("Wait until the scan, the pumping or the venting has ended")
            latch, pressure = self.chamber.waxs_latch, gauge_torr(self.chamber.waxs.get())
            if latch.status.get() == 1 and pressure > torr:
                raise ChamberError(f"The WAXS gauge reads {pressure:.2g} torr. Below that its latch could open and close the valves")
            latch.torr.put(torr)
            deadline = time.monotonic() + self.valve_timeout
            while abs((read := latch.torr.get()) - torr) > .02 * torr:
                if time.monotonic() > deadline:
                    raise ChamberError(f"The vacuum IOC did not take {torr:g} torr. It now has {read:g}")
                time.sleep(min(.2, self.poll))
            return torr

    def start_plan(self, function, **kwargs):
        """Start a sequence from a queued plan and return once it is under way, or was refused.

        The RunEngine is then free, so sample moves work while the chamber pumps or vents. Later
        problems are published like those of a background function.
        """
        outcome, before = {}, self._doc

        def target():
            try:
                function(**kwargs)
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=target, name="chamber-sequence", daemon=True)
        thread.start()
        while thread.is_alive() and self._doc is before:
            yield from bps.sleep(min(0.2, self.poll))
        if self._doc is before:
            thread.join()
            raise outcome.get("error") or ChamberError("The chamber sequence did not start")

    def as_plan(self, function, **kwargs):
        """Run a sequence from a plan, for the console. Aborting the plan cancels a pump."""
        outcome = {}

        def target():
            try:
                outcome["result"] = function(**kwargs)
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=target, name="chamber-sequence", daemon=True)
        thread.start()
        try:
            while thread.is_alive():
                yield from bps.sleep(min(1, self.poll))
        except BaseException:
            if self._cancellable:
                self._cancel.set()
            raise
        if "error" in outcome:
            raise outcome["error"]
        return outcome["result"]


def install_experiment_gate(RE, control, detectors):
    """Refuse any plan that uses one of ``detectors`` while the chamber is not ready."""
    RE.preprocessors[:] = [p for p in RE.preprocessors if not getattr(p, "_smi_chamber_gate", False)]

    def refuse(exc):
        raise exc
        yield  # pragma: no cover - makes this a plan, so the refused plan can clean up

    def check(msg):
        if msg.command in ("stage", "trigger", "kickoff"):
            root = getattr(msg.obj, "root", msg.obj)
            if any(root is d for d in detectors):
                try:
                    control.begin_experiment()
                except ChamberError as exc:
                    return refuse(exc), None
        return None, None

    def finished():
        control.end_experiment()
        yield from bps.null()

    def gate(plan):
        return (yield from bpp.finalize_wrapper(bpp.plan_mutator(plan, check), finished()))

    gate._smi_chamber_gate = True
    RE.preprocessors.append(gate)
    return gate
