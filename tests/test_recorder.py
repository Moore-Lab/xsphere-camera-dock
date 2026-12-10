"""Streaming recorder: frames are encoded as they arrive, so takes can be long.

The old recorder buffered raw frames (RAM, then a raw spill file) and encoded
only after stop; a 20-minute multi-camera take filled the disk before the encode
began. These pin the streaming replacement: every quality writes a file cv2
reads back frame for frame, the sidecars stay aligned with the frames that are
actually in it, a slow encoder costs counted drops but never blocks capture, and
a recording ends itself — with a reason — at a limit, on a nearly full disk, or
when its encoder dies. Teardown saves a running recording instead of
discarding it.

Needs ffmpeg (skipped without it). Files go to pytest's temp dir.
"""
import json
import os
import time
from datetime import datetime

import cv2
import numpy as np
import pytest

from camera_dock import imaging, webapp
from camera_dock.base import Frame, FrameMeta
from camera_dock.drivers.sim import SimCamera
from camera_dock.recorder import QUALITIES, StreamRecorder, find_ffmpeg, video_extension

pytestmark = pytest.mark.skipif(find_ffmpeg() is None, reason="ffmpeg not installed")

W, H, FPS = 320, 240, 30.0


def to8(f):
    return (f >> 2).astype(np.uint8)          # 10-bit, like the Zelux


def frames(n, w=W, h=H):
    """Distinct 10-bit frames (a moving bar), with a consecutive hw counter."""
    for i in range(n):
        a = np.full((h, w), 200, np.uint16)
        a[:, (i * 7) % w] = 1000
        yield Frame(data=a, meta=FrameMeta(t_sw=0.0, hw_count=100 + i,
                                           hw_timestamp_ns=i * 1e9 / FPS))


def record(tmp_path, quality="high", n=40, w=W, h=H, **kw):
    path = str(tmp_path / ("take" + video_extension(quality)))
    rec = StreamRecorder(path, FPS, to8, quality=quality, stamp=imaging.draw_timestamp,
                         clock=lambda: datetime(2026, 10, 15, 12, 0, 0), **kw)
    t0 = time.perf_counter()
    for i, f in enumerate(frames(n, w, h)):
        rec.submit(f, i, t0 + i / FPS)
    return rec, path


def read_back(path):
    cap = cv2.VideoCapture(path)
    out = []
    while True:
        ok, f = cap.read()
        if not ok:
            break
        out.append(f)
    cap.release()
    return out


@pytest.mark.parametrize("quality", list(QUALITIES))
def test_every_quality_writes_a_readable_frame_aligned_file(tmp_path, quality):
    rec, path = record(tmp_path, quality)
    stats = rec.stop_and_encode(camera={"model": "test"}, extra={"roi": [0, 0, W, H]})
    assert stats["ok"] and stats["path"] == path and stats["encoded"] == 40
    assert stats["dropped"] == 0
    got = read_back(path)
    assert len(got) == 40 and got[0].shape[:2] == (H, W)
    side = json.load(open(stats["sidecar"]))
    assert side["n_frames"] == 40 and (side["width"], side["height"]) == (W, H)
    assert side["quality"] == quality and side["roi"] == [0, 0, W, H]
    stem = os.path.splitext(path)[0]
    assert len(np.load(stem + "_timestamps.npy")) == 40
    counts = np.load(stem + "_hwclock.npz")["hw_count"]
    assert list(np.diff(counts)) == [1] * 39


