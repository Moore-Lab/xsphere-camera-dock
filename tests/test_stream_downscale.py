"""The MJPEG stream's ?w= downscale: smaller JPEGs when asked, the old bytes when not.

A dashboard tile shows a camera at a few hundred pixels across, so it asks the
stream for a frame no wider than that and the dock shrinks it before encoding.
Everything else (the camera page, the Home grid) asks for nothing and must get
exactly the frame it always got.
"""
from datetime import datetime, timedelta, timezone

import cv2
import numpy as np
import pytest

from camera_dock import imaging, webapp
from camera_dock.base import Frame, FrameMeta

FIXED_NOW = datetime(2026, 10, 15, 3, 0, 0, 123000, tzinfo=timezone(timedelta(hours=-4)))


@pytest.fixture
def session(monkeypatch):
    """A session with a 10-bit sensor's settings, rendering at a frozen time —
    the timestamp is burnt into every frame, so two renders only match if the
    clock does."""
    monkeypatch.setattr(imaging, "eastern_now", lambda: FIXED_NOW)
    s = webapp.CameraSession("downscale-test", webapp.make_camera("sim"))
    s.bit_depth = 10
    s.to8 = webapp._to_8bit(10)
    s._sat_max = imaging.max_value_for(10)
    s.status_exposure_us = 5000.0
    return s


def _frame(h=1080, w=1440, seed=0):
    """Gradient + noise + a clipped patch, so the saturation readout shows too."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w]
    img = ((xx + yy) % 512) / 512.0 * 600 + rng.normal(0, 20, (h, w))
    img[100:160, 200:300] = 1023
    return Frame(np.clip(img, 0, 1023).astype(np.uint16), FrameMeta(t_sw=0.0))


def _render_before(s, frame, *, status, hist=False):
    """CameraSession.render as it was before ?w= existed, verbatim."""
    data = frame.data
    bgr = cv2.cvtColor(s.to8(data), cv2.COLOR_GRAY2BGR)
    if status:
        exp = s.status_exposure_us
        sat = imaging.saturation_fraction(data, s._sat_max)
        txt = f"acq {s.engine.acquisition_fps:5.1f} fps"
        if exp is not None:
            txt += f"   exp {exp/1000.0:.2f} ms"
        if sat > 0.001:
            txt += f"   sat {sat*100:.1f}%"
        cv2.putText(bgr, txt, (10, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                    (0, 255, 0), 1, cv2.LINE_AA)
        state = s.rec_state
        if state != "idle":
            rec = s.recorder
            label = (f"REC {rec.captured}" if state == "recording" and rec is not None
                     else "ENCODING")
            cv2.putText(bgr, label, (bgr.shape[1] - 190, 22),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 255), 2, cv2.LINE_AA)
    if hist:
        imaging.histogram_overlay(bgr, s.to8(data))
    imaging.draw_timestamp(bgr, imaging.eastern_now())
    return bgr


def _jpeg(img):
    ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, webapp.JPEG_QUALITY])
    assert ok
    return jpg.tobytes()


def _size(jpg):
    img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_UNCHANGED)
    assert img is not None
    return img.shape[1], img.shape[0]


@pytest.mark.parametrize("status,hist", [(True, False), (True, True), (False, False)])
@pytest.mark.parametrize("rec_state", ["idle", "encoding"])
@pytest.mark.parametrize("max_width", [0, 1440, 4000])
def test_no_width_or_a_wide_one_is_the_old_stream_byte_for_byte(
        session, status, hist, rec_state, max_width):
    session.rec_state = rec_state
    frame = _frame()
    before = _jpeg(_render_before(session, frame, status=status, hist=hist))
    assert session.encode(frame, status=status, hist=hist) == before
    assert session.encode(frame, status=status, hist=hist, max_width=max_width) == before


@pytest.mark.parametrize("shape,max_width,expect", [
    ((1080, 1440), 480, (480, 360)),
    ((1080, 1440), 720, (720, 540)),
    ((1080, 1440), 960, (960, 720)),
    ((1080, 1440), 1000, (1000, 750)),
    ((1440, 1080), 480, (480, 640)),     # portrait: a camera mounted sideways
    ((200, 296), 160, (160, 108)),       # an ROI
])
def test_a_width_shrinks_the_jpeg_keeping_the_aspect(session, shape, max_width, expect):
    frame = _frame(*shape)
    jpg = session.encode(frame, status=True, max_width=max_width)
    assert _size(jpg) == expect
    assert len(jpg) < len(session.encode(frame, status=True))


def test_the_small_frame_is_an_average_not_a_sample(session):
    """INTER_AREA: each output pixel is the mean of the block it covers, so a
    one-pixel feature dims instead of vanishing (or not) by where it falls."""
    data = np.zeros((1080, 1440), np.uint16)
    data[::3, ::3] = 900                   # one lit pixel in every 3x3 block
    small = session.render(Frame(data, FrameMeta(t_sw=0.0)), status=False, max_width=480)
    centre = small[100:250, 100:350, 0]    # clear of the timestamp
    assert np.all(centre == (900 // 9) >> 2)


def test_overlays_fit_a_narrow_frame_while_recording(session):
    class Rec:
        captured = 12345

    session.rec_state, session.recorder = "recording", Rec()
    for w in (160, 300, 480, 720):
        img = session.render(_frame(), status=True, hist=True, max_width=w)
        assert img.shape[1] == w
        # Green status text sits in the top-left, red REC label somewhere at the top.
        top = img[:60]
        assert (top[..., 1] > 200).any() and (top[..., 2] > 200).any()


def test_the_stream_route_takes_w(monkeypatch):
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    s = webapp.CameraSession("downscale-http", webapp.make_camera("sim"))
    s.start()
    try:
        assert s.ok, s.error
        seen = []
        real = s.encode

        def encode_once(frame, **kw):
            seen.append(kw)
            s.ok = False                   # end the (otherwise endless) stream here
            return real(frame, **kw)

        monkeypatch.setattr(s, "encode", encode_once)
        client = TestClient(webapp.create_app({"downscale-http": s}, manage_lifecycle=False))

        def first_frame(query):
            s.ok = True
            r = client.get(f"/cam/downscale-http/stream{query}")
            assert r.status_code == 200
            head, _, rest = r.content.partition(b"\r\n\r\n")
            n = int(head.split(b"Content-Length: ")[1])
            return rest[:n]

        assert _size(first_frame("?w=480")) == (480, 360)
        assert _size(first_frame("")) == (1440, 1080)
        assert _size(first_frame("?w=0")) == (1440, 1080)
        assert _size(first_frame("?w=5")) == (webapp.MIN_STREAM_WIDTH, 120)
        assert [kw["max_width"] for kw in seen] == [480, 0, 0, webapp.MIN_STREAM_WIDTH]
    finally:
        s.ok = True
        s.stop()
