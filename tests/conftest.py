"""Put the dock root on sys.path so `camera_dock` imports when pytest runs.

pytest adds the *test* directory to sys.path, not the project root, so without
this `import camera_dock` fails when the suite is run from anywhere.
"""
import atexit
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Any app whose lifespan runs starts the camera archive: never at the real
# D:\xsphere-data. Tests that write archives pass their own tmp root as well.
os.environ["XSPHERE_DATA_ROOT"] = _DATA = tempfile.mkdtemp(prefix="xsphere-data-test-")
atexit.register(shutil.rmtree, _DATA, ignore_errors=True)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _presets_in_tmp(tmp_path_factory, monkeypatch):
    """Sim cameras keep their settings in the "last" preset (presets.LAST), so
    every test that sets an exposure would otherwise write the dock's real
    presets folder. Each test gets an empty one of its own."""
    from camera_dock import presets
    d = str(tmp_path_factory.mktemp("presets"))
    monkeypatch.setattr(presets, "_dir", lambda: d)
