# Camera dock redesign — standardized driver interface + eval server

*v1.1, 2026-08-02. Supersedes the `CameraBase` Protocol in the pre-rebuild `camera_dock/base.py`.
Grounded in the 2026-08-01 six-subsystem study (Zelux driver, TSI SDK 0.0.8 surface, dualcam_fast
reference, webapp, parent DAQ, paused drivers), then amended by a four-lens adversarial design
review (SDK reality, web UX, concurrency, DAQ contract/scope). Zelux CS165MU is the only active
camera; the other modules (basler, ids-ueye, hayear) are paused but shaped the command set.*

## 1. Architecture

```
camera_dock/
  base.py        CameraDriver ABC + ControlSpec/ControlValue + Frame/FrameMeta + errors
  drivers/
    __init__.py  make_camera(token) registry ("zelux", "zelux:SERIAL", ...) — NEVER raises
    zelux.py     Thorlabs Zelux CS165MU driver (TSI SDK), rebuilt in-repo
  engine.py      AcquisitionEngine — producer thread, latest-Frame slot, per-frame sink
  recorder.py    StreamRecorder — encodes while recording (ffmpeg), sidecars, limits, disk guard
  metadata.py    sidecar writing (adopted from reference/video_metadata.py, never raises)
  imaging.py     histogram / auto-expose / timestamp burn / snapshots (carried forward)
  presets.py     capture/apply/save/load (carried forward; DATA_ROOT-anchored)
  webapp.py      eval server: FastAPI app, MJPEG streams, generic control UI, drag-ROI
  static/        cam.html/js/css + index.html — pages derive their API base from
                 window.location, so they work standalone and mounted (no .replace hacks)
```

Decisions:

- **Drivers move into the dock package.** The submodule-per-camera indirection (sys.path hacks,
  cross-repo commits per interface change) cost more than it bought. A driver is a thin translation
  layer; it lives at `camera_dock/drivers/<name>.py`. Old submodules stay as reference.
- **The dock stays multi-camera.** One server, N `CameraSession`s at `/cam/{name}/…`.
- **`make_camera(token)` never raises.** Unknown token, missing SDK, constructor error → an
  `UnavailableCamera(token, reason)` stub whose `connect()` raises `RuntimeError(reason)`;
  `CameraSession.start()`'s try/except then yields `ok=False` with the reason. This matters because
  the parent panel constructs sessions *itself* before uvicorn starts (`panel.py:86`) with the bat
  file's token set `basler zelux hayear` — the app must boot with only zelux registered.
- **Parent-DAQ contract preserved**: package dir `camera_dock/` at repo root, module `webapp`,
  symbols `create_app(sessions, manage_lifecycle=False)` (no lifespan when False), `start_all`
  (never raises), `stop_all` (per-session try/except — one bad disconnect must not skip the rest),
  `CameraSession(name, camera)`, `make_camera` + `_make_camera` alias. `camera_dock/__init__.py` is
  in scope: reduced to light exports (no `preview`, no driver imports — drivers import lazily
  inside `make_camera` so a broken driver file can never poison `import camera_dock`).
- **`DATA_ROOT` = the dock repo root** (`dirname(dirname(abspath(webapp.__file__)))`). Used by
  `presets`, `recordings/`, `captures/`, and relative timelapse dirs — the bat launch (CWD=parent)
  and standalone runs write the same tree. (Verified safe: parent `presets/` is empty; parent
  `recordings/` holds only write-only old AVIs.)
- **Legacy shims**: `CameraDriver` base provides `get_exposure/set_exposure/exposure_range`,
  `get_gain/set_gain/gain_range`, `get_frame_rate/set_frame_rate/frame_rate_range`,
  `resulting_frame_rate`, `get_binning/set_binning` as thin wrappers over the funnel, so
  `presets.py` and `imaging.auto_expose` carry forward unchanged (same on-disk preset JSON keys).

## 2. The standardized command set (dock ↔ driver)

One funnel for scalar controls; dedicated verbs for geometry and acquisition. The base class owns
normalization and graceful-unsupported handling; a concrete driver *registers* what its hardware
has. **Driver-level contract: `get`/`set` never raise** — they return `ControlValue` with
`ok=False` on failure; the web layer converts to HTTP status.

### 2.1 Scalar controls — the generic funnel

