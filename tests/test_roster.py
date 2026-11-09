"""The roster can change while the server runs: add a camera, remove one.

Removing is the dangerous direction. It releases a camera, so it must refuse
whenever that would cut something the operator did not ask to cut (a recording,
a timelapse, a file still being finished, or whatever the parent's guard
reports), and it must never drop a camera from the roster that it failed to
release, or the handle is left open with nothing that could ever close it.

Adding has to keep the command line's rule: a camera whose driver exists is
added even if it does not connect, marked unavailable, while an unknown driver
is a typo and is refused.

Hardware-free: sim cameras only, and detection is replaced by a fake, so
nothing here enumerates the rig's real cameras (which a live panel holds).
Preset files are redirected to a temp dir.
"""
import threading

import pytest
from fastapi.testclient import TestClient

from camera_dock import presets, webapp
from camera_dock.drivers import make_camera


@pytest.fixture(autouse=True)
def preset_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(presets, "_dir", lambda: str(tmp_path))


@pytest.fixture
def roster():
    sessions = {"sim": webapp.CameraSession("sim", make_camera("sim"), token="sim")}
    sessions["sim"].start()
    yield sessions
    webapp.stop_all(sessions)


def _client(sessions, **hooks):
    return TestClient(webapp.create_app(sessions, manage_lifecycle=False, **hooks))


def _names(client):
    return [c["name"] for c in client.get("/cameras").json()]


