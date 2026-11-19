"""Keep the machine awake during a production run and notice when it slept anyway.

Windows only (SetThreadExecutionState); a no-op elsewhere or with KEEP_AWAKE=0. The execution state is per
thread, so a dedicated holder thread owns it and also acts as the heartbeat for sleep-gap detection.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import threading
import time
from typing import Iterator, Optional

logger = logging.getLogger("KeepAwake")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
HEARTBEAT_SECONDS = 5.0
GAP_THRESHOLD_SECONDS = 60.0   # a heartbeat later than interval+this means the machine slept (or was frozen)
SLEEP_GRACE_SECONDS = 180.0    # network/timeouts this soon after waking are not provider failures

_lock = threading.Lock()
_count = 0
_release: Optional[threading.Event] = None
_holder: Optional[threading.Thread] = None
_last_wall = 0.0
_last_mono = 0.0
_resumed_at: Optional[float] = None  # time.monotonic() of the last detected wake-up


def enabled() -> bool:
    return os.getenv("KEEP_AWAKE", "1").strip().casefold() not in {"0", "false", "no", "off"}


def _set_state(flags: int) -> None:
    import ctypes
    ctypes.windll.kernel32.SetThreadExecutionState(flags)


def _use_windows_api() -> bool:
    return sys.platform == "win32" and enabled()


def heartbeat(wall: Optional[float] = None, mono: Optional[float] = None) -> Optional[float]:
    """Record one tick; returns the gap in seconds when this tick came far later than expected, else None."""
    global _last_wall, _last_mono, _resumed_at
    wall = time.time() if wall is None else wall
    mono = time.monotonic() if mono is None else mono
    gap = None
    with _lock:
        if _last_wall:
            elapsed = max(wall - _last_wall, mono - _last_mono)
            if elapsed > HEARTBEAT_SECONDS + GAP_THRESHOLD_SECONDS:
                gap = elapsed
                _resumed_at = mono
        _last_wall, _last_mono = wall, mono
    if gap is not None:
        logger.warning("Sistem uyumuş olabilir (%.0f sn boşluk); bu sürede oluşan anlık zaman aşımı/bağlantı hataları "
                       "sağlayıcıyı devre dışı bırakmayacak.", gap)
    return gap


def recently_resumed(within: float = SLEEP_GRACE_SECONDS) -> bool:
    with _lock:
        return _resumed_at is not None and time.monotonic() - _resumed_at <= within


def _hold(release: threading.Event, ready: threading.Event) -> None:
    api = _use_windows_api()
    try:
        if api:
            _set_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    except Exception as exc:  # never let power management break a run
        logger.warning("Uyku engelleme başlatılamadı: %s", exc)
        api = False
    heartbeat()
    ready.set()
    try:
        while not release.wait(HEARTBEAT_SECONDS):
            heartbeat()
    finally:
        if api:
            try:
                _set_state(ES_CONTINUOUS)
            except Exception:
                pass


def acquire() -> None:
    global _count, _release, _holder, _last_wall
    with _lock:
        _count += 1
        if _count > 1:
            return
        _release, ready = threading.Event(), threading.Event()
        _last_wall = 0.0  # a new run must not see the idle time since the previous one as a sleep
        _holder = threading.Thread(target=_hold, args=(_release, ready), name="keep-awake", daemon=True)
        _holder.start()
    ready.wait(2.0)


def release() -> None:
    global _count, _release, _holder
    with _lock:
        if _count == 0:
            return
        _count -= 1
        if _count:
            return
        event, thread, _release, _holder = _release, _holder, None, None
    if event is not None:
        event.set()
    if thread is not None:
        thread.join(2.0)


@contextlib.contextmanager
def keep_awake() -> Iterator[None]:
    acquire()
    try:
        yield
    finally:
        release()
