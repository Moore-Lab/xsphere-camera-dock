"""Streaming recorder — encode while recording, so a take can run for hours.

The recorder this replaces (HybridRecorder) buffered raw frames — 2 GB of RAM,
then a raw spill file — and encoded only after stop, single-threaded, to
3-channel FFV1. A Zelux at 35 fps is ~109 MB/s raw, so twenty minutes meant
~130 GB of spill per camera: the disk filled before the encode even began, and
the encode then ran about as long as the take. (2026-10-15; DESIGN §4.)

This one streams:

1. **Hot path** (acquisition thread): ``submit`` puts the frame on a bounded
   queue without blocking. If the encoder ever falls ``queue_seconds`` behind,
   the frame is dropped and *counted* (its time kept for the sidecar) — it is
   never allowed to stall acquisition. Only queued frames get metadata, so the
   sidecars stay frame-for-frame aligned with the video.
2. **Encoder thread**: 8-bit conversion, timestamp burn-in, then a pipe write
   to an ``ffmpeg`` subprocess that compresses on its own cores at below-normal
   priority. The file grows while you record.
3. **Finish** (``stop_and_encode`` — the old name and signature, so the
   session's hand-off code is unchanged): drain the short backlog, close
   ffmpeg, write the sidecars. Well under a second, whatever the take's length.

Quality presets (:data:`QUALITIES`) trade size for fidelity. Measured on real
full-frame Zelux frames: every preset runs at 10x real time or better per
stream, and all four rig cameras recording together at "high" added ~8 % CPU.
H.264 goes to fragmented MP4 — plays in the browser (offline measure), and a
take interrupted by a crash is still readable up to its last 2 s fragment.
Lossless FFV1 goes to AVI as before; at ~127 GB/h per Zelux it is for short
takes.

A recording also ends itself — through the same ``limit_reached`` flag the
session's watchdog already acts on — when the disk runs low or the encoder
dies; ``stop_reason`` says which.
"""

from __future__ import annotations

import collections
import glob
import os
import queue
import shutil
import subprocess
import threading
from datetime import datetime, timedelta
from time import perf_counter, time as unix_time
from typing import Callable, Optional

import numpy as np

from . import metadata
from .base import Frame

# Convert a native mono frame (uint8/uint16) to a uint8 2-D array for video.
To8Bit = Callable[[np.ndarray], np.ndarray]
# Burn an overlay (e.g. a timestamp) onto an 8-bit frame, given its wall time.
Stamp = Callable[[np.ndarray, datetime], None]
# Where that overlay sits on a (width, height) frame: (x, y, w, h), or None.
StampBox = Callable[[int, int, datetime], Optional[tuple]]

# name -> preset. gb_per_hour: one full-frame Zelux at 35 fps on real frames
# (2026-10-15); darker or smaller frames are much smaller (the DCx: ~0.1 GB/h).
QUALITIES = {
    "high": {"label": "high (H.264, near-lossless)", "codec": "libx264", "crf": 18,
             "ext": ".mp4", "gb_per_hour": 46},
    "standard": {"label": "standard (H.264)", "codec": "libx264", "crf": 23,
                 "ext": ".mp4", "gb_per_hour": 20},
    "compact": {"label": "compact (H.264, small files)", "codec": "libx264", "crf": 28,
                "ext": ".mp4", "gb_per_hour": 4},
    "lossless": {"label": "lossless (FFV1, very large)", "codec": "ffv1",
                 "ext": ".avi", "gb_per_hour": 127},
}
DEFAULT_QUALITY = "high"

QUEUE_SECONDS = 3.0                 # backlog the encoder may fall behind before drops
MIN_FREE_BYTES = 5_000_000_000      # a recording ends itself below this much free disk
FINISH_TIMEOUT_S = 120.0            # longest a finish waits for the backlog to drain

_ffmpeg_path: Optional[str] = None


