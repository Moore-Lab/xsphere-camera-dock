"""Dock eval web server — stream and control cameras from the browser.

A FastAPI server that runs each :class:`~camera_dock.base.CameraDriver` through a
shared :class:`~camera_dock.engine.AcquisitionEngine`, streams live frames as
MJPEG, and exposes the standardized command set as HTTP endpoints. One server
drives several cameras at once, each under ``/cam/{name}/…``. This is the
standalone eval surface; the parent DAQ mounts the same app under ``/cameras``.

Run it::

    python -m camera_dock.webapp zelux
    python -m camera_dock.webapp zelux:12345 --host 0.0.0.0 --port 8000

Per-camera endpoints (prefix ``/cam/{name}``):

    GET  /stream?e=&hist=&w=   MJPEG (multipart/x-mixed-replace); w = max width
                               in px, shrinks the picture before encoding (display only)
    GET  /snapshot             current frame as JPEG
    POST /snapshot/save?fmt=tiff|png|npy&scale=raw|view|align  (default align; npy raw)
    GET  /info                 identity, sizes, measured fps, ROI, states
    GET  /capabilities         ControlSpec document + geometry + values
    POST /control/{ctl}?value=&normalized=     the generic funnel
    POST /auto_exposure
    POST /roi?x=&y=&w=&h=  ·  POST /roi/reset  ·  POST /binning?bx=&by=
    GET  /orientation  ·  POST /orientation?op=cw|ccw|flip_h|flip_v|reset  (or rotate=&mirror=)
    POST /record/start?max_seconds=&max_frames=&quality=  ·  /record/stop  ·  GET /record/status
    POST /timelapse/start?interval=&hours=&dir=&fmt=&scale=raw|view|align
                         &resolution=full|half|quarter  (scale default as for snapshots)
                       ·  /timelapse/stop  ·  GET /timelapse/status
    GET  /presets  ·  POST /presets/save?preset=  ·  POST /presets/load?preset=
    GET  /calibration  ·  POST /calibration/save?name=&um_per_px=&label=&notes=
                       ·  POST /calibration/load?name=  ·  /calibration/clear
                       ·  POST /calibration/delete?name=
    POST /connect  ·  POST /disconnect  ·  POST /remove (out of the roster)

Roster endpoints (the camera list itself can change while the server runs):

    GET  /cameras              every session's info, in roster order
    GET  /drivers?scan=0|1     driver tokens; scan=1 also enumerates attached units
    POST /cameras/add?token=   e.g. zelux:32943 — connect it and add it

Always-on archive (archive.py; every camera at 1 Hz onto the data drive):

    GET  /archive/status  ·  GET /archive/days (day folders, sizes, reduced, disk)
    GET  /archive/config  ·  POST /archive/config?enabled=&rate_hz=&resolution=
                                                 &camera=&camera_enabled=

Every camera at once (AllCameras):

    GET  /all/status           archive + timelapse all + record all, one poll
    POST /all/timelapse/start?interval=|rate_hz=&tag=&hours=&fmt=&scale=&resolution=
    POST /all/timelapse/stop?every=0|1   ·  GET /all/timelapse/status
    POST /all/record/start?max_seconds=&quality=
    POST /all/record/stop?every=0|1      ·  GET /all/record/status

Error convention: 404 unknown camera · 409 state conflict (recording, timelapse,
wedged) · 422 control unsupported/invalid · 503 camera unavailable.

Locking (docs/DESIGN.md §4): the session lock serializes control writes,
connect/disconnect, record/timelapse lifecycle, and region changes. The MJPEG /
snapshot paths never touch the driver — they read the engine's latest frame and
session-cached status only.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import threading
import time
from datetime import datetime
from time import perf_counter, sleep
from typing import Optional

import cv2
import numpy as np
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, Response, StreamingResponse

from . import calibration, imaging, orientation, presets
from .archive import Archive, Refused as _ArchiveRefused
from .base import Frame
from .drivers import detect as detect_cameras, make_camera, registered as registered_drivers
from .engine import AcquisitionEngine
from .orientation import Orientation
from .paths import data_dir, resolve
from .recorder import DEFAULT_QUALITY, QUALITIES, StreamRecorder, video_extension

STREAM_FPS = 30.0
JPEG_QUALITY = 80
MIN_STREAM_WIDTH = 160        # narrowest a downscaled stream (?w=) may be
_STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

# Serializes changes to the camera roster (POST /cameras/add, /cam/{name}/remove)
# against each other and against stop_all's teardown pass, so a camera added
# while the rig comes down is either in the teardown or never added — never an
# open handle nobody releases. Readers never take it: they iterate a snapshot
# (list(sessions.values())), because a dict that changes size under a live
# iterator raises, and the roster is polled every 2 s by every open page.
# Module-level, not per-app: there is one roster per process.
_roster_lock = threading.Lock()

# A roster token: a driver name, optionally ":SERIAL". The key it becomes
# (":" -> "-") is a URL path segment and a presets/orientation file name, so
# nothing else gets through.
_TOKEN_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")


def token_key(token: str) -> str:
    """The session name for a roster token: URL-safe, ``zelux:123`` -> ``zelux-123``."""
    return str(token).replace(":", "-")


def _to_8bit(bit_depth: int):
    shift = max(bit_depth - 8, 0)
    if shift == 0:
        return lambda f: f if f.dtype == np.uint8 else f.astype(np.uint8)
    return lambda f: (f >> shift).astype(np.uint8)


# How a saved still is scaled. A sensor shallower than its container (the Zelux
# is 10-bit delivered in uint16) writes values in the bottom 1/64 of the file's
# range, so every viewer renders it far darker than the live stream — same
# photons, same exposure and gain, different scaling.
SNAPSHOT_SCALES = ("raw", "view", "align")


def _default_scale(fmt: str) -> str:
    """Scaling for a caller that does not choose one.

    Image files default to ``align``: they look like the live stream in any
    viewer and keep every bit (``>> 6`` gives the Zelux's sensor counts back).
    This used to be ``raw``, and stills from every path without its own
    selector — the camera page, the panel dashboard's snapshot button — came
    out ~64x darker than what the operator was looking at. ``npy`` is read by
    code, not viewed, so it keeps the sensor's own values.
    """
    return "raw" if (fmt or "").lower() == "npy" else "align"

# Saved-still resolution. A monitoring timelapse does not need sensor
# resolution, and the file size is what decides whether a week-long run fits:
# halving each side is a quarter of the data, quartering it a sixteenth.
RESOLUTIONS = {"full": 1, "half": 2, "quarter": 4}


def _resize_frame(data: np.ndarray, resolution: str) -> np.ndarray:
    """Downscale a native frame by an integer factor (INTER_AREA = pixel
    averaging, the correct filter for shrinking — plain sampling would alias
    small features away). Applied BEFORE any bit-depth scaling so the average
    is taken at full precision."""
    n = RESOLUTIONS.get(resolution, 1)
    if n <= 1:
        return data
    h, w = data.shape[:2]
    return cv2.resize(data, (max(1, w // n), max(1, h // n)),
                      interpolation=cv2.INTER_AREA)


def _scale_frame(data: np.ndarray, scale: str, to8, bit_depth: int) -> np.ndarray:
    """Apply a save-time scaling to a native frame.

    ``raw``   the sensor's own values, untouched (the historical behaviour, and
              what anything already parsing these files expects)
    ``view``  exactly what the live stream shows — 8-bit via the session's own
              ``to8``, so the saved still cannot drift from the preview
    ``align`` full precision, brightness corrected: the same bits shifted up to
              fill the container (a 10-bit frame becomes 16-bit MSB-aligned).
              Lossless and exactly reversible (>> the same shift).
    """
    if scale == "view":
        return to8(data)
    if scale == "align" and data.dtype == np.uint16:
        shift = max(16 - int(bit_depth), 0)
        if shift:
            return (data << shift).astype(np.uint16)
    return data


def _slug(info: dict) -> str:
    return str(info.get("model", "camera")).replace(" ", "").replace("/", "-").lower()


class _Conflict(Exception):
    pass


class Timelapse:
    """Interval still-capture on a background thread (one shot every N seconds).

    Samples the engine's latest frame — never touches the camera — so it runs
    happily alongside streaming and recording. Shots are scheduled against the
    start time (t0 + k*interval) so cadence never drifts; skipped slots are
    dropped, not fired as catch-up bursts. The stale guard uses the engine's
    monotonic frame index: a tick with no NEW frame is counted, not saved.
    """

    def __init__(self, session: "CameraSession", interval_s: float,
                 duration_s: float, directory: str, fmt: str,
                 scale: str = "raw", resolution: str = "full") -> None:
        self.session = session
        self.interval_s = float(interval_s)
        self.duration_s = float(duration_s)          # 0 = run until stopped
        self.directory = directory
        self.fmt = fmt
        self.scale = scale                           # see _scale_frame
        self.resolution = resolution                 # see _resize_frame
        self.saved_size = None                       # (w, h) actually written
        self.taken = 0
        self.missed = 0
        self.stale = 0
        self._last_index = -1
        self.last_path = ""
        self.error = ""
        try:
            self._slug = _slug(session.camera.device_info)
        except Exception:
            self._slug = session.name
        self.t0 = perf_counter()
        self.started_wall = datetime.now()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="timelapse", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        k = 0
        while True:
            due = self.t0 + k * self.interval_s
            if self.duration_s > 0 and due - self.t0 > self.duration_s:
                break
            if self._stop.wait(max(0.0, due - perf_counter())):
                break
            frame, index = self.session.engine.latest()
            if frame is None:
                self.missed += 1
            elif index == self._last_index:
                self.stale += 1
            else:
                base = datetime.now().strftime(f"{self._slug}_%Y%m%d_%H%M%S_%f")
                try:
                    # Read to8/bit_depth per shot, not at construction: they are
                    # re-derived on every connect, and a timelapse outlives one.
                    data = _resize_frame(frame.data, self.resolution)
                    data = _scale_frame(data, self.scale,
                                        self.session.to8, self.session.bit_depth)
                    self.saved_size = (int(data.shape[1]), int(data.shape[0]))
                    self.last_path = imaging.save_snapshot(
                        data, os.path.join(self.directory, base), self.fmt)
                    self.taken += 1
                    self._last_index = index
                    self.error = ""
                except Exception as exc:
                    self.error = str(exc)
                    self.missed += 1
            k = max(k + 1, int((perf_counter() - self.t0) / self.interval_s))

    def signal_stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float = 5.0) -> None:
        self._thread.join(timeout=timeout)

    @property
    def running(self) -> bool:
        return self._thread.is_alive()

    def status(self) -> dict:
        elapsed = perf_counter() - self.t0
        remaining = max(0.0, self.duration_s - elapsed) if self.duration_s > 0 else None
        next_in = self.interval_s - (elapsed % self.interval_s) if self.running else None
        return {"running": self.running, "interval_s": self.interval_s,
                "duration_s": self.duration_s, "elapsed_s": round(elapsed, 1),
                "remaining_s": round(remaining, 1) if remaining is not None else None,
                "next_in_s": round(next_in, 1) if next_in is not None else None,
                "taken": self.taken, "missed": self.missed, "stale": self.stale,
                "dir": self.directory, "fmt": self.fmt, "scale": self.scale,
                "resolution": self.resolution,
                "saved_size": list(self.saved_size) if self.saved_size else None,
                "last_path": self.last_path,
                "error": self.error,
                "started": self.started_wall.strftime("%Y-%m-%d %H:%M:%S")}


class CameraSession:
    """One camera + engine + recording/timelapse state, behind the web API.

    Recording state machine: idle -> recording -> encoding -> idle. All
    transitions under ``self.lock``; the encode runs on a dedicated non-daemon
    thread WITHOUT the lock (it never touches the camera).
    """

    def __init__(self, name: str, camera, token: Optional[str] = None) -> None:
        self.name = name
        self.camera = camera
        # What the operator typed to get this camera ("zelux:32943"), kept so a
        # saved roster can rebuild it. The name is that with ":" made URL-safe,
        # which is not reversible for a serial that itself contains "-".
        self.token = token or name
        # Orientation is how the camera is MOUNTED, so it is loaded here — before
        # any connect — and survives restarts (orientation.py).
        self.engine = AcquisitionEngine(camera, orientation.load(name))
        self.to8 = _to_8bit(8)
        self.bit_depth = 8
        self.has_roi = False
        self.ok = False
        self.error = ""
        self.lock = threading.Lock()

        self.rec_state = "idle"                  # idle | recording | encoding
        self.recorder: Optional[StreamRecorder] = None
        self.rec_path = ""
        self.rec_stats: Optional[dict] = None
        self._encode_thread: Optional[threading.Thread] = None

        self.timelapse: Optional[Timelapse] = None

        # Caches for the render path (never call the driver per streamed frame).
        self.expected_shape: Optional[tuple] = None   # (h, w) of current geometry
        self.status_exposure_us: Optional[float] = None
        # Read per frame by the archive (archive.py), which never calls the driver.
        self.status_gain: Optional[float] = None
        self.status_roi: Optional[tuple] = None       # sensor (x, y, w, h)
        self._sat_max = 255

        # A camera that forgets its settings when opened (the driver's
        # keeps_settings: the IDS uEye / DCx) gets its region, exposure and gain
        # back from the "last" preset at every start; every write saves them
        # (presets.LAST). A Zelux keeps its ROI on the camera and does not.
        self.keeps_settings = bool(getattr(camera, "keeps_settings", False))
        self._kept: Optional[dict] = None    # what the last-preset file holds
        self.restored: Optional[dict] = None  # what the last start() put back

        # A camera in a process of its own can be given up while it streams
        # (drivers/isolated.py): why, until _finish_lost_locked has tidied up.
        self._lost = ""
        if hasattr(camera, "on_lost"):
            camera.on_lost = self._camera_lost

    # --- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        """Connect + start streaming. Idempotent; never raises (ok/error)."""
        with self.lock:
            self._finish_lost_locked()        # a recording it cut short comes first
            if self.ok:
                return
            try:
                self.camera.connect()
                self.bit_depth = int(getattr(self.camera, "bit_depth", 8))
                self.to8 = _to_8bit(self.bit_depth)
                self._sat_max = imaging.max_value_for(self.bit_depth)
                try:
                    self.camera.roi_range()
                    self.has_roi = True
                except Exception:
                    self.has_roi = False
                self._apply_defaults()
                # Apply a saved "default" preset before the engine starts, so an
                # ROI in the preset applies without a region-change cycle.
                try:
                    if presets.exists(self.name, "default"):
                        presets.apply(self.camera, presets.load(self.name, "default"))
                except Exception:
                    pass
                self._restore_kept()      # after default: the last settings win
                self.engine.start()
                self._refresh_caches()
                self.ok = True
                self.error = ""
            except Exception as exc:      # one bad camera never sinks the app
                # Release the handle if connect() succeeded and something after
                # it failed (defaults, preset, engine.start, cache refresh).
                # Without this the driver holds the camera open while ok=False,
                # and _stop_locked's early return means nothing ever closes it —
                # with a shared SDK that makes the serial permanently unloadable.
                try:
                    self.camera.disconnect()
                except Exception:
                    pass
                self.ok, self.error = False, str(exc)

    def _apply_defaults(self) -> None:
        """Sane streaming defaults. fps first: exposure duty depends on it."""
        try:
            _, fh = self.camera.frame_rate_range()
            if fh > 0:
                # Ask for 30 outright — the funnel clamps — so a driver that
                # remembers the request (uEye) reaches it once a smaller ROI
                # raises the ceiling, instead of remembering the full-frame max.
                self.camera.set_frame_rate(30.0)
        except Exception:
            pass
        try:
            _, eh = self.camera.exposure_range()
            if eh > 0:
                self.camera.set_exposure(min(5000.0, eh))
        except Exception:
            pass

    def _restore_kept(self) -> None:
        """Put back the region, exposure and gain this camera last ran with.

        Runs before engine.start, so an ROI applies without a region-change
        cycle (and on the uEye, starting capture re-applies the exposure against
        the new frame-time range). Key by key and best effort (presets.apply).
        It never saves: a restore that partly fails must not overwrite what was
        kept; the next write saves what the camera really has.
        """
        self.restored = None
        if not self.keeps_settings:
            return
        kept = presets.load_last(self.name)
        if not kept:
            return
        try:
            presets.apply(self.camera, kept)
        except Exception as exc:
            print(f"[{self.name}] could not restore its last settings: {exc}",
                  flush=True)
            return
        self._kept = {k: kept[k] for k in presets.KEPT if k in kept}
        self.restored = dict(self._kept, saved=kept.get("saved"))
        print(f"[{self.name}] restored its last settings "
              f"(saved {kept.get('saved') or '?'}): "
              + ", ".join(f"{k} {self._kept[k]}" for k in self._kept), flush=True)

    def remember_settings(self) -> None:
        """Save the region, exposure and gain after a write (keeps_settings only)."""
        with self.lock:
            self._remember_locked()

    def _remember_locked(self) -> None:
        """Caller holds the lock. Reads the settings back from the camera and
        writes the "last" preset when they changed. Never raises: a failed save
        is printed, and the write it follows still stands."""
        if not self.keeps_settings or not self.ok:
            return
        try:
            now = presets.capture_kept(self.camera, has_roi=self.has_roi)
            if not now or now == self._kept:
                return
            presets.save_last(self.name, dict(
                now, saved=datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
            self._kept = now
        except Exception as exc:
            print(f"[{self.name}] could not save its settings: {exc}", flush=True)

    def _refresh_caches(self) -> None:
        try:
            # The engine hands out ORIENTED frames, so a quarter turn swaps the
            # shape. Comparing against the native size would reject every frame
            # as stale geometry and black out the stream.
            w, h = self.engine.orientation.size(*self.camera.image_size())
            self.expected_shape = (h, w)
        except Exception:
            self.expected_shape = None
        v = self.camera.get("exposure")
        self.status_exposure_us = v.value if v.ok else None
        g = self.camera.get("gain")
        self.status_gain = g.value if g.ok else None
        try:
            self.status_roi = (tuple(int(x) for x in self.camera.get_roi())
                               if self.has_roi else None)
        except Exception:
            self.status_roi = None

    def stop(self) -> None:
        """Release the camera (engine + disconnect). Joins a running encode."""
        try:
            self.begin_stop()
        finally:
            self.join_encode()            # even if disconnect raised — the file matters

    def begin_stop(self) -> None:
        """Stop acquiring and hand any recording to the encode thread.

        Returns as soon as *this* camera is released — it does not wait for the
        encode. Split out from ``stop`` so a multi-camera teardown can stop every
        camera first and only then wait (see ``stop_all``).
        """
        with self.lock:
            self._stop_locked()

    def join_encode(self, timeout: float = 600.0) -> None:
        """Wait for a handed-off encode to finish writing its file."""
        t = self._encode_thread
        if t is not None:
            t.join(timeout=timeout)       # finalize the file (non-daemon backstop)

    def _stop_locked(self) -> None:
        # Not `if not self.ok` — a session whose start() failed after connect()
        # succeeded is ok=False while the driver still holds the camera open.
        # Under a shared SDK that leaks the serial for the life of the process.
        self._finish_lost_locked()
        if not self.ok and not getattr(self.camera, "is_connected", False):
            return
        self._release_locked()

    def _camera_lost(self, reason: str) -> None:
        """The camera's process was given up (IsolatedCamera.on_lost).

        Called on whichever thread noticed: the acquisition thread, or a request
        that may hold ``self.lock``. So it only marks the camera unavailable,
        which ends its streams, and leaves the rest to a thread of its own.
        """
        self._lost = reason
        self.ok, self.error = False, reason
        threading.Thread(target=self._finish_lost, name=f"lost-{self.name}",
                         daemon=True).start()

    def _finish_lost(self) -> None:
        with self.lock:
            self._finish_lost_locked()

    def _finish_lost_locked(self) -> None:
        """Stop the engine and save the recording of a camera that was given up."""
        if not self._lost:
            return
        reason, self._lost = self._lost, ""
        try:
            self._release_locked()
        except Exception as exc:
            print(f"[{self.name}] after losing the camera: {exc}", flush=True)
        self.ok, self.error = False, reason

    def _release_locked(self) -> None:
        try:
            tl = self.timelapse
            if tl is not None:
                tl.signal_stop()
                self.timelapse = None
            self.engine.set_sink(None)
            if self.rec_state == "recording":
                # Teardown SAVES a running recording. It used to discard it: the
                # old recorder encoded only after stop, which could take minutes
                # and would have blocked shutdown. The streaming recorder has
                # already written the file, so finishing is closing it (well under
                # a second). Hand-off happens before disconnect, while the camera
                # can still be asked for the sidecar's ROI and binning; stop_all
                # waits for it in its second pass.
                rec = self.recorder
                n = rec.captured if rec is not None else 0
                path = self._begin_encode_locked()
                print(f"[{self.name}] recording saved as the camera closes ({n} frames): "
                      f"{os.path.basename(path or '?')}", flush=True)
            # engine.stop() returns False when the producer is still inside an
            # SDK call. Closing the camera under it is a segfault, and with a
            # shared SDK it would take the other cameras with it. Leave the
            # handle open and say so — a leaked camera beats a crashed rig.
            joined = self.engine.stop()
            if joined is False:
                self.error = ("acquisition thread is wedged inside the SDK; the "
                              "camera was left open — restart the DAQ to release it")
                print(f"[{self.name}] {self.error}", flush=True)
            else:
                self.camera.disconnect()
        finally:
            self.ok = False

    # --- render path (no driver calls — session caches only) ----------------
    def render(self, frame: Frame, *, status: bool, hist: bool = False,
               max_width: int = 0) -> np.ndarray:
        data = frame.data
        if 0 < max_width < data.shape[1]:
            return self._render_small(frame, max_width, status=status, hist=hist)
        bgr = cv2.cvtColor(self.to8(data), cv2.COLOR_GRAY2BGR)
        if status:
            exp = self.status_exposure_us
            sat = imaging.saturation_fraction(data, self._sat_max)
            txt = f"acq {self.engine.acquisition_fps:5.1f} fps"
            if exp is not None:
                txt += f"   exp {exp/1000.0:.2f} ms"
            if sat > 0.001:
                txt += f"   sat {sat*100:.1f}%"
            cv2.putText(bgr, txt, (10, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                        (0, 255, 0), 1, cv2.LINE_AA)
            state = self.rec_state
            if state != "idle":
                rec = self.recorder
                label = (f"REC {rec.captured}" if state == "recording" and rec is not None
                         else "ENCODING")
                cv2.putText(bgr, label, (bgr.shape[1] - 190, 22),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 255), 2, cv2.LINE_AA)
        if hist:
            imaging.histogram_overlay(bgr, self.to8(data))
        imaging.draw_timestamp(bgr, imaging.eastern_now())
        return bgr

    def _render_small(self, frame: Frame, max_width: int, *, status: bool,
                      hist: bool) -> np.ndarray:
        """``render`` for a viewer that shows the frame smaller than the sensor
        (a dashboard tile). Display only: recordings and timelapses never come
        through here.

        The frame shrinks FIRST (INTER_AREA on the native values, as
        ``_resize_frame``), so the colour conversion, overlays and JPEG all run
        on the small image: a 480 px frame is a ninth of the work. Overlays are
        then drawn at the full frame's pixel sizes — drawn on the full frame and
        shrunk with it they come out a third of their size, too small to read.
        Saturation and the histogram still come from the native frame; averaging
        would hide the few clipped pixels the saturation readout exists for.
        """
        data = frame.data
        h, w = data.shape[:2]
        size = (max_width, max(1, round(h * max_width / w)))
        small = cv2.resize(data, size, interpolation=cv2.INTER_AREA)
        bgr = cv2.cvtColor(self.to8(small), cv2.COLOR_GRAY2BGR)
        bw = bgr.shape[1]
        if status:
            exp = self.status_exposure_us
            sat = imaging.saturation_fraction(data, self._sat_max)
            txt = f"acq {self.engine.acquisition_fps:5.1f} fps"
            if exp is not None:
                txt += f"   exp {exp/1000.0:.2f} ms"
            if sat > 0.001:
                txt += f"   sat {sat*100:.1f}%"
            # A narrow frame shrinks the line to fit rather than cutting it off.
            fs = 0.55
            tw = cv2.getTextSize(txt, cv2.FONT_HERSHEY_SIMPLEX, fs, 1)[0][0]
            if tw > bw - 20:
                fs *= (bw - 20) / tw
                tw = bw - 20
            cv2.putText(bgr, txt, (10, 22), cv2.FONT_HERSHEY_SIMPLEX, fs,
                        (0, 255, 0), 1, cv2.LINE_AA)
            state = self.rec_state
            if state != "idle":
                rec = self.recorder
                label = (f"REC {rec.captured}" if state == "recording" and rec is not None
                         else "ENCODING")
                lw = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.7, 2)[0][0]
                x, y = bw - 10 - lw, 22
                if x < 10 + tw + 12:          # no room beside the status line
                    x, y = max(10, x), 48
                cv2.putText(bgr, label, (x, y), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                            (0, 0, 255), 2, cv2.LINE_AA)
        if hist:
            imaging.histogram_overlay(bgr, self.to8(data))
        imaging.draw_timestamp(bgr, imaging.eastern_now())
        return bgr

    def encode(self, frame: Frame, *, status: bool, hist: bool = False,
               max_width: int = 0) -> bytes:
        ok, jpg = cv2.imencode(".jpg", self.render(frame, status=status, hist=hist,
                                                   max_width=max_width),
                               [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])
        return jpg.tobytes() if ok else b""

    def fresh_frame(self) -> Optional[Frame]:
        """Latest frame matching the current geometry (stale shapes skipped)."""
        frame, _ = self.engine.latest()
        if frame is None:
            return None
        if self.expected_shape is not None and frame.data.shape != self.expected_shape:
            return None
        return frame

    def grab_fresh(self):
        """Wait for a genuinely NEW native frame (for auto-exposure)."""
        _, start = self.engine.latest()
        t0 = perf_counter()
        while perf_counter() - t0 < 2.0:
            f, i = self.engine.latest()
            if f is not None and i >= start + 4:
                return f.data
            sleep(0.005)
        f, _ = self.engine.latest()
        return f.data if f is not None else None

    # --- info / capabilities ------------------------------------------------
    def info(self) -> dict:
        d = {"name": self.name, "token": self.token, "ok": self.ok, "error": self.error,
             "rec_state": self.rec_state,
             "timelapse_running": self.timelapse.running if self.timelapse else False,
             "acquisition_fps": round(self.engine.acquisition_fps, 1),
             "acquisition_errors": self.engine.error_count,
             "orientation": self.engine.orientation.as_dict()}
        pid = getattr(self.camera, "worker_pid", None)
        if pid:
            d["process"] = pid                # the camera's own process
        if self.keeps_settings:
            # What the last start put back from the "last" preset (None: nothing).
            d["restored_settings"] = self.restored
        if self.ok:
            try:
                di = self.camera.device_info
                # width/height describe the frames as DELIVERED — oriented, i.e.
                # what the stream shows and a recording contains.
                w, h = self.engine.orientation.size(*self.camera.image_size())
                d.update({"model": di.get("model"), "serial": di.get("serial"),
                          "width": w, "height": h})
                if self.has_roi:
                    d["roi"] = list(self.camera.get_roi())
                v = self.camera.get("exposure")
                if v.ok:
                    self.status_exposure_us = v.value
            except Exception as exc:
                d["error"] = str(exc)
        return d

    def capabilities(self) -> dict:
        caps = {"controls": self.camera.capabilities(),
                "bit_depth": self.bit_depth,
                "has_roi": self.has_roi,
                "orientation": self.engine.orientation.as_dict()}
        try:
            caps["sensor_size"] = list(self.camera.sensor_size())
            # image_size stays NATIVE — the ROI/binning grid that sensor maths
            # needs. display_size is the oriented frame the stream actually sends.
            iw, ih = self.camera.image_size()
            caps["image_size"] = [iw, ih]
            caps["display_size"] = list(self.engine.orientation.size(iw, ih))
        except Exception:
            pass
        if self.has_roi:
            try:
                caps["roi"] = list(self.camera.get_roi())
                caps["roi_range"] = self.camera.roi_range()
            except Exception:
                caps["has_roi"] = False
        try:
            caps["binning"] = list(self.camera.get_binning())
            caps["binning_range"] = list(self.camera.binning_range())
        except Exception:
            pass
        return caps

    # --- region changes (stop -> geometry -> restart), DESIGN §2.2 ----------
    def change_region(self, action) -> dict:
        with self.lock:
            if not self.ok:
                raise _Conflict("camera not connected")
            if self.rec_state != "idle":
                raise _Conflict("stop recording before changing the region")
            if self.timelapse is not None and self.timelapse.running:
                raise _Conflict("stop the timelapse before changing the region")
            if not self.engine.stop():
                self.error = "acquisition thread wedged in the SDK"
                raise RuntimeError(self.error)   # -> 503; never touch geometry
            try:
                action()                  # driver applies + clamps + reads back
            finally:
                # Restart even if the geometry call failed — driver.start()
                # re-arms and re-applies last-commanded fps/exposure against
                # fresh ranges.
                self.engine.start()
            self._refresh_caches()
            self._remember_locked()
            out = {"capabilities": self.capabilities()}
            out["roi"] = out["capabilities"].get("roi")
            out["image_size"] = out["capabilities"].get("image_size")
            out["display_size"] = out["capabilities"].get("display_size")
            return out

    # --- orientation (software rotate / mirror of every frame) ---------------
    def change_orientation(self, *, op: Optional[str] = None,
                           rotate: Optional[int] = None,
                           mirror: Optional[bool] = None) -> dict:
        """Re-orient the camera: a display-space ``op`` (cw, ccw, flip_h, flip_v,
        reset) or an absolute ``rotate``/``mirror``. Saved per camera.

        Refused while recording or timelapsing, exactly like a region change:
        the recorder latches the frame shape, and one folder of stills must not
        mix orientations. Allowed while disconnected — it is mounting config,
        not camera state.
        """
        with self.lock:
            if self.rec_state != "idle":
                raise _Conflict("stop recording before changing the orientation")
            if self.timelapse is not None and self.timelapse.running:
                raise _Conflict("stop the timelapse before changing the orientation")
            cur = self.engine.orientation
            if op is not None:
                new = cur.compose(op)                 # ValueError -> 422
            else:
                new = Orientation(cur.rotate if rotate is None else rotate,
                                  cur.mirror if mirror is None else mirror)
            orientation.save(self.name, new)          # persist first: a failed
            self.engine.set_orientation(new)          # save changes nothing
            if self.ok:
                self._refresh_caches()
        out = {"orientation": new.as_dict()}
        if self.ok:
            out["capabilities"] = self.capabilities()
        return out

    # --- recording -----------------------------------------------------------
    def record_start(self, max_seconds: float = 0.0, max_frames: int = 0,
                     quality: str = DEFAULT_QUALITY, directory: Optional[str] = None,
                     stem: str = "") -> dict:
        """Start a streaming recording (encoded as it is captured; recorder.py).

        ``directory``: where the file goes (created if missing); default the
        dock's recordings folder. ``stem``: what the file name starts with,
        before the time stamp; default the camera model's slug. Both are for a
        caller that files a recording with others (the panel's named
        acquisitions); the HTTP routes never pass them.

        Raises ValueError for an unknown quality, RuntimeError when it cannot
        record at all (no ffmpeg, disk nearly full).
        """
        if quality not in QUALITIES:
            raise ValueError(f"unknown quality '{quality}' (choose from "
                             f"{', '.join(QUALITIES)})")
        with self.lock:
            if not self.ok:
                raise _Conflict("camera not connected")
            if self.rec_state != "idle":
                raise _Conflict(f"recorder is {self.rec_state}")
            if directory:
                rec_dir = os.path.abspath(directory)
                os.makedirs(rec_dir, exist_ok=True)
            else:
                rec_dir = data_dir("recordings")
            stem = _clean_tag(stem) or _slug(self.camera.device_info)
            path = os.path.join(rec_dir, datetime.now().strftime(
                f"{stem}_%Y%m%d_%H%M%S_%f") + video_extension(quality))
            # The container's frame rate is fixed when the file opens, so it is
            # the rate measured now; the sidecar keeps every frame's real time.
            try:
                fps = self.engine.acquisition_fps or (self.camera.get("fps").value or 30.0)
            except Exception:
                fps = 30.0
            rec = StreamRecorder(path, float(fps or 30.0), self.to8, quality=quality,
                                 stamp=imaging.draw_timestamp, clock=imaging.eastern_now,
                                 stamp_box=imaging.timestamp_box,
                                 max_seconds=max_seconds, max_frames=max_frames)
            try:
                self.recorder = rec
                self.rec_path = path
                self.rec_stats = None
                self.rec_state = "recording"
                self.engine.set_sink(rec.submit)      # LAST — after state is set
            except Exception:
                self.engine.set_sink(None)
                self.recorder, self.rec_state = None, "idle"
                rec.stop_and_encode()                 # no frames: just ends its thread
                raise
            # Always watched: besides the limits, a recording ends itself when the
            # disk runs low or the encoder dies, and the server must finalize it.
            self._start_limit_watchdog(rec)
            return {"rec_state": "recording", "path": path, "quality": quality}

    def record_stop(self) -> dict:
        with self.lock:
            if self.rec_state != "recording":
                raise _Conflict(f"recorder is {self.rec_state}")
            self.engine.set_sink(None)                # barrier: no submit in flight
            path = self._begin_encode_locked()
        return {"rec_state": "encoding", "path": path}

    def _recording_extra(self) -> dict:
        """Pixel scale + geometry for the sidecar, read while the camera is alive.

        Gathered by the caller rather than the encode thread: teardown hands the
        recording to that thread and then disconnects, so anything read there
        would come back empty exactly when a recording is being rescued.
        Each probe stands alone — a missing calibration must not cost the ROI.
        """
        extra: dict = {}
        try:
            cal = calibration.active(self.name)
            if cal:
                extra["um_per_px"] = cal["um_per_px"]
                extra["calibration"] = cal.get("name")
        except Exception:
            pass
        try:
            extra["roi"] = list(self.camera.get_roi()) if self.has_roi else None
        except Exception:
            pass
        try:
            extra["binning"] = list(self.camera.get_binning())
        except Exception:
            pass
        # The frames in the file are oriented; roi and binning above are SENSOR
        # coordinates. This is the key that maps one onto the other.
        extra["orientation"] = self.engine.orientation.as_dict()
        return extra

    def _begin_encode_locked(self) -> str:
        """Hand the current recording to the encode thread; return its path.

        The caller holds the lock and has already detached the sink — that is
        the barrier `stop_and_encode` requires. Shared by the three ways a
        recording ends: the operator stops it, it hits its limit, or the rig is
        being torn down.
        """
        rec, path = self.recorder, self.rec_path
        self.recorder = None
        self.rec_state = "encoding"
        try:
            fps = self.engine.acquisition_fps or (self.camera.get("fps").value or 30.0)
        except Exception:
            fps = 30.0
        try:
            cam_info = self.camera.device_info
        except Exception:
            cam_info = {"name": self.name}
        t = threading.Thread(
            target=self._encode_worker,
            args=(rec, path, float(fps or 30.0), cam_info, self._recording_extra()),
            name="encode", daemon=False)
        self._encode_thread = t
        t.start()
        return path

    def _start_limit_watchdog(self, rec: StreamRecorder) -> None:
        """Finalize a recording that ended itself, without needing a browser.

        The recorder stops *accepting* frames and raises ``limit_reached`` at
        max_seconds/max_frames, when the disk runs low, or when its encoder
        dies (``stop_reason`` says which); something must still call stop. That
        used to be the camera page's poll (cam.js), so such a recording only
        finalized while its tab happened to be open — and the DAQ panel mounts
        camera panes lazily, so switching tabs or reloading stranded it in
        `recording` forever. The server owns it now; the browser call is
        harmless redundancy (it 409s once the state is `encoding`).
        """
        def watch() -> None:
            while True:
                sleep(0.2)
                with self.lock:
                    if self.recorder is not rec or self.rec_state != "recording":
                        return                    # stopped by hand, or torn down
                    if not rec.limit_reached:
                        continue
                    self.engine.set_sink(None)    # barrier, as in record_stop
                    self._begin_encode_locked()
                    return

        threading.Thread(target=watch, name=f"rec-limit-{self.name}",
                         daemon=True).start()

    def _encode_worker(self, rec: StreamRecorder, path: str, fps: float,
                       cam_info: dict, extra: dict) -> None:
        try:
            stats = rec.stop_and_encode(path, fps, self.to8,
                                        stamp=imaging.draw_timestamp, camera=cam_info,
                                        extra=extra)
        except Exception as exc:
            stats = {"ok": False, "error": str(exc), "path": None}
        with self.lock:
            self.rec_stats = stats
            self.rec_state = "idle"
            self._encode_thread = None

    def record_status(self) -> dict:
        with self.lock:
            d = {"rec_state": self.rec_state, "path": self.rec_path or None}
            rec = self.recorder
            if self.rec_state == "recording" and rec is not None:
                d.update({"captured": rec.captured,
                          "elapsed_s": round(rec.elapsed_s, 1),
                          "limit_reached": rec.limit_reached,
                          **rec.status()})   # encoded / behind_s / dropped / bytes / disk
            if self.rec_stats is not None:
                d["stats"] = self.rec_stats
            return d

    # --- timelapse -----------------------------------------------------------
    def timelapse_start(self, interval_s: float, hours: float,
                        directory: str, fmt: str, scale: str = "",
                        resolution: str = "full") -> dict:
        with self.lock:
            if not self.ok:
                raise _Conflict("camera not connected")
            if self.timelapse is not None and self.timelapse.running:
                st = self.timelapse.status()
                st["already_running"] = True
                return st
            interval_s = float(interval_s)
            if interval_s < 1.0:
                raise ValueError("interval must be at least 1 second")
            hours = float(hours)
            if hours < 0:
                raise ValueError("hours must be >= 0 (0 = run until stopped)")
            fmt = (fmt or "tiff").lower()
            if fmt not in imaging.SNAPSHOT_FORMATS:
                raise ValueError(f"format must be one of {', '.join(imaging.SNAPSHOT_FORMATS)}")
            scale = (scale or _default_scale(fmt)).lower()
            if scale not in SNAPSHOT_SCALES:
                raise ValueError(f"scale must be one of {', '.join(SNAPSHOT_SCALES)}")
            resolution = (resolution or "full").lower()
            if resolution not in RESOLUTIONS:
                raise ValueError(f"resolution must be one of {', '.join(RESOLUTIONS)}")
            directory = (directory or "").strip() or datetime.now().strftime(
                f"captures/timelapse_{_slug(self.camera.device_info)}_%Y%m%d_%H%M%S")
            directory = resolve(directory)
            try:
                os.makedirs(directory, exist_ok=True)
            except OSError as exc:
                raise ValueError(f"cannot create save directory: {exc}")
            self.timelapse = Timelapse(self, interval_s, hours * 3600.0, directory,
                                       fmt, scale, resolution)
            return self.timelapse.status()

    def timelapse_stop(self) -> dict:
        with self.lock:
            tl = self.timelapse
            if tl is None:
                return {"running": False}
            tl.signal_stop()
        tl.join()                      # join OUTSIDE the lock (slow disk safe)
        return tl.status()

    def timelapse_status(self) -> dict:
        tl = self.timelapse
        return tl.status() if tl is not None else {"running": False}

    # --- presets --------------------------------------------------------------
    def save_preset(self, name: str) -> dict:
        path = presets.save(self.name, name,
                            presets.capture(self.camera, has_roi=self.has_roi))
        return {"saved": name, "path": path}

    def load_preset(self, name: str) -> dict:
        settings = presets.load(self.name, name)
        with self.lock:
            if not self.ok:
                raise _Conflict("camera not connected")
            presets.apply(self.camera, settings, set_roi=False)
        if self.has_roi and settings.get("roi"):
            x, y, w, h = (int(v) for v in settings["roi"])
            self.change_region(lambda: self.camera.set_roi(x, y, w, h))
        else:
            self._refresh_caches()
        self.remember_settings()
        return {"loaded": name, "settings": settings}

    def list_presets(self) -> list:
        return presets.list_presets(self.name)


# --------------------------------------------------------------------------- #
# app assembly
# --------------------------------------------------------------------------- #

def start_all(sessions: dict) -> None:
    """Connect + start every session. NEVER raises (per-session isolation)."""
    # Only for Zeluxes driven in this process (CAMERA_DOCK_ISOLATE without them);
    # one in a process of its own searches there, and the SDK never loads here.
    # Seed the Thorlabs handle table before anything opens: open_camera() fails
    # with "Serial number not found" unless discover_available_cameras() has run
    # on the shared SDK. Doing it here, with nothing open, is the only condition
    # we have evidence for.
    try:
        if any(type(s.camera).__module__ == "camera_dock.drivers.zelux"
               for s in list(sessions.values())):
            from .drivers import tsi
            tsi.discover(force=True)
    except Exception:
        pass
    for s in list(sessions.values()):
        try:
            s.start()
        except Exception as exc:          # belt and braces — start() shouldn't raise
            s.ok, s.error = False, str(exc)


def finalize_recordings(sessions: dict, timeout: float = 600.0) -> list:
    """Stop and finish every running recording, keeping the cameras open.

    The panel's "stop all" and "shut down" controls come through here. Teardown
    (``stop_all``) now saves a running recording too, since the streaming
    recorder only has to close its file; this is the path that leaves the
    cameras running. Two passes for the same reason ``stop_all`` uses two — every
    camera must stop capturing before any finish is waited on, or the clips stop
    being co-terminal.

    Never raises. Returns the names of the cameras that were finalized.
    """
    finalized = []
    snapshot = list(sessions.values())
    for s in snapshot:
        try:
            if s.rec_state == "recording":
                s.record_stop()               # detach sink + spawn the encode
                finalized.append(s.name)
        except Exception as exc:
            s.error = str(exc)
            print(f"[{s.name}] could not stop recording: {exc}", flush=True)
    for s in snapshot:
        try:
            s.join_encode(timeout=timeout)    # then wait for the files
        except Exception as exc:
            s.error = str(exc)
            print(f"[{s.name}] error finalizing recording: {exc}", flush=True)
    return finalized


def stop_all(sessions: dict) -> None:
    """Stop every session; one bad disconnect never skips the rest.

    Fast even mid-recording: a running recording is saved, not discarded, and
    finishing a streamed file is only closing it (see ``_stop_locked``). Two
    passes — every camera stops acquiring first, then the files are waited on —
    so no camera keeps capturing while another's file closes.
    """
    # Under the roster lock, so a camera mid-add finishes connecting and is
    # stopped here rather than slipping in after the snapshot (see _roster_lock).
    with _roster_lock:
        snapshot = list(sessions.values())
        for s in snapshot:
            try:
                s.begin_stop()            # pass 1: everything stops acquiring
            except Exception as exc:
                s.error = str(exc)
                print(f"[{s.name}] error during stop: {exc}", flush=True)
    for s in snapshot:
        try:
            s.join_encode()               # pass 2: wait for the files
        except Exception as exc:
            s.error = str(exc)
            print(f"[{s.name}] error finalizing recording: {exc}", flush=True)
    # Last: release the process-wide Thorlabs SDK, once every camera is closed.
    # Never before — closing it under a live handle is a segfault.
    try:
        from .drivers import tsi
        tsi.shutdown()
    except Exception:
        pass


def _clean_tag(tag: str) -> str:
    """A folder-safe tag: letters, digits, _ . - (anything else becomes _)."""
    out = "".join(c if c in _TOKEN_CHARS else "_" for c in (tag or "").strip())
    return out.strip("_.-")[:60]


class AllCameras:
    """Timelapse all and record all: one action on every connected camera.

    Built on each session's own timelapse_start / record_start, so the per-camera
    rules still hold: a camera already in a timelapse of its own (or recording)
    is left alone and reported. It remembers what it started, so stop ends only
    that, unless asked for every one.

    Timelapse folders: captures/timelapse_<YYYYMMDD_HHMM>[_<tag>]/<role>_<camera>/
    (camera alone without a role). They are manual captures: never reduced.
    A camera that drops out of a running timelapse-all rejoins it when it is
    connected again (a disconnect clears its timelapse; a stop by hand does not,
    so a camera stopped from its own page stays stopped).
    """

    REJOIN_S = 5.0

    def __init__(self, sessions: dict, role_of=None) -> None:
        self.sessions = sessions
        self.role_of = role_of
        self.lock = threading.Lock()
        self.tl: Optional[dict] = None        # the last timelapse-all
        self.rec: Optional[dict] = None       # the last record-all
        self._rejoin: Optional[threading.Thread] = None

    def _role(self, name: str) -> str:
        try:
            return str(self.role_of(name) or "") if self.role_of else ""
        except Exception:
            return ""

    # --- timelapse all -------------------------------------------------------
    def _tl_ours(self, s: "CameraSession") -> bool:
        run, tl = self.tl, s.timelapse
        d = run["cameras"].get(s.name) if run else None
        return bool(d and tl is not None and tl.running
                    and os.path.normcase(tl.directory) == os.path.normcase(d))

    def timelapse_start(self, interval_s: float, tag: str = "", hours: float = 0.0,
                        fmt: str = "png", scale: str = "view",
                        resolution: str = "full") -> dict:
        interval_s = float(interval_s)
        if not interval_s >= 1.0:
            raise ValueError("interval must be at least 1 second (at most 1 Hz)")
        hours = float(hours or 0.0)
        if hours < 0:
            raise ValueError("hours must be >= 0 (0 = until stopped)")
        fmt = (fmt or "png").lower()
        if fmt not in imaging.SNAPSHOT_FORMATS:
            raise ValueError(f"format must be one of {', '.join(imaging.SNAPSHOT_FORMATS)}")
        scale = (scale or _default_scale(fmt)).lower()
        if scale not in SNAPSHOT_SCALES:
            raise ValueError(f"scale must be one of {', '.join(SNAPSHOT_SCALES)}")
        resolution = (resolution or "full").lower()
        if resolution not in RESOLUTIONS:
            raise ValueError(f"resolution must be one of {', '.join(RESOLUTIONS)}")
        tag = _clean_tag(tag)
        with self.lock:
            snapshot = list(self.sessions.values())
            if any(self._tl_ours(s) for s in snapshot):
                raise _Conflict("a timelapse-all is running: stop it first")
            base = "captures/timelapse_" + datetime.now().strftime("%Y%m%d_%H%M") + (
                f"_{tag}" if tag else "")
            run_dir, k = base, 2
            while os.path.exists(resolve(run_dir)):   # never mix two runs in a folder
                run_dir, k = f"{base}-{k}", k + 1
            started, already, failed, skipped = {}, [], {}, []
            for s in snapshot:
                if not s.ok:
                    skipped.append(s.name)
                    continue
                role = self._role(s.name)
                sub = f"{role}_{s.name}" if role else s.name
                try:
                    st = s.timelapse_start(interval_s, hours, f"{run_dir}/{sub}",
                                           fmt, scale, resolution)
                except Exception as exc:
                    failed[s.name] = str(exc)
                    continue
                if st.get("already_running"):
                    already.append(s.name)
                else:
                    started[s.name] = st["dir"]
            if started:
                self.tl = {"dir": resolve(run_dir), "interval_s": interval_s, "tag": tag,
                           "hours": hours, "fmt": fmt, "scale": scale,
                           "resolution": resolution, "cameras": started,
                           "started": datetime.now().isoformat(timespec="seconds"),
                           "started_unix": time.time(), "stopped": False}
                self._start_rejoin()
        return {"started": list(started), "already_running": already, "failed": failed,
                "skipped": skipped, "dir": resolve(run_dir) if started else None,
                "interval_s": interval_s}

    def timelapse_stop(self, every: bool = False) -> dict:
        with self.lock:
            if self.tl is not None:
                self.tl["stopped"] = True     # no rejoin from here on
            names = [s.name for s in list(self.sessions.values())
                     if s.timelapse is not None and s.timelapse.running
                     and (every or self._tl_ours(s))]
        stopped = {}
        for name in names:
            s = self.sessions.get(name)
            if s is None:
                continue
            try:
                st = s.timelapse_stop()
                stopped[name] = {"taken": st.get("taken"), "dir": st.get("dir")}
            except Exception as exc:
                stopped[name] = {"error": str(exc)}
        return {"stopped": stopped}

    def timelapse_status(self) -> dict:
        snapshot = list(self.sessions.values())
        run = self.tl
        ours = [s for s in snapshot if self._tl_ours(s)]
        others = [s.name for s in snapshot
                  if s.timelapse is not None and s.timelapse.running and s not in ours]
        cams = {}
        if run:
            for name in run["cameras"]:
                s = self.sessions.get(name)
                if s is None:
                    cams[name] = {"state": "removed"}
                elif s in ours:
                    cams[name] = dict(s.timelapse_status(), state="capturing")
                else:
                    cams[name] = {"state": "disconnected" if not s.ok else "stopped"}
        return {"running": bool(ours), "capturing": [s.name for s in ours],
                "others": others, "run": run, "cameras": cams}

    def _start_rejoin(self) -> None:
        if self._rejoin is not None and self._rejoin.is_alive():
            return
        self._rejoin = threading.Thread(target=self._rejoin_loop, name="tl-all-rejoin",
                                        daemon=True)
        self._rejoin.start()

    def _rejoin_loop(self) -> None:
        while True:
            sleep(self.REJOIN_S)
            run = self.tl
            if run is None or run["stopped"]:
                return
            if run["hours"] and time.time() > run["started_unix"] + run["hours"] * 3600:
                return
            for name, d in list(run["cameras"].items()):
                s = self.sessions.get(name)
                # timelapse None = it went with a disconnect (or never ran here);
                # a stopped Timelapse object = stopped by hand: leave it.
                if s is None or not s.ok or s.timelapse is not None:
                    continue
                left = (run["started_unix"] + run["hours"] * 3600 - time.time()) / 3600 \
                    if run["hours"] else 0.0
                try:
                    with self.lock:
                        if self.tl is not run or run["stopped"]:
                            return
                        s.timelapse_start(run["interval_s"], max(left, 0.0), d,
                                          run["fmt"], run["scale"], run["resolution"])
                    print(f"[{name}] rejoined the timelapse-all", flush=True)
                except Exception:
                    pass

    # --- record all ------------------------------------------------------------
    def _rec_ours(self, s: "CameraSession") -> bool:
        run = self.rec
        return bool(run and s.rec_state == "recording"
                    and run["cameras"].get(s.name) == s.rec_path)

    def record_start(self, max_seconds: float = 0.0, quality: str = DEFAULT_QUALITY,
                     directory: Optional[str] = None) -> dict:
        """Record every connected camera at once.

        ``directory``: put every file there, each named
        ``<role>_<camera>_<time stamp>`` (``<camera>_...`` without a role) so
        one folder of several cameras says which file is which. Default: each
        camera's usual file in the dock's recordings folder. For the panel's
        named acquisitions; the HTTP route does not take it.
        """
        if quality not in QUALITIES:
            raise ValueError(f"unknown quality '{quality}' (choose from {', '.join(QUALITIES)})")
        max_seconds = float(max_seconds or 0.0)
        if max_seconds < 0:
            raise ValueError("max_seconds must be >= 0 (0 = until stopped)")
        with self.lock:
            snapshot = list(self.sessions.values())
            if any(self._rec_ours(s) for s in snapshot):
                raise _Conflict("a record-all is running: stop it first")
            started, busy, failed, skipped = {}, {}, {}, []
            for s in snapshot:
                if not s.ok:
                    skipped.append(s.name)
                    continue
                try:
                    if directory:
                        role = self._role(s.name)
                        stem = f"{role}_{s.name}" if role else s.name
                        started[s.name] = s.record_start(max_seconds, 0, quality,
                                                         directory=directory,
                                                         stem=stem)["path"]
                    else:
                        started[s.name] = s.record_start(max_seconds, 0, quality)["path"]
                except _Conflict as exc:
                    busy[s.name] = str(exc)
                except Exception as exc:
                    failed[s.name] = str(exc)
            if started:
                self.rec = {"cameras": started, "quality": quality,
                            "max_seconds": max_seconds, "directory": directory,
                            "started": datetime.now().isoformat(timespec="seconds"),
                            "started_unix": time.time()}
        return {"started": list(started), "busy": busy, "failed": failed,
                "skipped": skipped, "paths": started}

    def record_stop(self, every: bool = False) -> dict:
        with self.lock:
            names = [s.name for s in list(self.sessions.values())
                     if s.rec_state == "recording" and (every or self._rec_ours(s))]
        stopped = {}
        for name in names:
            s = self.sessions.get(name)
            if s is None:
                continue
            try:
                stopped[name] = s.record_stop()["path"]
            except Exception as exc:
                stopped[name] = f"error: {exc}"
        return {"stopped": stopped}

    def record_status(self) -> dict:
        snapshot = list(self.sessions.values())
        run = self.rec
        ours = [s for s in snapshot if self._rec_ours(s)]
        others = [s.name for s in snapshot if s.rec_state == "recording" and s not in ours]
        cams = {}
        if run:
            for name in run["cameras"]:
                s = self.sessions.get(name)
                if s is None:
                    cams[name] = {"rec_state": "removed"}
                    continue
                st = s.record_status()
                if not self._rec_ours(s) and st.get("rec_state") == "recording":
                    st = {"rec_state": "idle"}     # recording something else now
                cams[name] = st
        elapsed = None
        if ours and run:
            elapsed = round(time.time() - run["started_unix"], 1)
        return {"running": bool(ours), "recording": [s.name for s in ours],
                "others": others, "run": run, "elapsed_s": elapsed, "cameras": cams,
                "qualities": {k: v["label"] for k, v in QUALITIES.items()},
                "default_quality": DEFAULT_QUALITY}


def create_app(sessions: dict, *, manage_lifecycle: bool = True,
               remove_guard=None, on_roster_change=None, role_of=None,
               archive=True):
    """Build the FastAPI app for ``{name: CameraSession}``.

    ``manage_lifecycle=False`` omits the startup/shutdown lifespan so a parent
    app (xsphere_daq.panel) can own start_all/stop_all itself. All pages derive
    their API base from window.location, so mounting under any prefix works.

    The roster can change while the app runs (POST /cameras/add,
    POST /cam/{name}/remove); ``sessions`` is mutated in place, so a parent that
    holds the same dict sees every change. Two optional hooks let the parent
    take part, because the dock cannot know what else is using a camera:

    ``remove_guard(name) -> str | None``: a reason to refuse removing that
    camera now (the panel's: a capture or run list is using it), or None.

    ``on_roster_change(tokens)``: called with the roster's tokens, in order,
    after every add or remove (the panel saves them so a restart keeps the
    change). If it raises, the change still stands and the reply says it was
    not saved.

    ``role_of(name) -> str``: the camera's role (closeup, wide, ...), for the
    archive's frames.csv and the timelapse-all folder names.

    ``archive``: the always-on archive (archive.py), built here unless False;
    an Archive instance is used as is. It is ``app.state.archive`` and runs
    from ``start()`` to ``stop()``: the lifespan below does both, and a parent
    with manage_lifecycle=False calls them itself.
    """
    if isinstance(archive, Archive):
        arch = archive
    else:
        arch = Archive(sessions, role_of=role_of) if archive else None
    allcams = AllCameras(sessions, role_of=role_of)

    @asynccontextmanager
    async def lifespan(app):
        start_all(sessions)
        if arch is not None:
            arch.start()
        try:
            yield
        finally:
            if arch is not None:
                arch.stop()
            stop_all(sessions)

    app = FastAPI(lifespan=lifespan) if manage_lifecycle else FastAPI()
    app.state.archive = arch
    app.state.all_cameras = allcams

    def sess(name: str, *, need_ok: bool = True) -> CameraSession:
        s = sessions.get(name)
        if s is None:
            raise HTTPException(404, f"no camera '{name}'")
        if need_ok and not s.ok:
            raise HTTPException(503, f"camera '{name}' unavailable: {s.error}")
        return s

    # --- pages / static ---
    # These are read from disk per request and are edited often (the UI is the
    # eval surface). Tell browsers to revalidate, or an edit silently doesn't
    # reach the page until someone hard-reloads.
    def _page(fname: str) -> FileResponse:
        return FileResponse(os.path.join(_STATIC, fname),
                            headers={"Cache-Control": "no-cache"})

    @app.get("/")
    def index():
        return _page("index.html")

    @app.get("/static/{fname}")
    def static_file(fname: str):
        path = os.path.join(_STATIC, os.path.basename(fname))
        if not os.path.isfile(path):
            raise HTTPException(404)
        return _page(os.path.basename(fname))

    @app.get("/favicon.ico")
    def favicon():
        return FileResponse(os.path.join(_STATIC, "xsphere.ico"))

    @app.get("/cam/{name}")
    def cam_page(name: str):
        if name not in sessions:
            raise HTTPException(404)
        return _page("cam.html")

    @app.get("/cameras")
    def cameras():
        return [s.info() for s in list(sessions.values())]

    # --- stream / snapshot ---
    @app.get("/cam/{name}/stream")
    def stream(name: str, e: int = 0, hist: int = 0, w: int = 0):
        # w = the widest the viewer will show it, in device pixels: a frame wider
        # than that is shrunk before encoding (CameraSession._render_small). 0 or
        # anything at least the frame's width is the full frame, byte for byte.
        # Floored so the overlays always have room to draw.
        width = max(w, MIN_STREAM_WIDTH) if w > 0 else 0
        s = sess(name)

        async def mjpeg():
            period = 1.0 / STREAM_FPS
            while s.ok:
                frame = s.fresh_frame()
                if frame is not None:
                    jpg = await asyncio.to_thread(s.encode, frame, status=True,
                                                  hist=bool(hist), max_width=width)
                    if jpg:
                        yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                               + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
                await asyncio.sleep(period)

        return StreamingResponse(mjpeg(),
                                 media_type="multipart/x-mixed-replace; boundary=frame",
                                 headers={"Cache-Control": "no-store"})

    @app.get("/cam/{name}/snapshot")
    def snapshot(name: str):
        s = sess(name)
        frame = s.fresh_frame()
        if frame is None:
            raise HTTPException(503, "no frame yet")
        return Response(content=s.encode(frame, status=False), media_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})

    @app.post("/cam/{name}/snapshot/save")
    def snapshot_save(name: str, fmt: str = "tiff", scale: str = ""):
        s = sess(name)
        scale = (scale or _default_scale(fmt)).lower()
        if scale not in SNAPSHOT_SCALES:
            raise HTTPException(422, f"scale must be one of {', '.join(SNAPSHOT_SCALES)}")
        frame = s.fresh_frame()
        if frame is None:
            raise HTTPException(503, "no frame yet")
        base = datetime.now().strftime(f"{_slug(s.camera.device_info)}_%Y%m%d_%H%M%S_%f")
        data = _scale_frame(frame.data, scale, s.to8, s.bit_depth)
        return {"path": imaging.save_snapshot(
            data, os.path.join(data_dir("captures"), base), fmt), "scale": scale}

    # --- info / capabilities / controls ---
    @app.get("/cam/{name}/info")
    def info(name: str):
        return sess(name, need_ok=False).info()

    @app.get("/cam/{name}/capabilities")
    def capabilities(name: str):
        return sess(name).capabilities()

    @app.post("/cam/{name}/control/{ctl}")
    def set_control(name: str, ctl: str, value: float, normalized: bool = False):
        s = sess(name)
        with s.lock:
            if not s.ok:
                raise HTTPException(503, "camera disconnected")
            result = s.camera.set(ctl, value, normalized=normalized)
        if not result.supported:
            raise HTTPException(422, result.error)
        if not result.ok:
            raise HTTPException(422, result.error)
        if ctl == "exposure" and result.value is not None:
            s.status_exposure_us = result.value
        if ctl == "gain" and result.value is not None:
            s.status_gain = result.value
        se = result.side_effects.get("exposure")
        if se and se.get("value") is not None:
            s.status_exposure_us = se["value"]
        sg = result.side_effects.get("gain")
        if sg and sg.get("value") is not None:
            s.status_gain = sg["value"]
        # Any control: an fps or pixel-clock change can move the exposure too.
        s.remember_settings()
        return {"control": ctl, **result.as_dict()}

    @app.get("/cam/{name}/control/{ctl}")
    def get_control(name: str, ctl: str):
        result = sess(name).camera.get(ctl)
        if not result.supported:
            raise HTTPException(422, result.error)
        return {"control": ctl, **result.as_dict()}

    @app.post("/cam/{name}/auto_exposure")
    def auto_exposure(name: str):
        s = sess(name)
        if s.rec_state != "idle":
            raise HTTPException(409, "stop recording before auto-exposure")
        exp = imaging.auto_expose(s.camera, s.grab_fresh)
        s.status_exposure_us = exp
        s.remember_settings()
        return {"exposure": exp}

    # --- geometry ---
    def _region(s: CameraSession, action):
        try:
            return s.change_region(action)
        except _Conflict as exc:
            raise HTTPException(409, str(exc))
        except RuntimeError as exc:
            raise HTTPException(503, str(exc))
        except Exception as exc:
            raise HTTPException(422, str(exc))

    @app.post("/cam/{name}/roi")
    def set_roi(name: str, x: int, y: int, w: int, h: int):
        s = sess(name)
        if not s.has_roi:
            raise HTTPException(422, "ROI not supported")
        return _region(s, lambda: s.camera.set_roi(x, y, w, h))

    @app.post("/cam/{name}/roi/reset")
    def reset_roi(name: str):
        s = sess(name)
        if not s.has_roi:
            raise HTTPException(422, "ROI not supported")
        return _region(s, s.camera.reset_roi)

    @app.post("/cam/{name}/binning")
    def set_binning(name: str, bx: int, by: int):
        s = sess(name)
        return _region(s, lambda: s.camera.set_binning(bx, by))

    # --- orientation ---
    @app.get("/cam/{name}/orientation")
    def get_orientation(name: str):
        return sess(name, need_ok=False).engine.orientation.as_dict()

    @app.post("/cam/{name}/orientation")
    def set_orientation(name: str, op: Optional[str] = None,
                        rotate: Optional[int] = None, mirror: Optional[bool] = None):
        s = sess(name, need_ok=False)
        if op is None and rotate is None and mirror is None:
            raise HTTPException(422, "give op=cw|ccw|flip_h|flip_v|reset, "
                                     "or rotate= and/or mirror=")
        try:
            return s.change_orientation(op=op, rotate=rotate, mirror=mirror)
        except _Conflict as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        except OSError as exc:
            raise HTTPException(500, f"could not save the orientation: {exc}")

    # --- recording ---
    @app.post("/cam/{name}/record/start")
    def record_start(name: str, max_seconds: float = 0.0, max_frames: int = 0,
                     quality: str = DEFAULT_QUALITY):
        try:
            return sess(name).record_start(max_seconds, max_frames, quality)
        except _Conflict as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:                 # unknown quality
            raise HTTPException(422, str(exc))
        except RuntimeError as exc:               # no ffmpeg / disk nearly full
            raise HTTPException(503, str(exc))

    @app.post("/cam/{name}/record/stop")
    def record_stop(name: str):
        try:
            return sess(name, need_ok=False).record_stop()
        except _Conflict as exc:
            raise HTTPException(409, str(exc))

    @app.get("/cam/{name}/record/status")
    def record_status(name: str):
        return sess(name, need_ok=False).record_status()

    # --- timelapse ---
    @app.post("/cam/{name}/timelapse/start")
    def timelapse_start(name: str, interval: float = 30.0, hours: float = 0.0,
                        dir: str = "", fmt: str = "tiff", scale: str = "",
                        resolution: str = "full"):
        s = sess(name)
        try:
            return s.timelapse_start(interval, hours, dir, fmt, scale, resolution)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        except _Conflict as exc:
            raise HTTPException(409, str(exc))

    @app.post("/cam/{name}/timelapse/stop")
    def timelapse_stop(name: str):
        return sess(name, need_ok=False).timelapse_stop()

    @app.get("/cam/{name}/timelapse/status")
    def timelapse_status(name: str):
        return sess(name, need_ok=False).timelapse_status()

    # --- the always-on archive ---
    def _arch() -> Archive:
        if arch is None:
            raise HTTPException(503, "the archive is off in this server")
        return arch

    @app.get("/archive/status")
    def archive_status():
        return _arch().status()

    @app.get("/archive/config")
    def archive_config():
        return _arch().get_config()

    @app.post("/archive/config")
    def archive_set_config(enabled: Optional[bool] = None, rate_hz: Optional[float] = None,
                           interval_s: Optional[float] = None,
                           resolution: Optional[str] = None, camera: Optional[str] = None,
                           camera_enabled: Optional[bool] = None):
        if interval_s is not None:
            if rate_hz is not None:
                raise HTTPException(422, "give rate_hz or interval_s, not both")
            if interval_s <= 0:
                raise HTTPException(422, "interval_s must be > 0")
            rate_hz = 1.0 / interval_s
        try:
            return _arch().set_config(enabled=enabled, rate_hz=rate_hz,
                                      resolution=resolution, camera=camera,
                                      camera_enabled=camera_enabled)
        except _ArchiveRefused as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @app.get("/archive/days")
    def archive_days():
        return _arch().days()

    # --- every camera at once ---
    @app.get("/all/status")
    def all_status():
        """One poll for the dashboard: archive, timelapse all, record all."""
        return {"archive": arch.status() if arch is not None else {"available": False},
                "timelapse": allcams.timelapse_status(),
                "record": allcams.record_status()}

    @app.post("/all/timelapse/start")
    def all_timelapse_start(interval: Optional[float] = None,
                            rate_hz: Optional[float] = None, tag: str = "",
                            hours: float = 0.0, fmt: str = "png", scale: str = "view",
                            resolution: str = "full"):
        if (interval is None) == (rate_hz is None):
            raise HTTPException(422, "give interval= (seconds) or rate_hz=")
        if rate_hz is not None:
            if rate_hz <= 0:
                raise HTTPException(422, "rate_hz must be > 0")
            interval = 1.0 / rate_hz
        try:
            return allcams.timelapse_start(interval, tag, hours, fmt, scale, resolution)
        except _Conflict as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @app.post("/all/timelapse/stop")
    def all_timelapse_stop(every: bool = False):
        return allcams.timelapse_stop(every=every)

    @app.get("/all/timelapse/status")
    def all_timelapse_status():
        return allcams.timelapse_status()

    @app.post("/all/record/start")
    def all_record_start(max_seconds: float = 0.0, quality: str = DEFAULT_QUALITY):
        try:
            return allcams.record_start(max_seconds, quality)
        except _Conflict as exc:
            raise HTTPException(409, str(exc))
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    @app.post("/all/record/stop")
    def all_record_stop(every: bool = False):
        return allcams.record_stop(every=every)

    @app.get("/all/record/status")
    def all_record_status():
        return allcams.record_status()

    # --- calibration (pixel -> micrometre scale) ---
    @app.get("/cam/{name}/calibration")
    def get_calibration(name: str):
        sess(name, need_ok=False)
        return calibration.document(name)

    @app.post("/cam/{name}/calibration/save")
    def save_calibration(name: str, um_per_px: float, cal: str = "default",
                         label: str = "", notes: str = ""):
        sess(name, need_ok=False)
        try:
            calibration.save_entry(name, cal, um_per_px, label=label, notes=notes)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        return calibration.document(name)

    @app.post("/cam/{name}/calibration/load")
    def load_calibration(name: str, cal: str):
        sess(name, need_ok=False)
        try:
            calibration.set_active(name, cal)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc))
        return calibration.document(name)

    @app.post("/cam/{name}/calibration/clear")
    def clear_calibration(name: str):
        sess(name, need_ok=False)
        calibration.set_active(name, None)
        return calibration.document(name)

    @app.post("/cam/{name}/calibration/delete")
    def delete_calibration(name: str, cal: str):
        sess(name, need_ok=False)
        calibration.delete_entry(name, cal)
        return calibration.document(name)

    # --- presets ---
    @app.get("/cam/{name}/presets")
    def list_presets(name: str):
        return sess(name).list_presets()

    @app.post("/cam/{name}/presets/save")
    def save_preset(name: str, preset: str = "default"):
        return sess(name).save_preset(preset)

    @app.post("/cam/{name}/presets/load")
    def load_preset(name: str, preset: str = "default"):
        s = sess(name)
        try:
            return s.load_preset(preset)
        except FileNotFoundError:
            raise HTTPException(404, f"no preset '{preset}'")
        except _Conflict as exc:
            raise HTTPException(409, str(exc))

    # --- connect / disconnect ---
    @app.post("/cam/{name}/connect")
    def cam_connect(name: str):
        s = sess(name, need_ok=False)
        s.start()
        if not s.ok:
            raise HTTPException(503, s.error or "failed to connect")
        return {"connected": True}

    @app.post("/cam/{name}/disconnect")
    def cam_disconnect(name: str):
        s = sess(name, need_ok=False)
        with s.lock:
            if s.rec_state == "recording":
                raise HTTPException(409, "stop recording before disconnecting")
            if s.timelapse is not None and s.timelapse.running:
                raise HTTPException(409, "stop the timelapse before disconnecting")
            s._stop_locked()
        return {"connected": False}

    # --- roster: add / remove cameras while the rig runs ---
    def _roster_changed() -> dict:
        """Tell the parent; never let its failure undo or hide the change."""
        if on_roster_change is None:
            return {}
        try:
            on_roster_change([s.token for s in list(sessions.values())])
            return {"saved": True}
        except Exception as exc:
            print(f"[roster] change not saved: {exc}", flush=True)
            return {"saved": False, "save_error": str(exc)}

    def _same_unit(s: CameraSession, serial: str) -> bool:
        # "zelux" (no serial), "ids:N" and "dcc:N" can all be the same unit, so
        # the key alone does not say whether a detected camera is already here.
        try:
            return bool(serial) and s.ok and str(s.camera.device_info.get("serial")) == serial
        except Exception:
            return False

    @app.get("/drivers")
    def drivers(scan: int = 0):
        """What can be added: driver tokens, and with ?scan=1 the attached units.

        Scanning enumerates the hardware (drivers.detect), so it is the
        operator's explicit action, never part of a poll.
        """
        out = {"drivers": registered_drivers(), "detected": None}
        if scan:
            found = detect_cameras()
            snapshot = list(sessions.values())
            for d in found:
                d["in_panel"] = (token_key(d["token"]) in sessions
                                 or any(_same_unit(s, d["serial"]) for s in snapshot))
            out["detected"] = found
        return out

    @app.post("/cameras/add")
    def cameras_add(token: str):
        """Bring a camera into the roster and connect it.

        A token whose driver exists is added even if it does not connect (not
        plugged in yet, a mistyped serial): it appears as unavailable with the
        reason and a connect button, exactly like an unreachable camera named
        on the command line, and can be removed again. An unknown driver is
        refused outright: that is a typo with nothing to retry.
        """
        token = (token or "").strip()
        base, _, serial = token.partition(":")
        if not base or not set(base + serial) <= _TOKEN_CHARS:
            raise HTTPException(422, "a camera is a driver name, optionally with "
                                     ":SERIAL (e.g. zelux:32943, ids:4103060588, sim)")
        if base not in registered_drivers():
            raise HTTPException(422, make_camera(token).reason)
        key = token_key(token)
        with _roster_lock:
            if key in sessions:
                raise HTTPException(409, f"'{key}' is already in the panel")
            s = CameraSession(key, make_camera(token), token=token)
            s.start()                         # never raises: ok / error
            sessions[key] = s
            saved = _roster_changed()
        print(f"[roster] added {key}" + ("" if s.ok else f" (not connected: {s.error})"),
              flush=True)
        return {**s.info(), **saved}

    @app.post("/cam/{name}/remove")
    def cam_remove(name: str):
        """Release a camera and take it out of the roster.

        Refused while it records, runs a timelapse or is still finishing a
        file, for the reason disconnect refuses: the operator asked for a
        camera to go away, not for a recording to be cut. A camera that cannot
        be released (a wedged acquisition) stays in the roster, so the handle
        is never left open with nothing left that could close it.
        """
        with _roster_lock:
            s = sess(name, need_ok=False)
            reason = remove_guard(name) if remove_guard is not None else None
            if reason:
                raise HTTPException(409, reason)
            with s.lock:
                if s.rec_state == "recording":
                    raise HTTPException(409, "stop recording before removing this camera")
                if s.rec_state == "encoding":
                    raise HTTPException(409, "still finishing its recording; try again in a moment")
                if s.timelapse is not None and s.timelapse.running:
                    raise HTTPException(409, "stop the timelapse before removing this camera")
                try:
                    s._stop_locked()
                except Exception as exc:
                    raise HTTPException(503, f"could not release '{name}': {exc}")
                if getattr(s.camera, "is_connected", False):
                    raise HTTPException(503, s.error or f"could not release '{name}'")
            del sessions[name]
            saved = _roster_changed()
        print(f"[roster] removed {name}", flush=True)
        return {"removed": name, **saved}

    return app


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def _make_camera(token: str):
    """Back-compat alias for the parent panel; see drivers.make_camera."""
    return make_camera(token)


def serve(sessions: dict, host: str = "127.0.0.1", port: int = 8000) -> None:
    import uvicorn
    uvicorn.run(create_app(sessions), host=host, port=port)


def main() -> None:
    parser = argparse.ArgumentParser(description="Stream and control cameras over the web.")
    parser.add_argument("cameras", nargs="+",
                        help="cameras to serve: a driver token, or token:SERIAL to "
                             "pick a specific unit (e.g. zelux, zelux:12345). "
                             "Several Zeluxes are fine; name each serial. Each "
                             "runs in a process of its own (drivers/isolated.py).")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    sessions = {}
    for tok in args.cameras:
        key = token_key(tok)                 # URL-safe /cam/{key} namespace
        if key in sessions:
            raise SystemExit(f"duplicate camera '{tok}' — each must be distinct")
        sessions[key] = CameraSession(key, make_camera(tok), token=tok)
    serve(sessions, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
