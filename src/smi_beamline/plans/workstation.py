"""Single-device QueueServer controls for the first smi-acquire commissioning slice."""

import asyncio
import copy
import functools
import math
import time

from bluesky import plan_stubs as bps, preprocessors as bpp
from bluesky.utils import FailedPause, RequestStop, RunEngineControlException
from bluesky_queueserver import parameter_annotation_decorator


# Below and above this energy (eV) the beamline needs different mirror settings.
MIRROR_CHANGE_EV = 4000


def _target(*aliases):
    # Let QueueServer validate the device against its allowed list and translate
    # the wire name to the worker's existing object before calling the plan.
    return parameter_annotation_decorator({'parameters': {'device': {
        'annotation': 'Target', 'devices': {'Target': list(aliases)},
    }}})


def workstation_surface(namespace):
    """Expose only bindings the device factory actually loaded; create no PVs."""
    surface = {}
    axes = {}
    for alias, attr in [('x', 'x'), ('y', 'y'), ('z', 'z'), ('th', 'th'), ('chi', 'ch')]:
        motor = getattr(namespace.get('piezo'), attr, None)
        if motor is not None:
            axes['sample_piezo_' + alias] = motor
    for attr in ('x', 'y', 'z', 'theta', 'chi', 'phi'):
        motor = getattr(namespace.get('stage'), attr, None)
        if motor is not None:
            axes['stage_' + attr] = motor

    absolute = dict(axes)
    waxs = namespace.get('waxs')
    if callable(getattr(waxs, 'set', None)):
        absolute['waxs'] = waxs
    arc = getattr(waxs, 'arc', None)
    if arc is not None:
        absolute['waxs_arc'] = arc
    if namespace.get('energy') is not None:
        absolute['energy'] = namespace['energy']
    attenuation = namespace.get('attenuation')
    if attenuation is not None:
        absolute['attenuation'] = attenuation
    exposure = None
    if namespace.get('OAV') is not None:
        exposure = namespace['OAV'].cam.acquire_time
        absolute['oav_acquire_time'] = exposure
    exposures = [exposure]
    if namespace.get('OAV2') is not None:
        exposures.append(namespace['OAV2'].cam.acquire_time)
        absolute['oav2_acquire_time'] = exposures[-1]

    if absolute:
        @_target(*absolute)
        def mv(device, value: float):
            """Set exposure (s), a sample axis, WAXS angle (deg), energy (eV), or attenuation (1/T).

            For WAXS, ``waxs`` coordinates the arc and beamstop X; ``waxs_arc`` moves only the arc.
            Energy stays on its side of 4 keV; ``move_energy`` (staff) has no such check.
            """
            if not any(device is target for target in absolute.values()) or not math.isfinite(value):
                raise ValueError('Expected an approved absolute target and finite value')
            if any(device is e for e in exposures if e is not None) and not .0001 <= value <= 2:
                raise ValueError('Expected camera exposure in [0.0001, 2] seconds')
            if device is attenuation and value < 1:
                raise ValueError('Expected attenuation factor >= 1 (1/transmission)')
            if device is absolute.get('energy'):
                now = float((yield from bps.rd(getattr(device, 'energy', device))))
                if (not math.isfinite(now) or value == MIRROR_CHANGE_EV
                        or (value > MIRROR_CHANGE_EV) != (now > MIRROR_CHANGE_EV)):
                    raise ValueError(f'Moving from {now:.0f} to {value:.0f} eV crosses 4 keV, which needs '
                                     'mirror changes. Ask beamline staff')
            yield from bps.mv(device, value)

        surface.update(absolute, mv=mv)

    if axes:

        @_target(*axes)
        def mvr(device, delta: float):
            """Jog one sample stage or piezo axis in native motor units."""
            if not any(device is axis for axis in axes.values()) or not math.isfinite(delta):
                raise ValueError('Expected a configured sample axis and finite displacement')
            yield from bps.mvr(device, delta)

        surface['mvr'] = mvr
    def reviewed(prefix, second, x0, y0, dx, dy, limit, tolerance, units):
        plane = 'X' + second.upper()
        if not all(map(math.isfinite, (x0, y0, dx, dy))) or max(abs(dx), abs(dy)) > limit:
            raise ValueError(f'{plane} move limited to {limit:,} {units} per axis')
        moves = []
        for axis, origin, delta in (('x', x0, dx), (second, y0, dy)):
            motor = axes[prefix + axis]
            now = float((yield from bps.rd(motor)))
            # Clients preview from the motor record. A lab-frame axis differs from it whenever the
            # stage is tilted, so compare the real motor and move the lab axis by the displacement.
            real = getattr(getattr(motor, 'parent', None), axis + '_real', None)
            seen = now if real is None else float((yield from bps.rd(real)))
            if not math.isclose(seen, origin, abs_tol=tolerance, rel_tol=0):
                raise ValueError(f'Stage moved since preview; no {plane} move issued')
            target = now + delta
            motor.check_value(target)
            moves.extend((motor, target))
        yield from bps.mv(*moves)

    if {'sample_piezo_x', 'sample_piezo_y'} <= axes.keys():
        def move_piezo_xy(x0: float, y0: float, dx: float, dy: float):
            """Move piezo X and Y to a reviewed target (um); reject a stale origin."""
            yield from reviewed('sample_piezo_', 'y', x0, y0, dx, dy, 10_000, .1, 'um')
        surface['move_piezo_xy'] = move_piezo_xy
    if {'stage_x', 'stage_y'} <= axes.keys():
        def move_huber_xy(x0: float, y0: float, dx: float, dy: float):
            """Move Huber X and Y to a reviewed target (mm); reject a stale origin."""
            yield from reviewed('stage_', 'y', x0, y0, dx, dy, 10, .002, 'mm')
        surface['move_huber_xy'] = move_huber_xy
    if {'sample_piezo_x', 'sample_piezo_z'} <= axes.keys():
        def move_piezo_xz(x0: float, z0: float, dx: float, dz: float):
            """Move piezo X and Z to a target reviewed on the top-down camera (um)."""
            yield from reviewed('sample_piezo_', 'z', x0, z0, dx, dz, 10_000, .1, 'um')
        surface['move_piezo_xz'] = move_piezo_xz
    if {'stage_x', 'stage_z'} <= axes.keys():
        def move_huber_xz(x0: float, z0: float, dx: float, dz: float):
            """Move Huber X and Z to a target reviewed on the top-down camera (mm)."""
            yield from reviewed('stage_', 'z', x0, z0, dx, dz, 10, .002, 'mm')
        surface['move_huber_xz'] = move_huber_xz
    return surface


