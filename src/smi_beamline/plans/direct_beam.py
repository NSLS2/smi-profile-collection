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
    """The mode as this session knows it.

    The end is kept here on a clock of its own, so that neither a slow or lost Redis nor the clock of another computer
    can keep the shutter open for longer.
    """

    def __init__(self, store, shutter, engine, *, clock=time.time, ticks=time.monotonic, poll=2, wait=5):
        self.store, self.shutter, self.engine = store, shutter, engine
        self.clock, self.ticks, self.poll, self.wait = clock, ticks, poll, wait
        self.lock = threading.RLock()
        self.doc, self.seen, self.end = None, 0, 0  # the last known mode, when it was first seen, when it ends here
        self.stop = threading.Event()

    def _note(self, doc):
        """Remember a mode, and work out its end when it is new or was renewed."""
        old, self.doc = self.doc, doc
        if doc.get('active') is not True:
            return
        begun = not (old and old.get('active') is True)
        if begun:
            self.seen = self.ticks()
        if begun or doc.get('until') != old.get('until'):
            until, since = (v if isinstance(v, (int, float)) else 0 for v in (doc.get('until'), doc.get('since')))
            # One that this session finds at its start may be old: its own end counts. One that appears while we watch
            # counts from now, whatever the clock of the computer that wrote it says.
            left = until - (self.clock() if old is None else since)
            self.end = self.ticks() + max(0, min(MINUTES * 60, left))

    def read(self):
        """The recorded mode. If Redis fails or has lost the record, the last known one still counts."""
        try:
            value = self.store.get(KEY)
            doc = json.loads(value) if value else None
        except Exception:
            return self.doc or {}
        if doc is None and self.doc and self.doc.get('active') is True:
            return self.doc
        self._note(doc or {})
        return self.doc

    def write(self, **doc):
        self._note(doc)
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

    def _over(self):
        self.write(active=False, since=self.clock(), until=0, by='', problem='')

    def close(self):
        """Close the fast shutter, then end the mode. Allowed at any time, and pressed before anything is waited for."""
        self.shutter.close_cpt.put(1)
        with self.lock:
            try:
                self._press(self.shutter.close_cpt, 'NOT OPEN')
            except Exception as exc:
                doc = self.doc or self.read()
                if doc.get('active'):
                    try:
                        self.write(**dict(doc, problem=f'The fast shutter did not close: {exc}'))
                    except Exception:
                        pass
                raise
            self._over()
        return 'closed'

    def clear(self, seen_closed=False):
        """End the mode when the shutter has no usable readback, after somebody has looked at the shutter."""
        if seen_closed is not True:
            raise RuntimeError('Look at the shutter first, and confirm that it is closed')
        self.shutter.close_cpt.put(1)
        with self.lock:
            if self.shutter.read_state() == 'OPEN':
                raise RuntimeError('The fast shutter reads open')
            self._over()
        return 'ended'

    def check(self):
        """One look: close when the time is up, and end the mode if the shutter was closed elsewhere."""
        with self.lock:
            if self.doc and self.doc.get('active') is True and self.ticks() >= self.end:
                self.read()  # it may just have been renewed; with a lost Redis this returns what is known
                if self.ticks() >= self.end:
                    return self.close()
            if self.read().get('active') is not True:
                return
            if self.ticks() >= self.end:
                self.close()
            elif self.ticks() > self.seen + GRACE and self.shutter.read_state() == 'NOT OPEN':
                self._over()
            elif self.store.get(KEY) is None:
                self.write(**self.doc)  # Redis lost it, and the shutter is open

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
        # Also a plan that starts the camera itself, without a trigger.
        if msg.command in ('stage', 'trigger', 'kickoff') or (msg.command == 'set' and str(getattr(msg.obj, 'name', '')).endswith('_acquire')):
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

    def direct_beam_clear(seen_closed: bool = False):
        """Staff: end the mode when the readback is dead, after looking at the shutter."""
        return control.clear(seen_closed)

    return dict(direct_beam_open=direct_beam_open, direct_beam_renew=direct_beam_renew, direct_beam_close=direct_beam_close,
                direct_beam_clear=direct_beam_clear)
