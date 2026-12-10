"""Is this machine ready to run the dock and record? ``python -m camera_dock.check``

Written for setting the dock up on a new PC (README, "Install on a new
machine"). It changes nothing; it reports each piece and, for anything missing,
the fix:

* Python and the pip dependencies (requirements.txt);
* ffmpeg, which recordings are encoded through in real time;
* the Thorlabs Zelux SDK: the ``thorlabs_tsi_sdk`` Python package and the
  native DLLs it loads, then the Zelux serials attached (``--no-cameras`` skips
  the camera search, e.g. while another program has the cameras open);
* where recordings, captures and presets will be written, and the free space;
* the always-on archive's data root (optional; off unless that folder exists).

Exit status 0 when everything needed to record from a Zelux is there, 1 if not.
"""

from __future__ import annotations

import argparse
import importlib
import os
import shutil
import sys

OK, MISSING, NOTE = "ok", "MISSING", "note"

#: (import name, pip name, needed to record?)
PACKAGES = (
    ("numpy", "numpy", True),
    ("cv2", "opencv-python", True),
    ("fastapi", "fastapi", True),
    ("uvicorn", "uvicorn", True),
    ("scipy", "scipy", False),
    ("matplotlib", "matplotlib", False),
)


def _row(name, status, detail, fix=""):
    return {"name": name, "status": status, "detail": detail, "fix": fix}


def check_python() -> list:
    v = sys.version_info
    ok = v >= (3, 9)
    return [_row("python", OK if ok else MISSING,
                 f"{v.major}.{v.minor}.{v.micro} at {sys.executable}",
                 "" if ok else "use Python 3.9 or newer (3.13 is what the rig runs)")]


def check_packages() -> list:
    rows = []
    for mod, pip, needed in PACKAGES:
        try:
            m = importlib.import_module(mod)
            rows.append(_row(pip, OK, getattr(m, "__version__", "") or "installed"))
        except Exception as exc:
            rows.append(_row(pip, MISSING if needed else NOTE,
                             f"not importable ({type(exc).__name__})",
                             f"pip install {pip}" + ("" if needed else
                                                     "   (only for the droplet analysis)")))
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo("America/New_York")
        rows.append(_row("tzdata", OK, "America/New_York resolves"))
    except Exception as exc:
        rows.append(_row("tzdata", MISSING, f"time zone not found ({type(exc).__name__})",
                         "pip install tzdata"))
    return rows


def check_ffmpeg() -> list:
    from .recorder import find_ffmpeg
    f = find_ffmpeg()
    if f:
        return [_row("ffmpeg", OK, f)]
    return [_row("ffmpeg", MISSING, "not on PATH, not in XSPHERE_FFMPEG, no winget install",
                 "winget install Gyan.FFmpeg   (or set XSPHERE_FFMPEG to ffmpeg.exe)")]


def check_zelux(search: bool = True) -> list:
    from .drivers import tsi
    rows = []
    dll_dir = os.environ.get("THORLABS_TSI_DLL_DIR", tsi._DEFAULT_DLL_DIR)
    if os.path.isdir(dll_dir):
        rows.append(_row("Thorlabs DLLs", OK, dll_dir))
    else:
        rows.append(_row("Thorlabs DLLs", MISSING, f"{dll_dir} does not exist",
                         "install ThorCam (Thorlabs 'Scientific Camera Software'), or set "
                         "THORLABS_TSI_DLL_DIR to the folder holding thorlabs_tsi_camera_sdk.dll"))
    try:
        tsi._ensure_dll_dir()
        import thorlabs_tsi_sdk  # noqa: F401
        rows.append(_row("thorlabs_tsi_sdk", OK, os.path.dirname(thorlabs_tsi_sdk.__file__)))
    except Exception as exc:
        rows.append(_row("thorlabs_tsi_sdk", MISSING, f"not importable ({type(exc).__name__}: {exc})",
                         'pip install "<ThorCam>\\..\\Scientific Camera Support\\Scientific_Camera_'
                         'Interfaces.zip -> SDK\\Python Toolkit\\thorlabs_tsi_camera_python_sdk_'
                         'package.zip"  (unzip the outer zip first; README has the steps)'))
        return rows
    if not search:
        rows.append(_row("Zelux cameras", NOTE, "not searched (--no-cameras)"))
        return rows
    try:
        serials = tsi.discover(force=True)
    finally:
        tsi.shutdown()
    if serials:
        rows.append(_row("Zelux cameras", OK, ", ".join(serials),
                         "launch with zelux:" + serials[0] if len(serials) > 1 else ""))
    else:
        rows.append(_row("Zelux cameras", MISSING, "none found",
                         "plug the camera into a USB 3 port on the PC itself (no hub), close "
                         "ThorCam or any other program using it, then run this again"))
    return rows


def check_storage() -> list:
    from .paths import DATA_ROOT
    rows = []
    rec = os.path.join(DATA_ROOT, "recordings")
    try:
        os.makedirs(rec, exist_ok=True)
        probe = os.path.join(rec, ".write-test")
        with open(probe, "w") as f:
            f.write("ok")
        os.remove(probe)
        free = shutil.disk_usage(rec).free / 1e9
        rows.append(_row("recordings", OK if free > 5 else MISSING,
                         f"{rec} ({free:.0f} GB free)",
                         "" if free > 5 else "free some space: high quality takes about 46 GB "
                                             "an hour, lossless about 127"))
    except OSError as exc:
        rows.append(_row("recordings", MISSING, f"{rec} not writable ({exc})",
                         "clone the repo somewhere you can write"))
    from .archive import data_root
    root, src = data_root()
    if os.path.isdir(root):
        rows.append(_row("archive root", NOTE, f"{root} ({src}): the always-on 1 Hz archive "
                         f"will write there", ""))
    else:
        rows.append(_row("archive root", NOTE, f"{root} absent: the always-on archive stays "
                         f"paused (normal off the rig)",
                         "optional: set XSPHERE_DATA_ROOT to an existing folder to turn it on"))
    return rows


def run(search_cameras: bool = True) -> list:
    rows = check_python() + check_packages() + check_ffmpeg() + check_storage()
    rows += check_zelux(search_cameras)
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Is this machine ready to run the camera dock?")
    ap.add_argument("--no-cameras", action="store_true",
                    help="don't search for Zelux cameras (another program may have them open)")
    a = ap.parse_args(argv)
    rows = run(search_cameras=not a.no_cameras)
    w = max(len(r["name"]) for r in rows)
    for r in rows:
        print(f"  {r['status']:>7}  {r['name']:<{w}}  {r['detail']}")
        if r["fix"] and r["status"] != OK:
            print(f"  {'':>7}  {'':<{w}}  -> {r['fix']}")
    missing = [r["name"] for r in rows if r["status"] == MISSING]
    print()
    print("Ready to record from a Zelux." if not missing else
          "Not ready: " + ", ".join(missing) + ".")
    return 0 if not missing else 1


if __name__ == "__main__":
    sys.exit(main())
