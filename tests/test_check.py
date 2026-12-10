"""camera_dock.check: the new-machine readiness report (README, "Install on a new machine")."""

from camera_dock import check


def test_the_report_covers_every_piece_and_never_searches_with_no_cameras(monkeypatch):
    from camera_dock.drivers import tsi
    monkeypatch.setattr(tsi, "discover", lambda force=False: (_ for _ in ()).throw(
        AssertionError("searched for cameras with --no-cameras")))
    rows = check.run(search_cameras=False)
    names = [r["name"] for r in rows]
    for want in ("python", "numpy", "opencv-python", "fastapi", "uvicorn", "tzdata",
                 "ffmpeg", "recordings", "archive root", "Thorlabs DLLs"):
        assert want in names, want
    assert all(r["status"] in (check.OK, check.MISSING, check.NOTE) for r in rows)
    assert all(r["fix"] for r in rows if r["status"] == check.MISSING)


def test_a_missing_piece_is_reported_with_its_fix_and_fails_the_exit(monkeypatch, capsys):
    from camera_dock import recorder
    monkeypatch.setattr(recorder, "find_ffmpeg", lambda: None)
    rc = check.main(["--no-cameras"])
    out = capsys.readouterr().out
    assert rc == 1
    assert any("MISSING" in line and "ffmpeg" in line for line in out.splitlines())
    assert "winget install Gyan.FFmpeg" in out
    assert "Not ready:" in out and "ffmpeg" in out.split("Not ready:")[1]


def test_a_missing_thorlabs_dll_folder_says_where_to_get_it(monkeypatch, tmp_path):
    monkeypatch.setenv("THORLABS_TSI_DLL_DIR", str(tmp_path / "nope"))
    rows = {r["name"]: r for r in check.check_zelux(search=False)}
    assert rows["Thorlabs DLLs"]["status"] == check.MISSING
    assert "ThorCam" in rows["Thorlabs DLLs"]["fix"]