def find_ffmpeg() -> Optional[str]:
    """The ffmpeg executable: ``XSPHERE_FFMPEG``, then PATH, then a winget install.

    winget (``Gyan.FFmpeg``) adds itself to PATH only for shells started after
    the install, so a panel launched from an older console would not see it.
    """
    global _ffmpeg_path
    if _ffmpeg_path and os.path.isfile(_ffmpeg_path):
        return _ffmpeg_path
    found = os.environ.get("XSPHERE_FFMPEG") or shutil.which("ffmpeg")
    if not found and os.name == "nt":
        local = os.environ.get("LOCALAPPDATA", "")
        hits = sorted(glob.glob(os.path.join(
            local, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "*", "bin", "ffmpeg.exe")))
        found = hits[-1] if hits else None
    _ffmpeg_path = found if found and os.path.isfile(found) else None
    return _ffmpeg_path


def video_extension(quality: str) -> str:
    return QUALITIES[quality]["ext"]


def _ffmpeg_cmd(ffmpeg: str, quality: str, w: int, h: int, fps: float, path: str) -> list:
    """The encoder's command line.

    ``-r`` on the OUTPUT matters: left to itself ffmpeg snaps a rate within
    ~0.5 % of a "standard" one (240, 120, ...) to it, then drops frames to hold
    that rate. Until 2026-11-14 the close-up at 241 fps lost 0.34-0.58 % of its
    frames that way, spread through the file, with nothing recorded about which
    (so frame i in the file was no longer hwclock entry i). With the output rate
    equal to the input rate, frame i in is frame i out, at every rate.
    ``-progress`` reports the frames actually written (and any dup/drop), which
    ``stop_and_encode`` checks against the frames it sent.
    """
    q = QUALITIES[quality]
    rate = f"{fps:.6g}"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostats", "-y",
           "-progress", "pipe:1",
           "-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{w}x{h}",
           "-framerate", rate, "-i", "pipe:0", "-r", rate]
    if q["codec"] == "ffv1":
        cmd += ["-c:v", "ffv1", "-level", "3", "-g", "1", "-slices", "24",
                "-threads", "8", "-pix_fmt", "gray"]
    else:
        if w % 2 or h % 2:                       # yuv420p needs even sides
            cmd += ["-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2"]
        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", str(q["crf"]),
                "-pix_fmt", "yuv420p", "-g", str(max(1, round(2 * fps))), "-threads", "4",
                # a fragment per keyframe: a killed take stays readable
                "-movflags", "+frag_keyframe+empty_moov+default_base_moof"]
    return cmd + [path]


