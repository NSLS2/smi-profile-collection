"""QueueServer plans and functions behind the user controls in Finch.

Each surface uses only devices the factory loaded; a missing device leaves its controls out.
"""

import math
import threading
import time

from bluesky import plan_stubs as bps
from bluesky.utils import RequestStop


def shutter_functions(namespace, RE):
    """Photon shutter during a scan.

    ``shopen`` and ``shclose`` are plans, so they wait for the running plan. These are functions:
    call them with ``run_in_background=True``, also while a plan runs or is paused.
    """
    shutter, energy = namespace.get('ph_shutter'), namespace.get('energy')
    if shutter is None or energy is None:
        return {}
    feedback = (energy.pitch_feedback_disabled, energy.roll_feedback_disabled)

    def press(command, wanted, word, *, timeout=15, again=3, poll=.2):
        deadline, press_at = time.monotonic() + timeout, 0
        while shutter.status.get() != wanted:
            now = time.monotonic()
            if now > deadline:
                raise RuntimeError(f'The photon shutter did not {word} within {timeout} s')
            if now >= press_at:
                command.put(shutter.cmd_actuate_val)
                press_at = now + again
            time.sleep(poll)

    def shutter_close_now(settle: float = 3):
        """Turn the DCM feedback off, then close the photon shutter. Allowed at any time."""
        try:
            for signal in feedback:
                signal.put('1')
            time.sleep(settle)
        finally:  # close even if the feedback cannot be written
            press(shutter.close_cmd, shutter.close_val, 'close')
        return 'closed'

    def shutter_open_now():
        """Open the photon shutter, then turn the DCM feedback on. Refused while a plan is running."""
        if RE.state not in ('idle', 'paused'):
            raise RuntimeError('Pause the scan before opening the photon shutter')
        press(shutter.open_cmd, shutter.open_val, 'open')
        for signal in feedback:
            signal.put('0')
        return 'open'

    return dict(shutter_close_now=shutter_close_now, shutter_open_now=shutter_open_now)


def linkam_plans(namespace):
    """Set the Linkam stage and return at once; the stage ramps by itself."""
    linkam = namespace.get('LThermal')
    if linkam is None:
        return {}

    def linkam_set(temperature: float, rate: float):
        """Heat or cool to ``temperature`` (C) at ``rate`` (C/min). Does not wait for it."""
        if not math.isfinite(temperature) or not math.isfinite(rate) or rate <= 0:
            raise ValueError('Expected a finite temperature and a positive rate')
        now = yield from bps.rd(linkam.temperature_current)
        if not math.isfinite(float(now)):
            raise ValueError('The Linkam does not report a temperature. Check that it is connected and on')
        yield from bps.mv(linkam.temperature_rate_setpoint, rate)
        yield from bps.mv(linkam.temperature_setpoint, temperature)
        yield from bps.mv(linkam.cmd, 1)

    def linkam_off():
        """Stop heating or cooling."""
        yield from bps.mv(linkam.cmd, 0)

    return dict(linkam_set=linkam_set, linkam_off=linkam_off)


def lakeshore_plans(namespace):
    """The same for the Lakeshore stage, whose ramp is set at the controller."""
    lakeshore = namespace.get('ls')
    if lakeshore is None:
        return {}

    def lakeshore_set(temperature: float):
        """Heat or cool the Lakeshore stage to ``temperature`` (C). Does not wait for it."""
        if not math.isfinite(temperature):
            raise ValueError('Expected a finite temperature')
        now = yield from bps.rd(lakeshore.input_A_celsius)
        if not -273 < float(now) < 1000:
            raise ValueError('The Lakeshore does not report a temperature. Check that its sensor is connected')
        yield from lakeshore.output1.mv_temp(temperature + 273.15)
        yield from bps.mv(lakeshore.output1.status, 1 if temperature < 50 else 3)

    def lakeshore_off():
        """Turn the output of the Lakeshore stage off."""
        yield from lakeshore.output1.turn_off()

    return dict(lakeshore_set=lakeshore_set, lakeshore_off=lakeshore_off)


def go_signal():
    """A plan that waits for somebody, and the function that lets it go on."""
    pressed, waiting = threading.Event(), threading.Event()

    def wait_for_go(message: str = '', timeout_s: float = None):
        """Wait until somebody presses Go, such as after starting their own equipment. ``message`` says what for.

        With ``timeout_s`` it goes on by itself after that many seconds, not counting a pause.
        """
        if timeout_s is not None and not (math.isfinite(timeout_s) and timeout_s >= 0):
            raise ValueError('Expected a time limit in seconds, or none')
        waited = 0.
        pressed.clear()
        waiting.set()
        try:
            while not pressed.is_set() and not (timeout_s and waited >= timeout_s):
                yield from bps.sleep(.1)  # can be paused and stopped
                waited += .1
        except RequestStop as exc:
            # A stopped plan counts as done, and the next one would start without the Go.
            raise RuntimeError('Stopped while waiting for Go. It waits again when the queue starts') from exc
        finally:
            waiting.clear()

    def go_now():
        """Let ``wait_for_go`` go on. Call it with run_in_background=True."""
        if not waiting.is_set():
            raise RuntimeError('Nothing is waiting for Go')
        pressed.set()
        return 'go'

    return dict(wait_for_go=wait_for_go, go_now=go_now)


def snapshot_plan(namespace):
    """One recorded picture from each sample camera."""
    cameras = [namespace[name] for name in ('OAV_writing', 'OAV2_writing') if namespace.get(name) is not None]
    if not cameras:
        return {}
    from smi_beamline.plans.oav_snapshot import oav_snapshot

    def camera_snapshot(label: str = 'snapshot', md: dict = None):
        """Save the on-axis and top-down camera images as one run. ``md`` may name the sample."""
        yield from oav_snapshot(cameras, label=label, md=md)

    return dict(camera_snapshot=camera_snapshot)


def user_controls_surface(namespace, RE):
    return {**shutter_functions(namespace, RE), **linkam_plans(namespace), **lakeshore_plans(namespace), **go_signal(),
            **snapshot_plan(namespace)}
