"""Headless launcher for server.py — shows live progress, opens the dashboard.

Invoked from Start_Seppia_Launcher.bat (also runnable directly). Prints progress
and the server's own log lines while it starts, opens http://127.0.0.1:8470/ in
the default browser once it answers, then exits so the cmd window closes.
Return code 1 = startup failed (the bat then pauses and shows the log tail).

  1. :8470 already answers -> do not start a second server; open the dashboard.
  2. otherwise spawn server.py detached (CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
     so it gets no console at all) with
     stdout+stderr appended to logs/suite.console.log (rotated at ~5 MiB), wait up
     to 40 s for the port to answer, then open the dashboard.
"""
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(HERE, "logs")
LOG_PATH = os.path.join(LOG_DIR, "suite.console.log")
MAX_LOG_BYTES = 5 * 1024 * 1024
SUITE_HOST = "127.0.0.1"
SUITE_PORT = 8470
SUITE_URL = "http://%s:%d/" % (SUITE_HOST, SUITE_PORT)
WAIT_S = 40.0

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000


def say(msg: str) -> None:
    try:
        print(msg, flush=True)
    except Exception:
        pass


def _port_open(timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((SUITE_HOST, SUITE_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def rotate_if_big() -> None:
    """Keep at most one rotated generation of the console log."""
    try:
        if os.path.getsize(LOG_PATH) > MAX_LOG_BYTES:
            os.replace(LOG_PATH, LOG_PATH + ".1")
    except OSError:
        pass


def _open_dashboard() -> None:
    try:
        os.startfile(SUITE_URL)  # default browser; no console window
    except OSError:
        try:
            import webbrowser
            webbrowser.open(SUITE_URL)
        except Exception:
            pass


def _tail_from(pos: int) -> int:
    """Print any log lines appended since ``pos``; return the new offset."""
    try:
        size = os.path.getsize(LOG_PATH)
    except OSError:
        return pos
    if size < pos:
        pos = 0
    if size <= pos:
        return pos
    try:
        with open(LOG_PATH, "rb") as fh:
            fh.seek(pos)
            chunk = fh.read(min(size - pos, 65536))
    except OSError:
        return pos
    text = chunk.decode("utf-8", "replace")
    for line in text.splitlines():
        if line.strip():
            say("    " + line.rstrip())
    return pos + len(chunk)


def main() -> int:
    os.chdir(HERE)
    os.makedirs(LOG_DIR, exist_ok=True)

    if _port_open():
        say("[suite] already running on %s - opening dashboard" % SUITE_URL)
        _open_dashboard()
        say("[suite] done (existing server kept)")
        return 0

    rotate_if_big()
    try:
        pos = os.path.getsize(LOG_PATH)
    except OSError:
        pos = 0
    log = open(LOG_PATH, "ab", buffering=0)
    say("[suite] starting server.py ...")
    t0 = time.monotonic()
    subprocess.Popen(
        [sys.executable, os.path.join(HERE, "server.py")],
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        cwd=HERE,
        creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )
    deadline = t0 + WAIT_S
    while time.monotonic() < deadline:
        pos = _tail_from(pos)
        if _port_open():
            say("[suite] ready in %.1f s - opening %s" % (time.monotonic() - t0, SUITE_URL))
            _tail_from(pos)
            _open_dashboard()
            say("[suite] done")
            return 0
        time.sleep(0.4)
    say("[suite] ERROR: backend did not answer on %s after %.0f s" % (SUITE_URL, WAIT_S))
    say("[suite] see %s" % LOG_PATH)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())