"""The always-on archive (camera_dock/archive.py) and the all-camera routes.

The archive is the rig's permanent record: every camera at 1 Hz, written in the
layout D:\\xsphere-data\\README.md defines (the reducer is written against it).
What must hold:

- the layout and frames.csv are exactly the contract, with every frame's settings;
- it never blocks a region or orientation change (it is not a Timelapse);
- a manual timelapse supersedes it on that camera, and it resumes after;
- it refuses to write without its data root or below the free-space floor,
  and never creates the root (no fallback to C:);
- a slow disk drops frames (counted) instead of holding the sampler;
- the routes work: status, config (persisted), days, timelapse all, record all.

Hardware-free: sim cameras. Everything goes to pytest's tmp dir, through an
explicit root or XSPHERE_DATA_ROOT; never the real D:\\xsphere-data.
"""
import csv
import json
import os
import threading
import time

import cv2
import numpy as np
import pytest

from camera_dock import archive as archmod
from camera_dock import orientation, presets, webapp
from camera_dock.archive import CSV_COLUMNS, Archive
from camera_dock.base import Frame, FrameMeta
from camera_dock.drivers import make_camera
from camera_dock.orientation import Orientation
from camera_dock.recorder import find_ffmpeg

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    """Presets, orientation files and relative capture dirs into tmp."""
    monkeypatch.setattr(presets, "_dir", lambda: str(tmp_path / "presets"))
    monkeypatch.setattr(orientation, "save", lambda *a, **k: None)
    monkeypatch.setattr(webapp, "resolve", lambda p: os.path.join(str(tmp_path / "dock"), p))
    def data_dir(name):
        d = tmp_path / "dock" / name
        d.mkdir(parents=True, exist_ok=True)
        return str(d)
    monkeypatch.setattr(webapp, "data_dir", data_dir)


def _wait(cond, timeout=10.0, step=0.05):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(step)
    return False


def _sim(name="sim", token=None):
    s = webapp.CameraSession(name, make_camera(token or name.replace("-", ":")),
                             token=token or name.replace("-", ":"))
    s.start()
    assert s.ok, s.error
    s.change_region(lambda: s.camera.set_roi(0, 0, 320, 240))   # small: quick
    assert _wait(lambda: s.fresh_frame() is not None)
    return s


@pytest.fixture
def cams():
    sessions = {"sim": _sim("sim"), "sim-2": _sim("sim-2")}
    yield sessions
    webapp.stop_all(sessions)


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "xsphere-data"
    r.mkdir()
    return str(r)


def _fast(a, hz=5.0):
    a.config["rate_hz"] = hz          # faster than the API allows, for the tests


def _rows(a, cam):
    day = time.strftime("%Y-%m-%d")
    path = os.path.join(a.dir, day, cam, "frames.csv")
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


def _taken(a, cam):
    return next(c["taken"] for c in a.status()["cameras"] if c["name"] == cam)


def _state(a, cam):
    return next(c["state"] for c in a.status()["cameras"] if c["name"] == cam)