```python
class ControlSpec:
    name: str            # "exposure", "gain", "fps", "black_level", ...
    units: str           # native units: "us", "index", "fps", "ADU"
    lo, hi: float        # native range — UI hint only; setters re-read hardware ranges
    step: float          # increment hint (0 = continuous)
    kind: str            # "int" | "float" — base casts int(round(v)) before writing
    scale: str           # "linear" | "log" — normalized 0..1 mapping
    display: dict        # hints: {"label": "exposure", "unit_display": "ms", "db_lo":.., "db_hi":..}
    getter, setter       # bound callables registered by the driver (setter=None → read-only)

class ControlValue:
    ok: bool; supported: bool
    value: float | None       # applied native value, READ BACK from hardware
    normalized: float | None
    error: str | None         # failure reason
    warning: str | None       # applied-but-heads-up (e.g. exposure auto-reduced)
    side_effects: dict        # {other_control: ControlValue} when a set changed another control
```

- `capabilities() -> {name: ControlSpec-as-dict + current value}` — one document; the web UI
  renders its control panel generically from it. Unsupported controls are **absent** (single
  convention). Ranges in the document are refreshed on every call.
- `set(name, value, *, normalized=False) -> ControlValue`: clamp **against ranges read from
  hardware at write time** (never the cached spec — ranges shift with geometry), snap to step,
  cast per `kind`, write, read back, return applied value. Unknown/unregistered name →
  `ControlValue(ok=False, supported=False, error=...)`.
- **Normalization**: 0..1 across the *current* native range via `scale`. Guards: `scale="log"`
  requires `lo > 0` (else registration falls back to linear); `hi == lo` → normalized 0; values
  clamped into `[lo, hi]` before converting. Exposure is log-scale; gain/fps linear.
- **fps/exposure coupling** (`clamp_fps_exposure`, ported from dualcam): setting fps reduces
  exposure to ≤ 0.98× the frame period when needed (reported in `side_effects` + `warning`);
  setting exposure beyond the current frame period is applied with a `warning` that achievable
  fps will drop. This helper is the *sole* coupling authority — the SDK's
  `exposure_time_range_us` does **not** reflect the frame period, and measured fps must come from
  the engine's own t_sw deltas (the SDK's measured-fps call returns 0.0 on this unit).

### 2.2 Geometry — ROI and binning (not in the funnel)

```python
roi_range() -> {w_min, h_min, w_inc, h_inc, x_inc, y_inc,
                min_lrx, min_lry, max_ulx, max_uly}       # sensor coords
set_roi(x, y, w, h) -> (x, y, w, h)   # FULL-SENSOR coords in, APPLIED roi out (read back)
get_roi() / reset_roi()               # reset = explicit full-sensor rect (never None)
set_binning(bx, by) / get_binning() / binning_range()
sensor_size() -> (w, h)               # PHYSICAL sensor, constant
image_size() -> (w, h)                # current readout dims (post ROI+binning)
```

`roi_range` sourcing on the Zelux (the SDK's `ROIRange` has **no increments and no direct
w/h minimums**): `w_min/h_min` come from `image_width_range_pixels.min` /
`image_height_range_pixels.min` (× binx/biny to convert to sensor coords when binning > 1);
`min_lrx/min_lry/max_ulx/max_uly` come from `ROIRange`; the four increments are driver constants
(2) documented as hints. Clamp precedence: offsets by ul maxes → corners by lr mins → enforce
w_min/h_min → **hardware read-back is authoritative** (the camera snaps beyond all of this).

Region-change flow (dock side, under the session lock):
1. Read the driver's **last-commanded** fps and exposure (a small commanded-value store in the
   driver, updated by every successful set — not a pre-change hardware read).
2. Stop engine (engine.stop() clears the latest-frame slot; abort with 503 if the producer thread
   fails to join — never touch geometry with a live producer).
3. Driver applies geometry inside its SDK lock (single atomic disarm → set → read-back → re-arm →
   re-trigger sequence).
4. Re-apply fps then exposure through the funnel — which clamps against **fresh** hardware ranges.
5. Restart engine; read refreshed `capabilities()` **after** re-arm (ranges depend on the armed
   state); return `{roi, image_size, capabilities}`.
Blocked with 409 while recording **or timelapsing**.

### 2.3 Acquisition and frames

