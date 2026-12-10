"""Camera-agnostic imaging helpers — shared by the GUIs, the dock, and the DAQ.

These operate on plain ``numpy`` frames (and, for auto-exposure, a ``CameraBase``),
so the same code backs the test GUIs today and the dock/DAQ UI tomorrow. Covers:
histogram + saturation, software one-shot auto-exposure, and multi-format snapshots.
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable, Optional

import cv2
import numpy as np

try:
    from zoneinfo import ZoneInfo
    _EASTERN: Optional["ZoneInfo"] = ZoneInfo("America/New_York")  # New Haven, CT (DST-aware)
except Exception:
    _EASTERN = None  # tz database unavailable (see camera_dock requirements: tzdata)

# Snapshot formats: tiff/png are lossless and preserve bit depth; npy is the raw
# native array (exact sensor values, no image-format quantisation).
SNAPSHOT_FORMATS = ("tiff", "png", "npy")


def max_value_for(bit_depth: int) -> int:
    """Largest pixel value for a given bit depth (e.g. 255 for 8-bit, 1023 for 10)."""
    return (1 << int(bit_depth)) - 1


def saturation_fraction(frame: np.ndarray, max_value: int) -> float:
    """Fraction of pixels at/above the sensor max — i.e. clipped/saturated [0..1]."""
    if frame.size == 0:
        return 0.0
    return float(np.count_nonzero(frame >= max_value)) / frame.size


def histogram_overlay(bgr: np.ndarray, frame8: np.ndarray, *, height: int = 90,
                      bins: int = 128, color=(0, 255, 0)) -> np.ndarray:
    """Draw a luminance histogram (of ``frame8``) into the bottom-left of ``bgr``.

    Mutates and returns ``bgr``. Log-scaled bars so faint detail is visible.
    """
    h, w = bgr.shape[:2]
    hist = cv2.calcHist([frame8], [0], None, [bins], [0, 256]).flatten()
    hist = np.log1p(hist)
    peak = hist.max()
    if peak > 0:
        hist = hist / peak

    pad = 10
    bw = max(1, (w // 4) // bins)
    panel_w = bw * bins
    x0, y0 = pad, h - pad

    backdrop = bgr.copy()
    cv2.rectangle(backdrop, (x0 - 4, y0 - height - 4), (x0 + panel_w + 4, y0 + 4), (0, 0, 0), -1)
    cv2.addWeighted(backdrop, 0.45, bgr, 0.55, 0, bgr)
    for i, v in enumerate(hist):
        bh = int(v * height)
        if bh:
            cv2.rectangle(bgr, (x0 + i * bw, y0), (x0 + i * bw + bw - 1, y0 - bh), color, -1)
    return bgr


def auto_expose(camera, grab_fresh: Callable[[], Optional[np.ndarray]], *,
                target: float = 0.9, percentile: float = 99.0,
                max_iters: int = 8, tol: float = 0.04) -> float:
    """Software one-shot auto-exposure.

    Iteratively scales exposure so the ``percentile`` brightness reaches ``target``
    times the sensor max. ``grab_fresh`` must return a *fresh* native frame captured
    at the current exposure (the caller is responsible for freshness — e.g. waiting
    for the acquisition engine's frame index to advance). Returns the final exposure
    in microseconds.
    """
    max_value = max_value_for(int(getattr(camera, "bit_depth", 8)))
    lo, hi = camera.exposure_range()
    exp = camera.get_exposure()
    for _ in range(max_iters):
        frame = grab_fresh()
        if frame is None:
            break
        level = float(np.percentile(frame, percentile)) / max_value if max_value else 0.0
        if level <= 1e-4:
            exp = min(exp * 4.0, hi)            # pitch black: open up fast
        else:
            factor = max(0.25, min(4.0, target / level))   # damped multiplicative step
            exp = min(max(exp * factor, lo), hi)
        camera.set_exposure(exp)
        if abs(level - target) <= tol:
            break
    return camera.get_exposure()


def eastern_now() -> datetime:
    """Current wall-clock time in New Haven, CT (America/New_York, DST-aware).

    Falls back to the system local time zone if the IANA tz database is missing
    (install ``tzdata`` on Windows — see the dock requirements).
    """
    if _EASTERN is not None:
        return datetime.now(_EASTERN)
    return datetime.now().astimezone()


def format_timestamp(dt: datetime) -> str:
    """e.g. ``2026-06-12 14:30:45.123 EDT`` (millisecond precision + tz label)."""
    tz = dt.tzname() or ""
    return (dt.strftime("%Y-%m-%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"
            + (f" {tz}" if tz else ""))


def format_time_only(dt: datetime) -> str:
    """e.g. ``14:30:45.123``: the stamp a small frame has room for."""
    return dt.strftime("%H:%M:%S.") + f"{dt.microsecond // 1000:03d}"


# The burned-in clock is sized to the frame it sits on, in its bottom-right
# corner. Before 2026-11-14 its font never went below a fixed size, so on the
# small closeup crops used for 240-390 fps (e.g. 188x80, 120x56) the box ran the
# full width and covered a third to a half of the image, drop included.
_STAMP_FONT = cv2.FONT_HERSHEY_SIMPLEX
_STAMP_CAP_PX = 22.0         # Hershey simplex glyph height at scale 1
STAMP_WIDTH_SHARE = 0.35     # the box aims at no more than this share of the width
STAMP_HEIGHT_SHARE = 0.05    # ... and of the height
STAMP_DATE_MIN_PX = 9        # the date is kept only while its glyphs are this tall
STAMP_MIN_PX = 5             # the smallest glyphs still read by eye
STAMP_MAX_WIDTH_SHARE = 0.5  # rather than cover more than this, no stamp at all
STAMP_MAX_HEIGHT_SHARE = 0.2


def _stamp_box_size(text: str, fs: float) -> tuple[int, int, int, int]:
    """(box width, box height, pad, thickness) for ``text`` at scale ``fs``."""
    th = max(1, int(round(fs * 2)))
    (tw, tht), _ = cv2.getTextSize(text, _STAMP_FONT, fs, th)
    pad = max(1, int(0.3 * tht))
    return tw + 2 * pad, tht + 2 * pad, pad, th


def timestamp_layout(w: int, h: int, dt: datetime):
    """How the clock goes on a ``w`` x ``h`` frame, or None if it does not fit.

    Returns ``(text, scale, thickness, pad, (x, y, box_w, box_h))``; the box is
    the bottom-right rectangle that is dimmed and drawn in, and nothing outside
    it is touched. The rules, in order:

    * full date and time (``2026-11-14 14:30:45.123 EST``) at the old size
      (scale w/1600), shrunk if needed to stay within 35 % of the width and 5 %
      of the height, as long as the glyphs stay 9 px or taller;
    * otherwise the time alone (``14:30:45.123``; the date is in the file name
      and sidecar), as large as those shares allow, never below 5 px glyphs;
    * no stamp if even that would cover more than half the width or a fifth of
      the height (a frame under ~100 x 35 px): the sidecar has every frame's time.
    """
    def fit(text: str, cap: float) -> float:
        unit_w = cv2.getTextSize(text, _STAMP_FONT, 1.0, 1)[0][0]
        per_fs_w = unit_w + 0.6 * _STAMP_CAP_PX     # text plus both pads, per unit scale
        per_fs_h = 1.6 * _STAMP_CAP_PX
        return min(cap, STAMP_WIDTH_SHARE * w / per_fs_w, STAMP_HEIGHT_SHARE * h / per_fs_h)

    text = format_timestamp(dt)
    fs = fit(text, w / 1600.0)
    if fs * _STAMP_CAP_PX < STAMP_DATE_MIN_PX:
        text = format_time_only(dt)
        fs = max(fit(text, float("inf")), STAMP_MIN_PX / _STAMP_CAP_PX)
    bw, bh, pad, th = _stamp_box_size(text, fs)
    if bw > STAMP_MAX_WIDTH_SHARE * w or bh > STAMP_MAX_HEIGHT_SHARE * h:
        return None
    return text, fs, th, pad, (w - bw, h - bh, bw, bh)


def timestamp_box(w: int, h: int, dt: datetime) -> Optional[tuple[int, int, int, int]]:
    """The (x, y, width, height) rectangle the clock occupies on a ``w`` x ``h``
    frame (None: no clock on frames that small). Written into each recording's
    sidecar so analysis can mask exactly the pixels the clock changed."""
    lay = timestamp_layout(w, h, dt)
    return lay[4] if lay else None


def draw_timestamp(bgr: np.ndarray, dt: datetime, *, scale: float | None = None) -> np.ndarray:
    """Burn a New-Haven timestamp into the bottom-right of a BGR image (mutates it).

    Used both for the live preview and, as frames are recorded, for each one —
    so the time is permanently in the movie. Sized to the frame, in a small
    corner box (see ``timestamp_layout``); frames too small for it get none.
    Also takes a single-channel uint8 frame (the recorder's), drawn in white.
    Only the box under the text is dimmed: blending a copy of the whole frame
    cost a full-frame copy per frame, per camera, on the recording path.
    ``scale`` forces the full stamp at that font scale, ignoring the shares.
    """
    h, w = bgr.shape[:2]
    if scale is not None:
        text = format_timestamp(dt)
        bw, bh, pad, th = _stamp_box_size(text, scale)
        fs, (x, y) = scale, (max(0, w - bw), max(0, h - bh))
    else:
        lay = timestamp_layout(w, h, dt)
        if lay is None:
            return bgr
        text, fs, th, pad, (x, y, bw, bh) = lay
    box = bgr[y:h, x:w]
    np.right_shift(box, 1, out=box)            # 50 % toward black, as before
    color = (0, 255, 0) if bgr.ndim == 3 else 255
    cv2.putText(bgr, text, (x + pad, h - pad), _STAMP_FONT, fs, color, th, cv2.LINE_AA)
    return bgr


def save_snapshot(frame: np.ndarray, path_base: str, fmt: str = "tiff") -> str:
    """Save a native frame as ``path_base.<ext>``; returns the full path.

    tiff/png keep full bit depth (lossless); npy stores the exact raw array.
    """
    fmt = fmt.lower()
    if fmt == "npy":
        path = path_base + ".npy"
        np.save(path, frame)
    elif fmt == "png":
        path = path_base + ".png"
        if not cv2.imwrite(path, frame):     # imwrite fails silently (returns False),
            raise IOError(f"could not write {path}")   # e.g. on over-long Windows paths
    else:
        path = path_base + ".tiff"
        if not cv2.imwrite(path, frame):
            raise IOError(f"could not write {path}")
    return path