# --------------------------------------------------------------- contract --
def test_writes_the_contract_layout_and_frames_csv(cams, root):
    roles = {"sim": "closeup", "sim-2": "wide"}
    a = Archive(cams, root=root, role_of=roles.get, min_free_gb=0)
    _fast(a)
    a.start()
    try:
        assert _wait(lambda: _taken(a, "sim") >= 3 and _taken(a, "sim-2") >= 3)
    finally:
        a.stop()
    day = time.strftime("%Y-%m-%d")
    for cam, role in roles.items():
        rows = _rows(a, cam)
        assert rows[0] == CSV_COLUMNS
        assert rows[0] == ("unix_s,local_time,file,width,height,exposure_us,gain,"
                           "frame_index,role,roi,orientation,bit_depth,scale,"
                           "resolution").split(",")
        body = [dict(zip(rows[0], r)) for r in rows[1:]]
        assert len(body) == _taken(a, cam)
        for r in body:
            # file is relative to the camera-day folder: HH/<camera>_<YYYYMMDD>_<HHMMSS>_<ffffff>.png
            hh, fname = r["file"].split("/")
            assert len(hh) == 2 and fname.startswith(cam + "_") and fname.endswith(".png")
            stamp = fname[len(cam) + 1:-4]
            assert len(stamp) == len("20261108_130000_123456")
            assert time.strftime("%Y%m%d", time.localtime(float(r["unix_s"]))) == stamp[:8]
            assert r["local_time"].startswith(day)
            path = os.path.join(a.dir, day, cam, hh, fname)
            img = cv2.imread(path, cv2.IMREAD_UNCHANGED)
            assert img is not None and img.dtype == np.uint8 and img.ndim == 2
            assert (int(r["width"]), int(r["height"])) == (img.shape[1], img.shape[0]) == (320, 240)
            assert r["role"] == role and r["roi"] == "0 0 320 240"
            assert r["orientation"] == "rot0" and r["bit_depth"] == "10"
            assert r["scale"] == "view" and r["resolution"] == "full"
            assert float(r["exposure_us"]) > 0 and r["gain"] != ""
        idx = [int(r["frame_index"]) for r in body]
        assert idx == sorted(idx) and len(set(idx)) == len(idx)     # never the same frame twice
    # nothing but the contract at the top: day folders and the config file
    assert not [f for f in os.listdir(a.dir) if f.startswith(".probe")]
    assert not [f for f in os.listdir(os.path.join(a.dir, day, "sim", hh))
                if not f.endswith(".png")]                           # no .part left


def test_view_scale_is_what_the_live_view_shows(root):
    """8-bit via the session's own to8, half size averages before scaling."""
    s = _FakeSession("cam-a", np.full((40, 60), 1020, np.uint16), bit_depth=10)
    a = Archive({"cam-a": s}, root=root, min_free_gb=0)
    a.config["resolution"] = "half"
    a._paused = ""
    a._sample(s, a._stat("cam-a"), dict(a.config))
    a._write(a._queue.get_nowait())
    r = dict(zip(*_rows(a, "cam-a")[:2]))
    img = cv2.imread(os.path.join(a.dir, time.strftime("%Y-%m-%d"), "cam-a",
                                  *r["file"].split("/")), cv2.IMREAD_UNCHANGED)
    assert img.shape == (20, 30) and int(img[0, 0]) == 1020 >> 2
    assert r["resolution"] == "half" and (r["width"], r["height"]) == ("30", "20")


# ------------------------------------------------- never freezes the camera --
def test_never_blocks_region_or_orientation_changes(cams, root):
    s = cams["sim"]
    a = Archive(cams, root=root, min_free_gb=0)
    _fast(a)
    a.start()
    try:
        assert _wait(lambda: _taken(a, "sim") >= 2)
        s.change_region(lambda: s.camera.set_roi(0, 0, 160, 120))    # no _Conflict
        n = _taken(a, "sim")
        assert _wait(lambda: _taken(a, "sim") >= n + 2)
        s.change_orientation(op="cw")
        n = _taken(a, "sim")
        assert _wait(lambda: _taken(a, "sim") >= n + 2)
        # exposure and gain too, through the funnel the pages use
        client = TestClient(webapp.create_app(cams, manage_lifecycle=False, archive=a))
        assert client.post("/cam/sim/control/exposure", params={"value": 2000}).status_code == 200
        assert client.post("/cam/sim/control/gain", params={"value": 12}).status_code == 200
        n = _taken(a, "sim")
        assert _wait(lambda: _taken(a, "sim") >= n + 2)
    finally:
        a.stop()
    body = [dict(zip(CSV_COLUMNS, r)) for r in _rows(a, "sim")[1:]]
    sizes = [(r["width"], r["height"], r["roi"], r["orientation"]) for r in body]
    assert ("320", "240", "0 0 320 240", "rot0") in sizes
    assert ("160", "120", "0 0 160 120", "rot0") in sizes
    assert ("120", "160", "0 0 160 120", "rot90") in sizes          # frames change size
    last = body[-1]
    assert float(last["exposure_us"]) == pytest.approx(2000, rel=0.05)
    assert float(last["gain"]) == 12
    for r in body:                                                    # settings match the file
        path = os.path.join(a.dir, time.strftime("%Y-%m-%d"), "sim", *r["file"].split("/"))
        img = cv2.imread(path, cv2.IMREAD_UNCHANGED)
        assert (img.shape[1], img.shape[0]) == (int(r["width"]), int(r["height"]))


