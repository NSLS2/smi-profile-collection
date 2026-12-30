"""Direct beam mode: the fast shutter held open by hand, for beamline staff who align on a YAG screen.

The mode is one key in the RunEngine status store (Redis db 3), so the worker, Finch and Phoebus agree:
``{"active", "since", "until", "by", "problem"}``, times in unix seconds. Whoever sets it, the worker

* refuses SAXS and WAXS detectors and ``load_sample`` while it is active, also from the console;
* closes the shutter at ``until``, 30 minutes after the last confirmation;
* ends the mode if the shutter was closed some other way.
"""

import json
import threading
import time

from bluesky import plan_stubs as bps
from bluesky import preprocessors as bpp

KEY = 'swaxsstatus:direct_beam'
MINUTES = 30
GRACE = 10  # seconds between recording the mode and the shutter reading open
REFUSED = 'The fast shutter is held open by hand (direct beam mode). Close it first'

current = None  # the control of this session, for load_sample


class DirectBeam:
    def __init__(self, store, shutter, engine, *, clock=time.time, poll=2, wait=5):
        self.store, self.shutter, self.engine = store, shutter, engine
        self.clock, self.poll, self.wait = clock, poll, wait
        self.lock = threading.RLock()
        self.doc = {}  # the last known mode, for when Redis cannot be reached
        self.stop = threading.Event()

    def read(self):
        """The recorded mode; the last known one if Redis fails, so that a forgotten shutter still closes."""
        try:
            value = self.store.get(KEY)
            self.doc = json.loads(value) if value else {}
        except Exception:
            pass
        return self.doc

    def write(self, **doc):
        self.doc = doc
        self.store.set(KEY, json.dumps(doc))

    @property
    def active(self):
        return self.read().get('active') is True

    def _press(self, command, wanted):
        command.put(1)
        deadline = time.monotonic() + self.wait
        while (state := self.shutter.read_state()) != wanted:
            if time.monotonic() > deadline:
                raise RuntimeError(f'The fast shutter reads {state}, not {wanted}')
            time.sleep(.1)

    def open(self, confirmed=False, by='console'):
        """Open the fast shutter. ``confirmed``: staff say that the YAG is in, or the beamline is safe."""
        if confirmed is not True:
            raise RuntimeError('Confirm that the YAG is in, or that the beamline is safe for the direct beam')
        if self.engine.state != 'idle':
            raise RuntimeError('Stop the scan before opening the fast shutter by hand')
        with self.lock:
            now = self.clock()
            self.write(active=True, since=now, until=now + MINUTES * 60, by=by, problem='')  # recorded before it opens
            try:
                self._press(self.shutter.open_cpt, 'OPEN')
            except Exception:
                self.close()
                raise
        return self.doc

    def renew(self):
        """Another 30 minutes."""
        with self.lock:
            doc = self.read()
            if doc.get('active') is not True:
                raise RuntimeError('The fast shutter is not held open by hand')
            self.write(**dict(doc, until=self.clock() + MINUTES * 60))
        return self.doc

    def close(self):
        """Close the fast shutter, then end the mode. Allowed at any time."""
        with self.lock:
            try:
                self._press(self.shutter.close_cpt, 'NOT OPEN')
            except Exception as exc:
                doc = self.read()
                if doc.get('active'):
                    try:
                        self.write(**dict(doc, problem=f'The fast shutter did not close: {exc}'))
                    except Exception:
                        pass
                raise
            self.write(active=False, since=self.clock(), until=0, by='', problem='')
        return 'closed'

    def check(self):
        """One look: close when the time is up, and end the mode if the shutter was closed elsewhere."""
        with self.lock:
            doc, now = self.read(), self.clock()
            if doc.get('active') is not True:
                return
            until = doc.get('until')
            if not isinstance(until, (int, float)) or now >= until:
                self.close()
            elif now > doc.get('since', 0) + GRACE and self.shutter.read_state() == 'NOT OPEN':
                self.write(active=False, since=now, until=0, by='', problem='')

    def watch(self):
        while not self.stop.wait(self.poll):
            try:
                self.check()
            except Exception:
                pass  # the reason is in the recorded mode; try again


def install_gate(RE, control, detectors):
    """Refuse any plan that uses one of ``detectors`` while the fast shutter is held open."""
    RE.preprocessors[:] = [p for p in RE.preprocessors if not getattr(p, '_smi_direct_beam_gate', False)]

    def refuse():
        raise RuntimeError(REFUSED)
        yield  # pragma: no cover - makes this a plan, so the refused plan can clean up

    def look(msg):
        if msg.command in ('stage', 'trigger', 'kickoff'):
            root = getattr(msg.obj, 'root', msg.obj)
            if any(root is d for d in detectors) and control.active:
                return refuse(), None
        return None, None

    def gate(plan):
        return (yield from bpp.plan_mutator(plan, look))

    gate._smi_direct_beam_gate = True
    RE.preprocessors.append(gate)


def refuse_sample_move():
    """For ``load_sample``: a plan that stops while the fast shutter is held open."""
    if current is not None and current.active:
        raise RuntimeError(REFUSED)
    yield from bps.null()


def direct_beam_surface(namespace, RE, store, detectors):
    """The worker functions, the gate and the watch. Nothing without the shutter or Redis."""
    global current
    if current is not None:
        current.stop.set()
        current = None
    shutter = namespace.get('fs')
    if shutter is None or store is None:
        return {}
    control = current = DirectBeam(store, shutter, RE)
    install_gate(RE, control, detectors)
    threading.Thread(target=control.watch, name='direct-beam', daemon=True).start()

    def direct_beam_open(confirmed: bool = False, by: str = 'console'):
        """Staff: hold the fast shutter open for the direct beam, at most 30 minutes. Refused while a plan runs."""
        return control.open(confirmed, by)

    def direct_beam_renew():
        """Staff: 30 more minutes of direct beam."""
        return control.renew()

    def direct_beam_close():
        """Close the fast shutter and end the direct beam mode. Allowed at any time."""
        return control.close()

    return dict(direct_beam_open=direct_beam_open, direct_beam_renew=direct_beam_renew, direct_beam_close=direct_beam_close)