def stages_surface(namespace):
    """Both sample stages in one move, to absolute positions as the motor records show them."""
    piezo, stage = namespace.get('piezo'), namespace.get('stage')
    if piezo is None or stage is None:
        return {}
    axes = {'piezo_' + a: getattr(piezo, attr, None) for a, attr in (('x', 'x'), ('y', 'y'), ('z', 'z'), ('th', 'th'), ('chi', 'ch'))}
    axes.update({'stage_' + a: getattr(stage, a + '_real', None) or getattr(stage, a, None) for a in ('x', 'y', 'z', 'theta', 'chi', 'phi')})

    def move_stages(positions: dict):
        """Move piezo axes (um, deg) and Huber axes (mm, deg) together, such as ``{"piezo_x": 100, "stage_y": 1.5}``.

        The Huber goes by its real motors, as saved positions do. All limits are checked before the first move.
        """
        if not isinstance(positions, dict) or not positions:
            raise ValueError('Expected positions by axis')
        moves = []
        for name, value in positions.items():
            motor = axes.get(name)
            if motor is None or isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f'Expected a sample axis and a finite position, not {name}: {value}')
            motor.check_value(value)
            moves += [motor, value]
        yield from bps.mv(*moves)

    return dict(move_stages=move_stages)


SLITS = ('wbs', 'ssa', 'cslit', 'eslit', 'hfmslit', 'vfmslit', 'dsa')