```python
start(max_throughput=False); stop(); is_grabbing
grab(timeout_ms) -> Frame             # requires streaming (engine owns start/stop)
class Frame:
    data: np.ndarray                  # 2-D mono, np.copy'd at the poll site (never SDK-owned)
    meta: FrameMeta(t_sw,             # host perf_counter at dequeue
                    hw_count,         # hardware frame counter (int on TSI; None elsewhere)
                    hw_timestamp_ns)  # device timestamp or None — None is COMMON (unit-dependent)
```

- Engine: `latest() -> (Frame | None, index)`; sink signature `sink(frame: Frame, index, t)`.
  `_frame_index` is **monotonic across restarts** (never reset — index-based freshness guards in
  auto-exposure and timelapse depend on it); `stop()` clears `_latest`. Sink invocation happens
  under a dedicated `_sink_lock`, and `set_sink` acquires it — so `set_sink(None)` returning is a
  barrier: no `submit` is in flight afterwards.
- The TSI SDK 0.0.8 already returns `image_buffer` shaped `(h, w)` from arm-time cached dims — the
  driver just `np.copy`s it (no reshape from live properties; that was the geometry race).
- hw_count re-baselines at every arm; drop detection per recording is safe because ROI changes are
  blocked while recording.
- Stale-geometry guard: webapp session tracks expected `image_size`; the MJPEG/snapshot path skips
  frames whose `data.shape` mismatches.

Lifecycle: `connect()` / `disconnect()` / `is_connected` / `device_info` / `bit_depth`.

## 3. Zelux driver specifics (`drivers/zelux.py`)

- **One internal `threading.RLock` around every SDK touch** (the TSI DLL is not concurrency-safe;
  dualcam needed a global SDK lock for the same reason). The poll loop must *not* hold the lock
  across a blocking poll: set `image_poll_timeout_ms = 0` (non-blocking) and loop
  `{with lock: get_pending_frame_or_null()} + sleep(~1 ms)` so setter threads never starve.
  `set()` holds the lock across clamp+write+read-back; `set_roi` holds it across the entire
  disarm → set → read-back → `frames_per_trigger=0` → arm → `issue_software_trigger` → re-apply
  sequence (RLock so internal re-applies can call `set()`).
- DLL bootstrap before `TLCameraSDK()`: `THORLABS_TSI_DLL_DIR` env or ThorCam default; **both**
  `os.add_dll_directory` and PATH prepend. SDK import deferred into `connect()`.
- Dispose order: Frame refs → `camera.dispose()` → `sdk.dispose()` in `finally`. On dispose
  failure, force-reset `TLCameraSDK._is_sdk_open = False` before the next connect (documented
  0.0.8 workaround — `dispose()` raises *without* clearing the singleton flag).
- Continuous video triple: `SOFTWARE_TRIGGERED` + `frames_per_trigger_zero_for_unlimited=0`
  (re-set before **every** arm) + exactly one `issue_software_trigger()` after arm.
- fps: enable `is_frame_rate_control_enabled` **once, at connect, while disarmed**; if the enable
  fails or reads back False, don't register the fps control at all. The live set path writes
  `frame_rate_control_value` only. Registered `lo` floored at `max(range.min, 1.0)` (SDK can
  report 0.0).
- Gain: integer index (0–480 ↔ 0–48 dB on CS165MU); display hints carry converted dB endpoints
  (`convert_gain_to_decibels` at lo and hi — not assumed linear).
- black_level: register iff `black_level_range.max > 0` (the SDK swallows error 1002 into
  `Range(0,0)` — there is no exception to catch).
- Exposure: integer µs (`c_longlong`); all int controls cast `int(round(v))` before the write.
- 10-bit data in the LOW bits of uint16; display shift by `bit_depth − 8` (absolute levels — never
  per-frame MINMAX). Saved stills (snapshots, timelapse) take `scale=raw|view|align`
  (`webapp._scale_frame`). Unspecified, image formats get `align` — the 10 bits shifted to the top
  of the uint16, so the file looks like the stream in any viewer and `>> 6` returns the counts —
  and `npy` gets `raw`. The default was `raw` until 2026-10-15: those stills sit in the bottom
  1/64 of the file's range and every viewer showed them near-black although exposure and gain
  were the stream's.
- Optional extras probed at connect, registered only if present: black_level, hot-pixel
  correction, LED. Trigger modes deferred (SW-triggered pinned). All scalar controls on the Zelux
  are live-settable while armed — no disarm-wrapper machinery.

