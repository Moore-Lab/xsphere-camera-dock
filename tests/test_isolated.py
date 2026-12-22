"""A camera in a process of its own (drivers/isolated.py, worker.py, ring.py).

What must hold on the rig: a camera that hangs or dies costs only itself, at once
and visibly; its recording is saved; it can be connected again; and a camera is
closed properly even when the server is killed.

Real worker processes, simulated cameras (faulty_cams.py). No hardware.
"""
import os
import subprocess
import sys
import textwrap
import time

import numpy as np
import pytest
from fastapi.testclient import TestClient

from camera_dock import drivers, webapp
from camera_dock.drivers import isolated, make_camera, make_local
from camera_dock.drivers.isolated import CameraLost, IsolatedCamera

HERE = os.path.dirname(os.path.abspath(__file__))


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", HERE)
    monkeypatch.setenv("FAULTY_CAMS_DIR", str(tmp_path))
    monkeypatch.setattr(isolated, "STALL_S", 1.5)
    monkeypatch.setattr(isolated, "CALL_S", 1.5)
    monkeypatch.setattr(isolated, "EXIT_S", 2.0)
    # the limit is a default argument, bound when the class was made
    kw = dict(IsolatedCamera._call.__kwdefaults__, timeout=1.5)
    monkeypatch.setattr(IsolatedCamera._call, "__kwdefaults__", kw)


def cam(kind):
    return IsolatedCamera(f"factory=faulty_cams:{kind}")


def wait(cond, s=10.0):
    end = time.perf_counter() + s
    while time.perf_counter() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def alive(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                         capture_output=True, text=True).stdout
    return str(pid) in out


@pytest.fixture
def sessions():
    made = {}

    def add(name, kind):
        made[name] = webapp.CameraSession(name, cam(kind))
        made[name].start()
        return made[name]
    yield made, add
    webapp.stop_all(made)


# --- it stands in for the driver ---------------------------------------------------

def test_only_the_zelux_is_isolated_by_default(monkeypatch):
    monkeypatch.delenv(isolated.ENV, raising=False)
    assert isinstance(make_camera("zelux:32943"), IsolatedCamera)
    assert type(make_camera("sim")).__name__ == "SimCamera"
    assert type(make_camera("ids:4103060615")).__name__ == "IDSCamera"
    monkeypatch.setenv(isolated.ENV, "none")
    assert type(make_camera("zelux:32943")).__name__ == "ZeluxCamera"
    assert type(make_camera("nope")).__name__ == "UnavailableCamera"


def test_it_answers_as_the_driver_does():
    here, there = make_local("sim:7"), IsolatedCamera("sim:7")
    try:
        for c in (here, there):
            c.connect()
            c.set("exposure", 1234)
            c.set_roi(100, 50, 640, 480)
        assert there.capabilities() == here.capabilities()
        for m in ("sensor_size", "image_size", "get_roi", "roi_range", "binning_range",
                  "get_binning", "exposure_range", "gain_range", "frame_rate_range"):
            assert getattr(there, m)() == getattr(here, m)(), m
        assert there.device_info == here.device_info and there.bit_depth == here.bit_depth
        assert there.get("exposure") == here.get("exposure")
        assert there.commanded("exposure") == 1234
        assert there.get("nope").supported is False
        assert there.set("exposure", 0.5, normalized=True) == here.set(
            "exposure", 0.5, normalized=True)
    finally:
        here.disconnect()
        there.disconnect()


def test_every_frame_arrives_once_in_order_and_intact():
    c = cam("Counts")
    c.connect()
    try:
        c.start(max_throughput=True)
        frames = [c.grab(2000) for _ in range(1500)]
        time.sleep(0.5)                         # a slow reader: the ring fills, nothing is lost
        frames += [c.grab(2000) for _ in range(500)]
        counts = [f.meta.hw_count for f in frames]
        assert counts == list(range(counts[0], counts[0] + 2000))
        for f in frames[::50]:
            assert f.data.shape == (240, 320) and f.data.dtype == np.uint16
            assert (f.data == f.meta.hw_count % 1024).all()
        assert all(b.meta.t_sw >= a.meta.t_sw for a, b in zip(frames, frames[1:]))
        assert abs(frames[-1].meta.t_sw - time.perf_counter()) < 5.0   # this clock
        c.stop()
        c.set_roi(0, 0, 640, 480)               # a new shape starts clean
        c.start()
        assert c.grab(2000).data.shape == (480, 640)
    finally:
        c.disconnect()


def test_an_error_opening_it_is_the_drivers_own():
    c = cam("WillNotOpen")
    with pytest.raises(RuntimeError, match="Camera 39311 not found"):
        c.connect()
    assert not c.is_connected and c.worker_pid is None


def test_disconnect_closes_the_camera_and_ends_its_process(tmp_path):
    c = cam("Small")
    c.connect()
    c.start()
    pid = c.worker_pid
    c.disconnect()
    assert (tmp_path / f"closed-{pid}").exists()
    assert not c.is_connected and not alive(pid)
    c.disconnect()                              # again: harmless
    c.connect()                                 # and it can come back
    assert c.is_connected and c.worker_pid != pid
    c.disconnect()


# --- one bad camera costs only itself -------------------------------------------------