# ------------------------------------------------------------ superseding --
def test_manual_timelapse_supersedes_and_it_resumes_after(cams, root, tmp_path):
    s = cams["sim"]
    a = Archive(cams, root=root, min_free_gb=0)
    _fast(a)
    a.start()
    try:
        assert _wait(lambda: _taken(a, "sim") >= 2)
        s.timelapse_start(1.0, 0, str(tmp_path / "tl"), "png", "view", "full")
        assert _wait(lambda: _state(a, "sim") == "superseded")
        frozen = _taken(a, "sim")
        other = _taken(a, "sim-2")
        time.sleep(0.8)
        st = next(c for c in a.status()["cameras"] if c["name"] == "sim")
        assert st["taken"] == frozen and st["superseded"] >= 2
        assert _taken(a, "sim-2") > other                 # only that camera pauses
        assert a.status()["counts"].get("superseded") == 1
        s.timelapse_stop()
        assert _wait(lambda: _state(a, "sim") == "archiving")
        assert _wait(lambda: _taken(a, "sim") >= frozen + 2)
    finally:
        a.stop()
    # the manual timelapse kept its own folder; the archive did not write there
    assert os.listdir(tmp_path / "tl")
    assert all(f.endswith(".png") for f in os.listdir(tmp_path / "tl"))


# ---------------------------------------------------------------- safety --
def test_refuses_without_the_data_root_and_never_creates_it(cams, tmp_path):
    missing = str(tmp_path / "no-such-drive" / "xsphere-data")
    a = Archive(cams, root=missing, min_free_gb=0)
    _fast(a)
    a.start()
    try:
        assert _wait(lambda: "not found" in (a.status()["paused"] or ""))
        time.sleep(0.5)
        assert all(c["state"] == "paused" and c["taken"] == 0 for c in a.status()["cameras"])
    finally:
        a.stop()
    assert not os.path.exists(missing)                    # no fallback, no mkdir


def test_refuses_below_the_free_space_floor(cams, root):
    a = Archive(cams, root=root, min_free_gb=1e9)         # a billion GB: never enough
    _fast(a)
    a.start()
    try:
        assert _wait(lambda: "free" in (a.status()["paused"] or ""))
        time.sleep(0.5)
        st = a.status()
        assert st["paused"].startswith("only ") and st["disk"]["free_gb"] >= 0
        assert all(c["taken"] == 0 for c in st["cameras"])
    finally:
        a.stop()
    assert not os.path.exists(os.path.join(a.dir, time.strftime("%Y-%m-%d")))


def test_default_root_is_d_unless_the_env_says(monkeypatch):
    monkeypatch.delenv(archmod.ENV_ROOT, raising=False)
    assert archmod.data_root() == (r"D:\xsphere-data", "default")
    monkeypatch.setenv(archmod.ENV_ROOT, r"X:\somewhere")
    assert archmod.data_root() == (os.path.abspath(r"X:\somewhere"), "env")


def test_sim_cameras_never_go_into_the_real_archive(monkeypatch, tmp_path):
    """A simulated panel at the default root archives nothing and cannot
    rewrite the real config."""
    monkeypatch.delenv(archmod.ENV_ROOT, raising=False)
    monkeypatch.setattr(archmod, "DEFAULT_ROOT", str(tmp_path / "real"))   # not D: itself
    (tmp_path / "real").mkdir()
    s = _FakeSession("sim", np.zeros((8, 8), np.uint8), token="sim")
    a = Archive({"sim": s})
    assert a.root_source == "default"
    a._paused = ""
    assert a._sample(s, a._stat("sim"), dict(a.config)) == "sim"
    assert a._queue.empty()
    with pytest.raises(archmod.Refused):
        a.set_config(enabled=False)
    assert not os.path.exists(a.config_path)


