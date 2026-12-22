"""A camera whose driver runs in a process of its own.

Why. All Zeluxes in one process share one Thorlabs SDK behind one lock
(drivers/tsi.py), so a single native call that never returns stops every Zelux,
ties up the server's request threads and hangs its shutdown. That happened on the
rig on 2026-11-27 and 2026-12-10. Here each Zelux gets its own process
(worker.py), its own SDK and its own lock, and this class stands in for the
driver: same interface, so the session, engine, recorder and archive are
unchanged. Frames come through shared memory (ring.py), everything else over a
private pipe.

Nothing here waits without a limit. A camera is given up ("lost") when

* a request is not answered within its time limit,
* the worker's frame loop stands still for STALL_S (it turns at least every 2 s,
  frames or no frames, so this means a call that is stuck), or
* the worker process ends.

A lost camera's worker is asked to close and then killed, ``on_lost`` tells the
session, and ``connect()`` starts a new worker. A camera that merely sends no
frames is NOT given up: it reports timeouts, as the in-process driver does.

``CAMERA_DOCK_ISOLATE`` lists the drivers that run this way (default ``zelux``;
empty or ``none`` for the old behaviour).
"""

from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
import threading
from multiprocessing.connection import Client, Listener
from time import perf_counter, sleep
from typing import Callable, Optional, Tuple

from ..base import CameraDriver, ControlValue, Frame, FrameMeta
from .ring import FrameRing, size_for

ENV = "CAMERA_DOCK_ISOLATE"
SPAWN_S = 20.0                 # process start to pipe connected
OPEN_S = 30.0                  # load the SDK, find the camera, open it
CALL_S = 5.0                   # an ordinary request
MOVE_S = 10.0                  # start, stop, ROI, binning: these arm or disarm
STALL_S = 10.0                 # frame loop standing still
EXIT_S = 7.0                   # worker.CLOSE_S and a margin, before it is killed

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# One SDK start at a time: every worker enumerates the cameras as it opens its own.
_open_gate = threading.Lock()
_live: "set[IsolatedCamera]" = set()
_live_lock = threading.Lock()


class CameraLost(RuntimeError):
    """The camera's process stopped answering, or ended."""


def isolated_drivers() -> set:
    names = os.environ.get(ENV, "zelux").replace(",", " ").split()
    return {n for n in names if n != "none"}


def _popen(args, **kw) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [_ROOT] + [p for p in (env.get("PYTHONPATH"),) if p])
    flags = 0
    if os.name == "nt":
        # No console, and not in the panel's Ctrl+C group: a worker ends when its
        # pipe closes, after releasing the camera, never by a signal.
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen([sys.executable, "-m", "camera_dock.drivers.worker", *args],
                            cwd=_ROOT, env=env, creationflags=flags,
                            start_new_session=os.name != "nt", **kw)


def open_serials(driver: str) -> set:
    """Serials of this driver's cameras held here through workers."""
    with _live_lock:
        cams = list(_live)
    return {str(c.device_info.get("serial")) for c in cams
            if c.is_connected and c.token.partition(":")[0] == driver}


