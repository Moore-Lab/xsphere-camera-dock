"""Cameras that forget their settings when opened keep them across restarts.

The IDS uEye / Thorlabs DCx come back from is_InitCamera at full frame, 5 ms and
gain 0, so after every panel restart the scatter camera (200 us) and the qpdview
camera (ROI [128, 268, 412, 692], 5016 us, gain 39) had to be set up again by
hand. A driver with ``keeps_settings = True`` now has its region, exposure and
gain saved as the ``last`` preset whenever one of them is set, and put back when
the camera opens (presets.LAST, CameraSession._restore_kept).

Hardware-free: the sim camera keeps its settings like the uEye. A restart is a
new CameraSession around a new SimCamera under the same name, which is what a
panel restart builds. conftest.py gives every test its own presets folder.
"""
import os
import time

import pytest

pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from camera_dock import presets, webapp  # noqa: E402
from camera_dock.drivers import make_camera, make_local  # noqa: E402
from camera_dock.drivers.sim import SimCamera  # noqa: E402

QPD = "ids-4103060615"            # the qpdview camera's session name; a sim stands in
SCATTER = "ids-4103060588"
DEFAULTS = {"roi": [0, 0, 1440, 1080], "exposure": 5000.0, "gain": 0.0}


class Forgetful(SimCamera):
    """A camera whose driver does not ask for its settings to be kept."""
    keeps_settings = False


@pytest.fixture
def restart():
    """``restart(name, cam)`` stops the running session and starts a new one,
    as a panel restart does. Everything is stopped at the end."""
    live = []

    def _new(name=QPD, cam=None):
        while live:
            live.pop().stop()
        s = webapp.CameraSession(name, cam or make_camera("sim"), token=name)
        s.start()
        assert s.ok, s.error
        live.append(s)
        return s

    yield _new
    while live:
        live.pop().stop()


def _client(*sessions):
    return TestClient(webapp.create_app({s.name: s for s in sessions},
                                        manage_lifecycle=False))