# -------------------------------------------------- slow disk, stale frames --
class _FakeEngine:
    def __init__(self, data):
        self.data, self.index = data, 0
        self.auto = False                     # a new frame on every look
        self.orientation = Orientation()

    def latest(self):
        if self.auto:
            self.index += 1
        return Frame(self.data, FrameMeta(t_sw=time.perf_counter())), self.index


class _FakeSession:
    def __init__(self, name, data, bit_depth=8, token=None):
        self.name, self.token, self.ok, self.timelapse = name, token or name, True, None
        self.engine = _FakeEngine(data)
        self.expected_shape = data.shape
        self.status_roi, self.status_exposure_us, self.status_gain = None, 1000.0, 0.0
        self.bit_depth = bit_depth
        self.to8 = webapp._to_8bit(bit_depth)


def test_stale_frames_are_skipped_and_counted(root):
    s = _FakeSession("cam-a", np.zeros((16, 16), np.uint8))
    a = Archive({"cam-a": s}, root=root, min_free_gb=0)
    a._paused = ""
    st, cfg = a._stat("cam-a"), dict(a.config)
    s.engine.index = 7
    a._sample(s, st, cfg)
    a._sample(s, st, cfg)                     # no new frame since the last tick
    a._sample(s, st, cfg)
    assert a._queue.qsize() == 1 and st.stale == 2
    s.engine.index = 8
    a._sample(s, st, cfg)
    assert a._queue.qsize() == 2 and st.stale == 2


def test_a_slow_disk_drops_frames_and_never_blocks(root, monkeypatch):
    s = _FakeSession("cam-a", np.zeros((16, 16), np.uint8))
    a = Archive({"cam-a": s}, root=root, min_free_gb=0)
    gate = threading.Event()
    real = a._write
    monkeypatch.setattr(a, "_write", lambda job: (gate.wait(10), real(job)))
    a._paused = ""
    st, cfg = a._stat("cam-a"), dict(a.config)
    a.start()                                  # writer stuck on the first frame
    t0 = time.perf_counter()
    for i in range(1, 60):
        s.engine.index = 1000 + i
        a._sample(s, st, cfg)
    assert time.perf_counter() - t0 < 0.5      # the sampler never waited
    assert st.dropped > 0 and a._queue.qsize() <= archmod.QUEUE_MAX
    gate.set()
    a.stop()
    assert _taken(a, "cam-a") > 0


def test_write_errors_go_to_status_not_the_loop(root, monkeypatch):
    s = _FakeSession("cam-a", np.zeros((16, 16), np.uint8))
    s.engine.auto = True
    a = Archive({"cam-a": s}, root=root, min_free_gb=0)
    _fast(a, 20)

    def boom(job):
        raise OSError("disk on fire")
    monkeypatch.setattr(a, "_write", boom)
    a.start()
    try:
        assert _wait(lambda: a.status()["cameras"][0]["errors"] >= 2)
        assert a.running
        c = a.status()["cameras"][0]
        assert "disk on fire" in c["last_error"]
    finally:
        a.stop()


# ------------------------------------------------------------------ config --
def test_config_persists_across_restarts(root):
    s = _FakeSession("cam-a", np.zeros((8, 8), np.uint8))
    a = Archive({"cam-a": s}, root=root, min_free_gb=0)
    assert a.get_config()["enabled"] is True and a.get_config()["rate_hz"] == 1.0
    out = a.set_config(rate_hz=0.5, resolution="half", camera="cam-a", camera_enabled=False)
    assert out["saved"] is True
    with open(os.path.join(root, "camera", "archive", "archive_config.json")) as fh:
        doc = json.load(fh)
    assert doc["rate_hz"] == 0.5 and doc["resolution"] == "half"
    assert doc["cameras"] == {"cam-a": False}
    b = Archive({"cam-a": s}, root=root, min_free_gb=0)       # a restart
    assert b.config["rate_hz"] == 0.5 and b.config["resolution"] == "half"
    b._paused = ""
    assert b._sample(s, b._stat("cam-a"), dict(b.config)) == "off for this camera"
    with pytest.raises(ValueError):
        b.set_config(rate_hz=50)
    with pytest.raises(ValueError):
        b.set_config(resolution="quarter")


