"""Optional persistent ``Gaea.SwarmHost.exe`` warm daemon manager.

Follows the official SideFXLabs Houdini Copernicus protocol (no license workarounds):
checks for an already-running primary ``Gaea.SwarmHost.exe`` instance or spawns one
and watches stdout for ``"Primary instance running."``. If SwarmHost is missing,
empty (fake test installs), disabled, or reports a license error, caches the fallback
state for the session so builds use ``Gaea.Swarm.exe`` without repeated probe delays.
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import psutil

from ..config import Config

log = logging.getLogger("gaea_mcp.swarmhost")

READY_MARKER = "Primary instance running."
FAILURE_MARKERS = ("License is not valid", "Failed to initialize SwarmHost")
UNCONNECTED_HEIGHT_MARKER = "height dependent nodes are not fully connected"
PROBE_TIMEOUT_S = 8.0


@dataclass(frozen=True)
class SwarmHostState:
    """Result of checking or launching ``Gaea.SwarmHost.exe``."""

    available: bool
    mode: str  # disabled | missing | empty | warm_existing | warm_spawned | fallback_swarm
    reason: str
    pid: int | None = None


_cache_lock = threading.Lock()
_state_cache: dict[tuple[str, int], SwarmHostState] = {}
_spawned_pid: int | None = None
_job_handle: int | None = None
_atexit_registered = False


def _attach_kill_on_close(proc: subprocess.Popen[str] | subprocess.Popen[bytes]) -> int | None:
    """Attach ``proc`` to a Windows Job Object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``.

    If the MCP server process exits or is force-killed, Windows closes the job handle and
    terminates the spawned ``Gaea.SwarmHost.exe`` daemon automatically.
    """
    if os.name != "nt":
        return None
    handle = getattr(proc, "_handle", None)
    if not handle:
        return None
    try:
        kernel32 = ctypes.windll.kernel32
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        class _BasicLimitInfo(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", ctypes.c_uint32),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", ctypes.c_uint32),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", ctypes.c_uint32),
                ("SchedulingClass", ctypes.c_uint32),
            ]

        class _IoCounters(ctypes.Structure):
            _fields_ = [(f"c{i}", ctypes.c_uint64) for i in range(6)]

        class _ExtendedLimitInfo(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _BasicLimitInfo),
                ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        info = _ExtendedLimitInfo()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok_set = kernel32.SetInformationJobObject(
            ctypes.c_void_p(job),
            9,  # JobObjectExtendedLimitInformation
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        ok_assign = ok_set and kernel32.AssignProcessToJobObject(
            ctypes.c_void_p(job), ctypes.c_void_p(int(handle))
        )
        if not ok_assign:
            kernel32.CloseHandle(ctypes.c_void_p(job))
            return None
        return int(job)
    except Exception:  # noqa: BLE001
        return None


def _close_job_handle(job: int | None) -> None:
    if job is not None and os.name == "nt":
        try:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(job))
        except Exception:  # noqa: BLE001
            pass


def _cache_key(exe: Path) -> tuple[str, int]:
    try:
        return (str(exe.resolve()), exe.stat().st_mtime_ns)
    except OSError:
        return (str(exe), 0)


def _kill_pid(pid: int) -> None:
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    procs = parent.children(recursive=True) + [parent]
    for proc in procs:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=5)


def _find_existing(exe: Path) -> int | None:
    target = str(exe.resolve()).casefold() if exe.exists() else str(exe).casefold()
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            name = (proc.info.get("name") or "").casefold()
            proc_exe = proc.info.get("exe") or ""
            if (
                name == "gaea.swarmhost.exe"
                and proc_exe
                and str(Path(proc_exe).resolve()).casefold() == target
            ):
                return int(proc.info["pid"])
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return None


def stop_daemon() -> None:
    """Terminate the ``Gaea.SwarmHost.exe`` instance spawned by this session, if any."""
    global _spawned_pid, _job_handle
    with _cache_lock:
        pid = _spawned_pid
        job = _job_handle
        _spawned_pid = None
        _job_handle = None
    _close_job_handle(job)
    if pid is not None:
        _kill_pid(pid)


def clear_cache() -> None:
    """Reset the cached probe state (intended for unit tests)."""
    with _cache_lock:
        _state_cache.clear()


def _reader(stream: object, out_q: queue.Queue[str]) -> None:
    try:
        for line in stream:  # type: ignore[attr-defined]
            out_q.put(str(line).strip())
    except Exception:  # noqa: BLE001
        pass


def ensure_warm(cfg: Config, timeout_s: float = PROBE_TIMEOUT_S) -> SwarmHostState:
    """Ensure a warm ``Gaea.SwarmHost.exe`` is available, or cache fallback to ``Gaea.Swarm.exe``.

    Args:
        cfg: Active server configuration.
        timeout_s: Maximum seconds to wait for the ready marker on startup.

    Returns:
        Cached or freshly probed ``SwarmHostState``.
    """
    global _spawned_pid, _job_handle, _atexit_registered
    if not cfg.use_swarmhost:
        return SwarmHostState(False, "disabled", "GAEA_MCP_USE_SWARMHOST is false")
    exe = cfg.swarmhost_exe
    if not exe.is_file():
        return SwarmHostState(False, "missing", f"{exe.name} not found")
    try:
        if exe.stat().st_size == 0:
            return SwarmHostState(False, "empty", f"{exe.name} is empty")
    except OSError as exc:
        return SwarmHostState(False, "missing", str(exc))

    key = _cache_key(exe)
    with _cache_lock:
        cached = _state_cache.get(key)
        if cached is not None:
            if not cached.available or (cached.pid is not None and psutil.pid_exists(cached.pid)):
                return cached
            _state_cache.pop(key, None)

    existing_pid = _find_existing(exe)
    if existing_pid is not None:
        state = SwarmHostState(True, "warm_existing", "Primary instance already running", existing_pid)
        with _cache_lock:
            _state_cache[key] = state
        return state

    try:
        proc = subprocess.Popen(  # noqa: S603 - explicit executable path, no shell
            [str(exe)],
            cwd=str(cfg.gaea_path),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        state = SwarmHostState(False, "fallback_swarm", f"SwarmHost failed to start ({exc}); using Swarm")
        with _cache_lock:
            _state_cache[key] = state
        return state

    out_q: queue.Queue[str] = queue.Queue()
    if proc.stdout is not None:
        threading.Thread(target=_reader, args=(proc.stdout, out_q), daemon=True).start()

    deadline = time.monotonic() + timeout_s
    last_line = ""
    while time.monotonic() < deadline:
        try:
            line = out_q.get(timeout=0.1)
            if line:
                last_line = line
                if READY_MARKER in line and proc.poll() is None:
                    job_handle = _attach_kill_on_close(proc)
                    state = SwarmHostState(True, "warm_spawned", READY_MARKER, proc.pid)
                    with _cache_lock:
                        _state_cache[key] = state
                        _spawned_pid = proc.pid
                        _job_handle = job_handle
                        if not _atexit_registered:
                            atexit.register(stop_daemon)
                            _atexit_registered = True
                    log.info("SwarmHost warm daemon started (pid=%s)", proc.pid)
                    return state
                if any(marker in line for marker in FAILURE_MARKERS):
                    _kill_pid(proc.pid)
                    state = SwarmHostState(
                        False,
                        "fallback_swarm",
                        f"SwarmHost unavailable ({line}); using Gaea.Swarm.exe",
                    )
                    with _cache_lock:
                        _state_cache[key] = state
                    log.info("%s", state.reason)
                    return state
        except queue.Empty:
            if proc.poll() is not None:
                break

    exited = proc.poll()
    if exited is None:
        _kill_pid(proc.pid)
    detail = last_line or (f"exit {exited}" if exited is not None else f"timed out after {timeout_s:g}s")
    state = SwarmHostState(
        False,
        "fallback_swarm",
        f"SwarmHost unavailable ({detail}); using Gaea.Swarm.exe",
    )
    with _cache_lock:
        _state_cache[key] = state
    log.info("%s", state.reason)
    return state


def status_line(cfg: Config) -> str:
    """Return a non-blocking one-line status summary for ``gaea info``."""
    if not cfg.use_swarmhost:
        return "SwarmHost: disabled (GAEA_MCP_USE_SWARMHOST=false)"
    exe = cfg.swarmhost_exe
    if not exe.is_file():
        return f"SwarmHost: not present ({exe.name} missing)"
    try:
        if exe.stat().st_size == 0:
            return f"SwarmHost: present ({exe.name}, empty)"
    except OSError:
        return f"SwarmHost: not present ({exe.name})"
    key = _cache_key(exe)
    with _cache_lock:
        cached = _state_cache.get(key)
    if cached is None:
        return f"SwarmHost: ready to probe ({exe.name}, not yet started)"
    if cached.available:
        return f"SwarmHost: warm ({cached.mode}, pid={cached.pid})"
    return f"SwarmHost: fallback ({cached.reason})"
