#!/usr/bin/env python3
"""Tests for lifecycle.py -- plain-python runnable AND pytest compatible.

    python tests/test_lifecycle.py
    python -m pytest tests/test_lifecycle.py -q      # if pytest happens to exist

Everything here touches the real OS: a live ``ping -n 30 127.0.0.1`` child is
assigned to a real Job Object and must be dead after ``close()`` (checked with
``tasklist``), the SIGINT path is proven in a throw-away child process, and the
heartbeat is driven for real time.  Whole run stays well under ~25 s.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
SUITE = HERE.parent
sys.path.insert(0, str(SUITE))

import lifecycle  # noqa: E402
from lifecycle import EngineJob, ShutdownGuard, UiHeartbeat  # noqa: E402

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
IS_WINDOWS = os.name == "nt"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _tasklist(pid: int) -> str:
    """Raw `tasklist` text for one pid ('' on failure)."""
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "PID eq %d" % int(pid), "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        return "tasklist failed: %s" % (exc,)
    return (((r.stdout or "") + (r.stderr or "")).strip())


def _pid_alive(pid: int) -> bool:
    """True when `tasklist` still lists exactly this pid."""
    want = str(int(pid))
    for line in _tasklist(pid).splitlines():
        parts = [p.strip().strip('"') for p in line.split(",")]
        if len(parts) >= 2 and parts[1] == want:
            return True
    return False


def _flat(text: str) -> str:
    return " | ".join(line for line in text.splitlines() if line.strip())


# ---------------------------------------------------------------------------
# EngineJob -- real subprocess, real kernel kill
# ---------------------------------------------------------------------------


def test_engine_job_kills_real_child():
    """Assign a live ping to the job, close the job, prove the pid is gone."""
    if not EngineJob.available:
        return "SKIP: EngineJob.available is False on this host"

    job = EngineJob("seppia-suite-test")
    assert job.status()["available"] is True
    assert job.status()["error"] is None, job.status()

    proc = subprocess.Popen(
        ["ping", "-n", "30", "127.0.0.1"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=CREATE_NO_WINDOW,
    )
    pid = proc.pid
    try:
        time.sleep(0.4)
        assert _pid_alive(pid), "ping did not start: %r" % (_tasklist(pid),)
        before = _flat(_tasklist(pid))

        assert job.assign(pid) is True, job.status()
        st = job.status()
        assert st["assigned"] is True and st["pid"] == pid, st
        # assigning must not disturb the child
        assert _pid_alive(pid), "child died during assign: %r" % (_tasklist(pid),)

        job.close()

        deadline = time.time() + 6.0
        gone = False
        while time.time() < deadline:
            if not _pid_alive(pid):
                gone = True
                break
            time.sleep(0.2)
        after = _flat(_tasklist(pid))

        assert gone, "ping %d still alive after job close: %r" % (pid, after)
        assert job.status() == {"available": True, "assigned": False,
                                "pid": None, "error": None}, job.status()
        job.close()  # idempotent, must not raise
        return "pid=%d before=[%s] after=[%s]" % (pid, before, after)
    finally:
        try:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):  # pragma: no cover
            pass


def test_job_kills_child_when_owner_is_terminated():
    """The real guarantee: TerminateProcess the owner, the kernel still kills the child.

    This is the case that motivates the module -- the owner runs no atexit hook
    and no signal handler, only its job handle closes.
    """
    if not EngineJob.available:
        return "SKIP: EngineJob.available is False on this host"

    fd, path = tempfile.mkstemp(prefix="lifecycle_owner_", suffix=".py")
    os.close(fd)
    script = Path(path)
    script.write_text(CHILD_OWNER_SCRIPT.replace("\r\n", "\n"), encoding="utf-8")
    owner = None
    try:
        owner = subprocess.Popen(
            [sys.executable, str(script), str(SUITE)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            errors="replace", bufsize=1, creationflags=CREATE_NO_WINDOW,
        )
        got: list = []

        def _read_ready() -> None:
            try:
                got.append(owner.stdout.readline())
            except Exception:  # pragma: no cover - pipe closed under us
                pass

        reader = threading.Thread(target=_read_ready, name="owner-ready", daemon=True)
        reader.start()
        reader.join(20.0)                           # READY arrives within ~1 s
        assert got, "owner never reported READY (timed out)"
        line = got[0].strip()
        assert line.startswith("READY "), "owner said %r" % (line,)
        child_pid = int(line.split("pid=")[1].split()[0])
        assert _pid_alive(child_pid), "owner's child never started: %r" % (_tasklist(child_pid),)

        owner.kill()                                # TerminateProcess: no cleanup runs
        owner.wait(timeout=20)

        deadline = time.time() + 8.0
        gone = False
        while time.time() < deadline:
            if not _pid_alive(child_pid):
                gone = True
                break
            time.sleep(0.2)
        after = _flat(_tasklist(child_pid))
        assert gone, ("orphan survived its owner being terminated: pid %d -> %r"
                      % (child_pid, after))
        return "owner rc=%s, child %d after=[%s]" % (owner.returncode, child_pid, after)
    finally:
        try:
            if owner is not None and owner.poll() is None:
                owner.kill()
                owner.wait(timeout=10)
        except (OSError, subprocess.SubprocessError):  # pragma: no cover
            pass
        try:
            script.unlink()
        except OSError:  # pragma: no cover
            pass


CHILD_OWNER_SCRIPT = r'''
import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import lifecycle

CNW = 0x08000000
job = lifecycle.EngineJob("seppia-owner-test")
proc = subprocess.Popen(["ping", "-n", "30", "127.0.0.1"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, creationflags=CNW)
ok = job.assign(proc.pid)
print("READY pid=%d assigned=%s" % (proc.pid, ok), flush=True)
time.sleep(120)      # wait to be TerminateProcess'd by the test
'''


def test_engine_job_rejects_dead_pid():
    """A pid that cannot be opened must fail cleanly, with an error recorded."""
    job = EngineJob("seppia-suite-test-dead")
    if not job.available:
        return "SKIP: EngineJob.available is False on this host"

    # above the pid range Windows hands out -> OpenProcess fails deterministically
    assert job.assign(4000000) is False
    st = job.status()
    assert st["assigned"] is False and st["pid"] is None
    assert st["error"], st
    assert job.assign("not-a-pid") is False
    assert job.assign(0) is False
    job.close()
    return "error=%r" % (st["error"],)


def test_job_struct_sizes():
    """The EXTENDED_LIMIT_INFO layout must match the Windows SDK (no raw buffers)."""
    if not EngineJob.available:
        return "SKIP: EngineJob.available is False on this host"
    import ctypes

    want = 144 if ctypes.sizeof(ctypes.c_void_p) == 8 else 108
    got = lifecycle._WIN.struct_size
    assert got == want, "JOBOBJECT_EXTENDED_LIMIT_INFORMATION is %d bytes, want %d" % (got, want)
    return "%d bytes (64-bit=%s)" % (got, ctypes.sizeof(ctypes.c_void_p) == 8)


# ---------------------------------------------------------------------------
# ShutdownGuard
# ---------------------------------------------------------------------------


def test_guard_run_once_is_idempotent():
    calls = []

    def cleanup(reason):
        calls.append(reason)
        return {"ok": True, "stopped": True}

    guard = ShutdownGuard(cleanup, "test")
    assert guard.status() == {"installed": False, "ran": False, "reason": None}

    first = guard.run_once("manual")
    assert first["ran"] is True and first["reason"] == "manual", first
    assert first["ok"] is True and first["stopped"] is True, first

    second = guard.run_once("manual-again")
    assert second["ran"] is False, second
    assert second["reason"] == "manual", second        # the reason it really ran for
    assert second["ok"] is True, second

    third = guard.run_once("yet-another")
    assert third["ran"] is False

    assert calls == ["manual"], calls
    assert guard.status()["ran"] is True
    assert guard.status()["reason"] == "manual"
    return "cleanup calls=%d, dup ran=%s" % (len(calls), second["ran"])


def test_guard_cleanup_exception_still_counts_once():
    calls = []

    def boom(reason):
        calls.append(reason)
        raise RuntimeError("cleanup exploded")

    guard = ShutdownGuard(boom, "test-boom")
    out = guard.run_once("manual")
    assert out["ran"] is True
    assert "cleanup exploded" in (out["error"] or ""), out
    assert guard.run_once("manual")["ran"] is False
    assert len(calls) == 1
    return "error=%r" % (out["error"],)


def test_guard_reentrant_run_once_does_not_deadlock():
    seen = []
    box = {}

    def cleanup(reason):
        seen.append(reason)
        inner = box["guard"].run_once("from-cleanup")
        seen.append(inner["ran"])
        return {"ok": True}

    box["guard"] = ShutdownGuard(cleanup, "test-reentrant")
    t0 = time.time()
    out = box["guard"].run_once("outer")
    took = time.time() - t0
    assert out["ran"] is True, out
    assert took < 2.0, "re-entrant run_once blocked for %.1fs" % took
    assert seen == ["outer", False], seen
    return "re-entrant call returned ran=False in %.2fs" % took


def test_guard_install_hooks():
    guard = ShutdownGuard(lambda reason: {"ok": True}, "test-install")
    report = guard.install()
    hooks = report["hooks"]
    assert report["installed"] is True
    for want in ("atexit", "SIGINT", "SIGTERM", "sigbreak/console"):
        assert want in hooks, "missing hook %r in %r (skipped=%r)" % (
            want, hooks, report.get("skipped"))
    assert guard.status()["installed"] is True
    again = guard.install()
    assert again == report, "install() must be idempotent"
    assert guard.status()["ran"] is False
    assert guard.run_once("manual")["ran"] is True
    return "hooks=%s" % ",".join(hooks)


CHILD_SIGNAL_SCRIPT = r'''
import os, signal, sys
sys.path.insert(0, sys.argv[1])
import lifecycle

seen = []

def cleanup(reason):
    seen.append(reason)
    print("CLEANUP reason=%s count=%d" % (reason, len(seen)), flush=True)
    return {"ok": True, "n": len(seen)}

guard = lifecycle.ShutdownGuard(cleanup, "test-child")
report = guard.install()
print("HOOKS=" + ",".join(report["hooks"]), flush=True)
# raise_signal() goes through the CRT handler, so CPython's signal machinery
# runs it.  (os.kill(pid, SIGINT) on Windows is TerminateProcess instead.)
signal.raise_signal(signal.SIGINT)
print("SURVIVED-SIGINT", flush=True)
'''


def test_guard_console_ctrl_returns_true_only_for_close_events():
    """CTRL_C/BREAK -> False; close/logoff/shutdown -> True after cleanup ran.

    The routine is called directly here: a real console event cannot be
    synthesised without signalling the whole console process group.
    """
    calls = []

    def cleanup(reason):
        calls.append(reason)
        return {"ok": True}

    guard = ShutdownGuard(cleanup, "test-ctrl")
    assert guard._on_console_ctrl(lifecycle.CTRL_C_EVENT) is False
    assert guard._on_console_ctrl(lifecycle.CTRL_BREAK_EVENT) is False
    assert calls == [], "ctrl_c/ctrl_break must not run cleanup: %r" % (calls,)
    assert guard._on_console_ctrl(lifecycle.CTRL_CLOSE_EVENT) is True
    assert calls == ["console:ctrl_close"], calls
    assert guard._on_console_ctrl(lifecycle.CTRL_LOGOFF_EVENT) is True
    assert guard._on_console_ctrl(lifecycle.CTRL_SHUTDOWN_EVENT) is True
    assert len(calls) == 1, "console path ran cleanup twice: %r" % (calls,)
    return "ctrl_c/break->False, close/logoff/shutdown->True, cleanups=%d" % len(calls)


def test_guard_install_outside_main_thread_is_safe():
    """signal.signal() is main-thread only; install() must degrade, not raise."""
    report = {}

    def work() -> None:
        guard = ShutdownGuard(lambda reason: {"ok": True}, "test-thread")
        report["install"] = guard.install()
        report["run"] = guard.run_once("worker-thread")

    t = threading.Thread(target=work, name="install-in-worker", daemon=True)
    t.start()
    t.join(10.0)
    assert not t.is_alive(), "install() hung in a worker thread"
    inst = report["install"]
    assert inst["installed"] is True
    assert "atexit" in inst["hooks"], inst
    assert "sigbreak/console" in inst["hooks"], inst
    assert any(s.startswith("SIGINT") or s.startswith("SIGTERM")
               for s in inst.get("skipped", [])), inst
    assert report["run"]["ran"] is True
    return "hooks=%s skipped=%s" % (",".join(inst["hooks"]), inst.get("skipped"))


def test_guard_signal_runs_cleanup_then_chains():
    """SIGINT -> cleanup once, then the normal KeyboardInterrupt still happens."""
    if not IS_WINDOWS:
        return "SKIP: console/signal wiring is Windows-specific here"
    fd, path = tempfile.mkstemp(prefix="lifecycle_sigchild_", suffix=".py")
    os.close(fd)
    script = Path(path)
    try:
        script.write_text(CHILD_SIGNAL_SCRIPT.replace("\r\n", "\n"), encoding="utf-8")
        r = subprocess.run(
            [sys.executable, str(script), str(SUITE)],
            capture_output=True, text=True, errors="replace", timeout=60,
            creationflags=CREATE_NO_WINDOW,
        )
    finally:
        try:
            script.unlink()
        except OSError:  # pragma: no cover
            pass

    out = r.stdout or ""
    err = r.stderr or ""
    assert "HOOKS=" in out, "child produced no hook report: out=%r err=%r" % (out, err)
    assert "CLEANUP reason=signal:SIGINT count=1" in out, out
    assert out.count("CLEANUP ") == 1, "cleanup ran more than once (atexit ran again?): %r" % (out,)
    assert "SURVIVED-SIGINT" not in out, "SIGINT was swallowed: %r" % (out,)
    assert "KeyboardInterrupt" in err, "SIGINT did not chain to the default handler: %r" % (err,)
    return "child rc=%d stdout=%r" % (r.returncode, _flat(out))


# ---------------------------------------------------------------------------
# UiHeartbeat
# ---------------------------------------------------------------------------


def test_heartbeat_status_shape():
    hb = UiHeartbeat(grace_s=1.0, check_s=0.05)
    st = hb.status()
    assert st == {"last_beat": None, "age_s": None, "grace_s": 1.0, "armed": False,
                  "fired": False, "beats": 0, "byes": 0, "clients": 0}, st

    r = hb.beat("client-a")
    assert r == {"ok": True, "age_s": r["age_s"], "armed": False, "fired": False,
                 "grace_s": 1.0}, r
    assert isinstance(r["age_s"], float)
    hb.beat("client-a")
    hb.beat("client-b")
    bye = hb.beat("client-b", bye=True)
    assert bye["armed"] is True and bye["fired"] is False
    # frozen rule: a bye arms now + min(grace_s, 5.0)
    roomy = UiHeartbeat(grace_s=20.0, check_s=0.05)
    roomy.beat(bye=True)
    assert abs(roomy._deadline - time.monotonic() - 5.0) < 0.2, "bye window must cap at 5 s"
    assert abs(hb._deadline - time.monotonic() - 1.0) < 0.2, "bye window must be grace_s when smaller"
    st = hb.status()
    assert st["beats"] == 3 and st["byes"] == 1 and st["clients"] == 2, st
    assert st["armed"] is True and st["fired"] is False
    assert st["last_beat"] and st["last_beat"].count(":") >= 2, st
    # nothing is armed after a plain beat again
    assert hb.beat("client-a")["armed"] is False
    hb.stop()  # never started -> must not raise
    return "status=%s" % json.dumps(hb.status())


def test_heartbeat_no_bye_never_fires():
    """A quiet page is harmless: only an explicit bye can arm the deadline."""
    calls = []
    hb = UiHeartbeat(grace_s=0.5, on_dead=lambda: calls.append(time.time()), check_s=0.05)
    hb.start()
    try:
        hb.beat("c1")
        time.sleep(0.9)                      # 1.8x the grace, no beats at all
        assert calls == [], "on_dead fired without a bye"
        st = hb.status()
        assert st["fired"] is False and st["armed"] is False, st
        assert st["age_s"] >= 0.8, st
        return "quiet for 0.9s with grace 0.5s -> fired=%s age=%ss" % (st["fired"], st["age_s"])
    finally:
        hb.stop()


def test_heartbeat_bye_fires_once_after_grace():
    calls = []
    armed_at = [None]

    def on_dead():
        calls.append(time.monotonic())

    hb = UiHeartbeat(grace_s=1.0, on_dead=on_dead, check_s=0.05)
    hb.start()
    try:
        assert hb.beat("c1")["armed"] is False
        armed_at[0] = time.monotonic()
        r = hb.beat("c1", bye=True)
        assert r["armed"] is True and r["fired"] is False and r["grace_s"] == 1.0, r

        deadline = time.time() + 3.0
        while time.time() < deadline and not calls:
            time.sleep(0.02)
        assert len(calls) == 1, "on_dead did not fire within 3 s of the bye"
        delay = calls[0] - armed_at[0]
        assert 0.9 <= delay <= 1.6, "fired after %.3fs, expected ~1.0s" % delay

        st = hb.status()
        assert st["fired"] is True and st["armed"] is False, st

        time.sleep(0.6)                       # still no new beat
        assert len(calls) == 1, "on_dead fired twice without a new beat"
        return "fired after %.3fs, calls=%d, armed=%s fired=%s" % (
            delay, len(calls), st["armed"], st["fired"])
    finally:
        hb.stop()


def test_heartbeat_beat_after_bye_cancels():
    calls = []
    hb = UiHeartbeat(grace_s=1.0, on_dead=lambda: calls.append(1), check_s=0.05)
    hb.start()
    try:
        hb.beat("c1")
        assert hb.beat("c1", bye=True)["armed"] is True
        time.sleep(0.4)                       # inside the grace window
        r = hb.beat("c1")                     # page reloaded
        assert r["armed"] is False and r["fired"] is False, r
        time.sleep(1.2)                       # well past the original deadline
        assert calls == [], "a beat after bye did not cancel the firing"
        st = hb.status()
        assert st["armed"] is False and st["fired"] is False, st
        return "bye then beat 0.4s later -> 0 firings after 1.6s"
    finally:
        hb.stop()


def test_heartbeat_is_one_shot_until_a_new_beat():
    calls = []
    hb = UiHeartbeat(grace_s=0.5, on_dead=lambda: calls.append(1), check_s=0.05)
    hb.start()
    try:
        hb.beat("c1")
        hb.beat("c1", bye=True)
        deadline = time.time() + 3.0
        while time.time() < deadline and not calls:
            time.sleep(0.02)
        assert len(calls) == 1, calls

        extra = hb.beat("c1", bye=True)       # a second bye must not re-arm
        assert extra["armed"] is False and extra["fired"] is True, extra
        time.sleep(0.8)
        assert len(calls) == 1, "a repeat bye re-fired on_dead"

        fresh = hb.beat("c1")                 # beat resets the one-shot
        assert fresh["fired"] is False and fresh["armed"] is False, fresh
        assert hb.beat("c1", bye=True)["armed"] is True
        deadline = time.time() + 3.0
        while time.time() < deadline and len(calls) < 2:
            time.sleep(0.02)
        assert len(calls) == 2, "a beat did not re-arm the one-shot: %r" % (calls,)
        return "firings after beat->bye->bye->beat->bye = %d" % len(calls)
    finally:
        hb.stop()


# ---------------------------------------------------------------------------
# Runner (works without pytest)
# ---------------------------------------------------------------------------


def _main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    started = time.time()
    failures = 0
    for name, fn in tests:
        t0 = time.time()
        try:
            note = fn()
        except Exception:
            failures += 1
            print(f"FAIL {name}  ({(time.time() - t0):.1f}s)")
            traceback.print_exc()
        else:
            extra = f"  ({note})" if isinstance(note, str) else ""
            print(f"ok   {name}  ({(time.time() - t0):.1f}s){extra}")
    total = len(tests)
    print(f"\n{total - failures}/{total} passed in {time.time() - started:.1f}s"
          + ("" if not failures else f"  --  {failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(_main())
