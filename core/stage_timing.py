"""Per-thread stage timers: the generator records, the worker reads them for the 'generated' event."""
import threading
import time
from contextlib import contextmanager

_local = threading.local()


def reset() -> None:
    _local.timings = {}


@contextmanager
def stage(name: str):
    start = time.perf_counter()
    try:
        yield
    finally:
        timings = getattr(_local, "timings", None)
        if timings is not None:  # accumulates across retries
            timings[name] = timings.get(name, 0.0) + time.perf_counter() - start


def count(name: str, n: int = 1) -> None:
    timings = getattr(_local, "timings", None)
    if timings is not None:
        timings[name] = timings.get(name, 0) + n


def snapshot() -> dict:
    return {k: round(v, 2) for k, v in getattr(_local, "timings", {}).items()}
