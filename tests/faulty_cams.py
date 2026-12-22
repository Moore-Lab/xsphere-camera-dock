"""Cameras that go wrong, run by a worker process in test_isolated.py.

Each is the simulated camera with one fault. ``FAULTY_CAMS_DIR`` is where a camera
leaves a note that it was closed properly.
"""
import os
import time
from pathlib import Path

from camera_dock.drivers.sim import SimCamera


class Small(SimCamera):
    """No fault; small frames keep the tests quick. Notes a proper close."""

    def __init__(self):
        super().__init__("GOOD")
        self._roi = (0, 0, 320, 240)

    def disconnect(self):
        was = self.is_connected
        super().disconnect()
        if was and os.environ.get("FAULTY_CAMS_DIR"):
            Path(os.environ["FAULTY_CAMS_DIR"], f"closed-{os.getpid()}").touch()


class HangsInGrab(Small):
    """After 20 frames a native call never returns, as the rig's Zelux did."""

    def grab(self, timeout_ms=5000):
        if self._hw_count >= 20:
            time.sleep(3600)
        return super().grab(timeout_ms)


class HangsWhenAsked(Small):
    def get(self, name):
        if name == "gain":
            time.sleep(3600)
        return super().get(name)


class Dies(Small):
    def grab(self, timeout_ms=5000):
        if self._hw_count >= 20:
            os._exit(9)
        return super().grab(timeout_ms)


class SendsNothing(Small):
    """Answers every question but never delivers a frame (a wedged Zelux)."""

    def grab(self, timeout_ms=5000):
        time.sleep(min(timeout_ms / 1000.0, 0.2))
        raise TimeoutError("Timed out waiting for a frame from the Zelux.")


class WillNotOpen(Small):
    def connect(self):
        raise RuntimeError("Camera 39311 not found. Available: 32943, 29559")


class Counts(Small):
    """Every pixel is the frame number, as fast as the panel will take them."""

    def grab(self, timeout_ms=5000):
        import numpy as np
        from camera_dock.base import Frame, FrameMeta
        if not self._grabbing:
            raise RuntimeError("acquisition stopped")
        self._hw_count += 1
        w, h = self.image_size()
        return Frame(np.full((h, w), self._hw_count % 1024, np.uint16),
                     FrameMeta(time.perf_counter(), self._hw_count, None))