## 3a. One process per Zelux (`drivers/isolated.py`, `worker.py`, `ring.py`), 2026-12-22

**Why.** The Thorlabs SDK allows one instance per process and is not concurrency-safe, so all the
Zeluxes in the panel shared one SDK behind one lock (`tsi.py`). A native call that never returned
kept that lock: every Zelux stopped, request threads piled up behind it, and shutdown hung (rig,
2026-11-27 and 2026-12-10).

**What.** `make_camera("zelux:SERIAL")` returns an `IsolatedCamera`: the same `CameraDriver`
interface, with the real driver (`make_local`) running in its own process, with its own SDK and lock.
The session, engine, recorder and archive did not change. `CAMERA_DOCK_ISOLATE` lists the drivers run
this way: default `zelux`, `none` for the old behaviour, `sim` for trying it without hardware. IDS
cameras stay in the server's process.

- **Frames** go through a ring in shared memory. The worker waits when it is full rather than
  overwrite, so nothing is lost there; a stalled server backs up into the SDK's queue and shows as a
  gap in `hw_count`, as before. `t_sw` is taken in the worker; on Windows every process reads the same
  `perf_counter`, and an offset is measured at connect in case one does not.
- **Everything else** is one request at a time over a private pipe, each with a time limit.
- **Cut off** (`_lose`): a request unanswered past its limit (5 s; 10 s for start, stop and geometry;
  30 s to open), the frame loop standing still for 10 s (it turns at least every 2 s, frames or not), or
  the process ending. The worker is asked to close and is killed after 7 s. The session goes `ok=False`
  with the reason, its streams end, and a running recording is saved with its sidecar. **Connect**
  starts a new worker.
- **Not cut off:** a camera that answers but sends no frames. That is the wedge a USB replug or power
  cycle fixes and a reconnect does not; its rate now reads 0 instead of the last value.
- **The server dying** closes the pipe, and the worker then disarms and closes the camera itself. A
  Zelux killed while streaming can stay wedged (2026-12-20), so a hard kill of the panel should no
  longer do that. Workers are outside the console's Ctrl+C group for the same reason.
- **Searching** for cameras (`detect`) runs in a short-lived process with a time limit. Workers open
  one at a time.

Limits: a process stuck in a USB driver call may not be killable until the PC restarts, but it then
costs only its own camera. Isolation does not cure a fault in the USB link or in a camera.

## 3b. IDS uEye / Thorlabs DCx driver specifics (`drivers/ids.py`), 2026-10

Tokens `ids` and `dcc` (same driver; `ids:SERIAL` selects a unit, and an unqualified open with
several uEye cameras attached is refused). Ported from `ids-ueye/ids_ueye/camera.py`, keeping its
hardware-tested capture core (12-buffer freerun ring, frame event, pitch-stripped Mono8, AOI
free→set→realloc). Measured on a C1285R12M (DCC1545M class, 1280×1024 mono, USB 2) through
ThorCam's `uc480_64.dll` with no IDS suite installed. Findings that are load-bearing:

- **uc480 binding.** pyueye hardcodes the IDS DLL name; `_import_ueye` re-binds it to uc480. The
  uc480 DLL lacks `is_WaitEvent`, so frames wait on an app-owned Windows event (`is_InitEvent`).
- **Per-frame metadata needs the uc480 struct size.** `is_GetImageInfo` must get the *memory ID*
  of the buffer (looked up from `pcMemLast`'s address) and `nImageInfoSize = 80` (uc480.h's
  `UC480IMAGEINFO`); pyueye's 96-byte `UEYEIMAGEINFO` is rejected with 125. The legacy driver got
  both wrong, so its metadata was always `None`. Now every frame has `hw_count` (consecutive) and
  a 100 ns device timestamp, so sidecars carry genuine hw-clock fps and drops.
- **Read fps back from hardware** (`IS_GET_FRAMERATE`). The legacy getter echoed the request, so
  30 fps "succeeded" at 13.96.
