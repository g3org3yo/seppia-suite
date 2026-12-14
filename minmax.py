#!/usr/bin/env python3
"""MIN/MAX telemetry for the seppia suite (stdlib only).

Every metric we collect keeps a minimum, a maximum, the last value and the
timestamp of each extreme, split three ways:

* **class** -- ``cold`` vs ``hot`` vs ``all`` (the class rule is frozen in
  CONTRACT-3 and shipped to the UI verbatim as :data:`RULE`), and
* **scope** -- ``session`` (this process' lifetime) vs ``all`` (all-time,
  persisted to disk across launcher restarts).

Design rules
------------
* stdlib only, no third-party imports.
* no import-time side effects and no import-time file I/O; the only I/O is the
  constructor's single read of the history file plus every flush.
* values are coerced defensively: ``None``, non-numeric strings, ``NaN`` and
  ``inf`` are ignored, never raised on.  ``observe_row`` / ``observe_sample``
  never raise, so a malformed engine row cannot take the dashboard down.
* the on-disk history is written atomically (temp file in the same directory +
  ``os.replace``), UTF-8 without BOM, and merges with what is already there:
  restarting the launcher keeps ``started_at`` / ``sessions`` / all-time
  extremes and bumps ``sessions`` exactly once per process start.
* a missing, unreadable or corrupt history file degrades to a fresh state and
  the old file is renamed to ``<name>.corrupt.<ts>``; the snapshot then reports
  ``persist.corrupt_recovered = True``.

Class rule
----------
``reused`` (int, from the engine log) decides the class:

``reused == 0``            -> ``cold``  (no prefix-cache hit)
``reused is missing/None`` -> ``cold``, and the row is flagged class-unknown
``reused > 0``             -> ``hot``   (cached prefix tokens were reused)

Engine-wide samples (VRAM / GPU utilisation / temperature / power / clock) feed
the ``all`` bucket only -- there is no such thing as a cold or hot GPU sample.

Public API
----------
``METRICS``                                  metric -> label / unit / direction
``MinMax(path, class_rule=None, flush_s=2.0, log=None)``
``MinMax.session_started_at``                ISO string of this session's start
``MinMax.reset_session(started_at=None)``    clear the session scope (explicit user action)
``MinMax.observe_row(row)``                  one chat history row
``MinMax.observe_sample(sample)``            one GPU / system sample
``MinMax.classify_row(row)``                 the cold/hot decision, for inspection
``MinMax.snapshot()``                        the frozen JSON document the UI reads
``MinMax.flush(force=False)``                write now (debounced unless forced)
``MinMax.shutdown()``                        flush(force=True) + stop the timer
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

__all__ = [
    "METRICS",
    "RULE",
    "HISTORY_FILE_NAME",
    "HISTORY_VERSION",
    "ROW_METRICS",
    "SAMPLE_METRICS",
    "MinMax",
]

#: Shown in the UI verbatim (CONTRACT-3 section B, frozen text).
RULE = "cold = reused==0 (no prefix-cache hit) · hot = reused>0 (prefix cache reused)"

#: File name the suite uses next to the modules.
HISTORY_FILE_NAME = "telemetry_minmax_history.json"

HISTORY_VERSION = 1

#: ``metric -> {"label", "unit", "direction"}``; direction is "high" (bigger is better)
#: or "low" (smaller is better).  Labels are the short names the table renders.
METRICS: Dict[str, Dict[str, str]] = {
    "decode_tok_s": {"label": "decode", "unit": "tok/s", "direction": "high"},
    "prefill_tok_s": {"label": "prefill", "unit": "tok/s", "direction": "high"},
    "ttft_s": {"label": "ttft", "unit": "s", "direction": "low"},
    "tokens_per_round": {"label": "tok/round", "unit": "tok", "direction": "high"},
    "queued_s": {"label": "queued", "unit": "s", "direction": "low"},
    "duration_s": {"label": "duration", "unit": "s", "direction": "low"},
    "vram_used_mib": {"label": "VRAM", "unit": "MiB", "direction": "low"},
    "gpu_util_pct": {"label": "GPU util", "unit": "%", "direction": "high"},
    "gpu_temp_c": {"label": "GPU temp", "unit": "°C", "direction": "low"},
    "gpu_power_w": {"label": "GPU power", "unit": "W", "direction": "high"},
    "sm_clock_mhz": {"label": "SM clock", "unit": "MHz", "direction": "high"},
}

#: Metrics that come from a chat history row (cold/hot safe).
ROW_METRICS: Tuple[str, ...] = (
    "decode_tok_s",
    "prefill_tok_s",
    "ttft_s",
    "tokens_per_round",
    "queued_s",
    "duration_s",
)

#: Metrics that come from a GPU/system sample (engine-wide: "all" only).
SAMPLE_METRICS: Tuple[str, ...] = (
    "vram_used_mib",
    "gpu_util_pct",
    "gpu_temp_c",
    "gpu_power_w",
    "sm_clock_mhz",
)

#: Rounding per contract: tok/s, clock, power -> 1 decimal; seconds -> 3;
#: % and temp -> 1; MiB -> integer.  tokens_per_round is a count, 1 decimal.
_DECIMALS: Dict[str, int] = {
    "decode_tok_s": 1,
    "prefill_tok_s": 1,
    "ttft_s": 3,
    "tokens_per_round": 1,
    "queued_s": 3,
    "duration_s": 3,
    "vram_used_mib": 0,
    "gpu_util_pct": 1,
    "gpu_temp_c": 1,
    "gpu_power_w": 1,
    "sm_clock_mhz": 1,
}

#: The three buckets every row carries (frozen order).
CLASSES: Tuple[str, ...] = ("all", "cold", "hot")

_MISSING = object()

_LEADNUM_RE = re.compile(r"^[+-]?(?:\d[\d,]*\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")

LOG = logging.getLogger("minmax")


# ---------------------------------------------------------------------------
# Small coercion helpers -- everything public funnels through these
# ---------------------------------------------------------------------------


def _num(value: Any) -> Optional[float]:
    """Best-effort finite float out of anything; ``None`` when unusable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            out = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return out if math.isfinite(out) else None
    if isinstance(value, str):
        m = _LEADNUM_RE.match(value.strip())
        if not m:
            return None
        try:
            out = float(m.group(0).replace(",", ""))
        except (TypeError, ValueError, OverflowError):
            return None
        return out if math.isfinite(out) else None
    try:  # Decimal, numpy scalars, anything else numeric-ish
        out = float(value)
    except Exception:
        return None
    return out if math.isfinite(out) else None


