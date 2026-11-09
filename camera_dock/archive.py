"""Always-on camera archive: every camera at 1 Hz, all the time, on the data drive.

The layout is the contract in D:\\xsphere-data\\README.md, which the reducer
(xsphere_daq/archive_reduce.py) is written against:

    <root>\\camera\\archive\\<YYYY-MM-DD>\\<camera>\\<HH>\\<camera>_<YYYYMMDD>_<HHMMSS>_<ffffff>.png
    <root>\\camera\\archive\\<YYYY-MM-DD>\\<camera>\\frames.csv   one row per saved frame

Local time; <camera> is the session name (zelux-32943), which follows the serial.

A permanent record, not a capture: it never freezes the camera. It is not a
Timelapse, so region, orientation, exposure and binning changes go through
while it runs, and frames simply change size; every frame's settings go into
frames.csv. A manual timelapse supersedes it on that camera: the archive pauses
there (counted) and resumes when the timelapse ends.

It costs the stream nothing. One thread samples engine.latest() (no driver
call: settings come from the session's caches), another encodes and writes,
with a short queue between them. A slow disk drops a frame (counted), it is
never waited for.

Safety: the root is $XSPHERE_DATA_ROOT, else D:\\xsphere-data. A missing or
unwritable root, or less than 50 GB free, pauses the archive and status says
why. It never falls back to another drive (C: is nearly full), and it never
creates the root. Errors go into status, never into the camera loop.
"""

from __future__ import annotations

import csv
import io
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from time import perf_counter
from typing import Callable, Optional

import cv2

DEFAULT_ROOT = r"D:\xsphere-data"
ENV_ROOT = "XSPHERE_DATA_ROOT"
MIN_FREE_GB = 50.0
DEFAULT_RATE_HZ = 1.0
MIN_RATE_HZ = 1.0 / 3600            # one frame an hour
MAX_RATE_HZ = 2.0                   # ~200 GB/day at full size: the disk decides
RESOLUTIONS = {"full": 1, "half": 2}
SCALE = "view"                      # 8-bit, what the live view shows
QUEUE_MAX = 16                      # frames waiting for the writer, all cameras
HEALTH_EVERY_S = 30.0               # root + free-space check
REDUCE_AFTER_DAYS = 14              # the reducer's rule (README), for the pages
REDUCE_RULE = "first frame in each 100 s bin"
REDUCER_TASK = "xsphere archive reduce"   # Windows task, registered by archive_reduce.py

CSV_COLUMNS = ["unix_s", "local_time", "file", "width", "height", "exposure_us",
               "gain", "frame_index", "role", "roi", "orientation", "bit_depth",
               "scale", "resolution"]

_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Refused(Exception):
    """A config change the archive will not make (-> 409)."""


def data_root() -> tuple:
    """(root, source): $XSPHERE_DATA_ROOT when set, else D:\\xsphere-data."""
    env = os.environ.get(ENV_ROOT, "").strip()
    if env:
        return os.path.abspath(env), "env"
    return DEFAULT_ROOT, "default"


def is_sim(session) -> bool:
    """A simulated camera (token 'sim' or 'sim:N')."""
    tok = str(getattr(session, "token", "") or getattr(session, "name", ""))
    return tok.partition(":")[0].lower() == "sim"


def _orient_str(o) -> str:
    try:
        return f"rot{int(o.rotate)}" + ("+mirror" if o.mirror else "")
    except Exception:
        return ""


def _num(v) -> str:
    if v is None:
        return ""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return ""
    return str(int(v)) if v == int(v) else f"{v:.6g}"


def _gb(n) -> float:
    return round(n / 1e9, 1)


