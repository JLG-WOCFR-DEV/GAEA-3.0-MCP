"""Builds and the PC's sleep: keep the PC awake during a build, and count time without the sleep.

Windows sends an idle PC to sleep even while Swarm computes with nobody at the keyboard. The build then
stops until the PC wakes up, and a limit measured with the wall clock counts the whole night.
"""

from __future__ import annotations

import ctypes
import logging
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager

log = logging.getLogger("gaea_mcp.power")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def _request(flags: int) -> bool:
    if sys.platform != "win32":
        return False
    call = ctypes.WinDLL("kernel32").SetThreadExecutionState
    call.argtypes, call.restype = [ctypes.c_uint32], ctypes.c_uint32
    return bool(call(flags))


@contextmanager
def keep_awake(enabled: bool = True) -> Iterator[None]:
    """No automatic sleep inside this block. The screen may still turn off, and sleep asked by hand works.

    Windows keeps the request per thread, so each build worker holds and releases its own.
    """
    held = enabled and _request(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    if enabled and not held:
        log.debug("the keep-awake request was not accepted")
    try:
        yield
    finally:
        if held:
            _request(ES_CONTINUOUS)


def awake_time() -> float:
    """Seconds on a clock that stops while the PC sleeps or hibernates; only differences have a meaning."""
    if sys.platform == "win32":
        ticks = ctypes.c_uint64()
        if ctypes.WinDLL("kernel32").QueryUnbiasedInterruptTime(ctypes.byref(ticks)):
            return ticks.value / 1e7
    return time.monotonic()