def test_lossless_is_exact_apart_from_the_timestamp(tmp_path):
    rec, path = record(tmp_path, "lossless", n=5)
    rec.stop_and_encode()
    got = read_back(path)
    src = to8(next(iter(frames(1))).data)
    top = slice(0, H // 2)                    # the stamp sits bottom-right
    assert np.array_equal(cv2.cvtColor(got[0], cv2.COLOR_BGR2GRAY)[top], src[top])


@pytest.mark.parametrize("fps", [241.1, 240.9, 120.4, 239.3])
@pytest.mark.parametrize("quality", ["high", "lossless"])
def test_a_rate_near_a_standard_one_keeps_every_frame(tmp_path, fps, quality):
    """ffmpeg snaps a rate within ~0.5 % of 240 (120, ...) to it and drops frames
    to hold it unless the output rate is pinned: the close-up at 241 fps lost
    0.34-0.58 % of its frames that way until 2026-11-14. 300 frames: they are
    submitted at once, and the queue holds 3 s of them."""
    n = 300
    path = str(tmp_path / ("near" + video_extension(quality)))
    rec = StreamRecorder(path, fps, to8, quality=quality)
    t0 = time.perf_counter()
    for i, f in enumerate(frames(n, 64, 48)):
        rec.submit(f, i, t0 + i / fps)
    stats = rec.stop_and_encode()
    assert stats["encoded"] == n and stats["frames_in_file"] == n
    assert "warning" not in stats
    assert len(read_back(path)) == n
    side = json.load(open(stats["sidecar"]))
    assert side["encoder_frames_out"] == n == side["n_frames"]
    assert side["encoder_drop_frames"] == 0 and side["encoder_dup_frames"] == 0


def test_an_encoder_that_loses_frames_says_so(tmp_path, monkeypatch):
    """The old command line (no output rate) at 241.1 fps: the loss must show up
    in the stats and the sidecar instead of passing silently."""
    from camera_dock import recorder as recmod
    real = recmod._ffmpeg_cmd

    def old_cmd(*a):
        cmd = real(*a)
        i = cmd.index("-r")
        return cmd[:i] + cmd[i + 2:]

    monkeypatch.setattr(recmod, "_ffmpeg_cmd", old_cmd)
    n, fps = 600, 241.1
    rec = StreamRecorder(str(tmp_path / "lossy.mp4"), fps, to8, quality="high")
    t0 = time.perf_counter()
    for i, f in enumerate(frames(n, 64, 48)):
        rec.submit(f, i, t0 + i / fps)
    stats = rec.stop_and_encode()
    assert stats["ok"] and stats["encoded"] == n
    assert stats["frames_in_file"] < n and "warning" in stats
    side = json.load(open(stats["sidecar"]))
    assert side["encoder_frames_out"] == stats["frames_in_file"]
    assert side["encoder_drop_frames"] == n - stats["frames_in_file"]
    assert "encoder_warning" in side


def test_the_sidecar_says_where_the_clock_was_drawn(tmp_path):
    """A small closeup crop: the clock takes a small corner, the sidecar gives
    its rectangle, and every pixel outside it is exactly the camera's."""
    w, h = 188, 80
    rec, path = record(tmp_path, "lossless", n=5, w=w, h=h,
                       stamp_box=imaging.timestamp_box)
    stats = rec.stop_and_encode()
    side = json.load(open(stats["sidecar"]))
    x, y, bw, bh = side["timestamp_box_xywh"]
    assert (x + bw, y + bh) == (w, h) and bw <= w // 2 and bh <= h // 5
    got = cv2.cvtColor(read_back(path)[0], cv2.COLOR_BGR2GRAY)
    src = to8(next(iter(frames(1, w, h))).data)
    outside = np.ones((h, w), bool)
    outside[y:, x:] = False
    assert np.array_equal(got[outside], src[outside])
    assert not np.array_equal(got[~outside], src[~outside])


def test_no_clock_box_key_without_a_clock(tmp_path):
    path = str(tmp_path / "plain.mp4")
    rec = StreamRecorder(path, FPS, to8, quality="compact",
                         stamp_box=imaging.timestamp_box)
    t0 = time.perf_counter()
    for i, f in enumerate(frames(5)):
        rec.submit(f, i, t0 + i / FPS)
    side = json.load(open(rec.stop_and_encode()["sidecar"]))
    assert "timestamp_box_xywh" not in side


def test_odd_frame_sizes_are_padded_not_refused(tmp_path):
    rec, path = record(tmp_path, "standard", n=10, w=321, h=241)
    stats = rec.stop_and_encode()
    assert stats["ok"] and len(read_back(path)) == 10
    side = json.load(open(stats["sidecar"]))
    assert (side["width"], side["height"]) == (321, 241)   # the camera's size


def test_a_slow_encoder_costs_counted_drops_and_never_blocks_capture(tmp_path):
    path = str(tmp_path / "burst.mp4")
    rec = StreamRecorder(path, FPS, to8, quality="high", queue_seconds=0.1)
    t0 = time.perf_counter()
    for i, f in enumerate(frames(300, 1280, 1024)):      # an instant burst
        rec.submit(f, i, t0 + i / FPS)
    submit_s = time.perf_counter() - t0
    stats = rec.stop_and_encode()
    assert submit_s < 1.0                                # never waited on the encoder
    assert stats["dropped"] > 0
    assert stats["encoded"] + stats["dropped"] == 300
    side = json.load(open(stats["sidecar"]))
    assert side["n_frames"] == stats["encoded"]          # sidecar = frames in the file
    assert len(side["dropped_sw_times"]) == stats["dropped"]


def test_a_frame_limit_ends_the_recording(tmp_path):
    rec, _ = record(tmp_path, "compact", n=20, max_frames=10)
    assert rec.captured == 10 and rec.limit_reached
    assert rec.stop_reason == "frame limit reached"
    assert rec.stop_and_encode()["encoded"] == 10


def test_a_nearly_full_disk_refuses_to_start(tmp_path):
    with pytest.raises(RuntimeError, match="GB free"):
        StreamRecorder(str(tmp_path / "x.mp4"), FPS, to8, min_free_bytes=10 ** 18)


def test_an_unknown_quality_is_refused(tmp_path):
    with pytest.raises(ValueError):
        StreamRecorder(str(tmp_path / "x.mp4"), FPS, to8, quality="ultra")


def test_a_dead_encoder_ends_the_recording_with_its_reason(tmp_path):
    rec, _ = record(tmp_path, "high", n=10)
    deadline = time.time() + 10
    while rec._proc is None and time.time() < deadline:
        time.sleep(0.02)
    rec._proc.kill()
    t0 = time.perf_counter()
    for i, f in enumerate(frames(200)):
        if rec.limit_reached:
            break
        rec.submit(f, 10 + i, t0 + i / FPS)
        time.sleep(0.01)
    assert rec.limit_reached and "encoder" in rec.stop_reason
    assert "error" in rec.stop_and_encode()


def test_the_timestamp_burns_into_gray_frames_inside_its_box_only():
    img = np.full((240, 320), 200, np.uint8)
    imaging.draw_timestamp(img, datetime(2026, 10, 15, 12, 0, 0))
    assert (img[:150] == 200).all()                      # untouched above the box
    assert (img[-20:] != 200).any()                      # dimmed + text in it
    bgr = np.full((240, 320, 3), 200, np.uint8)
    imaging.draw_timestamp(bgr, datetime(2026, 10, 15, 12, 0, 0))
    assert (bgr[:150] == 200).all()


def test_teardown_saves_a_running_recording(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "data_dir", lambda name: str(tmp_path))
    s = webapp.CameraSession("rectest_sim", SimCamera())
    s.start()
    assert s.ok
    s.camera.set_roi(0, 0, 320, 240)          # small frames keep the sim fast
    s._refresh_caches()
    s.record_start(quality="compact")
    time.sleep(1.5)
    s.stop()                                  # teardown, not record_stop
    st = s.rec_stats
    assert s.rec_state == "idle" and st and st["ok"], st
    assert st["encoded"] > 10 and os.path.exists(st["path"])
    side = json.load(open(st["sidecar"]))
    assert side["n_frames"] == st["encoded"] and "orientation" in side