- **Exposure ceiling = current frame period** (unlike TSI). The advertised range runs to the
  longest frame period (slowest fps), and the driver implements §2.1 explicitly: setting fps
  shortens an exposure that no longer fits (warning + side effect, commanded exposure updated so
  a re-arm does not undo it); setting a long exposure lowers fps to fit (warning + side effect).
  The operator's fps request is kept separately and re-applied after capture start, AOI change
  and pixel-clock change, so shortening the exposure or shrinking the ROI brings the rate back.
  `_apply_defaults` therefore requests 30 fps outright rather than `min(30, fh)`: the funnel
  clamps, and the remembered 30 is reached once an ROI raises the ceiling (296×200 → 30 fps;
  ceiling 156). Note the slowest frame rate also rises as the AOI shrinks, so long exposures
  need a large ROI or a lower pixel clock (300×200 at 24 MHz: max 58 ms).
- **Pixel clock** is the funnel control `pixel_clock` (MHz, 5–43, default 24). It sets the fps
  ceiling and re-ranges fps and exposure; a set re-applies the intent and returns both as side
  effects. This USB 2 link tops out near 21 MB/s: at full frame 30 MHz delivers 16 of 17.5 fps,
  35 MHz 13.9 of 20.4, 43 MHz **nothing** (live or after re-arm, until the clock is lowered). Sets
  above the default carry a warning. Presets save the clock under `controls` and set it before
  fps and exposure (§4).
- **Locks.** `_lock` (RLock) wraps every SDK sequence; `_wait_lock` is held by `grab()` across
  one ≤100 ms event wait and by anything that destroys the event (stop, AOI change, disconnect),
  because closing a handle under a pending wait is undefined. Order `_wait_lock → _lock`; setters
  never take `_wait_lock` (0.24 ms per set while streaming). `stop()` signals the event first, so a
  waiting grab returns in ~1 ms. `_UEYE_LOCK` serializes enumerate/init/exit process-wide.
