"""The burned-in clock is sized to its frame and stays in a small corner.

Until 2026-11-14 its font had a fixed floor, so on the small closeup crops used
for 240-390 fps (188x80, 120x56, 184x120 px) the box ran the full width and
covered a third to a half of the frame, the drop included (Lucas, krypton runs
8-9). These pin the replacement: a small bottom-right box on every frame size,
nothing drawn outside the box the sidecar reports, the full date only where it
fits, and no clock at all on frames too small for one.
"""
from datetime import datetime

import numpy as np
import pytest

from camera_dock import imaging

DT = datetime(2026, 11, 14, 14, 30, 45, 123000)

LUCAS_CROPS = [(188, 80), (120, 56), (184, 120)]
FRAMES = LUCAS_CROPS + [(1440, 1080), (1280, 1024), (960, 720), (480, 360),
                        (320, 240), (296, 200), (1440, 60)]


def _changed(w, h, bg, nd=2):
    img = np.full((h, w) if nd == 2 else (h, w, 3), bg, np.uint8)
    imaging.draw_timestamp(img, DT)
    ch = img != bg
    return ch if nd == 2 else ch.any(axis=2)


@pytest.mark.parametrize("w,h", FRAMES)
def test_nothing_is_drawn_outside_the_reported_box(w, h):
    x, y, bw, bh = imaging.timestamp_box(w, h, DT)
    assert (x + bw, y + bh) == (w, h), "anchored bottom-right"
    for bg in (0, 128, 255):
        for nd in (2, 3):
            ch = _changed(w, h, bg, nd)
            inside = np.zeros_like(ch)
            inside[y:, x:] = True
            assert ch[inside].any(), "the clock was not drawn"
            assert not ch[~inside].any(), "pixels changed outside the box"


@pytest.mark.parametrize("w,h", LUCAS_CROPS)
def test_a_small_crop_loses_only_a_small_corner(w, h):
    x, y, bw, bh = imaging.timestamp_box(w, h, DT)
    assert bw <= 0.5 * w and bh <= 0.2 * h
    assert bw * bh <= 0.07 * w * h            # it was 31-45 % before
    text = imaging.timestamp_layout(w, h, DT)[0]
    assert text == "14:30:45.123"             # the date is in the file name


def test_a_full_frame_keeps_the_full_stamp_in_a_corner():
    text, fs, *_ , (x, y, bw, bh) = imaging.timestamp_layout(1440, 1080, DT)
    assert text.startswith("2026-11-14 14:30:45.123")
    assert fs == pytest.approx(0.9)           # the size it always had
    assert bw <= 0.35 * 1440 and bh <= 0.05 * 1080


@pytest.mark.parametrize("w,h", [(100, 40), (64, 32), (300, 30)])
def test_a_frame_too_small_for_a_clock_gets_none(w, h):
    assert imaging.timestamp_box(w, h, DT) is None
    assert not _changed(w, h, 128).any()


def test_a_forced_scale_still_draws_the_full_stamp():
    img = np.full((240, 320), 128, np.uint8)
    imaging.draw_timestamp(img, DT, scale=0.4)
    assert (img[-12:] != 128).any() and (img[:200] == 128).all()
