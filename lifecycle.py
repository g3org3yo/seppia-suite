#!/usr/bin/env python3
"""Lifecycle hardening for the seppia suite supervisor (stdlib only, Windows-first).

Why this module exists
----------------------
The engine holds 20+ GB of VRAM.  When the supervisor dies the *hard* way --
``TerminateProcess``, a crash, or the user closing the console window -- Windows
runs **no** ``atexit`` hook and **no** Python signal handler, so nothing of ours
gets a chance to ``taskkill`` the engine.  The child is then orphaned and keeps
the whole model resident until someone finds it in Task Manager.

The only thing Windows always honours in that case is kernel handle closure.
So the engine is put in a **Job Object** with
``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``: when the last handle to the job goes
away -- *including* when the kernel tears our process down -- the kernel kills
every process in the job.  No Python code has to run for the guarantee to hold.

Three independent layers, all optional and no-op safe:

``EngineJob``
    Job Object around the engine tree.  Survives the supervisor being killed at
    the OS level (this is the layer that protects VRAM unconditionally).
``ShutdownGuard``
    One cleanup callable, invoked exactly once, from every path we *can* hook:
    ``atexit``, ``SIGINT``/``SIGTERM`` (chaining to the previous handler, never
    swallowing Ctrl-C) and the Windows console ctrl handler
    (``CTRL_CLOSE_EVENT``/``CTRL_LOGOFF_EVENT``/``CTRL_SHUTDOWN_EVENT``).
    Gives the engine a chance to shut down gracefully instead of being killed.
``UiHeartbeat``
    Detects that the browser window is gone (``pagehide`` -> ``bye``) and fires
    a soft shutdown if no page comes back within the grace window -- the
    "user clicked the X on the dashboard" case, which leaves the supervisor
    process perfectly healthy and therefore needs its own signal.

Design rules
------------
* stdlib only, no third-party imports.
* no import-time side effects: resolving ``kernel32`` prototypes loads an
  already-loaded DLL, creates no job object, registers no handler and touches
  no file; everything observable happens in ``__init__``/``install``/``start``.
* nothing here imports ``server.py``; the parent wires us in.
* no ``print``; every diagnostic goes through ``logging``.
* not Windows (or ctypes unavailable) -> ``EngineJob.available`` is ``False``
  and every method degrades to a safe return value instead of raising.
* ``__del__`` is deliberately not implemented: closing a job handle kills its
  members, so a garbage-collected ``EngineJob`` must not be able to kill a
  running engine.  The caller owns the lifetime (``close()``), and process
  death closes the handle for us -- which is the case we care about.

Gotchas encoded here
--------------------
* The job is created **unnamed** even though ``name`` is kept for logs: a named
  job lives in a machine-global namespace, and a second ``CreateJobObjectW``
  with the same name silently *opens the existing job* instead of making a new
  one -- the two supervisors would then share a handle and closing one would
  not kill anything.
* ``JOBOBJECT_EXTENDED_LIMIT_INFORMATION`` is filled through real ctypes
  structures (144 bytes on x64, 112 on x86).  Hand-rolled buffers are the
  classic way to get ``ERROR_INVALID_PARAMETER`` here.
* While a ``CTRL_CLOSE_EVENT`` handler runs, Windows gives us about 5 s before
  it kills the process; the cleanup callable must be quick, and the job object
  is the backstop if it is not.

See ``CONTRACT-3.md`` section A for the frozen public API.
"""

from __future__ import annotations

import atexit
import ctypes
import logging
import os
import signal
import threading
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

LOG = logging.getLogger("lifecycle")

__all__ = [
    "EngineJob",
    "ShutdownGuard",
    "UiHeartbeat",
    "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
    "JobObjectExtendedLimitInformation",
    "CTRL_C_EVENT",
    "CTRL_BREAK_EVENT",
    "CTRL_CLOSE_EVENT",
    "CTRL_LOGOFF_EVENT",
    "CTRL_SHUTDOWN_EVENT",
]

_IS_WINDOWS = os.name == "nt"

# ---------------------------------------------------------------------------
# Windows constants (winnt.h values, spelled out so the numbers are greppable)
# ---------------------------------------------------------------------------

JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9

PROCESS_TERMINATE = 0x0001
PROCESS_SET_QUOTA = 0x0100

CTRL_C_EVENT = 0
CTRL_BREAK_EVENT = 1
CTRL_CLOSE_EVENT = 2
CTRL_LOGOFF_EVENT = 5
CTRL_SHUTDOWN_EVENT = 6