- Master gain (index 0–100 → 1.0–13.0×, 0–22.3 dB, from `is_SetHWGainFactor`) when the sensor
  reports `bMasterGain`. No binning. Mono8 only (the reference's tested mode).

## 4. Eval web server (`webapp.py`)

Carried forward: session model, MJPEG generator (asyncio pacing, JPEG off the event loop),
timelapse (drift-free schedule, stale guard via monotonic engine index, **UI state restore on page
load** incl. the already-running and server-restarted paths), presets (auto-`default` at connect,
before the engine starts so ROI applies without a region cycle; the top-level `exposure`/`gain`/
`fps`/`roi`/`binning` keys are unchanged, and every other writable funnel control, e.g.
`pixel_clock` (IDS) or `black_level` (Zelux), is saved under `controls` and applied FIRST, since a
pixel clock re-ranges fps and exposure; then fps before exposure, binning before ROI. A preset
without `controls`, or naming one the camera lacks, applies as before), runtime connect/disconnect (409
while recording/timelapsing; page reload re-establishes stream+controls), per-camera failure
isolation, auto-exposure.

Locking (from the concurrency review): session lock required by control POSTs, auto-exposure,
preset load, connect (**`start()` now takes the lock and re-checks `ok`**), disconnect, record
lifecycle, timelapse lifecycle, region changes. NOT required by: MJPEG/snapshot (read
`engine.latest()` only — **the render path never touches the driver**; status overlay uses
session-cached values), `/info` and capability GETs (driver RLock suffices). `Timelapse.stop`
detaches under the lock, joins outside it.

New/changed:

- **Generic control panel.** `GET /cam/{n}/capabilities` → ControlSpec document + values; JS
  builds one row per control (normalized 0..1000 slider + native-value box + unit label).
  `POST /cam/{n}/control/{name}?value=&normalized=` → applied ControlValue JSON; errors: 404
  unknown control, 422 supported=False, 409 state conflict. Sliders debounce (~80 ms), re-sync to
  the echoed applied value, and carry a client `capsRev` — echoes from a superseded revision are
  discarded; a response with non-empty `side_effects` triggers a capabilities refetch (the
  fps→exposure clamp is visible immediately).
- **Drag-ROI zoom.** Exact client transform (all CSS px; DPR-independent): inputs captured at
  pointerdown — applied ROI `(Rx,Ry,Rw,Rh)` (last server echo, sensor px), binning `(bx,by)`,
  server-reported image size `(Iw,Ih)` (authoritative — `naturalWidth` is only a *gate*, not the
  source), displayed content size excluding borders. Box corners:
  `ix0 = clamp(floor(min(u0,u1)·Iw/Dw), 0, Iw−1)`, `ix1 = clamp(ceil(max(u0,u1)·Iw/Dw)−1, ix0,
  Iw−1)` (same for y); sensor rect `x = Rx + ix0·bx`, `w = (ix1−ix0+1)·bx`, etc. POST; **adopt the
  echoed applied ROI** (hardware snaps). Drag is *gated* on `img.naturalWidth === Iw` (stale-frame
  protection) and cancelled if any captured input changed by pointerup. Browser plumbing:
  `draggable=false` + `dragstart`/`contextmenu` preventDefault (scoped to the stream), Pointer
  Events with `setPointerCapture`, `user-select:none`, absolutely-positioned overlay div for the
  box. Min drag 8 display px. After every successful ROI change the client resets
  `img.src = stream?e=<epoch>` (an `<img>` never auto-reconnects a stalled MJPEG response — this
  is also the reconnect path), cancels pending slider debounces, and re-renders sliders from the
  returned capabilities (updates applied LAST). Display CSS gives the stream a **fixed width**
  (small ROIs upscale — zooming must zoom).
- **Zoom stack semantics**: every *successful* ROI change (drag, typed Apply, preset-with-ROI)
  pushes the *previous applied* ROI after the 2xx lands; a pop never pushes; the full-frame button
  clears the stack; right-click with empty stack at full frame is a no-op; pushes are skipped when
  applied == current. On error (409 toast) stack and fields stay untouched. The 1 s status poll
  carries the current ROI — if it differs from the client's last echo (another tab changed it),
  the stack resets and fields redraw.
- **Orientation (rotate 90° steps / mirror), 2026-09.** The TSI SDK has no readout flip, so it
  is software, applied to **every frame in `AcquisitionEngine` right after the grab** — the
  latest slot and the sink only ever see oriented frames, so stream, recording, timelapse and
  snapshots cannot disagree (`camera_dock/orientation.py`; ~0.6–0.9 ms per full Zelux frame).
  Model: `(rotate cw ∈ {0,90,180,270}, mirror)`, mirror left-right FIRST then rotate; UI buttons
  compose in display space. Persisted per camera in `orientations/<camera>.json` (gitignored rig
  state, like `calibrations/`), loaded in `CameraSession.__init__`. **The sensor does not
  rotate:** ROI, binning, presets and annotations stay in sensor pixels. This amends the
  drag-ROI transform above: `capabilities.image_size` stays the NATIVE grid `(Iw,Ih)`;
  `display_size` `(Dw,Dh)` is the oriented frame, and the staleness gate compares
  `naturalWidth` against **it**. Box corners are floored/ceiled in oriented pixels, their outer
  edges sent through the inverse orientation (`orientInv` in cam.js — edges stay integer and a
  box maps to a box), then offset/scaled by ROI and binning as before; the measure-layer bridge
  (`sensorToDisplay`/`displayToSensor`) goes through the same pair. `expected_shape` and
  `/info` width/height are oriented — comparing against the native size would reject every
  frame as stale and black out the stream. `POST /orientation` is refused (409) while
  recording/encoding/timelapsing, exactly like a region change (the recorder latches the frame
  shape; one timelapse folder must not mix orientations), and allowed while disconnected. Video
  sidecars carry `orientation` beside the sensor-coordinate `roi`/`binning`.
  The engine re-checks the orientation generation at the **sink** as well as the latest slot —
  a recorder latches its first frame's shape, so one stale frame would cost the take. The page
  treats `/info` width/height (the delivered frame) as the last word and refetches capabilities
  on any mismatch, which covers a re-orientation made while disconnected. Sidecar scale readers
  (droplab `video.sidecar_image_binning`, measure.html) take the binning of the recording's own
  horizontal axis: by, not bx, after a quarter turn.
  `tests/test_orientation.py` mirrors the two JS maps and pins them against the numpy transform.
- **Recording state machine**: `rec_state ∈ {idle, recording, encoding}`, all transitions under
  the session lock. `record_start` (409 unless idle): makedirs + `%f`-timestamped path first,
  create recorder, assign state, `set_sink` **last** (cleanup on any failure). `record_stop`
  (409 unless recording): `set_sink(None)` (barrier), state=encoding, spawn **non-daemon** encode
- **Thorlabs SDK ownership.** (Since 2026-12-22 each Zelux has a process, and so an SDK, of its own:
  §3a. What follows holds inside each of them, and for Zeluxes sharing a process.) The TSI SDK is a per-process singleton, so `drivers/tsi.py`
  owns exactly one `TLCameraSDK` for the process and every Zelux borrows a handle from it.
  `ZeluxCamera` used to build its own, which is the only reason the dock was ever limited to one
  Zelux — **that limit is gone; three CS165MU run in one panel, measured**. Load-bearing details:
  the module global is the *only* strong reference (an open `TLCamera` gets the raw cdll, not the
  wrapper, so letting the SDK become garbage closes it under live cameras);
  `discover_available_cameras()` must run before any `open_camera()` or it fails with 1004;
  the SDK is **never** disposed on refcount zero, only once at teardown after `stop_all`, and it
  *neuters* instead of closing if any handle is still open. Locking is two-tier and the rule is
  what each is held **across**: the driver's own RLock wraps a *sequence* on one camera (a whole
  `set_roi`, the 3.1 MB frame copy); `tsi.TSI_LOCK` wraps a single *native call* process-wide.
  Order is always `camera._lock -> tsi.guard()`. Every acquisition is bounded, so a wedged DLL
  costs one camera and a stream of 503s instead of freezing every request handler. `TsiBusy` in
  the poll loop is a retry, not an acquisition error — otherwise one operator dragging an ROI
  makes every other camera read as faulty.
  thread; encode runs without the lock (never touches the camera); on completion stores stats,
  state=idle. `/record/status` polls state+stats. Disconnect/shutdown joins the encode thread.
  Both ways a recording is *finished* (operator stop, limit reached) funnel through
  `_begin_encode_locked`, which snapshots the sidecar `extra` **before** the camera can be
  disconnected. Optional frame/duration limits: the recorder just stops *accepting* at the limit
  and flags `limit_reached`; a per-recording watchdog thread sees it and calls stop — no
  cross-thread finalization from the hot path, and **no dependence on an open browser**.