def test_config_without_the_root_applies_but_is_not_saved(tmp_path):
    s = _FakeSession("cam-a", np.zeros((8, 8), np.uint8))
    missing = str(tmp_path / "gone")
    a = Archive({"cam-a": s}, root=missing, min_free_gb=0)
    out = a.set_config(enabled=False)
    assert out["enabled"] is False and out["saved"] is False and "not saved" in out["error"]
    assert not os.path.exists(missing)


# ------------------------------------------------------------------ routes --
def test_archive_routes(cams, root):
    a = Archive(cams, root=root, min_free_gb=0)
    client = TestClient(webapp.create_app(cams, manage_lifecycle=False, archive=a))
    st = client.get("/archive/status").json()
    assert st["available"] and st["running"] is False and len(st["cameras"]) == 2
    _fast(a)
    a.start()
    try:
        assert _wait(lambda: _taken(a, "sim") >= 2)
        st = client.get("/archive/status").json()
        assert st["running"] and st["paused"] == "" and st["counts"]["archiving"] == 2
        assert st["disk"]["free_gb"] > 0
        r = client.post("/archive/config", params={"interval_s": 2})
        assert r.status_code == 200 and r.json()["rate_hz"] == 0.5 and r.json()["saved"]
        assert client.post("/archive/config", params={"rate_hz": 99}).status_code == 422
        assert client.post("/archive/config", params={"resolution": "x"}).status_code == 422
        r = client.post("/archive/config", params={"camera": "sim-2", "camera_enabled": False})
        assert r.json()["cameras"] == {"sim-2": False}
        assert _wait(lambda: _state(a, "sim-2") == "off for this camera")
        assert client.get("/archive/config").json()["resolution"] == "full"
        days = client.get("/archive/days").json()
        assert days["days"][0]["date"] == time.strftime("%Y-%m-%d")
        assert days["days"][0]["reduced"] is None
        assert _wait(lambda: client.get("/archive/days").json()["days"][0]["measured"])
        d0 = client.get("/archive/days").json()["days"][0]
        assert d0["cameras"]["sim"]["frames"] >= 2 and d0["bytes"] > 0
        assert days["disk"]["total_gb"] > 0
        both = client.get("/all/status").json()
        assert set(both) == {"archive", "timelapse", "record"}
    finally:
        a.stop()


def test_days_reads_reduced_json(root):
    s = _FakeSession("cam-a", np.zeros((8, 8), np.uint8))
    a = Archive({"cam-a": s}, root=root, min_free_gb=0)
    old = os.path.join(a.dir, "2026-10-01", "cam-a", "13")
    os.makedirs(old)
    for i in range(3):
        with open(os.path.join(old, f"cam-a_20261001_1300{i:02d}_000000.png"), "wb") as fh:
            fh.write(b"x" * 100)
    with open(os.path.join(a.dir, "2026-10-01", "REDUCED.json"), "w") as fh:
        json.dump({"when": "2026-10-16T03:00:00", "kept": {"cam-a": 3}}, fh)
    assert _wait(lambda: a.days()["days"][0]["measured"])
    d = a.days()["days"][0]
    assert d["date"] == "2026-10-01" and d["reduced"]["kept"] == {"cam-a": 3}
    assert d["cameras"]["cam-a"] == {"frames": 3, "bytes": 300}


