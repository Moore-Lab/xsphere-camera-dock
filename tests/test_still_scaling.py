"""Saved stills look like the live view unless the caller asks for raw values.

The Zelux is 10-bit delivered in uint16, so a still saved with the sensor's own
values sits in the bottom 1/64 of the file's range and every viewer shows it
nearly black — the same exposure and gain as the stream, scaled differently.
Snapshots and timelapses from callers without their own scaling choice (the
camera page, the panel dashboard's snapshot button) used to get exactly that.

Image formats now default to ``align`` (MSB-aligned: looks like the stream and
keeps every bit, ``>> 6`` gives the counts back); ``npy`` stays ``raw``. The sim
camera is 10-bit like the Zelux. Files go to pytest's temp dir.
"""
import os
import time

import cv2
import numpy as np
import pytest

from camera_dock import webapp
from camera_dock.drivers.sim import SimCamera

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "data_dir", lambda name: str(tmp_path))
    s = webapp.CameraSession("stills-test", SimCamera())
    s.start()
    s.camera.set_roi(0, 0, 320, 240)          # small frames keep the sim quick
    s._refresh_caches()
    deadline = time.time() + 10
    while s.fresh_frame() is None and time.time() < deadline:
        time.sleep(0.05)
    try:
        yield TestClient(webapp.create_app({"stills-test": s}, manage_lifecycle=False))
    finally:
        s.stop()


def snap(client, query=""):
    r = client.post(f"/cam/stills-test/snapshot/save{query}")
    assert r.status_code == 200, r.text
    j = r.json()
    path = j["path"]
    img = np.load(path) if path.endswith(".npy") else cv2.imread(path, cv2.IMREAD_UNCHANGED)
    return j["scale"], img


def test_defaults_by_format():
    assert webapp._default_scale("tiff") == "align"
    assert webapp._default_scale("png") == "align"
    assert webapp._default_scale("npy") == "raw"


def test_a_snapshot_with_no_choice_looks_like_the_stream_and_keeps_every_bit(client):
    scale, img = snap(client)                 # tiff, no scale: the dark case before
    assert scale == "align" and img.dtype == np.uint16
    assert img.max() > 1023                   # brightened past the 10-bit range
    assert not (img % 64).any()               # exactly the 10 bits, shifted up


def test_npy_keeps_the_sensor_values(client):
    scale, img = snap(client, "?fmt=npy")
    assert scale == "raw" and img.dtype == np.uint16 and img.max() <= 1023


@pytest.mark.parametrize("scale,dtype,top", [("raw", np.uint16, 1023),
                                             ("view", np.uint8, 255),
                                             ("align", np.uint16, 65535)])
def test_each_explicit_choice_does_what_it_says(client, scale, dtype, top):
    got, img = snap(client, f"?fmt=png&scale={scale}")
    assert got == scale and img.dtype == dtype and img.max() <= top


def test_an_unknown_scale_is_refused(client):
    assert client.post("/cam/stills-test/snapshot/save?scale=bright").status_code == 422


def test_a_timelapse_with_no_choice_is_brightened_too(client, tmp_path):
    d = str(tmp_path / "tl")
    r = client.post(f"/cam/stills-test/timelapse/start?interval=1&hours=0&dir={d}&fmt=tiff")
    assert r.status_code == 200, r.text
    assert r.json()["scale"] == "align"
    deadline = time.time() + 10
    while not os.listdir(d) and time.time() < deadline:
        time.sleep(0.1)
    client.post("/cam/stills-test/timelapse/stop")
    img = cv2.imread(os.path.join(d, sorted(os.listdir(d))[0]), cv2.IMREAD_UNCHANGED)
    assert img.dtype == np.uint16 and img.max() > 1023 and not (img % 64).any()