- **Streaming recorder (2026-10-15, `recorder.StreamRecorder`).** The original HybridRecorder
  buffered raw frames (2 GB RAM, then a raw spill file) and encoded only after stop, single-
  threaded, to 3-channel FFV1. A Zelux at 35 fps is ~109 MB/s raw: a 20-minute three-camera take
  meant ~400 GB of spill against ~107 GB free, so the disk filled before the encode began. Now the
  acquisition sink only enqueues (non-blocking; a bounded ~3 s queue), and an encoder thread
  converts to 8-bit, burns the timestamp, and pipes gray frames to an `ffmpeg` subprocess
  (below-normal priority, no console so Ctrl+C reaches the panel, not the encoder). Finishing is
  draining that short queue and closing ffmpeg: ~0.03–0.2 s for any length of take.
  Quality presets (`QUALITIES`, chosen per recording, `?quality=`): `high` = libx264 ultrafast
  CRF 18, `standard` CRF 23, `compact` CRF 28 → fragmented MP4 (a frame-exact seekable file for
  cv2/droplab, plays and seeks in the browser so offline measure can open it, and a crash leaves
  it readable up to the last 2 s fragment); `lossless` = FFV1 gray → AVI. Measured on real
  full-frame Zelux frames: high 46 / standard 20 / compact 3.7 / lossless 127 GB/h per camera at
  35 fps (PSNR 38 / 34 / 30.5 dB / exact), each 10–17× faster than real time per stream; the whole
  rig (3 Zelux @ 35 + DCx @ 30) at `high` added ~8 % CPU, and a 6-minute rig-rate soak held
  memory flat (~230 MB) with zero backlog and zero drops. QuickSync (`h264_qsv`) works on this
  machine too but was not worth it: a 0.55 s start-up stall, little CPU to save.
  Load-bearing details: a full queue *drops and counts* (drop times go in the sidecar) and never
  blocks capture; metadata is appended only for queued frames, so sidecars stay frame-for-frame
  aligned with the file (on an encoder failure they are truncated to the frames written). The
  container fps is the engine-measured rate *at start* (the file opens then); the sidecar keeps
  every frame's real time. Odd frame sizes are padded to even for yuv420p; sidecar width/height
  stay the camera's. A recording ends itself through `limit_reached` + `stop_reason` — limits,
  free disk under 5 GB (also refused at start), or encoder death — and the per-recording watchdog
  (now always started) finalizes it. `stop_and_encode(...)` keeps its old signature so the
  session hand-off (`_begin_encode_locked` / `_encode_worker`) is unchanged. ffmpeg is found via
  `XSPHERE_FFMPEG`, PATH, or a winget `Gyan.FFmpeg` install; without it recording refuses (503).