def test_timelapse_all_routes(cams, root, tmp_path):
    roles = {"sim": "closeup"}                  # sim-2 has no role
    a = Archive(cams, root=root, min_free_gb=0)
    client = TestClient(webapp.create_app(cams, manage_lifecycle=False, archive=a,
                                          role_of=roles.get))
    # a camera already in a timelapse of its own is left alone
    cams["sim-2"].timelapse_start(5.0, 0, str(tmp_path / "own"), "png", "view", "full")
    assert client.post("/all/timelapse/start").status_code == 422      # no rate
    assert client.post("/all/timelapse/start", params={"interval": 0.5}).status_code == 422
    r = client.post("/all/timelapse/start", params={"rate_hz": 1, "tag": "cold xenon!"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["started"] == ["sim"] and j["already_running"] == ["sim-2"]
    run_dir = j["dir"]
    base = os.path.basename(run_dir)
    assert base.startswith("timelapse_") and base.endswith("_cold_xenon")
    assert len(base) == len("timelapse_20261108_0001_cold_xenon")
    assert os.path.dirname(run_dir) == os.path.join(str(tmp_path / "dock"), "captures")
    assert os.path.isdir(os.path.join(run_dir, "closeup_sim"))      # <role>_<camera>
    st = client.get("/all/timelapse/status").json()
    assert st["running"] and st["capturing"] == ["sim"] and st["others"] == ["sim-2"]
    assert st["run"]["interval_s"] == 1.0
    assert client.post("/all/timelapse/start", params={"interval": 2}).status_code == 409
    assert _wait(lambda: client.get("/all/timelapse/status").json()["cameras"]["sim"]
                 .get("taken", 0) >= 1)
    r = client.post("/all/timelapse/stop").json()
    assert list(r["stopped"]) == ["sim"]                  # its own run is not ours
    assert cams["sim-2"].timelapse.running
    r = client.post("/all/timelapse/stop", params={"every": 1}).json()
    assert list(r["stopped"]) == ["sim-2"]
    assert not client.get("/all/timelapse/status").json()["running"]
    # the same minute again: a new folder, never a shared one
    j2 = client.post("/all/timelapse/start", params={"interval": 1, "tag": "cold xenon!"}).json()
    assert j2["dir"] != run_dir
    client.post("/all/timelapse/stop")


def test_timelapse_all_rejoins_a_camera_that_dropped(cams, root, monkeypatch):
    monkeypatch.setattr(webapp.AllCameras, "REJOIN_S", 0.2)
    client = TestClient(webapp.create_app(cams, manage_lifecycle=False, archive=False))
    j = client.post("/all/timelapse/start", params={"interval": 1}).json()
    assert sorted(j["started"]) == ["sim", "sim-2"]
    s = cams["sim"]
    with s.lock:
        s._stop_locked()                       # a drop: the timelapse goes with it
    assert s.timelapse is None
    s.start()
    assert _wait(lambda: s.timelapse is not None and s.timelapse.running)
    assert client.get("/all/timelapse/status").json()["capturing"] == ["sim", "sim-2"]
    # stopped by hand from its own page: stays stopped
    s.timelapse_stop()
    time.sleep(0.6)
    assert not s.timelapse.running
    client.post("/all/timelapse/stop")


@pytest.mark.skipif(find_ffmpeg() is None, reason="ffmpeg not installed")
def test_record_all_routes(cams, root):
    client = TestClient(webapp.create_app(cams, manage_lifecycle=False, archive=False))
    assert client.post("/all/record/start", params={"quality": "nope"}).status_code == 422
    r = client.post("/all/record/start", params={"quality": "standard"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert sorted(j["started"]) == ["sim", "sim-2"] and not j["failed"]
    assert client.post("/all/record/start").status_code == 409
    time.sleep(0.6)
    st = client.get("/all/record/status").json()
    assert st["running"] and sorted(st["recording"]) == ["sim", "sim-2"]
    assert st["elapsed_s"] > 0 and st["cameras"]["sim"]["rec_state"] == "recording"
    r = client.post("/all/record/stop").json()
    assert sorted(r["stopped"]) == ["sim", "sim-2"]
    for s in cams.values():
        s.join_encode(timeout=30)
    st = client.get("/all/record/status").json()
    assert not st["running"]
    for name, path in j["paths"].items():
        assert os.path.getsize(path) > 0
