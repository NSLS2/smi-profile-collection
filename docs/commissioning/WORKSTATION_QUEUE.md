# SMI workstation QueueServer controls

The worker exports two single-target plans and top-level aliases. These are
references to objects created by the profile factory, not new PV connections.
Aliases allow the camera setting to be listed without expanding all detector
components. The terminal namespace is unchanged.

| Plan | Allowed device argument | Existing object | Value |
| --- | --- | --- | --- |
| `mv` | `oav_acquire_time` | `OAV.cam.acquire_time` (on-axis SAM camera) | Absolute exposure, 0.0001–2 s |
| `mv`, `mvr` | `sample_piezo_x`, `_y`, `_z` (same prefix) | `piezo.x`, `.y`, `.z` | Absolute position or relative displacement, µm |
| `mv`, `mvr` | `sample_piezo_th`, `sample_piezo_chi` | `piezo.th`, `.ch` | Absolute angle or relative jog, degrees |
| `mv`, `mvr` | `stage_x`, `stage_y`, `stage_z` | `stage.x`, `.y`, `.z` | Absolute lab position or relative jog, mm |
| `mv`, `mvr` | `stage_theta`, `stage_chi`, `stage_phi` | `stage.theta`, `.chi`, `.phi` | Absolute lab angle or relative jog, degrees |
| `mv` | `waxs_arc` | `waxs.arc` | Absolute WAXS angle, degrees |
| `mv` | `energy` | `energy` | Absolute photon energy, eV; same coordinated device as `move_energy` |

Run `python -m pytest tests/sim/test_workstation_queue.py` in the profile test environment
for offline QueueServer introspection, permission filtering, device-name resolution
and execution on in-memory signals. This does not load the operational startup file.

After review and deployment to the **worker**, refresh the manager's effective
permissions and its plan/device inventory using the site's normal idle-worker
procedure. In the ws1 monitor verify `mv`, `mvr` and their configured targets under
**Queue & Console → Capabilities**. A missing device factory group means its
alias and plan will be absent; inspect the worker startup report. Changing only
the workstation checkout or its CLI flags cannot register a worker plan.

For the first trial enable only `--exposure-device oav_acquire_time` with the
verified SAM camera config. Note the current direct readback; after a small
change check both completed history (by item UID) and the fresh readback, then
restore the original exposure and check again. The app's relative-jog step
and units must be selected separately after checking the installed axis, its
direction, limits and available travel. No step size is prescribed here.

### Reviewed piezo XY move

For a reviewed on-axis camera move the worker exposes `move_piezo_xy(x0, y0,
dx, dy)` when both `piezo.x` and `.y` are loaded. All values are native µm.
One queue item checks both starting coordinates, the 10,000 µm per-axis hard
limit on requested displacement, and both motor targets before yielding one
grouped `bps.mv`. The corresponding `move_huber_xy(x0, y0, dx, dy)` uses
Huber X/Y in mm and limits displacement to 10 mm per axis. Its starting
coordinates are the real motor readbacks (2 µm allowed for jitter), and the lab axes move by the
displacement, so it also works on a tilted stage. Neither moves Z or rotations.

### Bookmark positioning

Bookmark editing stays in the existing shared `swaxssamples` db=2 namespace.
`load_holder()` reads holder membership; it is not a holder transfer plan. The
worker's `load_sample(holder_id, sample_id, updated, max_step_um, proposal='')` resolves a
`Sample` by stable ID using `SampleStore(samplestore)`. It moves the piezo
and the Huber together to where the sample was saved, refined before nominal: X, Y, Z and the
angles of both, the Huber by its real motors. Axes that were not saved stay. All motor limits
are checked before anything moves; there is no other limit on the Huber. Named
arguments or JSON positional args are sufficient; no Python objects on the wire.
The worker refuses a stale version, mismatched measurement holder, non-lab frame,
incomplete XYZ or excessive per-axis displacement before issuing motion. The
caller must verify the actual mount; a stored ID is not physical confirmation.
If the sample record names a proposal (`md['proposal']`, such as `pass-123456`)
and another one is active, the plan runs `proposal_swap` before it moves. That
checks the present login again. API failures are tried three times; if the switch
does not succeed the old proposal is kept, nothing moves and the queue stops. The
new proposal stays active afterwards. A client that passes `proposal` is refused
if the record names another one.
The plan does not exchange holders, change the active pointer or configure other
run metadata. Existing `smi_plans` measurement plans that already hold a `Sample`
continue to use `goto_sample` directly; there is no second positioning algorithm.

### User controls

Defined in `plans/user_controls.py` and `instances/pilatus.py`; both `primary` and `gui` may use them.

| Name | Kind | Effect |
| --- | --- | --- |
| `shopen`, `shclose` | plan | Photon shutter with the DCM feedback; waits its turn in the queue |
| `shutter_close_now` | function, background | Feedback off, then close, also during a scan. Fails if closing is not confirmed |
| `shutter_open_now` | function, background | Open, then feedback on. Only with the RunEngine idle or paused |
| `move_stages(positions)` | plan | Piezo and Huber axes together to absolute positions, `{"piezo_x": 100, "stage_y": 1.5}` |
| `move_slit(device, value)` | plan, `primary` only | Staff: one slit axis, such as `wbs.h`, from the Alignment page |
| `direct_beam_open(confirmed, by)` | function, background | Staff: hold the **fast** shutter open. Needs `confirmed=True` (YAG in, or beamline safe) and an idle RunEngine |
| `direct_beam_renew`, `direct_beam_close` | function, background | 30 more minutes; close and end the mode, at any time |
| `direct_beam_clear(seen_closed)` | function, background | End the mode after looking at the shutter, when its readback is dead |
| `start_pump`, `start_vent` | plan | Start the chamber sequence and return, so sample moves keep working |
| `linkam_set(temperature, rate)`, `linkam_off` | plan | Set C and C/min and heat, without waiting; or stop |
| `camera_snapshot(label, md)` | plan | One run with a picture from each sample camera |
| `move_piezo_xz`, `move_huber_xz` | plan | As the XY moves below, for the top-down camera |
| `mv` with `oav2_acquire_time` | plan | Top-down camera exposure, 0.0001-2 s |
| `project_set` | function | Project name for later runs |

While the fast shutter is held open (`plans/direct_beam.py`), plans that use the Pilatus detectors and `load_sample` are
refused, also from the console; manual piezo and Huber moves are not. The mode is the Redis key `swaxsstatus:direct_beam` (db 3),
which Finch and Phoebus read and Phoebus also writes. The worker closes the shutter 30 minutes after the last confirmation.
No worker, no automatic closing: a worker that starts later catches up.

Queue `start_pump` or `start_vent` together with the instruction that stops the queue after it:

```json
[{"item_type": "plan", "name": "start_vent"}, {"item_type": "instruction", "name": "queue_stop"}]
```

QueueServer does not know that a sequence started this way is still running. Do not close the worker
environment before `chamber_status` reports `pumped` or `vented`: closing it ends the sequence.

`mv` refuses an energy on the other side of 4 keV. `move_energy` (`primary` only) does not.