def slit_surface(namespace):
    """Staff: one slit axis to the position chosen in an alignment scan. Only the axes that were loaded."""
    axes = {f'{slit}.{attr}': getattr(namespace[slit], attr) for slit in SLITS if namespace.get(slit) is not None
            for attr in namespace[slit].component_names}
    if not axes:
        return {}

    @_target(*axes)
    def move_slit(device, value: float):
        """Staff: move one slit axis, such as ``wbs.h``, to ``value`` (mm). Finch keeps it inside the scan it was read from."""
        if not any(device is axis for axis in axes.values()) or not math.isfinite(value):
            raise ValueError('Expected a slit axis and a finite position')
        yield from bps.mv(device, value)

    return dict(move_slit=move_slit)


# What proposal_swap writes, one key at a time.
PROPOSAL_KEYS = ('data_session', 'username', 'start_datetime', 'tiled_access_tags', 'cycle', 'proposal')


def switch_proposal(engine, data_session, swap, tries=3, wait=5):
    """Run the checked ``proposal_swap`` completely or not at all.

    The facility API fails now and then, which must not end a night's queue, so other errors than a
    refused login are tried again. A failure part way would leave data going to the new proposal
    with the old one's details, so everything is put back first.
    """
    number = data_session.removeprefix('pass-')
    before = {k: engine.md[k] for k in PROPOSAL_KEYS if k in engine.md}
    for left in reversed(range(tries)):
        try:
            swap(number)
            details = engine.md.get('proposal') or {}
            if engine.md.get('data_session') != data_session or str(details.get('proposal_id')) != number:
                raise RuntimeError('the switch was incomplete')
            return
        except Exception as exc:
            for k in PROPOSAL_KEYS:
                if k in before:
                    engine.md[k] = before[k]
                elif k in engine.md:
                    del engine.md[k]
            if not left or type(exc).__name__ == 'AuthorizationError':
                raise ValueError(f'Could not switch to {data_session}, so nothing was moved or measured: {exc}') from exc
        time.sleep(wait)


def saved_axes(piezo, stage, sample, pos):
    """(motor, target, name) for every axis saved with a sample.

    Clients save the motor records of the Huber. Its lab axes differ from them when the stage is tilted, and
    would be worked out from angles that are still moving, so the real motors go back to their own positions.
    """
    found = [(getattr(piezo, a), getattr(pos, 'piezo_' + a), 'piezo_' + a) for a in ('x', 'y', 'z')]
    found.append((getattr(piezo, 'th', None), pos.piezo_th, 'piezo_th'))
    found.append((getattr(piezo, 'ch', None), sample.md.get('capture_piezo_chi'), 'piezo_chi'))
    found += [(getattr(stage, f'{a}_real', None) or getattr(stage, a), getattr(pos, 'stage_' + a), 'stage_' + a)
              for a in ('x', 'y', 'z', 'theta', 'chi', 'phi')]
    return [f for i, f in enumerate(found) if i < 3 or (f[0] is not None and f[1] is not None)]


# Surface alignments that Finch offers, each called with the angle of the reflected beam.
ALIGNMENTS = ('alignment_gisaxs', 'quickalign_gisaxs', 'alignement_gisaxs_doblestack', 'alignement_gisaxs_hex')
# All motors of the Huber: a tilted stage moves several of them for one step in height or angle.
ALIGNED_AXES = ('piezo_y', 'piezo_th', *(f'stage_{a}' for a in ('x', 'y', 'z', 'theta', 'chi', 'phi')))


