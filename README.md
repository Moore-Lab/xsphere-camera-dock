# xsphere-camera-dock

The experiment's camera dock: one web page that streams, sets up and records the
cameras (Thorlabs Zelux CS165MU, IDS uEye / Thorlabs DCx, and a simulated camera for
practice). Live view, exposure, gain, frame rate, region of interest, stills,
recordings, timelapses and presets, in a browser.

It runs on its own (this README) and inside [`xsphere-daq`](https://github.com/Moore-Lab/xsphere-daq),
the rig's control panel, which mounts it. Development is logged in
[`docs/session-log.md`](docs/session-log.md).

## Install on a new machine (Windows)

1. **Python 3.9 or newer.** The rig uses Anaconda (Python 3.13). Miniconda, or
   python.org Python with a `.venv` in the repo folder, work too: the launcher looks
   for `.venv\Scripts\python.exe` first, then an Anaconda/Miniconda base, then `python`
   on PATH.
2. **The code**, with its submodules:
   ```powershell
   git clone --recurse-submodules https://github.com/Moore-Lab/xsphere-camera-dock.git
   cd xsphere-camera-dock
   python -m pip install -r requirements.txt
   ```
   After a plain clone, `git submodule update --init --recursive` fetches the submodules.
3. **ThorCam** (Thorlabs' "Scientific Camera Software", free from thorlabs.com). It
   installs the camera driver and the SDK's native DLLs in
   `C:\Program Files\Thorlabs\Scientific Imaging\ThorCam`, which is where the dock looks.
   Elsewhere, set `THORLABS_TSI_DLL_DIR` to the folder holding `thorlabs_tsi_camera_sdk.dll`.
4. **The Thorlabs Python SDK** (`thorlabs_tsi_sdk`, not on PyPI). It comes with ThorCam
   in a zip inside a zip:
   - unzip `C:\Program Files\Thorlabs\Scientific Imaging\Scientific Camera Support\Scientific_Camera_Interfaces.zip`
     somewhere you can write, e.g. `C:\Thorlabs-SDK`;
   - then
     ```powershell
     python -m pip install "C:\Thorlabs-SDK\Scientific Camera Interfaces\SDK\Python Toolkit\thorlabs_tsi_camera_python_sdk_package.zip"
     ```
5. **ffmpeg**, which encodes recordings as they are taken:
   ```powershell
   winget install Gyan.FFmpeg
   ```
   The dock also finds a winget install that is not on PATH yet. Elsewhere, set
   `XSPHERE_FFMPEG` to `ffmpeg.exe`.
6. **Check:**
   ```powershell
   python -m camera_dock.check
   ```
   It lists Python, the packages, ffmpeg, the Thorlabs DLLs and SDK, the Zelux serials it
   finds and where recordings will go, with the fix for anything missing. It ends with
   "Ready to record from a Zelux." when everything is there.

## Record with a Zelux

1. Plug the camera into a **USB 3 port on the PC itself** (not a hub; Thorlabs advises
   the same) and close ThorCam: a camera can be open in one program at a time.
2. Start the dock: double-click `launch_dock.bat`, or from a terminal in this folder:
   ```powershell
   .\launch_dock.bat zelux
   ```
   With more than one Zelux attached, name the one you want, e.g. `zelux:12345`, since
   a bare `zelux` is refused rather than picking one at random. `camera_dock.check`
   prints the serials. Several cameras: `.\launch_dock.bat zelux:12345 zelux:67890`.
   `sim` is a simulated camera, for trying the page with no hardware.
3. The page opens at <http://localhost:8000/>. Open the camera and set exposure, gain,
   frame rate and region there. Presets save and reload a setup; one named `default`
   is applied whenever the camera opens.
4. **Record**: pick a quality and press record.
   - `high` (H.264, near-lossless) suits most uses. `lossless` (FFV1) is exact but very
     large.
   - Each recording lands in `recordings\` as
     `<camera>_<date>_<time>.mp4` (`.avi` for lossless), with:
     - `.json`: the settings, frame rate, crop and scale;
     - `_timestamps.npy`: each frame's arrival time on the PC;
     - `_hwclock.npz`: the camera's own frame clock, where the camera has one.
   - Stop with the stop button. Ctrl+C in the launcher window also stops the dock
     cleanly, and a recording in progress is saved.
5. **Timelapse** (one still every N seconds) goes to `captures\timelapse_...\`.

Recordings, captures and presets are written inside this folder and never committed;
see `.gitignore`. Plan for disk space: the recorder's own estimates are about 4–46 GB
per hour (compact to high) and 127 GB per hour lossless.

## Settings (environment variables, all optional)

| Variable | What it does | Default |
|---|---|---|
| `THORLABS_TSI_DLL_DIR` | where the Thorlabs native DLLs are | `C:\Program Files\Thorlabs\Scientific Imaging\ThorCam` |
| `XSPHERE_FFMPEG` | path to `ffmpeg.exe` | PATH, then a winget install |
| `XSPHERE_DATA_ROOT` | root of the rig's always-on 1 Hz frame archive | `D:\xsphere-data`; if that folder does not exist the archive stays paused, which is normal off the rig |

The launcher serves on all network interfaces (`--host 0.0.0.0`) so the page can be
opened from another computer. The dock has **no login**: on a shared network, run it
for this PC only:
```powershell
python -m camera_dock.webapp zelux --host 127.0.0.1 --port 8000
```

## Tests

```powershell
python -m pip install pytest httpx
python -m pytest tests
```
They use the simulated camera, so no hardware is needed.

## What is in here

| Path | What |
|------|------|
| `camera_dock/` | the dock: drivers (`drivers/zelux.py`, `drivers/tsi.py`, `drivers/ids.py`, `drivers/sim.py`), acquisition engine, recorder, web app and pages. Each Zelux runs in a process of its own (`drivers/isolated.py`), so one that hangs does not stop the others |
| `zelux-cs165mu` (submodule) | [Moore-Lab/zelux-cs165mu](https://github.com/Moore-Lab/zelux-cs165mu): the Zelux on its own, with a test GUI |
| `basler-acA1440` (submodule) | [Moore-Lab/basler-acA1440](https://github.com/Moore-Lab/basler-acA1440): Basler acA1440-220um module |
| `ids-ueye/` | IDS uEye / Thorlabs DCx (DCC1545M, ...) module |
| `hayear/` | Hayear (ToupTek OEM) module, pending a camera |
| `analysis/` | droplet analysis (needs `scipy` and `matplotlib`) |
| `docs/session-log.md` | development log |