class StreamRecorder:
    """Encode frames to ``path`` as they arrive; sidecars on finish."""

    def __init__(self, path: str, fps: float, to_8bit: To8Bit, *,
                 quality: str = DEFAULT_QUALITY,
                 stamp: Optional[Stamp] = None,
                 clock: Optional[Callable[[], datetime]] = None,
                 stamp_box: Optional[StampBox] = None,
                 max_frames: int = 0,             # 0 = unlimited
                 max_seconds: float = 0.0,        # 0 = unlimited
                 queue_seconds: float = QUEUE_SECONDS,
                 min_free_bytes: int = MIN_FREE_BYTES) -> None:
        if quality not in QUALITIES:
            raise ValueError(f"unknown quality '{quality}' "
                             f"(choose from {', '.join(QUALITIES)})")
        self.ffmpeg = find_ffmpeg()
        if self.ffmpeg is None:
            raise RuntimeError("ffmpeg not found: install it (winget install Gyan.FFmpeg) "
                               "or point XSPHERE_FFMPEG at ffmpeg.exe")
        self.path = path
        self.fps = float(fps) if fps and fps > 0 else 30.0
        self.quality = quality
        self.max_frames = int(max_frames)
        self.max_seconds = float(max_seconds)
        self.min_free_bytes = int(min_free_bytes)
        self.limit_reached = False
        self.stop_reason: Optional[str] = None
        self._to8, self._stamp, self._clock = to_8bit, stamp, clock
        self._stamp_box = stamp_box

        free = self._disk_free()
        if free is not None and free < self.min_free_bytes:
            raise RuntimeError(f"only {free / 1e9:.1f} GB free on the recordings disk")
        self._disk_free_bytes = free

        # Parallel, index-aligned per-frame metadata — queued frames only.
        self._times: list[float] = []
        self._hw_counts: list[Optional[int]] = []
        self._hw_ts: list[Optional[float]] = []
        self._drop_times: list[float] = []

        self._queue: "queue.Queue[tuple]" = queue.Queue(
            maxsize=max(8, int(queue_seconds * self.fps)))
        self._shape: Optional[tuple] = None
        self._t0_perf: Optional[float] = None
        self._t0_wall: Optional[datetime] = None
        self._start_unix: Optional[float] = None
        self._t_first: Optional[float] = None
        self._t_last: Optional[float] = None
        self._captured = 0
        self._dropped = 0
        self._written = 0
        self._closed = False

        self._proc: Optional[subprocess.Popen] = None
        self._progress: dict = {}           # ffmpeg's last -progress block
        self._progress_thread: Optional[threading.Thread] = None
        self._stderr = collections.deque(maxlen=20)
        self._error: Optional[str] = None
        self._thread = threading.Thread(target=self._encode_loop, name="encoder",
                                        daemon=True)
        self._thread.start()

    @property
    def captured(self) -> int:
        return self._captured

    @property
    def elapsed_s(self) -> float:
        if self._t_first is None:
            return 0.0
        return (self._t_last or self._t_first) - self._t_first

    def status(self) -> dict:
        """Live encoder state for the UI (cheap; no locks)."""
        backlog = self._queue.qsize()
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = 0
        d = {"quality": self.quality, "encoded": self._written, "dropped": self._dropped,
             "behind_s": round(backlog / self.fps, 2), "bytes": size}
        if self._disk_free_bytes is not None:
            d["disk_free_gb"] = round(self._disk_free_bytes / 1e9, 1)
        if self.stop_reason:
            d["stop_reason"] = self.stop_reason
        if self._error:
            d["error"] = self._error
        return d

    # --- hot path (acquisition thread) ------------------------------------
    def submit(self, frame: Frame, index: int, t: float) -> None:
        """Accept one frame: a non-blocking enqueue, or a counted drop."""
        if self._closed or self.limit_reached:
            return
        data, meta = frame.data, frame.meta
        if self._shape is None:
            self._shape = data.shape
            self._t_first = self._t0_perf = t
            self._start_unix = unix_time()
            if self._clock is not None:
                self._t0_wall = self._clock()   # wall time anchored to first frame
        elif data.shape != self._shape:
            return                              # stale-geometry frame — never record
        self._t_last = t
        try:
            self._queue.put_nowait((data, t))
        except queue.Full:
            self._dropped += 1                  # encoder behind: never block capture
            self._drop_times.append(t)
            return
        self._times.append(t)
        self._hw_counts.append(meta.hw_count)
        self._hw_ts.append(meta.hw_timestamp_ns)
        self._captured += 1
        if self.max_frames and self._captured >= self.max_frames:
            self._end("frame limit reached")
        elif self.max_seconds and t - self._t_first >= self.max_seconds:
            self._end("time limit reached")

    def _end(self, reason: str) -> None:
        """Stop accepting; the session's watchdog sees the flag and finalizes."""
        if self.stop_reason is None:
            self.stop_reason = reason
        self.limit_reached = True

    # --- encoder thread ----------------------------------------------------
    def _encode_loop(self) -> None:
        next_disk_check = 0.0
        while True:
            try:
                data, t = self._queue.get(timeout=0.2)
            except queue.Empty:
                if self._closed:
                    break                       # finished and drained
                continue
            if self._error is None:
                try:
                    self._write(data, t)
                except Exception as exc:        # ffmpeg died, disk error, ...
                    tail = " | ".join(self._stderr)
                    self._fail(f"encoder stopped: {tail or exc}")
            now = perf_counter()
            if now >= next_disk_check:
                next_disk_check = now + 1.0
                self._check_disk()

    def _write(self, data: np.ndarray, t: float) -> None:
        img = self._to8(data)
        if self._stamp is not None and self._t0_wall is not None:
            if np.shares_memory(img, data):
                img = img.copy()                # never draw on the engine's frame
            self._stamp(img, self._t0_wall + timedelta(seconds=t - self._t0_perf))
        if self._proc is None:
            self._open(img.shape)
        self._proc.stdin.write(np.ascontiguousarray(img, dtype=np.uint8).tobytes())
        self._written += 1

    def _open(self, shape) -> None:
        h, w = shape
        flags = 0
        if os.name == "nt":
            # Below-normal priority: acquisition outranks compression. No console:
            # Ctrl+C in the panel's window must reach the panel (which finishes
            # this file), not kill the encoder under it.
            flags = subprocess.BELOW_NORMAL_PRIORITY_CLASS | subprocess.CREATE_NO_WINDOW
        self._proc = subprocess.Popen(
            _ffmpeg_cmd(self.ffmpeg, self.quality, w, h, self.fps, self.path),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=flags)
        threading.Thread(target=self._drain_stderr, args=(self._proc,),
                         name="encoder-log", daemon=True).start()
        self._progress_thread = threading.Thread(
            target=self._drain_progress, args=(self._proc,),
            name="encoder-progress", daemon=True)
        self._progress_thread.start()

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        for line in proc.stderr:
            self._stderr.append(line.decode("utf-8", "replace").strip())

    def _drain_progress(self, proc: subprocess.Popen) -> None:
        """Keep ffmpeg's frame/dup/drop counters (``-progress pipe:1``)."""
        for line in proc.stdout:
            key, sep, value = line.decode("ascii", "replace").strip().partition("=")
            if sep and key in ("frame", "dup_frames", "drop_frames"):
                try:
                    self._progress[key] = int(value)
                except ValueError:
                    pass

    def _frame_check(self, sent: int) -> tuple[dict, Optional[str]]:
        """What ffmpeg says it wrote, against the frames it was sent.

        Returns (sidecar fields, warning or None). A mismatch means the file's
        frame i is no longer the sidecar's entry i; it should not happen since
        the output rate is pinned, so it is reported loudly if it ever does.
        """
        p = dict(self._progress)
        out = p.get("frame")
        if out is None:
            return {}, None
        info = {"encoder_frames_out": out,
                "encoder_dup_frames": p.get("dup_frames", 0),
                "encoder_drop_frames": p.get("drop_frames", 0)}
        if out == sent:
            return info, None
        return info, (f"the encoder wrote {out} frames of the {sent} it was sent "
                      f"(dropped {info['encoder_drop_frames']}, duplicated "
                      f"{info['encoder_dup_frames']}): frames in the file no longer "
                      f"match the sidecar's per-frame times one to one")

    def _fail(self, msg: str) -> None:
        self._error = msg
        self._end(msg)

    def _disk_free(self) -> Optional[float]:
        try:
            return shutil.disk_usage(os.path.dirname(os.path.abspath(self.path))).free
        except OSError:
            return None

    def _check_disk(self) -> None:
        free = self._disk_free()
        self._disk_free_bytes = free
        if free is not None and free < self.min_free_bytes and not self.limit_reached:
            self._end(f"disk nearly full ({free / 1e9:.1f} GB left)")

    def _stamp_info(self, w: int, h: int) -> dict:
        """The burned-in clock's rectangle, for the sidecar: analysis masks it.

        ``timestamp_box_xywh`` is [x, y, width, height] in the video's pixels
        (top-left origin); inside it every pixel was halved and the digits
        drawn over. null: the frame was too small for a clock. Absent: the
        recorder drew no clock, or was not told where it goes.
        """
        if self._stamp is None or self._stamp_box is None or self._t0_wall is None:
            return {}
        try:
            box = self._stamp_box(w, h, self._t0_wall)
        except Exception:
            return {}
        return {"timestamp_box_xywh": [int(v) for v in box] if box else None}

    # --- finish (session's encode thread; never the capture path) ---------
    def stop_and_encode(self, path: Optional[str] = None, fps: Optional[float] = None,
                        to_8bit: Optional[To8Bit] = None, stamp: Optional[Stamp] = None,
                        camera: Optional[dict] = None,
                        extra: Optional[dict] = None) -> dict:
        """Stop accepting, drain the backlog, close the file, write sidecars.

        ``path``/``fps``/``to_8bit``/``stamp`` were fixed at construction (the
        file is written as frames arrive) and are accepted only so the session's
        hand-off keeps its signature. Call after the engine's sink is detached
        (``set_sink(None)`` is a barrier — no submit is in flight afterwards).
        """
        self._closed = True
        stop_unix = unix_time()
        t0 = perf_counter()
        self._thread.join(timeout=FINISH_TIMEOUT_S)
        if self._thread.is_alive() and self._proc is not None:
            self._proc.kill()                   # wedged encoder: unblock the write
            self._thread.join(timeout=10.0)
        if self._proc is not None:
            try:
                self._proc.stdin.close()        # EOF: ffmpeg flushes and closes the file
            except OSError:
                pass
            try:
                rc = self._proc.wait(timeout=60.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                rc = self._proc.wait()
            if rc != 0 and self._error is None:
                self._error = f"ffmpeg exited {rc}: {' | '.join(self._stderr)}"
            if self._progress_thread is not None:
                self._progress_thread.join(timeout=5.0)   # EOF follows the exit

        n = self._written                       # frames sent to the encoder
        ok = n > 0 and os.path.exists(self.path)
        frame_info, frame_warning = self._frame_check(n) if ok else ({}, None)
        sidecar = None
        if ok:
            h, w = self._shape
            q = QUALITIES[self.quality]
            info = {"quality": self.quality,
                    "codec": q["codec"] + (f" crf {q['crf']}" if "crf" in q else ""),
                    "encoder_dropped": self._dropped,
                    **({"stop_reason": self.stop_reason} if self.stop_reason else {}),
                    **({"encoder_error": self._error} if self._error else {}),
                    **({"dropped_sw_times": self._drop_times[:10000]}
                       if self._drop_times else {}),
                    **self._stamp_info(w, h),
                    **frame_info,
                    **({"encoder_warning": frame_warning} if frame_warning else {}),
                    **(extra or {})}
            sidecar = metadata.write_sidecars(
                self.path, t_sw=self._times[:n], hw_counts=self._hw_counts[:n],
                hw_ts_ns=self._hw_ts[:n], camera=camera, width=w, height=h,
                nominal_fps=self.fps, start_unix=self._start_unix, stop_unix=stop_unix,
                extra=info)

        span = (self._times[n - 1] - self._times[0]) if n >= 2 else 0.0
        try:
            size = os.path.getsize(self.path)
        except OSError:
            size = 0
        out = {
            "ok": ok, "path": self.path if ok else None, "sidecar": sidecar,
            "quality": self.quality, "captured": self._captured, "encoded": n,
            "dropped": self._dropped, "limit_reached": self.limit_reached,
            "capture_fps": round((n - 1) / span, 1) if span > 0 else 0.0,
            "capture_seconds": round(span, 3),
            "encode_seconds": round(perf_counter() - t0, 3),
            "bytes": size,
        }
        if "encoder_frames_out" in frame_info:
            out["frames_in_file"] = frame_info["encoder_frames_out"]
        if frame_warning:
            out["warning"] = frame_warning
        if self.stop_reason:
            out["stop_reason"] = self.stop_reason
        if self._error:
            out["error"] = self._error
        return out