def _int(value: Any, default: Optional[int] = None) -> Optional[int]:
    """Best-effort int; used for ``reused`` and for restored counters."""
    out = _num(value)
    if out is None:
        return default
    try:
        return int(out)
    except (TypeError, ValueError, OverflowError):
        return default


def _iso_now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _iso_text(value: Any) -> Optional[str]:
    """A timestamp string out of a row, or None (never a non-str)."""
    if isinstance(value, str) and value.strip():
        return value.strip()[:64]
    return None


def _rounded(metric: str, value: Any) -> Optional[float]:
    """Contract rounding for one metric; ``None`` stays ``None``."""
    val = _num(value)
    if val is None:
        return None
    dec = _DECIMALS.get(metric, 2)
    try:
        out = round(val, dec)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(out):
        return None
    if dec == 0:
        return int(out)
    return 0.0 if out == 0 else out  # normalise -0.0


def _new_node() -> Dict[str, Any]:
    """min/max/last node.  Key names are the snapshot's, so they persist as-is."""
    return {"n": 0, "min": None, "max": None, "last": None, "at_min": None, "at_max": None}


def _node_from(raw: Any) -> Dict[str, Any]:
    """Rebuild one node from disk, defensively (junk -> empty node)."""
    node = _new_node()
    if not isinstance(raw, dict):
        return node
    n = _int(raw.get("n"), 0) or 0
    if n <= 0:
        return node
    node["n"] = n
    node["min"] = _num(raw.get("min"))
    node["max"] = _num(raw.get("max"))
    node["last"] = _num(raw.get("last"))
    node["at_min"] = _iso_text(raw.get("at_min"))
    node["at_max"] = _iso_text(raw.get("at_max"))
    if node["min"] is not None and node["max"] is not None and node["min"] > node["max"]:
        node["min"], node["max"] = node["max"], node["min"]
        node["at_min"], node["at_max"] = node["at_max"], node["at_min"]
    return node


def _new_scope() -> Dict[str, Any]:
    return {
        "rows": 0,
        "row_cold": 0,
        "row_hot": 0,
        "samples": 0,
        "metrics": {metric: {cls: _new_node() for cls in CLASSES} for metric in METRICS},
    }