_CTRL_NAMES = {
    CTRL_C_EVENT: "ctrl_c",
    CTRL_BREAK_EVENT: "ctrl_break",
    CTRL_CLOSE_EVENT: "ctrl_close",
    CTRL_LOGOFF_EVENT: "ctrl_logoff",
    CTRL_SHUTDOWN_EVENT: "ctrl_shutdown",
}

#: ``bye`` may never arm a longer deadline than this (a closed tab should free
#: VRAM quickly, not after the full configured grace).
BYE_MAX_GRACE_S = 5.0


# ---------------------------------------------------------------------------
# ctypes bindings (built once, at import, with no side effect beyond DLL load)
# ---------------------------------------------------------------------------


def _load_bindings() -> Tuple[Any, Optional[str]]:
    """Resolve kernel32 prototypes + the job structures, or ``(None, reason)``."""
    if not _IS_WINDOWS:
        return None, "not running on Windows"
    try:
        from ctypes import wintypes

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.SetConsoleCtrlHandler.restype = wintypes.BOOL
        k32.SetConsoleCtrlHandler.argtypes = [ctypes.c_void_p, wintypes.BOOL]

        class _Bindings:
            """Plain namespace so the module stays free of global clutter."""

            def __init__(self) -> None:
                self.ctypes = ctypes
                self.wintypes = wintypes
                self.k32 = k32
                self.struct_size = ctypes.sizeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION)
                self.JOBOBJECT_EXTENDED_LIMIT_INFORMATION = (
                    JOBOBJECT_EXTENDED_LIMIT_INFORMATION
                )
                self.PHANDLER_ROUTINE = ctypes.WINFUNCTYPE(
                    wintypes.BOOL, wintypes.DWORD
                )

            # thin wrappers: one place where last_error is captured
            def create_job(self) -> int:
                return k32.CreateJobObjectW(None, None)

            def set_extended_limit(self, handle: int, limit_flags: int) -> bool:
                info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                info.BasicLimitInformation.LimitFlags = limit_flags
                return bool(
                    k32.SetInformationJobObject(
                        handle,
                        JobObjectExtendedLimitInformation,
                        ctypes.byref(info),
                        ctypes.sizeof(info),
                    )
                )

            def assign(self, job_handle: int, pid: int) -> Tuple[bool, int]:
                """Assign pid to the job; returns ``(ok, windows_error_code)``.

                The error code is captured *before* ``CloseHandle`` so the caller
                always reports the failure of the interesting call.
                """
                access = PROCESS_SET_QUOTA | PROCESS_TERMINATE
                proc = k32.OpenProcess(access, False, int(pid))
                if not proc:
                    return False, ctypes.get_last_error()
                try:
                    if k32.AssignProcessToJobObject(job_handle, proc):
                        return True, 0
                    return False, ctypes.get_last_error()
                finally:
                    k32.CloseHandle(proc)

            def close_handle(self, handle: int) -> bool:
                return bool(k32.CloseHandle(handle))

            def set_console_ctrl(self, routine: Any) -> bool:
                return bool(k32.SetConsoleCtrlHandler(ctypes.cast(routine, ctypes.c_void_p), True))

        return _Bindings(), None
    except Exception as exc:  # pragma: no cover - only on a broken ctypes setup
        return None, "ctypes bindings failed: %s" % (exc,)


_WIN, _WIN_ERROR = _load_bindings()


def _last_error_text(err: Optional[int] = None) -> str:
    """``'[WinError 5] Access is denied'`` for a Win32 error code (0 = last)."""
    try:
        code = ctypes.get_last_error() if err is None else int(err)
    except Exception:  # pragma: no cover
        return "unknown error"
    if not code:
        return "unknown error"
    try:
        exc = ctypes.WinError(code)  # type: ignore[attr-defined]
        return "%s" % (exc,)
    except Exception:  # pragma: no cover
        return "WinError %s" % (code,)


