"""A ring of frames in shared memory: one writer process, one reader process.

The camera worker (worker.py) writes, the panel (isolated.py) reads. Every frame
is delivered: the writer waits while the ring is full rather than overwriting, so
a recording loses nothing here that it would not have lost in the SDK's own queue
(a stalled reader backs up into that queue, and the hardware frame counter then
shows the gap, exactly as it does with the driver in this process).

``written`` and ``read`` only ever grow; a frame's slot is its number modulo the
slot count. Each counter has one writer, is 8 bytes and is aligned, so a plain
store is enough: the frame is in place before ``written`` moves past it.
"""

from __future__ import annotations

from multiprocessing import shared_memory
from typing import Optional

import numpy as np

MAX_SLOTS = 512               # small ROIs: about 2 s at 241 fps
FULL_SLOTS = 24               # full-sensor frames the ring holds (0.7 s at 35 fps)
_PAGE = 4096
_N_SLOTS, _STRIDE, _WRITTEN, _READ, _BEAT, _N_CTRL = range(6)

_META = np.dtype([("h", "<u8"), ("w", "<u8"), ("wide", "<u8"), ("t_sw", "<f8"),
                  ("hw_count", "<i8"), ("hw_ns", "<f8")])
_META_AT = 64
_DATA_AT = -(-(_META_AT + MAX_SLOTS * _META.itemsize) // _PAGE) * _PAGE


def size_for(full_frame_bytes: int) -> int:
    """Bytes of shared memory for a sensor whose full frame is this big."""
    return _DATA_AT + FULL_SLOTS * _round_up(full_frame_bytes)


def _round_up(n: int) -> int:
    return max(1, -(-int(n) // _PAGE)) * _PAGE


def _attach(name: str) -> shared_memory.SharedMemory:
    try:                       # 3.13+: the creator owns it, not this process
        return shared_memory.SharedMemory(name=name, track=False)
    except TypeError:
        return shared_memory.SharedMemory(name=name)


class FrameRing:
    def __init__(self, *, size: int = 0, name: Optional[str] = None) -> None:
        self._owner = name is None
        self._shm = (shared_memory.SharedMemory(create=True, size=size)
                     if name is None else _attach(name))
        buf = self._shm.buf
        self._ctl = np.ndarray((_N_CTRL,), "<u8", buf)
        self._meta = np.ndarray((MAX_SLOTS,), _META, buf, _META_AT)
        self._room = len(buf) - _DATA_AT
        self._data = np.ndarray((self._room,), np.uint8, buf, _DATA_AT)
        if self._owner:
            self._ctl[:] = 0

    @property
    def name(self) -> str:
        return self._shm.name

    # --- writer ---------------------------------------------------------------
    def begin(self, frame_bytes: int) -> int:
        """Lay the ring out for frames up to this size and empty it. Returns the
        number the next frame will have. Only while the writer is not writing."""
        stride = _round_up(frame_bytes)
        n = min(MAX_SLOTS, self._room // stride)
        if n < 2:
            raise ValueError(f"a {frame_bytes}-byte frame does not fit the frame ring")
        self._ctl[_STRIDE], self._ctl[_N_SLOTS] = stride, n
        self._ctl[_READ] = self._ctl[_WRITTEN]
        return int(self._ctl[_WRITTEN])

    def full(self) -> bool:
        return int(self._ctl[_WRITTEN]) - int(self._ctl[_READ]) >= int(self._ctl[_N_SLOTS])

    def put(self, data: np.ndarray, t_sw: float, hw_count, hw_ns) -> None:
        """Add one frame. The caller has checked ``full()``."""
        if data.ndim != 2 or data.dtype not in (np.uint8, np.uint16):
            raise ValueError(f"cannot pass on a {data.dtype} frame of shape {data.shape}")
        stride = int(self._ctl[_STRIDE])
        if data.nbytes > stride:
            raise ValueError(f"a {data.nbytes}-byte frame is larger than its slot ({stride})")
        seq = int(self._ctl[_WRITTEN])
        k = seq % int(self._ctl[_N_SLOTS])
        np.ndarray(data.shape, data.dtype, self._shm.buf, _DATA_AT + k * stride)[:] = data
        self._meta[k] = (data.shape[0], data.shape[1], int(data.dtype == np.uint16), t_sw,
                         -1 if hw_count is None else int(hw_count),
                         np.nan if hw_ns is None else float(hw_ns))
        self._ctl[_WRITTEN] = seq + 1            # last: the frame is now visible

    def beat(self) -> None:
        """The writer's loop is turning (read by the watchdog)."""
        self._ctl[_BEAT] += np.uint64(1)

    # --- reader ---------------------------------------------------------------
    @property
    def beats(self) -> int:
        return int(self._ctl[_BEAT])

    def take(self):
        """The oldest unread frame as ``(data copy, t_sw, hw_count, hw_ns)``, or None."""
        seq = int(self._ctl[_READ])
        if int(self._ctl[_WRITTEN]) <= seq:
            return None
        k = seq % int(self._ctl[_N_SLOTS])
        h, w, wide, t_sw, count, ns = self._meta[k].tolist()
        view = np.ndarray((h, w), np.uint16 if wide else np.uint8, self._shm.buf,
                          _DATA_AT + k * int(self._ctl[_STRIDE]))
        data = view.copy()
        self._ctl[_READ] = seq + 1               # last: the slot may be reused
        return data, t_sw, (None if count < 0 else count), (None if ns != ns else ns)

    # --- both -----------------------------------------------------------------
    def close(self) -> None:
        """Never raises. The memory goes when both processes have let go."""
        self._ctl = self._meta = self._data = None     # they pin the mapping
        try:
            self._shm.close()
        except (BufferError, OSError):
            pass
        if self._owner:
            try:
                self._shm.unlink()                     # a no-op on Windows
            except (OSError, FileNotFoundError):
                pass
