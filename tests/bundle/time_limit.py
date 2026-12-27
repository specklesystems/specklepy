"""An import that hangs fails its test. Windows has no SIGALRM, and runs unlimited."""

from __future__ import annotations

import signal
from collections.abc import Iterator
from contextlib import contextmanager


class ImportHangs(BaseException):
    """Not an Exception: the importer catches those for each product and goes on."""


@contextmanager
def time_limit(seconds: int = 60) -> Iterator[None]:
    if not hasattr(signal, "SIGALRM"):
        yield
        return

    def expired(signum: int, frame: object) -> None:
        raise ImportHangs(f"IFC import exceeded {seconds}s")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
