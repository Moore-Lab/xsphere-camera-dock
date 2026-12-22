"""Camera driver registry — token -> driver instance, contractually never-raise.

``make_camera("zelux")`` or ``make_camera("zelux:12345")`` (serial selection);
``ids``/``dcc`` (IDS uEye, Thorlabs DCC/DCx) take a serial the same way.
Any failure — unknown token, paused module, missing SDK, constructor error —
returns an :class:`~camera_dock.base.UnavailableCamera` stub instead of raising:
the parent DAQ panel constructs sessions before its server starts, and one bad
token must not take down the working cameras.

Driver modules import lazily inside ``make_camera`` so a broken driver file can
never poison ``import camera_dock``.

A Zelux is handed out as an :class:`~camera_dock.drivers.isolated.IsolatedCamera`:
its driver runs in a process of its own, so one that hangs cannot take the others
or the server with it (isolated.py; ``CAMERA_DOCK_ISOLATE`` changes which drivers).
``make_local`` builds the driver itself, in this process.
"""

from __future__ import annotations

from ..base import CameraDriver, UnavailableCamera

# token -> (module name under camera_dock.drivers, class name)
_REGISTRY = {
    "zelux": ("zelux", "ZeluxCamera"),
    "ids": ("ids", "IDSCamera"),     # IDS uEye, incl. Thorlabs DCC/DCx (uc480)
    "dcc": ("ids", "IDSCamera"),     # same driver, named for the Thorlabs DCC
    "sim": ("sim", "SimCamera"),     # hardware-free test fixture
}

# Tokens the old dock knew; development on them is paused during the rebuild.
_PAUSED = {"basler", "hayear"}


def make_camera(token: str) -> CameraDriver:
    """Build a camera for ``token`` ("model" or "model:SERIAL"). Never raises."""
    local = make_local(token)
    if isinstance(local, UnavailableCamera):
        return local
    try:
        from . import isolated
        if str(token).partition(":")[0] in isolated.isolated_drivers():
            return isolated.IsolatedCamera(
                str(token), keeps_settings=bool(getattr(local, "keeps_settings", False)))
    except Exception as exc:
        return UnavailableCamera(token, f"camera process support failed to load: {exc}")
    return local


def make_local(token: str) -> CameraDriver:
    """The driver itself, in this process (its constructor opens nothing). Never raises."""
    base, _, serial = str(token).partition(":")
    entry = _REGISTRY.get(base)
    if entry is None:
        if base in _PAUSED:
            reason = (f"camera '{base}' is paused during the zelux-first rebuild "
                      f"(see docs/DESIGN.md)")
        else:
            reason = (f"unknown camera '{base}' — registered: "
                      f"{', '.join(sorted(_REGISTRY))}")
        return UnavailableCamera(token, reason)
    mod_name, cls_name = entry
    try:
        module = __import__(f"camera_dock.drivers.{mod_name}", fromlist=[cls_name])
        cls = getattr(module, cls_name)
        return cls(serial) if serial else cls()
    except Exception as exc:
        return UnavailableCamera(token, f"driver '{base}' failed to load: {exc}")


def registered() -> list:
    """Driver tokens ``make_camera`` can build, for a picker. Paused ones excluded."""
    return sorted(_REGISTRY)


def detect() -> list:
    """Cameras attached to this machine, as ``{token, driver, serial, model, in_use}``.

    Asks each SDK that can enumerate (Thorlabs TSI for the Zelux, uEye for the
    IDS/DCx). NEVER raises, and an SDK that is not installed simply contributes
    nothing. This touches the hardware: it is for the operator's explicit "scan"
    when adding a camera, never something to poll. Both enumerations already
    run while other cameras stream: TSI discovery is measured safe (tsi.py,
    fact 3), and every IDS connect enumerates (IDSCamera._pick_device) while
    the rig's other uEye is streaming. With Zeluxes in processes of their own
    the search runs in one too, so it cannot hang this one.

    ``in_use`` is what can be seen from here: for a Zelux the cameras this server
    holds (TSI cannot see other programs), for a uEye any process.
    """
    out = []
    try:
        from . import isolated
        if "zelux" in isolated.isolated_drivers():
            open_here = isolated.open_serials("zelux")
            # A search may not list a camera another process has open.
            serials = sorted(set(isolated.discover_zelux()) | open_here)
        else:
            from . import tsi
            open_here, serials = tsi.open_serials(), tsi.discover(force=True)
        for serial in serials:
            out.append({"token": f"zelux:{serial}", "driver": "zelux",
                        "serial": serial, "model": "Zelux", "in_use": serial in open_here})
    except Exception:
        pass
    try:
        from . import ids
        for d in ids.list_devices():
            serial = str(d.get("serial") or "")
            if serial:
                out.append({"token": f"ids:{serial}", "driver": "ids", "serial": serial,
                            "model": d.get("model") or "uEye", "in_use": bool(d.get("in_use"))})
    except Exception:
        pass
    return out