def _iso(ts: Optional[float]) -> Optional[str]:
    """Local ISO timestamp of an epoch value, seconds precision (dashboard-safe)."""
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts)).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _num(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# EngineJob
# ---------------------------------------------------------------------------


class EngineJob:
    """Windows Job Object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``.

    Guarantees the OS kills the engine tree even if this Python process is
    terminated with TerminateProcess / console close, where no atexit hook and
    no signal handler can run.
    """

    #: ``True`` when the ctypes path resolved (Windows + kernel32 reachable).
    available: bool = _WIN is not None

    def __init__(self, name: str = "seppia-suite-engine") -> None:
        self.name = name or "seppia-suite-engine"
        self._lock = threading.Lock()
        self._handle: Optional[int] = None
        self._assigned = False
        self._pid: Optional[int] = None
        self._error: Optional[str] = None

        if not self.available:
            self._error = _WIN_ERROR or "windows job objects unavailable"
            LOG.info("engine job %s disabled: %s", self.name, self._error)
            return

        handle = _WIN.create_job()
        if not handle:
            self._error = "CreateJobObjectW failed: %s" % _last_error_text()
            LOG.error("engine job %s: %s", self.name, self._error)
            return

        if not _WIN.set_extended_limit(handle, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE):
            self._error = (
                "SetInformationJobObject failed: %s" % _last_error_text()
            )
            LOG.error("engine job %s: %s", self.name, self._error)
            _WIN.close_handle(handle)
            return

        self._handle = handle
        LOG.info("engine job %s created (KILL_ON_JOB_CLOSE)", self.name)

    # -- public API --------------------------------------------------------

    def assign(self, pid: int) -> bool:
        """Put ``pid`` (and any child it later spawns) into the job."""
        with self._lock:
            if self._handle is None:
                self._error = self._error or "job object not created"
                LOG.warning("engine job %s: assign(%s) refused: %s",
                            self.name, pid, self._error)
                return False
            try:
                pid_i = int(pid)
            except (TypeError, ValueError):
                self._error = "invalid pid %r" % (pid,)
                LOG.warning("engine job %s: %s", self.name, self._error)
                return False
            if pid_i <= 0:
                self._error = "invalid pid %r" % (pid,)
                LOG.warning("engine job %s: %s", self.name, self._error)
                return False

            ok, err = _WIN.assign(self._handle, pid_i)
            if ok:
                self._assigned = True
                self._pid = pid_i
                self._error = None
                LOG.info("engine job %s: pid %s assigned", self.name, pid_i)
            else:
                self._error = "AssignProcessToJobObject(%s) failed: %s" % (
                    pid_i,
                    _last_error_text(err),
                )
                LOG.warning("engine job %s: %s", self.name, self._error)
            return ok

    def close(self) -> None:
        """Close the job handle; the kernel then kills every job member."""
        with self._lock:
            handle, self._handle = self._handle, None
            was_assigned = self._assigned
            pid = self._pid
            self._assigned = False
            self._pid = None
        if handle is None:
            return
        if not _WIN.close_handle(handle):
            LOG.warning("engine job %s: CloseHandle failed: %s",
                        self.name, _last_error_text())
            return
        if was_assigned:
            LOG.info("engine job %s closed: killed pid %s and its tree", self.name, pid)
        else:
            LOG.info("engine job %s closed (no members)", self.name)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "available": bool(self.available),
                "assigned": bool(self._assigned),
                "pid": self._pid,
                "error": self._error,
            }


# ---------------------------------------------------------------------------
# ShutdownGuard
# ---------------------------------------------------------------------------