@pytest.mark.parametrize("kind", ["HangsInGrab", "Dies"])
def test_a_camera_that_hangs_or_dies_leaves_the_others_running(sessions, kind):
    made, add = sessions
    good, bad = add("good", "Small"), add("bad", kind)
    assert good.ok and bad.ok
    pid = bad.camera.worker_pid
    client = TestClient(webapp.create_app(made, manage_lifecycle=False, archive=False))

    slowest, n0 = 0.0, good.engine.latest()[1]
    t0 = time.perf_counter()
    while bad.ok and time.perf_counter() - t0 < 12:
        t = time.perf_counter()
        assert client.get("/cameras").status_code == 200
        slowest = max(slowest, time.perf_counter() - t)
        time.sleep(0.05)
    took = time.perf_counter() - t0
    assert not bad.ok, "never given up"
    assert "cut off" in bad.error and "replug" in bad.error
    assert took < 8 and slowest < 3.0
    assert wait(lambda: not alive(pid), 8), "its process is still there"
    assert good.ok and good.engine.error_count == 0
    assert (good.engine.latest()[1] - n0) / took > 15       # still at its 30 fps
    listed = {c["name"]: c for c in client.get("/cameras").json()}
    assert listed["good"]["ok"] and not listed["bad"]["ok"]
    assert client.get("/cam/bad/snapshot").status_code == 503

    bad.start()                                             # connect again
    assert bad.ok and bad.error == "" and bad.camera.worker_pid != pid


def test_a_request_that_is_never_answered_is_given_up(sessions):
    made, add = sessions
    good = add("good", "Small")
    t0 = time.perf_counter()
    bad = add("bad", "HangsWhenAsked")                      # start() reads the gain
    assert time.perf_counter() - t0 < 12
    assert wait(lambda: not bad.ok, 5) and "did not answer 'get'" in bad.error
    assert good.ok and good.camera.get("gain").ok


def test_no_frames_is_reported_but_not_given_up(sessions):
    made, add = sessions
    s = add("quiet", "SendsNothing")
    assert wait(lambda: s.engine.error_count >= 2, 10)      # 2 s each: past STALL_S
    assert s.ok and s.engine.acquisition_fps == 0.0
    assert s.camera.get("exposure").ok


def test_a_recording_is_saved_when_its_camera_is_lost(sessions, tmp_path, monkeypatch):
    from camera_dock import recorder
    if not recorder.find_ffmpeg():
        pytest.skip("no ffmpeg")
    monkeypatch.setattr(webapp, "data_dir", lambda name: str(tmp_path))
    made, add = sessions
    s = add("bad", "HangsInGrab")
    path = s.record_start()["path"]
    assert wait(lambda: not s.ok, 12)
    assert wait(lambda: s.rec_state == "idle", 10)
    assert s.rec_stats["ok"], s.rec_stats
    import json
    side = [p for p in os.listdir(os.path.dirname(os.path.abspath(path)))
            if p.endswith(".json")]
    assert os.path.getsize(path) > 0 and side
    meta = json.load(open(os.path.join(os.path.dirname(os.path.abspath(path)), side[0])))
    assert meta["roi"] == [0, 0, 320, 240], "the region it was taken with"


def test_shutdown_is_quick_with_a_hung_camera(sessions):
    made, add = sessions
    add("good", "Small")
    bad = add("bad", "HangsInGrab")
    assert wait(lambda: bad.engine.latest()[1] >= 20)
    time.sleep(0.3)                                         # stuck, not yet noticed
    pids = [s.camera.worker_pid for s in made.values()]
    t0 = time.perf_counter()
    webapp.stop_all(made)
    assert time.perf_counter() - t0 < 25
    assert wait(lambda: not any(alive(p) for p in pids), 8)


def test_the_camera_is_closed_when_the_server_is_killed(tmp_path):
    """taskkill, a crash: a Zelux cut off while streaming can need a power cycle."""
    code = textwrap.dedent(f"""
        import sys, time
        sys.path[:0] = [{os.path.dirname(HERE)!r}, {HERE!r}]
        from camera_dock.drivers.isolated import IsolatedCamera
        c = IsolatedCamera("factory=faulty_cams:Small")
        c.connect(); c.start(); c.grab(5000)
        print(c.worker_pid, flush=True)
        time.sleep(60)
    """)
    p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    pid = int(p.stdout.readline())
    assert alive(pid)
    p.kill()
    p.wait()
    assert wait((tmp_path / f"closed-{pid}").exists, 8), "the camera was not closed"
    assert wait(lambda: not alive(pid), 8)


# --- finding cameras -------------------------------------------------------------------

def test_a_search_for_zeluxes_stays_out_of_this_process(monkeypatch):
    monkeypatch.delenv(isolated.ENV, raising=False)
    monkeypatch.setattr(isolated, "discover_zelux", lambda: ["111"])
    monkeypatch.setattr(isolated, "open_serials", lambda driver: {"222"})
    monkeypatch.setattr("camera_dock.drivers.tsi.discover",
                        lambda force=False: pytest.fail("searched in this process"))
    monkeypatch.setattr("camera_dock.drivers.ids.list_devices", lambda: [])
    found = {d["serial"]: d["in_use"] for d in drivers.detect()}
    assert found == {"111": False, "222": True}


def test_lost_is_a_runtime_error():
    assert issubclass(CameraLost, RuntimeError)              # the web layer answers 503