def discover_zelux(timeout: float = 20.0) -> list:
    """Zelux serials attached, asked of a short-lived process. Never raises."""
    try:
        with _open_gate:
            p = _popen(["--discover"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.DEVNULL)
            try:
                out, _ = p.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                p.kill()
                return []
        return [str(s) for s in json.loads(out.decode() or "[]")]
    except Exception:
        return []


def _accept(listener: Listener, address: str, key: bytes, proc) -> object:
    """``listener.accept()`` with a time limit; it has none of its own."""
    got: list = []

    def wait():
        try:
            got.append(listener.accept())
        except Exception as exc:
            got.append(exc)

    t = threading.Thread(target=wait, name="worker-accept", daemon=True)
    t.start()
    deadline = perf_counter() + SPAWN_S
    while t.is_alive() and perf_counter() < deadline and proc.poll() is None:
        t.join(0.05)
    if t.is_alive():
        t.join(0.5)                          # it may have connected and then ended
    if t.is_alive():
        try:
            Client(address, authkey=key).close()       # lets accept() return
        except Exception:
            pass
        why = ("ended while starting" if proc.poll() is not None
               else f"did not start within {SPAWN_S:.0f} s")
        raise RuntimeError(f"the camera's process {why}")
    if isinstance(got[0], Exception):
        raise RuntimeError(f"the camera's process did not connect: {got[0]}")
    return got[0]


class IsolatedCamera(CameraDriver):
    """Stands in for the driver of ``token`` ("zelux:32943"), run by a worker."""

    def __init__(self, token: str, *, keeps_settings: bool = False) -> None:
        super().__init__()
        self.token = token
        self.keeps_settings = keeps_settings
        self.on_lost: Optional[Callable[[str], None]] = None
        self.lost_reason = ""                # why the last worker was given up
        self._life = threading.RLock()       # connect / disconnect / give up
        self._rpc = threading.Lock()         # one request on the pipe at a time
        self._ring_lock = threading.Lock()   # the mapping is not closed under a copy
        self._proc = self._conn = self._ring = None
        self._undertaker: Optional[threading.Thread] = None
        self._rid = 0
        self._grabbing = False
        self._up = False
        self._info: Optional[dict] = None
        self._seen: dict = {}                # last geometry read, by method
        self._depth = 8
        self._clock_offset = 0.0
        self._beat = (0, 0.0, 0.0)           # beats seen, time still, last look

    # --- requests -------------------------------------------------------------
    def _call(self, method: str, *args, timeout: float = CALL_S, **kwargs):
        """Ask a connected camera. Raises, within ``timeout``, if it cannot answer."""
        if self.lost_reason:
            raise CameraLost(self.lost_reason)
        if not self._up:
            raise RuntimeError("Camera is not connected. Call connect() first.")
        return self._request(method, *args, timeout=timeout, **kwargs)

    def _request(self, method: str, *args, timeout: float, **kwargs):
        if not self._rpc.acquire(timeout=timeout):
            raise RuntimeError(f"{self.token} is busy")
        try:
            conn, proc = self._conn, self._proc
            if self.lost_reason:
                raise CameraLost(self.lost_reason)
            if conn is None:
                raise RuntimeError("Camera is not connected. Call connect() first.")
            self._rid += 1
            try:
                conn.send((self._rid, method, args, kwargs))
                waited, last = 0.0, perf_counter()
                while True:
                    if conn.poll(0.1):
                        rid, ok, value = conn.recv()
                        if rid == self._rid:
                            break
                        continue
                    if self.lost_reason:                # given up by another thread
                        raise CameraLost(self.lost_reason)
                    if proc.poll() is not None:
                        raise EOFError
                    now = perf_counter()
                    waited += min(now - last, 0.5)      # as in _watch: not standby time
                    last = now
                    if waited > timeout:
                        self._lose(f"it did not answer '{method}' within {timeout:.0f} s")
                        raise CameraLost(self.lost_reason)
            except (EOFError, OSError, ValueError):
                self._lose("its process ended")
                raise CameraLost(self.lost_reason) from None
        finally:
            self._rpc.release()
        if ok:
            return value
        kind, text = value
        exc = getattr(builtins, kind, RuntimeError)
        if not (isinstance(exc, type) and issubclass(exc, Exception)):
            exc = RuntimeError
        raise exc(text)

    def _lose(self, why: str) -> None:
        """Give the camera up. Returns at once: the worker is dealt with behind."""
        with self._life:
            if self.lost_reason or self._proc is None:
                return
            was_up, self._up = self._up, False
            self._grabbing = False
            self.lost_reason = (f"{self.token} was cut off: {why}. The other cameras are "
                                f"not affected. If connect does not bring it back, unplug "
                                f"and replug its USB cable, then connect.")
            self._bury()
            callback = self.on_lost if was_up else None
        print(f"[{self.token}] {self.lost_reason}", flush=True)
        if callback is not None:
            try:
                callback(self.lost_reason)
            except Exception as exc:
                print(f"[{self.token}] on_lost: {exc}", flush=True)

    def _bury(self) -> None:
        """Let go of the worker on a thread: close the pipe (it then closes the
        camera and exits), and kill it if it has not gone within EXIT_S."""
        proc, conn, ring = self._proc, self._conn, self._ring
        self._proc = self._conn = self._ring = None
        with _live_lock:
            _live.discard(self)

        def work():
            with self._rpc:                 # a request in progress sees lost_reason
                try:
                    if conn is not None:
                        conn.close()
                except OSError:
                    pass
            try:
                proc.wait(EXIT_S)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(5.0)
                except subprocess.TimeoutExpired:
                    print(f"[{self.token}] its process (PID {proc.pid}) cannot be ended; "
                          f"it may hold the camera until the PC restarts", flush=True)
            if ring is not None:
                with self._ring_lock:
                    ring.close()

        self._undertaker = threading.Thread(target=work, name="camera-worker-exit",
                                            daemon=True)
        self._undertaker.start()

    # --- lifecycle ------------------------------------------------------------
    def connect(self) -> None:
        with self._life:
            if self._up:
                return
            old = self._undertaker
            if old is not None:
                old.join(EXIT_S + 6.0)      # it may still hold the camera
                self._undertaker = None
            self.lost_reason = ""
            try:
                with _open_gate:
                    self._spawn()
                    opened = self._request("open", timeout=OPEN_S)
                self._info = dict(opened["info"])
                self._depth = int(opened["bit_depth"])
                self._ring = FrameRing(size=size_for(opened["frame_bytes"]))
                self._request("attach", self._ring.name, timeout=CALL_S)
                self._clock_offset = self._measure_clock()
            except Exception as exc:
                why = self.lost_reason or str(exc)
                if self._proc is not None:
                    self._bury()
                raise RuntimeError(why) from None
            self._up = True
            with _live_lock:
                _live.add(self)

    def _spawn(self) -> None:
        key = os.urandom(32)
        listener = Listener(family="AF_PIPE" if os.name == "nt" else "AF_UNIX", authkey=key)
        try:
            proc = _popen([listener.address, self.token], stdin=subprocess.PIPE,
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            self._proc = proc
            threading.Thread(target=self._echo, args=(proc,), name="camera-worker-log",
                             daemon=True).start()
            proc.stdin.write(key.hex().encode() + b"\n")
            proc.stdin.close()
            self._conn = _accept(listener, listener.address, key, proc)
        finally:
            listener.close()

    def _echo(self, proc) -> None:
        """The worker's messages, in this process's log under the camera's name."""
        try:
            for line in proc.stderr:
                print(f"[{self.token} pid {proc.pid}] "
                      f"{line.decode(errors='replace').rstrip()}", flush=True)
        except (OSError, ValueError):
            pass

    def _measure_clock(self) -> float:
        """How far the worker's perf_counter is ahead of this one (0 on Windows,
        where both read the same counter), so ``t_sw`` compares across cameras."""
        t0 = perf_counter()
        theirs = self._request("clock", timeout=CALL_S)
        t1 = perf_counter()
        offset = theirs - (t0 + t1) / 2
        return offset if abs(offset) > (t1 - t0) / 2 + 0.001 else 0.0

    def disconnect(self) -> None:
        """Release the camera and end its process. Never raises."""
        self._grabbing = False
        try:
            with self._life:
                if self._proc is None:
                    return
                self._up = False
            self._request("disconnect", timeout=MOVE_S)
        except Exception as exc:
            print(f"[{self.token}] disconnect: {exc}", flush=True)
        with self._life:
            if self._proc is not None:      # not already given up
                self._bury()
        t = self._undertaker
        if t is not None:
            t.join(EXIT_S + 6.0)

    @property
    def is_connected(self) -> bool:
        return self._up

    @property
    def worker_pid(self) -> Optional[int]:
        p = self._proc
        return p.pid if p is not None else None

    @property
    def device_info(self) -> dict:
        # Kept after a loss: a recording being finished still needs its names.
        if self._info is None:
            raise RuntimeError("Camera is not connected. Call connect() first.")
        return dict(self._info)

    @property
    def bit_depth(self) -> int:
        return self._depth

    # --- the control funnel (never raises, as in the base class) ----------------
    def capabilities(self) -> dict:
        try:
            return self._call("capabilities")
        except Exception:
            return {}

    def get(self, name: str) -> ControlValue:
        try:
            return self._call("get", name)
        except Exception as exc:
            return ControlValue(ok=False, supported=True, error=str(exc))

    def set(self, name: str, value: float, *, normalized: bool = False) -> ControlValue:
        try:
            return self._call("set", name, value, normalized=normalized)
        except Exception as exc:
            return ControlValue(ok=False, supported=True, error=str(exc))

    def commanded(self, name: str) -> Optional[float]:
        return self._call("commanded", name)

    def exposure_range(self) -> Tuple[float, float]:
        return self._call("exposure_range")

    def gain_range(self) -> Tuple[float, float]:
        return self._call("gain_range")

    def frame_rate_range(self) -> Tuple[float, float]:
        return self._call("frame_rate_range")

    # --- geometry ---------------------------------------------------------------
    def _geometry(self, method: str):
        """The value, or after a loss the last one: the sidecar of the recording
        being finished needs the region it was taken with."""
        try:
            self._seen[method] = value = self._call(method)
            return value
        except CameraLost:
            if method in self._seen:
                return self._seen[method]
            raise

    def sensor_size(self) -> Tuple[int, int]:
        return self._call("sensor_size")

    def image_size(self) -> Tuple[int, int]:
        return self._geometry("image_size")

    def roi_range(self) -> dict:
        return self._call("roi_range")

    def set_roi(self, x: int, y: int, w: int, h: int) -> Tuple[int, int, int, int]:
        return self._call("set_roi", x, y, w, h, timeout=MOVE_S)

    def get_roi(self) -> Tuple[int, int, int, int]:
        return self._geometry("get_roi")

    def reset_roi(self) -> Tuple[int, int, int, int]:
        return self._call("reset_roi", timeout=MOVE_S)

    def binning_range(self) -> Tuple[int, int]:
        return self._call("binning_range")

    def set_binning(self, bx: int, by: int) -> Tuple[int, int]:
        return self._call("set_binning", bx, by, timeout=MOVE_S)

    def get_binning(self) -> Tuple[int, int]:
        return self._geometry("get_binning")

    # --- acquisition --------------------------------------------------------------
    def start(self, max_throughput: bool = False) -> None:
        self._call("start", max_throughput=max_throughput, timeout=MOVE_S)
        self._beat = (-1, 0.0, perf_counter())
        self._grabbing = True

    def stop(self) -> None:
        self._grabbing = False
        if not self._call("stop", timeout=MOVE_S):
            self._lose("its frame loop is stuck inside the SDK")

    @property
    def is_grabbing(self) -> bool:
        return self._grabbing

    def _watch(self) -> None:
        """Called while waiting for a frame: is the worker's loop still turning?

        Counts only time this process was itself running (at most 0.5 s per look),
        so the PC waking from standby is not mistaken for a stuck camera.
        """
        ring, proc = self._ring, self._proc
        if ring is None or proc is None:
            return
        if proc.poll() is not None:
            self._lose("its process ended")
            return
        seen, still, last = self._beat
        now, beats = perf_counter(), ring.beats
        still = 0.0 if beats != seen else still + min(now - last, 0.5)
        self._beat = (beats, still, now)
        if still > STALL_S:
            self._lose(f"it stopped answering (stuck for {STALL_S:.0f} s inside the SDK)")

    def grab(self, timeout_ms: int = 5000) -> Frame:
        deadline = perf_counter() + timeout_ms / 1000.0
        look = 0.0
        while True:
            if not self._grabbing:
                raise RuntimeError(self.lost_reason or "acquisition stopped")
            with self._ring_lock:
                ring = self._ring
                got = ring.take() if ring is not None else None
            if got is not None:
                data, t_sw, hw_count, hw_ns = got
                return Frame(data=data, meta=FrameMeta(
                    t_sw=t_sw - self._clock_offset, hw_count=hw_count, hw_timestamp_ns=hw_ns))
            now = perf_counter()
            if now >= look:
                look = now + 0.25
                with self._ring_lock:
                    alive = self._ring is not None
                if alive:
                    self._watch()
            if now >= deadline:
                raise TimeoutError(f"Timed out waiting for a frame from {self.token}.")
            sleep(0.001)