class ShutdownGuard:
    """Runs one cleanup callable exactly once, from every exit path we can hook."""

    def __init__(self, cleanup: Callable[[str], Any], name: str = "suite") -> None:
        if not callable(cleanup):
            raise TypeError("cleanup must be callable")
        self.cleanup = cleanup
        self.name = name or "suite"
        self._lock = threading.RLock()
        self._installed = False
        self._ran = False
        self._reason: Optional[str] = None
        self._result: Optional[Dict[str, Any]] = None
        self._runner: Optional[int] = None
        self._done = threading.Event()
        self._hooks: List[str] = []
        self._skipped: List[str] = []
        self._report: Dict[str, Any] = {"hooks": [], "installed": False}
        self._prev_signals: Dict[int, Any] = {}
        self._ctrl_routine: Any = None

    # -- public API --------------------------------------------------------

    def install(self) -> Dict[str, Any]:
        """Hook ``atexit``, ``SIGINT``, ``SIGTERM`` and the Windows console."""
        with self._lock:
            if self._installed:
                return dict(self._report)
            hooks: List[str] = []
            skipped: List[str] = []

            try:
                atexit.register(self._on_atexit)
                hooks.append("atexit")
            except Exception as exc:  # pragma: no cover - atexit is unavailable in odd embeddings
                skipped.append("atexit: %s" % (exc,))

            for label in ("SIGINT", "SIGTERM"):
                signum = getattr(signal, label, None)
                if signum is None:  # pragma: no cover - exotic platform
                    skipped.append("%s: unsupported" % label)
                    continue
                try:
                    prev = signal.getsignal(signum)
                    signal.signal(signum, self._signal_handler(signum, prev))
                except (ValueError, OSError, RuntimeError, AttributeError) as exc:
                    # ValueError == "signal only works in main thread": keep going,
                    # atexit and the console handler still cover us.
                    skipped.append("%s: %s" % (label, exc))
                    continue
                self._prev_signals[signum] = prev
                hooks.append(label)

            if _WIN is not None:
                try:
                    self._ctrl_routine = _WIN.PHANDLER_ROUTINE(self._on_console_ctrl)
                    if _WIN.set_console_ctrl(self._ctrl_routine):
                        hooks.append("sigbreak/console")
                    else:
                        skipped.append("console: %s" % _last_error_text())
                except Exception as exc:
                    skipped.append("console: %s" % (exc,))
            else:
                skipped.append("console: %s" % (_WIN_ERROR or "unavailable"))

            self._hooks = hooks
            self._skipped = skipped
            self._installed = True
            self._report = {
                "hooks": list(hooks),
                "installed": True,
                "name": self.name,
                "skipped": list(skipped),
            }
            LOG.info("shutdown guard %s installed: hooks=%s%s", self.name, hooks,
                     (" skipped=%s" % (skipped,)) if skipped else "")
            return dict(self._report)

    def run_once(self, reason: str) -> Dict[str, Any]:
        """Run the cleanup callable at most once; later calls are no-ops."""
        reason = str(reason or "unspecified")
        with self._lock:
            first = not self._ran
            if first:
                self._ran = True
                self._reason = reason
                self._runner = threading.get_ident()
            done = self._done
            runner = self._runner

        if not first:
            # A concurrent/duplicate path: wait briefly so a caller that lost the
            # race still gets the real result instead of an empty dict.  Never wait
            # on ourselves -- cleanup re-entering run_once() must not deadlock.
            if not done.is_set() and runner != threading.get_ident():
                done.wait(10.0)
            with self._lock:
                payload = dict(self._result or {})
            payload["reason"] = self._reason
            payload["ran"] = False
            LOG.debug("shutdown guard %s: duplicate run_once(%s) ignored (ran for %s)",
                      self.name, reason, self._reason)
            return payload

        LOG.info("shutdown guard %s: cleanup start (reason=%s)", self.name, reason)
        result: Any = None
        error: Optional[str] = None
        try:
            result = self.cleanup(reason)
        except Exception as exc:  # cleanup must never take the exit path down
            error = "%s: %s" % (type(exc).__name__, exc)
            LOG.exception("shutdown guard %s: cleanup failed (reason=%s)",
                          self.name, reason)

        if isinstance(result, dict):
            payload = dict(result)
        elif result is None:
            payload = {}
        else:
            payload = {"result": result}
        if error is not None:
            payload["error"] = error
        payload["reason"] = reason
        payload["ran"] = True

        with self._lock:
            self._result = payload
            self._done.set()
        LOG.info("shutdown guard %s: cleanup done (reason=%s)", self.name, reason)
        return dict(payload)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "installed": bool(self._installed),
                "ran": bool(self._ran),
                "reason": self._reason,
            }

    # -- hook surfaces -----------------------------------------------------

    def _on_atexit(self) -> None:
        try:
            self.run_once("atexit")
        except Exception:  # pragma: no cover
            LOG.exception("shutdown guard %s: atexit hook failed", self.name)

    def _signal_handler(self, signum: int, prev: Any) -> Callable[..., Any]:
        """Build one chaining handler; the previous handler always runs last."""

        def _handler(sig_num: int, frame: Any) -> Any:
            try:
                label = "signal:%s" % signal.Signals(sig_num).name
            except (ValueError, AttributeError):  # pragma: no cover
                label = "signal:%s" % sig_num
            try:
                self.run_once(label)
            except Exception:  # pragma: no cover
                LOG.exception("shutdown guard %s: cleanup in %s failed", self.name, label)
            return _chain(prev, sig_num, frame)

        return _handler

    def _on_console_ctrl(self, ctrl_type: int) -> Any:
        """``PHANDLER_ROUTINE``; runs on a thread the OS creates for us."""
        label = "console:%s" % _CTRL_NAMES.get(int(ctrl_type), int(ctrl_type))
        if ctrl_type in (CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT):
            try:
                ran = self.run_once(label)
            except Exception:  # pragma: no cover
                LOG.exception("shutdown guard %s: console cleanup failed", self.name)
                return False
            # True only now that cleanup has run -> Windows stops looking.
            LOG.info("shutdown guard %s: console event %s handled", self.name, label)
            return bool(ran)
        # CTRL_C / CTRL_BREAK: let CPython's own handler turn this into SIGINT,
        # which lands in our signal handler (and stays idempotent).
        return False