def _atomic_write_json(path: Path, obj: Any) -> None:
    """tmp in the same directory -> fsync -> os.replace.  No ``.tmp`` survives."""
    parent = path.parent if str(path.parent) else Path(".")
    parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# MinMax
# ---------------------------------------------------------------------------


class MinMax:
    """Min/max tracker: cold/hot x session/all-time, all-time persisted.

    ``path``      history file (``telemetry_minmax_history.json`` in the suite folder)
    ``class_rule`` optional override of the shown rule text; the logic never changes
    ``flush_s``   debounce window for disk writes (``0`` = write after every observe)
    ``log``       optional logger; falls back to the module logger
    """

    def __init__(
        self,
        path: "str | Path",
        class_rule: "str | None" = None,
        flush_s: float = 2.0,
        log: Any = None,
    ) -> None:
        self._path = Path(os.fspath(path))
        self._rule = class_rule if isinstance(class_rule, str) and class_rule else RULE
        self._log = log if log is not None else LOG
        self._lock = threading.RLock()

        try:
            flush = float(flush_s)
        except (TypeError, ValueError):
            flush = 2.0
        self._flush_s = max(0.0, flush) if math.isfinite(flush) else 2.0

        self._started_at = _iso_now()
        self._session_started_at = self._started_at
        self._all_started_at = self._started_at
        self._session = _new_scope()
        self._all = _new_scope()

        self._sessions = 0
        self._writes = 0
        self._updated: Optional[str] = None
        self._durable = False
        self._corrupt_recovered = False
        self._dirty = False
        self._last_write = time.monotonic()
        self._stop_evt: Optional[threading.Event] = None
        self._timer: Optional[threading.Thread] = None

        existed = self._load()

        # Exactly once per process start, here and nowhere else: a first-run
        # file starts at 1, an existing file keeps its count and gains one.
        self._sessions = (self._sessions + 1) if existed else 1
        self._dirty = True  # the sessions bump itself must eventually reach disk
        self._start_timer()

    # -- lifecycle ---------------------------------------------------------

    def __enter__(self) -> "MinMax":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.shutdown()

    def shutdown(self) -> None:
        """Flush hard and stop the debounce timer (idempotent, never raises)."""
        try:
            self.flush(force=True)
        except Exception:
            pass
        evt = self._stop_evt
        if evt is not None:
            try:
                evt.set()
            except Exception:
                pass
        timer = self._timer
        if timer is not None and timer.is_alive() and timer is not threading.current_thread():
            try:
                timer.join(timeout=1.0)
            except Exception:
                pass
        self._timer = None

    @property
    def session_started_at(self) -> str:
        return self._session_started_at

    @property
    def rule(self) -> str:
        return self._rule

    def reset_session(self, started_at: "str | None" = None) -> dict:
        """Clear the session scope (explicit user action only).

        Returns the new **session block** (the same shape as ``snapshot()["session"]``),
        which is what ``server.py`` wraps as ``{"ok": true, "session": ...}``.
        The all-time scope is untouched.
        """
        with self._lock:
            self._session_started_at = _iso_text(started_at) or _iso_now()
            self._session = _new_scope()
            return self._block(self._session, self._session_started_at)

    # -- observation -------------------------------------------------------

    def classify_row(self, row: Any) -> Dict[str, Any]:
        """``{"class": "cold"|"hot", "reused": int|None, "known": bool}`` for one row.

        The decision itself only ever looks at ``row["reused"]``.  A missing,
        ``None`` or non-numeric ``reused`` is treated as cold and flagged
        ``known: False`` -- the engine log simply did not tell us.
        """
        raw = row.get("reused", _MISSING) if isinstance(row, dict) else _MISSING
        if raw is _MISSING or raw is None:
            return {"class": "cold", "reused": None, "known": False}
        reused = _int(raw)
        if reused is None:
            return {"class": "cold", "reused": None, "known": False}
        return {"class": "hot" if reused > 0 else "cold", "reused": reused, "known": True}

    def observe_row(self, row: dict) -> None:
        """Feed one chat history row (cold/hot decided from ``reused``)."""
        try:
            if not isinstance(row, dict):
                return
            decision = self.classify_row(row)
            cls = decision["class"]
            ts = _iso_text(row.get("ts")) or _iso_now()
            names = [metric for metric in ROW_METRICS if _num(row.get(metric)) is not None]
            with self._lock:
                for scope in (self._session, self._all):
                    scope["rows"] += 1
                    if cls == "hot":
                        scope["row_hot"] += 1
                    else:
                        scope["row_cold"] += 1
                    for metric in names:
                        value = _num(row.get(metric))
                        if value is None:
                            continue
                        nodes = scope["metrics"][metric]
                        _push(nodes["all"], value, ts)
                        _push(nodes[cls], value, ts)
                self._dirty = True
            self._maybe_flush()
        except Exception:  # never let telemetry take the request path down
            self._warn("observe_row failed", exc=True)

    def observe_sample(self, sample: dict) -> None:
        """Feed one GPU/system sample -- engine-wide, so ``all`` buckets only."""
        try:
            if not isinstance(sample, dict):
                return
            ts = _iso_text(sample.get("ts")) or _iso_now()
            names = [metric for metric in SAMPLE_METRICS if _num(sample.get(metric)) is not None]
            with self._lock:
                for scope in (self._session, self._all):
                    scope["samples"] += 1
                    for metric in names:
                        value = _num(sample.get(metric))
                        if value is None:
                            continue
                        _push(scope["metrics"][metric]["all"], value, ts)
                self._dirty = True
            self._maybe_flush()
        except Exception:
            self._warn("observe_sample failed", exc=True)

    # -- snapshot ----------------------------------------------------------

    def snapshot(self) -> dict:
        """The frozen document: rule + session + all + persist."""
        with self._lock:
            return {
                "rule": self._rule,
                "session": self._block(self._session, self._session_started_at),
                "all": self._block(self._all, self._all_started_at, sessions=self._sessions),
                "persist": {
                    "path": str(self._path),
                    "version": HISTORY_VERSION,
                    "updated": self._updated,
                    "writes": self._writes,
                    "durable": bool(self._durable),
                    "corrupt_recovered": bool(self._corrupt_recovered),
                },
            }

    def _block(self, scope: Dict[str, Any], started_at: str, sessions: Optional[int] = None) -> dict:
        rows = scope["rows"]
        block = {
            "started_at": started_at,
            "requests": rows,
            "samples": scope["samples"],
            "counts": {"all": rows, "cold": scope["row_cold"], "hot": scope["row_hot"]},
            "rows": [self._row_out(metric, scope) for metric in METRICS],
        }
        if sessions is not None:  # CONTRACT-3: only the all-time block carries it
            block = {
                "started_at": started_at,
                "sessions": int(sessions),
                "requests": rows,
                "samples": scope["samples"],
                "counts": block["counts"],
                "rows": block["rows"],
            }
        return block

    def _row_out(self, metric: str, scope: Dict[str, Any]) -> dict:
        meta = METRICS[metric]
        nodes = scope["metrics"][metric]
        return {
            "metric": metric,
            "label": meta["label"],
            "unit": meta["unit"],
            "direction": meta["direction"],
            "all": _node_out(metric, nodes["all"]),
            "cold": _node_out(metric, nodes["cold"]),
            "hot": _node_out(metric, nodes["hot"]),
        }

    # -- persistence -------------------------------------------------------

    def flush(self, force: bool = False) -> bool:
        """Write the history now.  Returns True only when this call wrote the file."""
        with self._lock:
            if not self._dirty:
                return False
            if not force and (time.monotonic() - self._last_write) < self._flush_s:
                return False
            updated = _iso_now()
            doc = self._doc(updated)
            try:
                _atomic_write_json(self._path, doc)
            except Exception:
                self._durable = False
                self._warn("history write failed", exc=True)
                return False
            self._writes += 1
            self._dirty = False
            self._last_write = time.monotonic()
            self._updated = updated
            self._durable = True
            return True

    def _doc(self, updated: str) -> dict:
        rows = self._all["rows"]
        return {
            "version": HISTORY_VERSION,
            "rule": self._rule,
            "started_at": self._all_started_at,
            "updated": updated,
            "sessions": self._sessions,
            "requests": rows,
            "samples": self._all["samples"],
            "counts": {"all": rows, "cold": self._all["row_cold"], "hot": self._all["row_hot"]},
            "metrics": {
                metric: {cls: dict(self._all["metrics"][metric][cls]) for cls in CLASSES}
                for metric in METRICS
            },
        }

    def _load(self) -> bool:
        """Read ``self._path`` into the all-time scope.  True when a file existed."""
        path = self._path
        try:
            if not path.exists():
                return False
        except OSError:
            return False
        try:
            text = path.read_text(encoding="utf-8-sig", errors="strict")
            doc = json.loads(text)
            if not isinstance(doc, dict):
                raise ValueError("history root is not a JSON object")
            self._merge_doc(doc)
        except Exception:
            self._recover_corrupt()
            return True  # the file existed, it was just unreadable
        self._durable = True
        return True

    def _merge_doc(self, doc: Dict[str, Any]) -> None:
        started = _iso_text(doc.get("started_at"))
        if started:
            self._all_started_at = started
        self._sessions = max(0, _int(doc.get("sessions"), 0) or 0)
        self._all["rows"] = max(0, _int(doc.get("requests"), 0) or 0)
        self._all["samples"] = max(0, _int(doc.get("samples"), 0) or 0)
        counts = doc.get("counts")
        if isinstance(counts, dict):
            cold = _int(counts.get("cold"), None)
            hot = _int(counts.get("hot"), None)
            if cold is not None and hot is not None:
                self._all["row_cold"] = max(0, cold)
                self._all["row_hot"] = max(0, hot)
                # keep counts consistent with the request total even if the file is odd
                if self._all["row_cold"] + self._all["row_hot"] != self._all["rows"]:
                    self._all["row_cold"] = max(0, self._all["rows"] - self._all["row_hot"])
        self._updated = _iso_text(doc.get("updated"))
        metrics = doc.get("metrics")
        if not isinstance(metrics, dict):
            return
        for metric, buckets in metrics.items():
            if metric not in METRICS or not isinstance(buckets, dict):
                continue
            for cls in CLASSES:
                self._all["metrics"][metric][cls] = _node_from(buckets.get(cls))

    def _recover_corrupt(self) -> None:
        """Rename the unreadable history aside and start fresh.  Never raises."""
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = self._path.with_name(f"{self._path.name}.corrupt.{stamp}")
        self._corrupt_recovered = True
        self._durable = False
        try:
            os.replace(self._path, target)
        except Exception:
            try:
                os.unlink(self._path)
            except OSError:
                pass
        self._warn(f"history unreadable; started fresh (old file -> {target.name})")

    # -- internals ---------------------------------------------------------

    def _maybe_flush(self) -> None:
        if not self._dirty:
            return
        if self._flush_s <= 0:
            self.flush(force=True)
        elif (time.monotonic() - self._last_write) >= self._flush_s:
            self.flush()

    def _start_timer(self) -> None:
        if self._flush_s <= 0:
            return
        self._stop_evt = threading.Event()
        timer = threading.Thread(target=self._tick, name="minmax-flush", daemon=True)
        self._timer = timer
        timer.start()

    def _tick(self) -> None:
        evt = self._stop_evt
        if evt is None:
            return
        interval = max(0.25, min(self._flush_s, 30.0))
        while not evt.wait(interval):
            try:
                self.flush()
            except Exception:
                pass

    def _warn(self, msg: str, exc: bool = False) -> None:
        try:
            if exc:
                self._log.warning("minmax: %s", msg, exc_info=True)
            else:
                self._log.warning("minmax: %s", msg)
        except Exception:
            pass


def _push(node: Dict[str, Any], value: float, ts: str) -> None:
    """Fold one value into a node (min/max/last + the ISO of each extreme)."""
    node["n"] = int(node.get("n") or 0) + 1
    if node["min"] is None or value < node["min"]:
        node["min"] = value
        node["at_min"] = ts
    if node["max"] is None or value > node["max"]:
        node["max"] = value
        node["at_max"] = ts
    node["last"] = value


def _node_out(metric: str, node: Dict[str, Any]) -> dict:
    """Snapshot view of one node: rounded, and all-null when ``n == 0``."""
    n = _int(node.get("n"), 0) or 0
    if n <= 0:
        return {"n": 0, "min": None, "max": None, "last": None, "at_min": None, "at_max": None}
    return {
        "n": n,
        "min": _rounded(metric, node.get("min")),
        "max": _rounded(metric, node.get("max")),
        "last": _rounded(metric, node.get("last")),
        "at_min": _iso_text(node.get("at_min")),
        "at_max": _iso_text(node.get("at_max")),
    }