def _post(client, path, **params):
    r = client.post(path, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _state(s):
    return {"roi": list(s.camera.get_roi()),
            "exposure": s.camera.get("exposure").value,
            "gain": s.camera.get("gain").value}


def _set_up_qpdview(client, name=QPD):
    _post(client, f"/cam/{name}/roi", x=128, y=268, w=412, h=692)
    _post(client, f"/cam/{name}/control/exposure", value=5016)
    _post(client, f"/cam/{name}/control/gain", value=39)


def _first_frame(s, timeout=3.0):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        frame, _ = s.engine.latest()
        if frame is not None:
            return frame
        time.sleep(0.01)
    raise AssertionError("no frame from the sim camera")


def test_roi_exposure_and_gain_survive_a_restart(restart):
    s = restart()
    _set_up_qpdview(_client(s))
    before = _state(s)
    assert before == {"roi": [128, 268, 412, 692], "exposure": 5016.0, "gain": 39.0}

    again = restart()
    assert _state(again) == before
    # Put back before the engine starts: the very first frame has the crop.
    assert _first_frame(again).data.shape == (692, 412)
    assert again.status_roi == (128, 268, 412, 692)          # the archive's cache
    assert again.status_exposure_us == 5016.0 and again.status_gain == 39.0
    # What came back, and from when, is on the camera's info.
    info = _client(again).get(f"/cam/{QPD}/info").json()
    assert info["roi"] == [128, 268, 412, 692]
    restored = info["restored_settings"]
    assert {k: restored[k] for k in ("roi", "exposure", "gain")} == before
    assert restored["saved"]


def test_nothing_is_written_until_something_is_set(restart):
    s = restart()
    assert presets.load_last(QPD) is None
    assert presets.list_presets(QPD) == []
    assert s.restored is None and s.info()["restored_settings"] is None
    again = restart()
    assert _state(again) == DEFAULTS


def test_the_kept_settings_are_the_last_preset(restart):
    s = restart()
    client = _client(s)
    _post(client, f"/cam/{QPD}/control/exposure", value=200)
    assert os.path.basename(presets._path(QPD, presets.LAST)) == f"{QPD}__last.json"
    assert client.get(f"/cam/{QPD}/presets").json() == ["last"]
    kept = presets.load_last(QPD)
    assert set(kept) == {"roi", "exposure", "gain", "saved"}
    assert kept["exposure"] == 200.0 and kept["roi"] == DEFAULTS["roi"]
    # An ordinary preset: loading it by hand works like any other.
    _post(client, f"/cam/{QPD}/control/exposure", value=900)
    _post(client, f"/cam/{QPD}/presets/load", preset="last")
    assert s.camera.get("exposure").value == 900.0      # it was saved at 900


def test_every_way_of_changing_them_is_kept(restart):
    s = restart()
    client = _client(s)

    _post(client, f"/cam/{QPD}/roi", x=100, y=100, w=400, h=300)
    assert presets.load_last(QPD)["roi"] == [100, 100, 400, 300]
    _post(client, f"/cam/{QPD}/roi/reset")
    assert presets.load_last(QPD)["roi"] == DEFAULTS["roi"]

    exp = _post(client, f"/cam/{QPD}/auto_exposure")["exposure"]
    assert exp != DEFAULTS["exposure"]
    assert presets.load_last(QPD)["exposure"] == s.camera.get("exposure").value

    presets.save(QPD, "night", {"exposure": 777.0, "gain": 12.0, "roi": [0, 0, 720, 540]})
    _post(client, f"/cam/{QPD}/presets/load", preset="night")
    kept = presets.load_last(QPD)
    assert {k: kept[k] for k in presets.KEPT} == {
        "roi": [0, 0, 720, 540], "exposure": 777.0, "gain": 12.0}

    again = restart()
    assert _state(again) == {"roi": [0, 0, 720, 540], "exposure": 777.0, "gain": 12.0}


def test_the_last_settings_win_over_the_default_preset(restart):
    presets.save(QPD, "default", {"exposure": 1000.0, "gain": 5.0, "fps": 12.0})
    s = restart()
    assert s.camera.get("exposure").value == 1000.0
    _post(_client(s), f"/cam/{QPD}/control/exposure", value=200)

    again = restart()
    assert again.camera.get("exposure").value == 200.0    # last
    assert again.camera.get("gain").value == 5.0          # default (kept as 5 too)
    assert again.camera.get("fps").value == 12.0          # only default has an fps


def test_an_unchanged_write_is_not_saved_again(restart, monkeypatch):
    s = restart()
    client = _client(s)
    writes = []
    real = presets.save_last

    def counting(name, settings):
        writes.append(settings)
        return real(name, settings)

    monkeypatch.setattr(presets, "save_last", counting)
    for _ in range(3):
        _post(client, f"/cam/{QPD}/control/exposure", value=200)
    _post(client, f"/cam/{QPD}/control/fps", value=20)      # moves none of the three
    assert len(writes) == 1

    again = restart()                                       # restored = what is kept
    _post(_client(again), f"/cam/{QPD}/control/exposure", value=200)
    assert len(writes) == 1


def test_each_camera_keeps_its_own(restart):
    a = webapp.CameraSession(SCATTER, make_camera("sim"), token=SCATTER)
    b = webapp.CameraSession(QPD, make_camera("sim"), token=QPD)
    a.start(), b.start()
    try:
        client = _client(a, b)
        _post(client, f"/cam/{SCATTER}/control/exposure", value=200)
        _set_up_qpdview(client)
    finally:
        a.stop(), b.stop()

    assert _state(restart(SCATTER)) == dict(DEFAULTS, exposure=200.0)
    assert _state(restart(QPD)) == {"roi": [128, 268, 412, 692],
                                    "exposure": 5016.0, "gain": 39.0}


def test_a_camera_that_does_not_ask_is_left_alone(restart):
    s = restart(cam=Forgetful())
    _post(_client(s), f"/cam/{QPD}/control/exposure", value=200)
    assert presets.load_last(QPD) is None                   # nothing written

    presets.save_last(QPD, {"exposure": 300.0})
    again = restart(cam=Forgetful())
    assert again.camera.get("exposure").value == 5000.0     # nothing restored
    assert "restored_settings" not in again.info()


def test_the_ids_driver_keeps_its_settings_and_the_zelux_does_not(monkeypatch):
    monkeypatch.delenv("CAMERA_DOCK_ISOLATE", raising=False)
    # Built without hardware: neither constructor touches its SDK.
    assert make_camera("ids:4103060615").keeps_settings is True
    assert make_camera("dcc:4103060615").keeps_settings is True
    # The Zelux holds its ROI on the camera itself; its session is unchanged.
    zelux = make_camera("zelux:32943")
    assert type(zelux).__name__ == "IsolatedCamera"
    assert type(make_local("zelux:32943")).__name__ == "ZeluxCamera"
    assert zelux.keeps_settings is False


@pytest.mark.parametrize("content", ["{not json", "[1, 2, 3]", ""])
def test_an_unreadable_file_is_ignored(restart, content):
    with open(presets._path(QPD, presets.LAST), "w") as f:
        f.write(content)
    s = restart()
    assert s.ok and s.restored is None
    assert _state(s) == DEFAULTS


def test_a_bad_value_in_the_file_costs_only_that_value(restart):
    presets.save_last(QPD, {"roi": "wide", "exposure": 250.0, "gain": "high"})
    s = restart()
    assert _state(s) == dict(DEFAULTS, exposure=250.0)


def test_a_failed_save_does_not_fail_the_write(restart, monkeypatch, capsys):
    s = restart()
    client = _client(s)
    real = presets.save_last

    def refuse(name, settings):
        raise OSError("the disk says no")

    monkeypatch.setattr(presets, "save_last", refuse)
    r = _post(client, f"/cam/{QPD}/control/exposure", value=200)
    assert r["value"] == 200.0 and s.camera.get("exposure").value == 200.0
    assert "could not save its settings" in capsys.readouterr().out
    assert presets.load_last(QPD) is None

    # Nothing was marked as kept, so the next write saves it.
    monkeypatch.setattr(presets, "save_last", real)
    _post(client, f"/cam/{QPD}/control/gain", value=3)
    kept = presets.load_last(QPD)
    assert kept["exposure"] == 200.0 and kept["gain"] == 3.0


def test_a_crash_mid_write_keeps_the_previous_file(monkeypatch):
    presets.save_last(QPD, {"exposure": 1.0})
    real_dump = presets.json.dump

    def crash(obj, f, **kw):
        f.write('{"exposure": 2')
        raise RuntimeError("power cut")

    monkeypatch.setattr(presets.json, "dump", crash)
    with pytest.raises(RuntimeError):
        presets.save_last(QPD, {"exposure": 2.0})
    monkeypatch.setattr(presets.json, "dump", real_dump)

    assert presets.load_last(QPD) == {"exposure": 1.0}
    assert not [f for f in os.listdir(presets._dir()) if f.endswith(".part")]