def _chain(prev: Any, signum: int, frame: Any) -> Any:
    """Run the handler that was installed before us -- never swallow the signal."""
    try:
        if callable(prev):
            return prev(signum, frame)
        if prev == getattr(signal, "SIG_IGN", None):
            return None
        if signum == getattr(signal, "SIGINT", None):
            # default SIGINT behaviour == KeyboardInterrupt in the main thread
            return signal.default_int_handler(signum, frame)
        # any other default (SIGTERM/SIGBREAK): restore and re-raise
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    except Exception:  # pragma: no cover - chaining must not raise on its own
        LOG.exception("lifecycle: chaining signal %s failed", signum)
    return None


# ---------------------------------------------------------------------------
# UiHeartbeat
# ---------------------------------------------------------------------------


class UiHeartbeat:
    """Detects that the browser window went away (tab/window close = the X).

    A normal ``beat`` only records liveness.  ``bye`` (sent from ``pagehide``)
    *arms* a short deadline; if a beat arrives before it expires the pending
    shutdown is cancelled (the page simply reloaded), otherwise ``on_dead``
    fires once.  Absence of beats alone never kills the engine -- only an
    explicit goodbye does, so a slow page load can never stop the launcher.
    """

    def __init__(
        self,
        grace_s: float = 20.0,
        on_dead: Optional[Callable[[], Any]] = None,
        check_s: float = 2.0,
    ) -> None:
        self.grace_s = max(0.0, _num(grace_s, 20.0) or 0.0)
        self.check_s = max(0.01, _num(check_s, 2.0) or 2.0)
        self.on_dead = on_dead
        self._lock = threading.RLock()
        self._last_mono: Optional[float] = None
        self._last_wall: Optional[float] = None
        self._armed = False
        self._deadline: Optional[float] = None
        self._fired = False
        self._beats = 0
        self._byes = 0
        self._clients: set = set()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

    # -- public API --------------------------------------------------------

    def beat(self, client: Optional[str] = None, bye: bool = False) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if client is not None:
                try:
                    self._clients.add(str(client))
                except Exception:  # pragma: no cover
                    pass
            self._last_mono = now
            self._last_wall = time.time()
            if bye:
                self._byes += 1
                # A bye while already fired must not re-arm: one-shot until a beat.
                if not self._fired:
                    self._armed = True
                    self._deadline = now + min(self.grace_s, BYE_MAX_GRACE_S)
            else:
                self._beats += 1
                # a beat always disarms a pending bye and re-arms the one-shot
                self._armed = False
                self._deadline = None
                self._fired = False
            return {
                "ok": True,
                "age_s": self._age_locked(now),
                "armed": self._armed,
                "fired": self._fired,
                "grace_s": float(self.grace_s),
            }

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="ui-heartbeat", daemon=True
            )
            self._thread.start()
        LOG.info("ui heartbeat started (grace=%.1fs, check=%.2fs)",
                 self.grace_s, self.check_s)

    def stop(self) -> None:
        with self._lock:
            thread = self._thread
            self._thread = None
        self._stop.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(1.0, 2.0 * self.check_s))
        LOG.info("ui heartbeat stopped")

    def status(self) -> Dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            return {
                "last_beat": _iso(self._last_wall),
                "age_s": self._age_locked(now),
                "grace_s": float(self.grace_s),
                "armed": bool(self._armed),
                "fired": bool(self._fired),
                "beats": int(self._beats),
                "byes": int(self._byes),
                "clients": len(self._clients),
            }

    # -- internals ---------------------------------------------------------

    def _age_locked(self, now: float) -> Optional[float]:
        if self._last_mono is None:
            return None
        return round(max(0.0, now - self._last_mono), 3)

    def _loop(self) -> None:
        while not self._stop.wait(self.check_s):
            fire = False
            with self._lock:
                if self._armed and self._deadline is not None and time.monotonic() >= self._deadline:
                    # one-shot: disarm before calling out, so no second fire
                    self._armed = False
                    self._deadline = None
                    self._fired = True
                    fire = True
            if not fire:
                continue
            LOG.warning("ui heartbeat: window is gone and no beat arrived -- "
                        "firing on_dead")
            cb = self.on_dead
            if cb is None:
                continue
            try:
                cb()
            except Exception:  # the callback must never kill the monitor thread
                LOG.exception("ui heartbeat: on_dead raised")