def reducer_task(timeout: float = 5.0) -> Optional[dict]:
    """The reducer's scheduled task as Windows reports it, or None off Windows."""
    if os.name != "nt":
        return None
    try:
        r = subprocess.run(["schtasks", "/query", "/tn", REDUCER_TASK, "/fo", "LIST", "/v"],
                           capture_output=True, text=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as exc:
        return {"name": REDUCER_TASK, "found": False, "error": str(exc)}
    if r.returncode != 0:
        return {"name": REDUCER_TASK, "found": False}
    f = {}
    for line in r.stdout.splitlines():
        k, sep, v = line.partition(":")
        k = k.strip()
        if sep and k and k not in f:          # first trigger block wins
            f[k] = v.strip()
    return {"name": REDUCER_TASK, "found": True, "next_run": f.get("Next Run Time"),
            "last_run": f.get("Last Run Time"), "last_result": f.get("Last Result"),
            "status": f.get("Status"), "schedule": f.get("Schedule Type")}


class _CamStats:
    def __init__(self) -> None:
        self.state = "starting"
        self.taken = 0
        self.stale = 0          # no new frame since the last tick
        self.dropped = 0        # writer behind: frame dropped, not waited for
        self.superseded = 0     # ticks skipped for a manual timelapse
        self.missed = 0         # no frame at all, or one from the old geometry
        self.errors = 0
        self.last_error = ""
        self.last_file = ""
        self.last_unix = None
        self.last_size = None
        self.bytes = 0
        self.last_index = -1


class Archive:
    """The always-on archive over a session roster (``{name: CameraSession}``).

    ``role_of(name) -> str`` names a camera's role for frames.csv (the panel's
    experiment roles); without it the column is empty. Nothing runs until
    ``start()``; ``stop()`` drains what is queued.
    """

    def __init__(self, sessions: dict, *, root: Optional[str] = None,
                 role_of: Optional[Callable[[str], str]] = None,
                 min_free_gb: float = MIN_FREE_GB) -> None:
        if root is None:
            root, source = data_root()
        else:
            root, source = os.path.abspath(root), "arg"
        self.sessions = sessions
        self.root = root
        self.root_source = source
        self.dir = os.path.join(root, "camera", "archive")
        self.config_path = os.path.join(self.dir, "archive_config.json")
        self.role_of = role_of
        self.min_free_gb = float(min_free_gb)
        self._lock = threading.Lock()
        self._stats: dict = {}
        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._tick_thread: Optional[threading.Thread] = None
        self._write_thread: Optional[threading.Thread] = None
        self._paused = "not started"
        self._disk: Optional[dict] = None
        self._health_due = 0.0
        self._loop_error = ""
        self._tally: dict = {}                # (day, cam) -> [frames, bytes] this process
        self._bytes = 0
        self._first_write = None
        self._started = None
        self._config_loaded = False
        self.config_saved: Optional[bool] = None
        self.config_error = ""
        self.config = self._default_config()
        self._load_config()
        self._sizer = _DaySizer(self)
        self._task = (0.0, None)

    # --- config ------------------------------------------------------------
    @staticmethod
    def _default_config() -> dict:
        return {"enabled": True, "rate_hz": DEFAULT_RATE_HZ, "resolution": "full",
                "cameras": {}}

    def _load_config(self) -> None:
        """Read archive_config.json if the root has one. A bad file keeps the
        defaults (archive on) and says so; it is never overwritten unasked."""
        try:
            with open(self.config_path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            self._config_loaded = os.path.isdir(self.root)
            return
        except Exception as exc:
            self.config_error = f"could not read {self.config_path}: {exc}"
            self._config_loaded = os.path.isdir(self.root)
            return
        cfg = self._default_config()
        try:
            cfg["enabled"] = bool(raw.get("enabled", True))
            r = float(raw.get("rate_hz", DEFAULT_RATE_HZ))
            if MIN_RATE_HZ <= r <= MAX_RATE_HZ:
                cfg["rate_hz"] = r
            if raw.get("resolution") in RESOLUTIONS:
                cfg["resolution"] = raw["resolution"]
            cams = raw.get("cameras") or {}
            cfg["cameras"] = {str(k): bool(v) for k, v in cams.items()}
        except Exception as exc:
            self.config_error = f"ignored part of {self.config_path}: {exc}"
        with self._lock:
            self.config = cfg
        self._config_loaded = True

    def _save_config(self) -> None:
        """Write the config beside the archive (atomically). Never creates the root."""
        if not os.path.isdir(self.root):
            raise OSError(f"data root {self.root} not found")
        os.makedirs(self.dir, exist_ok=True)
        with self._lock:
            doc = dict(self.config, cameras=dict(self.config["cameras"]))
        doc["updated"] = datetime.now().isoformat(timespec="seconds")
        doc["_about"] = ("Always-on camera archive settings (camera_dock/archive.py). "
                         "Changed live from the panel's Timelapse page; read at start.")
        tmp = self.config_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
        os.replace(tmp, self.config_path)

    def get_config(self) -> dict:
        with self._lock:
            cfg = dict(self.config, cameras=dict(self.config["cameras"]))
        cfg.update({"path": self.config_path, "saved": self.config_saved,
                    "error": self.config_error, "resolutions": list(RESOLUTIONS),
                    "min_rate_hz": MIN_RATE_HZ, "max_rate_hz": MAX_RATE_HZ})
        return cfg

    def set_config(self, *, enabled: Optional[bool] = None, rate_hz: Optional[float] = None,
                   resolution: Optional[str] = None, camera: Optional[str] = None,
                   camera_enabled: Optional[bool] = None) -> dict:
        """Change the config live and persist it. ValueError for a bad value,
        Refused when a simulated panel would rewrite the real archive's file."""
        if (self.root_source == "default" and self.sessions
                and all(is_sim(s) for s in list(self.sessions.values()))):
            raise Refused("this panel has only simulated cameras: it does not change the "
                          "real archive's settings (set XSPHERE_DATA_ROOT to test)")
        if rate_hz is not None:
            rate_hz = float(rate_hz)
            if not (MIN_RATE_HZ <= rate_hz <= MAX_RATE_HZ):
                raise ValueError(f"rate must be between {MIN_RATE_HZ:.6g} and "
                                 f"{MAX_RATE_HZ:g} Hz")
        if resolution is not None and resolution not in RESOLUTIONS:
            raise ValueError(f"resolution must be one of {', '.join(RESOLUTIONS)}")
        if (camera is None) != (camera_enabled is None):
            raise ValueError("give camera= and camera_enabled= together")
        with self._lock:
            self._config_loaded = True        # a live change beats a file read later
            cfg = self.config
            if enabled is not None:
                cfg["enabled"] = bool(enabled)
            if rate_hz is not None:
                cfg["rate_hz"] = rate_hz
            if resolution is not None:
                cfg["resolution"] = resolution
            if camera is not None:
                cfg["cameras"][str(camera)] = bool(camera_enabled)
        self._wake.set()                      # a new rate starts now
        try:
            self._save_config()
            self.config_saved, self.config_error = True, ""
        except Exception as exc:
            self.config_saved = False
            self.config_error = f"applied, but not saved: {exc}"
        return self.get_config()

    # --- lifecycle -----------------------------------------------------------
    def start(self) -> None:
        """Start the sampler and the writer. Idempotent; never raises."""
        if self._tick_thread is not None and self._tick_thread.is_alive():
            return
        self._stop.clear()
        self._started = time.time()
        self._health_due = 0.0
        self._write_thread = threading.Thread(target=self._write_loop,
                                              name="archive-write", daemon=True)
        self._tick_thread = threading.Thread(target=self._tick_loop,
                                             name="archive-tick", daemon=True)
        self._write_thread.start()
        self._tick_thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Stop sampling, write what is queued (bounded), end both threads."""
        self._stop.set()
        self._wake.set()
        t = self._tick_thread
        if t is not None:
            t.join(timeout=timeout)
        try:
            self._queue.put(None, timeout=timeout)     # after the queued frames
        except queue.Full:
            pass
        w = self._write_thread
        if w is not None:
            w.join(timeout=timeout)
        self._paused = "stopped"

    @property
    def running(self) -> bool:
        t = self._tick_thread
        return t is not None and t.is_alive()

    # --- health --------------------------------------------------------------
    def _check_health(self) -> str:
        """'' when the archive may write, else why not."""
        if not os.path.isdir(self.root):
            return (f"data root {self.root} not found (the archive never writes "
                    f"anywhere else)")
        try:
            du = shutil.disk_usage(self.root)
        except OSError as exc:
            return f"cannot read the free space on {self.root}: {exc}"
        self._disk = {"total_gb": _gb(du.total), "free_gb": _gb(du.free),
                      "min_free_gb": self.min_free_gb, "checked": time.time()}
        if du.free < self.min_free_gb * 1e9:
            drive = os.path.splitdrive(self.root)[0] or self.root
            return (f"only {du.free / 1e9:.0f} GB free on {drive} (the archive "
                    f"pauses below {self.min_free_gb:.0f} GB)")
        try:
            os.makedirs(self.dir, exist_ok=True)
            probe = os.path.join(self.dir, f".probe-{os.getpid()}")
            with open(probe, "wb") as fh:
                fh.write(b"ok")
            os.remove(probe)
        except OSError as exc:
            return f"cannot write to {self.dir}: {exc}"
        return ""

    # --- sampler ---------------------------------------------------------------
    def _tick_loop(self) -> None:
        next_t = perf_counter()
        while not self._stop.is_set():
            wait = next_t - perf_counter()
            if wait > 0 and self._wake.wait(wait):
                self._wake.clear()
                next_t = perf_counter()        # config changed: tick now
                continue
            if self._stop.is_set():
                break
            try:
                self._tick()
                self._loop_error = ""
            except Exception as exc:           # a bug must not end the archive
                self._loop_error = f"{type(exc).__name__}: {exc}"
            period = 1.0 / max(MIN_RATE_HZ, float(self.config["rate_hz"]))
            next_t += period
            now = perf_counter()
            if next_t < now:                   # fell behind: skip, never burst
                next_t = now + period - ((now - next_t) % period)

    def _tick(self) -> None:
        mono = time.monotonic()
        if mono >= self._health_due:
            self._paused = self._check_health()
            self._health_due = mono + HEALTH_EVERY_S
            if not self._paused and not self._config_loaded:
                self._load_config()            # the root came back: its config counts
        with self._lock:
            cfg = dict(self.config, cameras=dict(self.config["cameras"]))
        for s in list(self.sessions.values()):
            st = self._stat(s.name)
            try:
                st.state = self._sample(s, st, cfg)
            except Exception as exc:
                st.errors += 1
                st.last_error = f"{type(exc).__name__}: {exc}"
                st.state = "error"

    def _stat(self, name: str) -> _CamStats:
        st = self._stats.get(name)
        if st is None:
            st = self._stats[name] = _CamStats()
        return st

    def _role(self, name: str) -> str:
        if self.role_of is None:
            return ""
        try:
            return str(self.role_of(name) or "")
        except Exception:
            return ""

    def _sample(self, s, st: _CamStats, cfg: dict) -> str:
        if not cfg["enabled"]:
            return "off"
        if not cfg["cameras"].get(s.name, True):
            return "off for this camera"
        if is_sim(s) and self.root_source == "default":
            return "sim"                       # never into the real archive
        if not s.ok:
            return "disconnected"
        tl = s.timelapse
        if tl is not None and tl.running:
            st.superseded += 1
            return "superseded"
        if self._paused:
            return "paused"
        frame, index = s.engine.latest()
        if frame is None:
            st.missed += 1
            return "no frame"
        if index == st.last_index:
            st.stale += 1
            return "archiving"
        exp = s.expected_shape
        if exp is not None and tuple(frame.data.shape[:2]) != tuple(exp):
            st.missed += 1                     # geometry changing: settings not yet cached
            return "archiving"
        age = perf_counter() - frame.meta.t_sw
        unix = time.time() - (age if 0.0 <= age < 3600.0 else 0.0)
        roi = s.status_roi
        job = {"name": s.name, "data": frame.data, "to8": s.to8, "index": index,
               "unix": unix, "resolution": cfg["resolution"],
               "exposure_us": s.status_exposure_us, "gain": s.status_gain,
               "roi": " ".join(str(int(v)) for v in roi) if roi else "",
               "orientation": _orient_str(s.engine.orientation),
               "bit_depth": s.bit_depth, "role": self._role(s.name)}
        try:
            self._queue.put_nowait(job)
        except queue.Full:
            st.dropped += 1
            return "archiving"
        st.last_index = index
        return "archiving"

    # --- writer ----------------------------------------------------------------
    def _write_loop(self) -> None:
        while True:
            try:
                job = self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._stop.is_set():
                    return
                continue
            if job is None:
                return
            try:
                self._write(job)
            except Exception as exc:
                st = self._stat(job["name"])
                st.errors += 1
                st.last_error = f"{type(exc).__name__}: {exc}"
                self._health_due = 0.0         # re-check the root on the next tick

    def _write(self, job: dict) -> None:
        if not os.path.isdir(self.root):       # never recreate a vanished root
            raise OSError(f"data root {self.root} not found")
        data = job["data"]
        n = RESOLUTIONS.get(job["resolution"], 1)
        if n > 1:
            h, w = data.shape[:2]
            data = cv2.resize(data, (max(1, w // n), max(1, h // n)),
                              interpolation=cv2.INTER_AREA)
        img = job["to8"](data)
        ok, buf = cv2.imencode(".png", img)
        if not ok:
            raise IOError("PNG encode failed")
        png = buf.tobytes()
        dt = datetime.fromtimestamp(job["unix"])
        day, hour = dt.strftime("%Y-%m-%d"), dt.strftime("%H")
        cam = job["name"]
        cam_dir = os.path.join(self.dir, day, cam)
        hour_dir = os.path.join(cam_dir, hour)
        fname = f"{cam}_{dt.strftime('%Y%m%d_%H%M%S_%f')}.png"
        os.makedirs(hour_dir, exist_ok=True)
        path = os.path.join(hour_dir, fname)
        tmp = path + ".part"                   # a crash leaves no half PNG
        with open(tmp, "wb") as fh:
            fh.write(png)
        os.replace(tmp, path)

        hh, ww = img.shape[:2]
        row = [f"{job['unix']:.6f}", dt.strftime("%Y-%m-%d %H:%M:%S.%f"),
               f"{hour}/{fname}", ww, hh, _num(job["exposure_us"]), _num(job["gain"]),
               job["index"], job["role"], job["roi"], job["orientation"],
               job["bit_depth"], SCALE, job["resolution"]]
        csv_path = os.path.join(cam_dir, "frames.csv")
        out = io.StringIO()
        wr = csv.writer(out, lineterminator="\n")
        try:
            new = os.path.getsize(csv_path) == 0
        except OSError:
            new = True
        if new:
            wr.writerow(CSV_COLUMNS)
        wr.writerow(row)
        line = out.getvalue()
        # Open, append, close per row: a crash loses at most this row.
        with open(csv_path, "a", newline="", encoding="utf-8") as fh:
            fh.write(line)

        nbytes = len(png) + len(line)
        st = self._stat(cam)
        with self._lock:
            t = self._tally.setdefault((day, cam), [0, 0])
            t[0] += 1
            t[1] += nbytes
            self._bytes += nbytes
            if self._first_write is None:
                self._first_write = time.time()
        st.taken += 1
        st.bytes += nbytes
        st.last_file = path
        st.last_unix = job["unix"]
        st.last_size = [int(ww), int(hh)]
        st.last_error = ""

    def tally(self, day: str) -> dict:
        """{camera: [frames, bytes]} this process wrote into ``day``."""
        with self._lock:
            return {c: list(v) for (d, c), v in self._tally.items() if d == day}

    # --- status ------------------------------------------------------------------
    def status(self) -> dict:
        with self._lock:
            cfg = dict(self.config, cameras=dict(self.config["cameras"]))
            total, first = self._bytes, self._first_write
        today = datetime.now().strftime("%Y-%m-%d")
        tally = self.tally(today)
        running = self.running
        cams, counts = [], {}
        for s in list(self.sessions.values()):
            st = self._stat(s.name)
            state = st.state if running else "stopped"
            counts[state] = counts.get(state, 0) + 1
            cams.append({
                "name": s.name, "role": self._role(s.name),
                "enabled": cfg["cameras"].get(s.name, True), "state": state,
                "taken": st.taken, "stale": st.stale, "dropped": st.dropped,
                "superseded": st.superseded, "missed": st.missed, "errors": st.errors,
                "last_error": st.last_error, "last_file": st.last_file,
                "last_time": (datetime.fromtimestamp(st.last_unix).strftime("%H:%M:%S")
                              if st.last_unix else None),
                "last_age_s": (round(time.time() - st.last_unix, 1)
                               if st.last_unix else None),
                "last_size": st.last_size, "bytes": st.bytes,
                "today_taken": tally.get(s.name, [0, 0])[0]})
        rate = None
        if first is not None and time.time() - first > 60:
            rate = round(total / (time.time() - first) * 86400 / 1e9, 1)
        return {"available": True, "running": running,
                "enabled": cfg["enabled"], "rate_hz": cfg["rate_hz"],
                "interval_s": round(1.0 / cfg["rate_hz"], 3),
                "resolution": cfg["resolution"], "scale": SCALE,
                "paused": self._paused if running else (self._paused or "stopped"),
                "root": self.root, "root_source": self.root_source,
                "dir": self.dir, "disk": self._disk, "counts": counts,
                "queue": self._queue.qsize(), "queue_max": QUEUE_MAX,
                "written_bytes": total, "gb_per_day": rate,
                "since": (datetime.fromtimestamp(self._started).isoformat(timespec="seconds")
                          if self._started else None),
                "error": self._loop_error,
                "config_saved": self.config_saved, "config_error": self.config_error,
                "cameras": cams}

    def days(self) -> dict:
        """Day folders: frames and bytes per camera, reduced or not, plus storage."""
        out = self._sizer.snapshot()
        disk = None
        try:
            if os.path.isdir(self.root):
                du = shutil.disk_usage(self.root)
                disk = {"total_gb": _gb(du.total), "free_gb": _gb(du.free),
                        "used_gb": _gb(du.used), "min_free_gb": self.min_free_gb}
        except OSError:
            pass
        now = time.monotonic()
        if now - self._task[0] > 60.0 or self._task[1] is None:
            self._task = (now, reducer_task())
        out.update({"root": self.root, "dir": self.dir, "disk": disk,
                    "reducer": self._task[1], "reduce_after_days": REDUCE_AFTER_DAYS,
                    "reduce_rule": REDUCE_RULE})
        return out


class _DaySizer:
    """Frames and bytes per day folder, measured off the request path.

    A day at 1 Hz is ~430,000 files over five cameras, so a walk takes seconds.
    Each day is walked once per process (again when its REDUCED.json appears or
    changes), and what this process writes later is added from the archive's
    own tally.
    """

    def __init__(self, archive: Archive) -> None:
        self.a = archive
        self._lock = threading.Lock()
        self._cache: dict = {}            # day -> {"sig", "cams", "other", "base"}
        self._reduced: dict = {}          # day -> (mtime, parsed REDUCED.json)
        self._thread: Optional[threading.Thread] = None

    def _days(self) -> list:
        try:
            return sorted((d for d in os.listdir(self.a.dir)
                           if _DAY.match(d) and os.path.isdir(os.path.join(self.a.dir, d))),
                          reverse=True)
        except OSError:
            return []

    def _sig(self, day: str):
        try:
            return os.path.getmtime(os.path.join(self.a.dir, day, "REDUCED.json"))
        except OSError:
            return None

    def _reduced_doc(self, day: str, sig):
        if sig is None:
            return None
        hit = self._reduced.get(day)
        if hit and hit[0] == sig:
            return hit[1]
        try:
            with open(os.path.join(self.a.dir, day, "REDUCED.json"), "r",
                      encoding="utf-8") as fh:
                doc = json.loads(fh.read(1_000_000))
        except Exception as exc:
            doc = {"error": f"unreadable REDUCED.json: {exc}"}
        self._reduced[day] = (sig, doc)
        return doc

    def snapshot(self) -> dict:
        days = self._days()
        sigs = {d: self._sig(d) for d in days}
        with self._lock:
            need = [d for d in days if d not in self._cache or self._cache[d]["sig"] != sigs[d]]
            busy = self._thread is not None and self._thread.is_alive()
            if need and not busy:
                self._thread = threading.Thread(target=self._run, args=(need, sigs),
                                                name="archive-sizer", daemon=True)
                self._thread.start()
                busy = True
            cache = dict(self._cache)
        rows, total = [], 0
        for d in days:
            ent = cache.get(d)
            row = {"date": d, "reduced": self._reduced_doc(d, sigs[d]),
                   "measured": ent is not None}
            if ent is not None:
                now = self.a.tally(d)
                cams = {}
                for c, (n, b) in ent["cams"].items():
                    cams[c] = {"frames": n, "bytes": b}
                for c, (n, b) in now.items():       # written since the walk
                    base = ent["base"].get(c, [0, 0])
                    cc = cams.setdefault(c, {"frames": 0, "bytes": 0})
                    cc["frames"] += n - base[0]
                    cc["bytes"] += b - base[1]
                row["cameras"] = cams
                row["frames"] = sum(c["frames"] for c in cams.values())
                row["bytes"] = sum(c["bytes"] for c in cams.values()) + ent["other"]
                total += row["bytes"]
            rows.append(row)
        return {"days": rows, "measuring": busy, "archive_bytes": total,
                "complete": all(r["measured"] for r in rows)}

    def _run(self, days: list, sigs: dict) -> None:
        for d in days:
            base = self.a.tally(d)               # before the walk; see snapshot
            try:
                cams, other = self._walk(os.path.join(self.a.dir, d))
            except OSError:
                continue
            with self._lock:
                self._cache[d] = {"sig": sigs.get(d), "cams": cams, "other": other,
                                  "base": base}

    @staticmethod
    def _walk(day_dir: str) -> tuple:
        cams, other = {}, 0
        with os.scandir(day_dir) as it:
            for cam in it:
                if not cam.is_dir():
                    try:
                        other += cam.stat().st_size
                    except OSError:
                        pass
                    continue
                n = b = 0
                with os.scandir(cam.path) as sub:
                    for h in sub:
                        try:
                            if h.is_dir():
                                with os.scandir(h.path) as files:
                                    for f in files:
                                        if f.is_file():
                                            b += f.stat().st_size
                                            if f.name.endswith(".png"):
                                                n += 1
                            elif h.is_file():
                                b += h.stat().st_size
                        except OSError:
                            pass
                cams[cam.name] = [n, b]
        return cams, other