def test_add_connects_and_joins_the_roster(roster):
    client = _client(roster)
    r = client.post("/cameras/add", params={"token": "sim:2"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["name"] == "sim-2" and j["token"] == "sim:2" and j["ok"] is True
    assert _names(client) == ["sim", "sim-2"]      # appended, order kept
    assert roster["sim-2"].camera.is_connected


def test_add_refuses_a_duplicate(roster):
    client = _client(roster)
    assert client.post("/cameras/add", params={"token": "sim"}).status_code == 409


@pytest.mark.parametrize("token", ["nope", "nope:12", ""])
def test_add_refuses_an_unknown_driver(roster, token):
    r = _client(roster).post("/cameras/add", params={"token": token})
    assert r.status_code == 422
    if token:
        assert "registered" in r.json()["detail"]    # says what would work


@pytest.mark.parametrize("token", ["sim:../x", "sim:a/b", "sim: 2", "sim:2?x"])
def test_add_refuses_a_token_that_is_not_a_safe_name(roster, token):
    # The key becomes a URL segment and a presets / orientation file name.
    assert _client(roster).post("/cameras/add", params={"token": token}).status_code == 422


def test_a_camera_that_does_not_connect_is_still_added(roster, monkeypatch):
    # Not plugged in yet: it shows as unavailable with the reason, like a
    # command-line camera that does not answer, and can be connected later.
    from camera_dock.drivers import sim

    def refuse(self):
        raise RuntimeError("no such sim unit")
    monkeypatch.setattr(sim.SimCamera, "connect", refuse)
    r = _client(roster).post("/cameras/add", params={"token": "sim:9"})
    assert r.status_code == 200
    assert r.json()["ok"] is False and "no such sim unit" in r.json()["error"]
    assert "sim-9" in roster


def test_remove_releases_and_leaves_the_roster(roster):
    client = _client(roster)
    cam = roster["sim"].camera
    r = client.post("/cam/sim/remove")
    assert r.status_code == 200 and r.json()["removed"] == "sim"
    assert _names(client) == []
    assert not cam.is_connected, "removed but never released"


def test_remove_unknown_camera_is_404(roster):
    assert _client(roster).post("/cam/ghost/remove").status_code == 404


@pytest.mark.parametrize("state", ["recording", "encoding"])
def test_remove_refuses_while_a_recording_is_live(roster, state):
    roster["sim"].rec_state = state
    try:
        r = _client(roster).post("/cam/sim/remove")
        assert r.status_code == 409
        assert "sim" in roster and roster["sim"].camera.is_connected
    finally:
        roster["sim"].rec_state = "idle"


def test_remove_honours_the_parent_guard(roster):
    client = _client(roster, remove_guard=lambda name: f"{name} is in a run")
    r = client.post("/cam/sim/remove")
    assert r.status_code == 409 and r.json()["detail"] == "sim is in a run"
    assert roster["sim"].camera.is_connected


def test_a_camera_that_will_not_release_stays_in_the_roster(roster, monkeypatch):
    # engine.stop() False = the producer is inside an SDK call, so the session
    # leaves the handle open (closing under it is a segfault). Dropping it from
    # the roster then would orphan an open camera.
    s = roster["sim"]
    monkeypatch.setattr(s.engine, "stop", lambda *a, **k: False)
    r = _client(roster).post("/cam/sim/remove")
    assert r.status_code == 503
    assert "sim" in roster
    monkeypatch.undo()
    s.camera.disconnect()


def test_every_change_reaches_the_parent_in_roster_order(roster):
    seen = []
    client = _client(roster, on_roster_change=lambda toks: seen.append(list(toks)))
    assert client.post("/cameras/add", params={"token": "sim:2"}).json()["saved"] is True
    client.post("/cam/sim/remove")
    assert seen == [["sim", "sim:2"], ["sim:2"]]


def test_a_failed_save_is_reported_and_the_change_stands(roster):
    def boom(_tokens):
        raise OSError("disk full")
    r = _client(roster, on_roster_change=boom).post("/cameras/add", params={"token": "sim:2"})
    assert r.status_code == 200
    assert r.json()["saved"] is False and "disk full" in r.json()["save_error"]
    assert "sim-2" in roster


def test_drivers_does_not_touch_hardware_unless_asked(roster, monkeypatch):
    def no(*a, **k):
        raise AssertionError("enumerated hardware without scan=1")
    monkeypatch.setattr(webapp, "detect_cameras", no)
    j = _client(roster).get("/drivers").json()
    assert "zelux" in j["drivers"] and "sim" in j["drivers"]
    assert j["detected"] is None


def test_scan_marks_what_is_already_in_the_panel(roster, monkeypatch):
    serial = str(roster["sim"].camera.device_info.get("serial"))
    monkeypatch.setattr(webapp, "detect_cameras", lambda: [
        {"token": "zelux:111", "driver": "zelux", "serial": "111", "model": "Zelux", "in_use": False},
        # the same unit under another token: matched by serial, not by key
        {"token": f"ids:{serial}", "driver": "ids", "serial": serial, "model": "uEye", "in_use": True},
    ])
    found = {d["token"]: d for d in _client(roster).get("/drivers", params={"scan": 1}).json()["detected"]}
    assert found["zelux:111"]["in_panel"] is False
    assert found[f"ids:{serial}"]["in_panel"] is True


def test_polling_survives_the_roster_changing_underneath_it(roster):
    # Every page polls /cameras every 2 s; a dict that changes size under a live
    # iterator raises, so the listing must iterate a snapshot.
    client = _client(roster)
    errors, stop = [], threading.Event()

    def poll():
        while not stop.is_set():
            r = client.get("/cameras")
            if r.status_code != 200:
                errors.append(r.status_code)

    t = threading.Thread(target=poll)
    t.start()
    try:
        for i in range(2, 8):
            assert client.post("/cameras/add", params={"token": f"sim:{i}"}).status_code == 200
        for i in range(2, 8):
            assert client.post(f"/cam/sim-{i}/remove").status_code == 200
    finally:
        stop.set()
        t.join()
    assert errors == []


def test_stop_all_releases_cameras_added_at_runtime(roster):
    client = _client(roster)
    client.post("/cameras/add", params={"token": "sim:2"})
    cams = [s.camera for s in roster.values()]
    webapp.stop_all(roster)
    assert not any(c.is_connected for c in cams)