def place_of(sample):
    """The numbers of a saved position. Clients compare them the same way."""
    return {k: v for k, v in sample.runnable_position().to_dict().items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def alignment_of(sample_mapping, sample):
    """The stored alignment of a sample, unless its position was changed or somebody asked for a new one since.

    Taking a bar off and putting it back keeps it: the holders sit on a kinematic mount.
    """
    found = sample_mapping.get('aligned:' + sample.id) or {}
    asked = max(sample_mapping.get(f'align_again:{key}') or 0 for key in (sample.holder_id, sample.id))  # written by clients
    return found if found.get('place') == place_of(sample) and (found.get('at') or 0) >= asked else {}


def only_if_aligned(acquire, sample_mapping):
    """``acquire_from_spec`` that skips a sample whose surface could not be aligned, when the spec says ``if_aligned``.

    Its incidence angle would be unknown. The step ends normally without a run, so the queue goes on.
    """
    @functools.wraps(acquire)
    def acquire_from_spec(spec):
        if spec.get('if_aligned'):
            from smi_plans import SampleStore
            sample = SampleStore(sample_mapping).get_sample((spec.get('md') or {}).get('sample_id'))
            if not alignment_of(sample_mapping, sample).get('ok'):
                print(f'Not measured: the surface of {sample.name} is not aligned')
                yield from bps.null()
                return
        return (yield from acquire(spec))
    first, *rest = (acquire.__doc__ or '').split('\n')
    # Clients see only the first line, and look there for what a worker can do.
    acquire_from_spec.__doc__ = '\n'.join([f'{first} Skips with ``if_aligned``.', *rest])
    return acquire_from_spec


def sample_loading_surface(namespace, sample_mapping, engine=None, swap=None, routines=None, recover=None, heat=None, acquire=None,
                           stay=None, known=None):
    """Worker adapter for smi_plans: IDs in queue items, resolved Sample in the plan."""
    def load_sample(holder_id: str, sample_id: str, updated: float, max_step_um: float, proposal: str = ''):
        """Restore piezo and Huber to where a sample was saved, on an already-mounted holder; no exchange or sample edits.

        The stages are stacked, so a position is both: X, Y, Z and the angles of each. A Huber axis or an angle that was
        not saved stays where it is. A later ``align_sample`` replaces the height and the incidence angle.

        A sample filed under another proposal first makes that one active, for this and later runs.
        ``proposal`` (such as ``pass-123456``) states the one the client checked.
        """
        from smi_beamline.plans.direct_beam import refuse_sample_move
        yield from refuse_sample_move()
        find_sample(holder_id, sample_id, updated, max_step_um, proposal)
        if recover is not None:
            yield from recover()  # an alignment that was cut off may have left the beamstop out
        return (yield from go_there(holder_id, sample_id, updated, max_step_um, proposal))

    def find_sample(holder_id, sample_id, updated, max_step_um, proposal=''):
        from smi_plans import SampleStore
        if sample_mapping.get('schema_version') != 1:
            raise ValueError('Uninitialized or unsupported shared sample store')
        store = SampleStore(sample_mapping)
        mag = store.magazine()
        if mag.measurement_holder_id != holder_id or holder_id not in mag.holder_ids:
            raise ValueError('Selected holder is not the recorded measurement holder')
        s = store.get_sample(sample_id)
        if (s.id != sample_id or s.holder_id != holder_id or s.id not in store.get_holder(holder_id).sample_ids
                or s.updated != updated):
            raise ValueError('Sample changed; refresh before loading')
        if proposal and proposal != (s.md.get('proposal') or ''):
            raise ValueError('The proposal of this sample changed; refresh before loading')
        return s

    def go_there(holder_id, sample_id, updated, max_step_um, proposal=''):
        s = find_sample(holder_id, sample_id, updated, max_step_um, proposal)
        pos = copy.copy(s.runnable_position())  # refined first, otherwise nominal, just as in goto_sample
        if pos.frame != 'lab' or not math.isfinite(max_step_um) or max_step_um <= 0:
            raise ValueError('Need an absolute lab position and positive piezo travel cap')
        for name, value in (alignment_of(sample_mapping, s).get('axes') or {}).items():
            if name in ALIGNED_AXES:
                setattr(pos, name, value)
        own = s.md.get('proposal') or ''
        moves = []
        for motor, target, name in saved_axes(namespace['piezo'], namespace['stage'], s, pos):
            current = float((yield from bps.rd(motor)))
            if (target is None or not math.isfinite(target) or not math.isfinite(current)
                    or (name in ('piezo_x', 'piezo_y', 'piezo_z') and abs(target-current) > max_step_um)):
                raise ValueError(f'Missing or out-of-range {name} target; no move issued')
            motor.check_value(target)  # all limits before anything moves
            moves += [motor, target]
        if own and engine is not None and engine.md.get('data_session') != own:
            errors = []

            def switch():
                try:
                    switch_proposal(engine, own, swap)
                except Exception as exc:
                    errors.append(exc)

            # Slow requests to the facility API stay off the RunEngine's own loop.
            yield from bps.wait_for([lambda: asyncio.to_thread(switch)])
            if errors:
                raise errors[0]
        yield from bps.mv(*moves)  # both stages together
        return s

    def here(motor):
        """Where a motor is, read directly: a read by message answers 0 when the ring is lost at that moment."""
        position = getattr(motor, 'position', None)
        return float(motor.get() if position is None else position)

    def real_axes():
        found = {}
        for name in ALIGNED_AXES:
            stack, axis = name.split('_')
            device = namespace.get(stack)
            motor = getattr(device, axis + '_real', None) or getattr(device, axis, None)
            if motor is not None:
                found[name] = here(motor)
        return found

    halfway = {}  # films done by an ``align_samples`` that was cut off, for when it runs again

    def align_samples(holder_id: str, samples: list, max_step_um: float, routine: str, angle: float, go_on: bool = True,
                      keep_arc: bool = True, temperature: float = None, soak: float = 0., heater: str = 'linkam'):
        """Align one film after another, each ``[id, updated, proposal]``, with the beamstop out until the last is done.

        For each it goes there as ``load_sample`` does, aligns its surface to the beam and keeps height and angle with it.
        The result is stored beside the sample, not in it, so queue items made before stay valid; saving a new position
        or asking for a new alignment discards it. However this ends, also when somebody stops it, the beamstop goes
        back in and the attenuation and, with ``keep_arc``, the WAXS arc return to what they were. After a failure a
        film goes back to where it was; a stopped plan runs again when the queue starts, without the films it had done.
        With ``go_on`` the others continue after a failure, the stored result names its scans, and scans with
        ``if_aligned`` leave that film out. With ``temperature`` (C) the ``heater`` goes there first and waits ``soak`` s.
        """
        if routine not in routines:
            raise ValueError(f'Unknown alignment {routine}')
        if not 0.02 <= angle <= 2:
            raise ValueError('The angle for the alignment must be between 0.02 and 2 degrees')
        if temperature is not None and heat is None:
            raise ValueError('No heating stage is available')
        if not samples:
            raise ValueError('No samples to align')
        films = [(holder_id, i, updated, max_step_um, *more) for i, updated, *more in samples]
        key = repr((films, routine, angle, temperature))
        done = halfway.pop(key, set())
        # All are looked up before the first moves, so that a changed list is refused at once.
        for load in films:
            find_sample(*load)
        yield from load_sample(*films[0])
        yield from recover(required=True)  # nothing starts unless the beamstop is known to be in
        if temperature is not None:
            yield from heat(temperature, soak, heater)
        attenuation, waxs = namespace.get('attenuation'), namespace.get('waxs')
        factor = attenuation.read_state()['attenuation_factor'] if attenuation is not None else 1
        arc = here(waxs.arc) if waxs is not None else None

        def arm():
            # With its beamstop. It may not stand between 10 and 14 degrees, so from there it does not return.
            if keep_arc and arc is not None and not 10 <= arc <= 14 and abs(here(waxs.arc) - arc) > .01:
                yield from bps.mv(waxs, arc)

        def back():
            if stay is not None:
                stay(False)
            yield from recover(always=True, first=arm)
            if factor > 1.001:
                yield from bps.mv(attenuation, factor)

        def one(load, first):
            sample_id = load[1]
            s = find_sample(*load)
            if sample_id in done and alignment_of(sample_mapping, s).get('ok'):
                return
            if not first:
                yield from go_there(*load)
            start, before, runs = real_axes(), alignment_of(sample_mapping, s), []
            result = dict(place=place_of(s), routine=routine, angle=angle)

            def note(name, doc):
                runs.append(dict(uid=doc['uid'], scan_id=doc.get('scan_id'), motors=list(doc.get('motors') or [])))

            def failed(problem):
                sample_mapping['aligned:' + sample_id] = dict(result, ok=False, axes=before.get('axes'), at=time.time(), problem=problem[:300], runs=runs)

            try:
                yield from bpp.subs_wrapper(bpp.inject_md_wrapper(routines[routine](angle), dict(
                    purpose='alignment', sample_id=sample_id, holder_id=holder_id)), {'start': [note]})
            except (RequestStop, RunEngineControlException, FailedPause):
                failed('stopped')
                raise
            except Exception as exc:
                failed(str(exc) or type(exc).__name__)
                if known is not None:
                    known()  # stops the queue if the beamstop is neither in nor out
                yield from go_there(*load)
                if not go_on:
                    raise
                print(f'The alignment of {s.name} failed: {exc}')
                return
            # Only what the alignment moved, so that other axes keep following the saved position.
            moved = {k: v for k, v in real_axes().items() if abs(v - start[k]) > (.01 if k == 'piezo_y' else 1e-4)}
            sample_mapping['aligned:' + sample_id] = dict(result, ok=True, axes={**(before.get('axes') or {}), **moved}, at=time.time(), runs=runs)
            done.add(sample_id)

        def each():
            if stay is not None and len(films) > 1:
                stay(True)  # changing to measuring and back costs more than an alignment
            for n, load in enumerate(films):
                yield from one(load, n == 0)

        try:
            yield from bpp.finalize_wrapper(each(), back)
        except RequestStop as exc:
            # A stopped plan counts as done, and the next one would measure samples half aligned.
            halfway[key] = done
            raise RuntimeError('The alignment was stopped. It runs again when the queue starts') from exc
        except BaseException:
            halfway[key] = done
            raise
        finally:
            if stay is not None:
                stay(False)

    def align_sample(holder_id: str, sample_id: str, updated: float, max_step_um: float, routine: str, angle: float,
                     proposal: str = '', go_on: bool = True, keep_arc: bool = True, temperature: float = None, soak: float = 0.,
                     heater: str = 'linkam'):
        """Align the surface of one film and keep the result, as ``align_samples`` does for several."""
        yield from align_samples(holder_id, [[sample_id, updated, proposal]], max_step_um, routine, angle, go_on, keep_arc,
                                 temperature, soak, heater)

    if not {'piezo', 'stage'} <= namespace.keys():
        return {}
    # Without the way back to measuring, a failed alignment would leave the beamstop out.
    routines = {name: plan for name, plan in (routines or {}).items() if name in ALIGNMENTS and recover}
    aligned = {'align_sample': align_sample, 'align_samples': align_samples, **({'acquire_from_spec': only_if_aligned(acquire, sample_mapping)} if acquire else {})}
    return {'load_sample': load_sample, **(aligned if routines else {}), **stages_surface(namespace)}
