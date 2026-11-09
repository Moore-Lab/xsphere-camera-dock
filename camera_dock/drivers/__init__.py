"""Camera driver registry — token -> driver instance, contractually never-raise.

``make_camera("zelux")`` or ``make_camera("zelux:12345")`` (serial selection);
``ids``/``dcc`` (IDS uEye, Thorlabs DCC/DCx) take a serial the same way.
Any failure — unknown token, paused module, missing SDK, constructor error —
returns an :class:`~camera_dock.base.UnavailableCamera` stub instead of raising:
the parent DAQ panel constructs sessions before its server starts, and one bad
token must not take down the working cameras.

Driver modules import lazily inside ``make_camera`` so a broken driver file can
never poison ``import camera_dock``.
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
    """Build a driver for ``token`` ("model" or "model:SERIAL"). Never raises."""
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
    the rig's other uEye is streaming.

    ``in_use`` is what the SDK can see: for a Zelux only cameras open in THIS
    process (TSI cannot see other programs), for a uEye any process.
    """
    out = []
    try:
        from . import tsi
        open_here = tsi.open_serials()
        for serial in tsi.discover(force=True):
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