- **Shutdown saves a running recording.** `stop_all` (Ctrl+C, lifespan shutdown) used to
  *discard* a running recording (an `ABORTED` line), because encoding there would have blocked
  shutdown for minutes. With streaming there is nothing left to encode, so teardown hands the
  recording to the normal finish path before disconnecting (still well under a second) and
  `stop_all`'s second pass waits for it. `finalize_recordings(sessions)` remains the path that
  finishes every recording while keeping the cameras running: the panel's *stop all* and
  *shut down* controls (`POST /shutdown`). The finish thread is non-daemon so a file is never
  left half-closed.
  Sidecars (best-effort, never raise): `<stem>_timestamps.npy` (sw monotonic, float64),
  `<stem>_hwclock.npz` (hw_count int64, hw_timestamp_ns **float64 with NaN** for missing — the
  Zelux may return None on every frame), `<stem>.json` (metadata.py: sw/hw measured fps, genuine
  drops from hw-counter gaps when available, plus `quality`, `codec`, `encoder_dropped`,
  `stop_reason`). `Cache-Control: no-store` on /stream and /snapshot.
- **Status line** per camera: model, serial, image size, acq fps (engine-measured), saturation %,
  REC state — all from session/engine caches, no driver calls.
- **Downscaled stream** (`/stream?w=<px>`, display only). A viewer showing the camera smaller
  than the sensor (the parent DAQ's dashboard tiles) asks for a maximum width; `render` shrinks
  the native frame with INTER_AREA *before* the 8-bit conversion, overlays and JPEG, then draws
  the overlays at the full frame's pixel sizes (shrunk with the frame they would be unreadable),
  fitting the status line and moving the REC label down when the frame is narrow. Saturation and
  the histogram still read the native frame. Floored at `MIN_STREAM_WIDTH` (160). No `w`, `w=0`,
  or `w` ≥ the frame's width takes the original code path, byte for byte
  (`tests/test_stream_downscale.py` pins it against a verbatim copy). Recording, timelapse and
  `/snapshot` never use it.

## 5. Graceful failure rules (summary)

| Condition | Behavior |
|---|---|
| Control not supported / unknown | absent from capabilities; `set`/`get` → `supported=False`; HTTP 422/404; UI hides row |
| Value out of range | clamped + snapped against fresh hardware ranges, applied value echoed |
| ROI while recording/timelapsing | 409 with reason; UI toast; zoom stack untouched |
| Camera fails to connect | session `ok=False` + reason; app and other cameras unaffected |
| Zelux hangs, or its process ends | cut off within about 10 s: session `ok=False` + reason, recording saved, others unaffected; Connect starts it again (§3a) |
| Unknown/paused camera token | `UnavailableCamera` stub; session `ok=False`; dashboard shows unavailable |
| Frame with stale geometry | shape-checked against expected image size, skipped |
| Producer thread won't join | region change aborted 503; geometry never touched with a live producer |
| Sidecar write failure | swallowed; noted in stats |
| SDK dispose failure | singleton flag force-reset; next connect recreates the SDK |

## 6. Definition of done (tonight)

1. `python -m camera_dock.webapp zelux` streams the live Zelux at ~30 fps preview.
2. Drag a box → sensor ROI shrinks → measured acquisition fps rises (status line); right-click
   steps back out (uniform undo); coordinate fields track and accept typed values. [verified-run]
3. Exposure/gain sliders drive normalized 0..1 across native ranges; ranges re-scale after ROI;
   fps→exposure clamp surfaces as a side-effect refresh. [verified-run]
4. Record start/stop → playable video + three sidecars; hwclock arrays handle None timestamps
   (NaN) without dying. [verified-artifact]
5. Unsupported-control path proven (e.g. `pixel_clock` on the Zelux → clean 422). [verified-run]
6. Parent contract: `python -m xsphere_daq.panel basler zelux hayear` (the bat's exact token set,
   CWD = parent repo) boots, zelux works under `/cameras`, paused tokens show unavailable.
   [verified-run]
