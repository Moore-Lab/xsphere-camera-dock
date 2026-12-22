"""The process that holds ONE camera, for isolated.IsolatedCamera.

    python -m camera_dock.drivers.worker ADDRESS TOKEN     (key on stdin)
    python -m camera_dock.drivers.worker --discover        (Zelux serials, as JSON)

It builds the ordinary driver (drivers.make_local), so everything the driver does
is unchanged; only which process it runs in differs. Three threads:

* the main thread only listens to the pipe. It never touches the camera, so it
  sees the panel go away even while a native call hangs;
* ``calls`` runs the panel's requests, one at a time, and answers them;
* ``pump`` grabs frames into the shared ring while the camera streams.

When the pipe closes, for any reason (the panel let the camera go, exited,
crashed or was killed), the camera is disarmed and closed and the process ends.
A Zelux whose program dies while it is streaming can be left sending no frames
until it is power-cycled, so this is the point of the exercise as much as the
isolation is. A camera that will not close in CLOSE_S is left to the process exit.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
from time import perf_counter, sleep

CLOSE_S = 5.0

# What the panel may ask the driver for by name. Everything else (lifecycle,
# streaming) goes through the Worker's own do_* methods.
METHODS = frozenset((
    "capabilities", "get", "set", "commanded", "exposure_range", "gain_range",
    "frame_rate_range", "sensor_size", "image_size", "roi_range", "set_roi",
    "get_roi", "reset_roi", "binning_range", "set_binning", "get_binning"))


def _say(text: str) -> None:
    try:
        print(text, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass                               # nobody is listening any more


class Worker:
    def __init__(self, conn, camera) -> None:
        self.conn = conn
        self.cam = camera
        self.ring = None
        self._pump = None
        self._pumping = False
        self._calls: queue.Queue = queue.Queue()

    # --- threads --------------------------------------------------------------
    def run(self) -> int:
        threading.Thread(target=self._serve, name="calls", daemon=True).start()
        try:
            while True:
                self._calls.put(self.conn.recv())
        except (EOFError, OSError):
            pass
        closer = threading.Thread(target=self._close, name="close", daemon=True)
        closer.start()
        closer.join(CLOSE_S)
        if closer.is_alive():
            _say("the camera did not close; leaving it to the process exit")
            return 3
        return 0

    def _serve(self) -> None:
        while True:
            rid, method, args, kwargs = self._calls.get()
            try:
                if method in METHODS:
                    value = getattr(self.cam, method)(*args, **kwargs)
                else:
                    value = getattr(self, "do_" + method)(*args, **kwargs)
                reply = (rid, True, value)
            except Exception as exc:
                # The nearest built-in type, so the panel re-raises something its
                # callers already handle (a driver's own classes stay here).
                kind = next(c.__name__ for c in type(exc).__mro__
                            if c.__module__ == "builtins")
                reply = (rid, False, (kind, str(exc)))
            try:
                self.conn.send(reply)
            except (OSError, ValueError):
                return                     # the pipe is gone; run() is closing

    def _pump_loop(self) -> None:
        said = None
        while self._pumping:
            self.ring.beat()
            if self.ring.full():
                sleep(0.001)
                continue
            try:
                f = self.cam.grab(timeout_ms=2000)
                self.ring.put(f.data, f.meta.t_sw, f.meta.hw_count, f.meta.hw_timestamp_ns)
                said = None
            except TimeoutError:
                continue                   # no frame yet; the panel counts these
            except Exception as exc:
                if not self._pumping:
                    break
                if str(exc) != said:       # once per run of the same failure
                    said = str(exc)
                    _say(f"no frame: {said}")
                sleep(0.02)

    # --- the panel's requests ---------------------------------------------------
    def do_open(self) -> dict:
        self.cam.connect()
        w, h = self.cam.sensor_size()
        depth = int(getattr(self.cam, "bit_depth", 8))
        return {"info": dict(self.cam.device_info), "bit_depth": depth,
                "frame_bytes": int(w) * int(h) * (2 if depth > 8 else 1),
                "pid": os.getpid()}

    def do_attach(self, name: str) -> None:
        from .ring import FrameRing
        self.ring = FrameRing(name=name)

    def do_clock(self) -> float:
        return perf_counter()

    def do_start(self, max_throughput: bool = False) -> None:
        if self._pump is not None and self._pump.is_alive():
            return                         # already streaming
        self.cam.start(max_throughput=max_throughput)
        w, h = self.cam.image_size()
        self.ring.begin(int(w) * int(h) * (2 if int(self.cam.bit_depth) > 8 else 1))
        self._pumping = True
        self._pump = threading.Thread(target=self._pump_loop, name="pump", daemon=True)
        self._pump.start()

    def do_stop(self) -> bool:
        """Stop streaming. False if the frame loop is stuck inside the SDK."""
        self._pumping = False
        self.cam.stop()                    # first: it ends a grab that is waiting
        if self._pump is not None:
            self._pump.join(3.0)
            if self._pump.is_alive():
                return False
            self._pump = None
        return True

    def do_disconnect(self) -> None:
        self._close()

    def _close(self) -> None:
        cam = self.cam
        try:
            if cam.is_connected:
                try:
                    if not self.do_stop():
                        return             # closing under a live grab is a segfault
                except Exception as exc:
                    _say(f"stopping: {exc}")
                cam.disconnect()
        except Exception as exc:
            _say(f"closing: {exc}")
        # The Thorlabs SDK is this process's own: close it once its camera is.
        tsi = sys.modules.get("camera_dock.drivers.tsi")
        if tsi is not None:
            tsi.shutdown()


def _discover() -> int:
    from . import tsi
    serials = tsi.discover(force=True)
    tsi.shutdown()
    print(json.dumps(serials), flush=True)
    return 0


def main(argv) -> int:
    if argv[:1] == ["--discover"]:
        return _discover()
    address, token = argv[0], argv[1]
    key = bytes.fromhex(sys.stdin.readline().strip())
    from multiprocessing.connection import Client
    conn = Client(address, authkey=key)
    if token.startswith("factory="):       # tests: "factory=module:Class"
        module, _, cls = token[len("factory="):].partition(":")
        camera = getattr(__import__(module, fromlist=[cls]), cls)()
    else:
        from . import make_local
        camera = make_local(token)
    return Worker(conn, camera).run()


if __name__ == "__main__":
    code = main(sys.argv[1:])
    # Not sys.exit: a thread stuck in a native call would keep the process, and
    # with it the camera, for ever.
    os._exit(code)
