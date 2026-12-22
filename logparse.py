#!/usr/bin/env python3
"""Structured telemetry parser for seppia engine logs (stdlib only).

The engine only prints this data when it runs with ``--log-level DEBUG`` (the
per-request perf / request lines are debug-tier), and it is NOT reachable over
the HTTP API.  This module turns the raw text into plain dicts so ``server.py``
(and the dashboard) can show live telemetry.

Design rules
------------
* stdlib only, no third-party imports.
* no import-time side effects and no file I/O at import (pure functions only;
  the caller streams lines in).
* :func:`parse_line` NEVER raises: garbage, truncated lines, binary junk and
  non-``str`` input all degrade to ``None``.  Every public entry point follows
  the same contract.
* line matching is tolerant: banner lines are prefixed with decorative ASCII
  glyphs and the label is padded with spaces, so we search for the *label*,
  never for a fixed prefix.

Public API
----------
``parse_line(line) -> dict | None``      one raw line -> one event dict
``parse_startup(lines) -> dict``         banner / drafter / kv-grow / ready
``parse_requests(lines) -> list[dict]``  merge per-request events by id
``perf_flags(events) -> dict``           last seen kernel-flag dict
``parse_lines(lines) -> list[dict]``     convenience: all non-None events

See ``LOG-TELEMETRY.md`` for the full line-format reference.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

__all__ = [
    "parse_line",
    "parse_lines",
    "parse_startup",
    "parse_requests",
    "perf_flags",
    "FLAG_KEYS",
    "EVENT_KINDS",
]

#: Kernel / CUDA-path toggles emitted on the ``[seppia:perf]`` line.
FLAG_KEYS = (
    "decode_graph",
    "spec_graph",
    "l2_hints",
    "prefill_gemm_pin",
    "sliding_l2_split",
    "moe_mma",
)

EVENT_KINDS = (
    "request_start",
    "request_done",
    "perf",
    "summary",
    "startup",
    "level",
    "tag",
)

# ---------------------------------------------------------------------------
# Regexes.  All are anchored at the start of the (progressively stripped) line
# and use bounded quantifiers so pathological input cannot blow up.
# ---------------------------------------------------------------------------

_TS_RE = re.compile(r"^\[\s*\d{1,2}:\d{2}:\d{2}(?:[.,]\d{1,9})?\s*\]\s*")
_LEVEL_RE = re.compile(
    r"^\[\s*(trace|debug|info|information|note|notice|warn|warning|error|err|fatal|critical|panic)\s*\]\s*",
    re.I,
)
_TAG_RE = re.compile(r"^\[\s*([A-Za-z][A-Za-z0-9_.:\-]{0,40})\s*\]\s*(.*)$", re.S)

# key=value, where the value may carry parenthetical notes with spaces inside
# (e.g. "OFF(heuristic cuBLASLt)", "OFF(bf16 dequant MMA)").  The parenthesised
# alternative must come FIRST, otherwise "[^\s=]+" would swallow "(heuristic"
# and the lazy tail would never be reached.
_KV_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=((?:\([^)]*\)|[^\s=])+)")

_START_RE = re.compile(r"^start\b", re.I)
_CHAT_RE = re.compile(r"^chat\b", re.I)
_REQ_RE = re.compile(r"^request\b", re.I)

_DRAFTER_RE = re.compile(
    r"^([A-Za-z][A-Za-z0-9_.+\-]{0,40})\s*:\s*loaded\s+(\d+)\s+layers\b(.*)$", re.I
)
_KVGROW_RE = re.compile(
    r"^(?:([A-Za-z][A-Za-z0-9_.+\-]{0,40})\s*:\s*)?kv-grow\s+VMM\s+([\d,]+)\s*/\s*([\d,]+)\s*"
    r"tokens\s+mapped(?:\s*\(\s*([\d,]+)\s*/\s*([\d,]+)\s*MiB\s*\))?",
    re.I,
)

_READY_RE = re.compile(r"\bready\s+in\s+([0-9]+(?:[.,][0-9]+)?)\s*s\b", re.I)
_VERSION_RE = re.compile(r"\bseppia\s+v?([0-9]+(?:\.[0-9]+){1,3})", re.I)

_BANNER_LABEL_RE = re.compile(r"^(model|gpu|drafter|listen)\b\s*[:\-]?\s*(.*)$", re.I)
_BANNER_FAINT_RE = re.compile(r"\b(model|gpu|drafter|listen)\s{2,}(\S.*)$", re.I)

_LEADNUM_RE = re.compile(r"[+-]?\d[\d,]*(?:\.\d+)?")
_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+|\d+[eE][+-]?\d+|\d+\.\d*[eE][+-]?\d+)$")

# Characters used as banner decoration (". : = +###", "|", etc).
_DECOR_CHARS = frozenset(" \t.·∙•:;=+*#|~^><`'\"_\\-/–—")

# Perf-line keys that are scalars, not kernel flags.
_PERF_SCALAR_KEYS = frozenset(
    {
        "kv_format",
        "reuse",
        "reused",
        "prefilled",
        "generated",
        "accept",
        "prefill",
        "decode",
        "ttft",
        "total",
        "id",
    }
)

_MAX_LINE = 65536  # hard cap so a runaway line stays cheap


# ---------------------------------------------------------------------------
# Small coercion helpers
# ---------------------------------------------------------------------------


def _as_text(line: Any) -> Optional[str]:
    """Best-effort str out of anything. Returns None for unusable input."""
    if line is None:
        return None
    if isinstance(line, str):
        return line
    if isinstance(line, (bytes, bytearray, memoryview)):
        try:
            return bytes(line).decode("utf-8", "replace")
        except Exception:
            return None
    return None


def _num(value: Any, default: Optional[float] = None) -> Optional[float]:
    """Leading number of a value -> float.  '46.00 MiB'->46.0, '8,192'->8192."""
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    m = _LEADNUM_RE.search(str(value))
    if not m:
        return default
    try:
        return float(m.group(0).replace(",", ""))
    except (TypeError, ValueError):
        return default


def _int(value: Any, default: Optional[int] = None) -> Optional[int]:
    f = _num(value, None)
    if f is None:
        return default
    try:
        return int(f)
    except (TypeError, ValueError, OverflowError):
        return default


def _coerce(value: Any) -> Any:
    """'30'->30, '0.000'->0.0, 'none'->'none' (stays raw text otherwise)."""
    if not isinstance(value, str):
        return value
    t = value.strip()
    if not t:
        return ""
    if _INT_RE.match(t):
        try:
            return int(t)
        except (TypeError, ValueError):
            return t
    if _FLOAT_RE.match(t):
        try:
            return float(t)
        except (TypeError, ValueError):
            return t
    return t


def _flag_on(value: Any) -> bool:
    """True only when the raw flag value starts with ON/TRUE/YES/ENABLED."""
    if value is None:
        return False
    head = str(value).split("(", 1)[0].strip().rstrip(".,;:").upper()
    return head in ("ON", "TRUE", "YES", "ENABLED", "1", "ACTIVE")


def _kv_pairs(text: str) -> Dict[str, str]:
    """All ``key=value`` pairs, values raw (parenthetical notes preserved)."""
    out: Dict[str, str] = {}
    if not text:
        return out
    for m in _KV_RE.finditer(text):
        key = m.group(1).lower()
        val = m.group(2).rstrip(",;")
        # first occurrence wins: the header tokens are the authoritative ones
        if key not in out:
            out[key] = val
    return out


def _strip_decor(text: str) -> str:
    """Drop the decorative glyph run that prefixes banner lines."""
    i, n = 0, len(text)
    while i < n and i < 40 and text[i] in _DECOR_CHARS:
        i += 1
    return text[i:].lstrip() if i else text.lstrip()


def _norm_level(raw: str) -> str:
    lv = raw.strip().lower()
    if lv in ("warn", "warning", "notice"):
        return "warn"
    if lv in ("error", "err", "fatal", "critical", "panic"):
        return "error"
    return lv


# ---------------------------------------------------------------------------
# Line parsers
# ---------------------------------------------------------------------------


def _parse_request_start(body: str, ts: Optional[str], level: Optional[str]):
    kv = _kv_pairs(body)
    rid = kv.get("id")
    if not rid:
        return None
    return {
        "kind": "request_start",
        "id": rid,
        "prompt": _int(kv.get("prompt")),
        "ts": ts,
        "level": level,
    }


def _parse_request_done(body: str, ts: Optional[str], level: Optional[str]):
    kv = _kv_pairs(body)
    rid = kv.get("id")
    if not rid:
        return None
    return {
        "kind": "request_done",
        "id": rid,
        "prompt": _int(kv.get("prompt")),
        "completion": _int(kv.get("completion")),
        "finish": kv.get("finish"),
        "queued_s": _num(kv.get("queued_s")),
        "ttft_s": _num(kv.get("ttft_s")),
        "tok_s": _num(kv.get("tok_s")),
        "ts": ts,
        "level": level,
    }


def _parse_summary(body: str, ts: Optional[str], level: Optional[str]):
    kv = _kv_pairs(body)
    rid = kv.get("id")
    if not rid:
        return None
    return {
        "kind": "summary",
        "id": rid,
        "reuse": kv.get("reuse"),
        "reused": _int(kv.get("reused")),
        "prefilled": _int(kv.get("prefilled")),
        "generated": _int(kv.get("generated")),
        "prefill_s": _num(kv.get("prefill_s")),
        "decode_s": _num(kv.get("decode_s")),
        "ts": ts,
        "level": level,
    }


def _parse_perf(body: str, ts: Optional[str], tag: Optional[str]):
    kv = _kv_pairs(body)
    if not kv:
        return None
    # sanity gate: a perf line must carry at least one perf-ish scalar
    if not any(k in kv for k in ("accept", "generated", "prefilled", "prefill", "decode")):
        return None
    flags: Dict[str, str] = {}
    for key, val in kv.items():
        if key in _PERF_SCALAR_KEYS:
            continue
        flags[key] = val
    return {
        "kind": "perf",
        "flags": flags,
        "kv_format": kv.get("kv_format"),
        "reuse": kv.get("reuse"),
        "reused": _int(kv.get("reused")),
        "prefilled": _int(kv.get("prefilled")),
        "generated": _int(kv.get("generated")),
        "accept_per_round": _num(kv.get("accept")),
        "prefill_s": _num(kv.get("prefill")),
        "decode_s": _num(kv.get("decode")),
        "ttft_s": _num(kv.get("ttft")),
        "total_s": _num(kv.get("total")),
        "id": kv.get("id"),
        "tag": tag,
        "ts": ts,
    }


def _parse_drafter_loaded(body: str, ts: Optional[str], level: Optional[str]):
    m = _DRAFTER_RE.match(body)
    if not m:
        return None
    kv = _kv_pairs(m.group(3) or "")
    try:
        layers = int(m.group(2))
    except (TypeError, ValueError):
        layers = None
    return {
        "kind": "startup",
        "what": "drafter_loaded",
        "name": m.group(1),
        "layers": layers,
        "block": _int(kv.get("block")),
        "ring": _int(kv.get("ring")),
        "format": kv.get("format"),
        "draft_ws_mib": _num(kv.get("draft_ws")),
        "commit_ws_mib": _num(kv.get("commit_ws")),
        "scratch_mib": _num(kv.get("scratch")),
        "heap_mib": _num(kv.get("heap")),
        "ts": ts,
        "level": level,
    }


def _parse_kv_grow(body: str, ts: Optional[str], level: Optional[str]):
    m = _KVGROW_RE.search(body)
    if not m:
        return None
    return {
        "kind": "startup",
        "what": "kv_grow",
        "context": m.group(1),
        "mapped_tokens": _int(m.group(2)),
        "max_tokens": _int(m.group(3)),
        "mapped_mib": _int(m.group(4)),
        "total_mib": _int(m.group(5)),
        "ts": ts,
        "level": level,
    }


def _parse_banner_model(value: str):
    parts = [p.strip() for p in value.split("|")]
    out: Dict[str, Any] = {
        "model": (parts[0] or None) if parts else None,
        "dense": None,
        "expert": None,
        "kv": None,
    }
    for part in parts[1:]:
        m = re.match(r"^(dense|expert|kv)\s*[=:]?\s*(\S+)", part, re.I)
        if m:
            key = m.group(1).lower()
            if out.get(key) is None:
                out[key] = m.group(2)
    # also tolerate everything on one pipe-segment: "dense=int8 kv=seal2"
    for m in re.finditer(r"\b(dense|expert|kv)\s*[=:]\s*([^\s,|]+)", value, re.I):
        key = m.group(1).lower()
        if out.get(key) is None:
            out[key] = m.group(2)
    return out


def _parse_banner_gpu(value: str):
    ctx = None
    m = re.search(r"\|\s*([\d,]+)\s*tok\b", value, re.I) or re.search(
        r"([\d,]+)\s*tok\b", value, re.I
    )
    if m:
        ctx = _int(m.group(1))
    sm = None
    vram = None
    name = None
    m = re.search(
        r"\(\s*sm[_-]?(\d+)\s*(?:,\s*([\d.]+)\s*GB\s*)?\)", value, re.I
    )
    if m:
        sm = _int(m.group(1))
        vram = _num(m.group(2))
        name = value[: m.start()].strip()
    else:
        name = re.split(r"[|(]", value)[0].strip()
    return {
        "gpu": name or None,
        "sm": sm,
        "vram_gb": vram,
        "ctx": ctx,
    }


def _parse_banner_drafter(value: str):
    parts = [p.strip() for p in value.split("|")]
    name = parts[0] or None
    parking = None
    for part in parts:
        m = re.search(
            r"parking\s*[=:]?\s*([\d.]+)\s*(MiB|GiB|GB|MB)?", part, re.I
        )
        if m:
            parking = _num(m.group(1))
            unit = (m.group(2) or "GB").lower()
            if unit in ("mib", "mb") and parking is not None:
                parking = round(parking / 1024.0, 6)
            break
    return {"drafter": name, "parking_gb": parking}


def _parse_banner(body: str, ts: Optional[str], level: Optional[str]):
    """Returns a startup banner event, or None."""
    m = _BANNER_LABEL_RE.match(body)
    if not m:
        m = _BANNER_FAINT_RE.search(body)
        if not m:
            return None
    label = m.group(1).lower()
    value = (m.group(2) or "").strip()
    if not value:
        return None
    ev: Dict[str, Any] = {
        "kind": "startup",
        "what": "banner_" + label,
        "label": label,
        "raw": value,
        "ts": ts,
        "level": level,
    }
    if label == "model":
        ev.update(_parse_banner_model(value))
    elif label == "gpu":
        ev.update(_parse_banner_gpu(value))
    elif label == "drafter":
        ev.update(_parse_banner_drafter(value))
    elif label == "listen":
        ev["listen"] = value
    return ev


def _parse_ready(body: str, ts: Optional[str], level: Optional[str]):
    m = _READY_RE.search(body)
    if not m:
        return None
    low = body.lower()
    vm = _VERSION_RE.search(body)
    # Only the engine banner carries a version / the "sfumato" word; the suite's
    # own "engine ready in 8.6 s (pid ...)" log line is deliberately ignored.
    if not vm and "sfumato" not in low:
        return None
    return {
        "kind": "startup",
        "what": "ready",
        "ready_s": _num(m.group(1)),
        "version": vm.group(1) if vm else None,
        "ts": ts,
        "level": level,
    }


# ---------------------------------------------------------------------------
# Public: one line
# ---------------------------------------------------------------------------


def _parse_line(line: Any) -> Optional[Dict[str, Any]]:
    text = _as_text(line)
    if text is None:
        return None
    s = text.strip()
    if not s:
        return None
    if len(s) > _MAX_LINE:
        s = s[:_MAX_LINE]

    ts = None
    m = _TS_RE.match(s)
    if m:
        ts = m.group(0).strip().strip("[]").strip()
        s = s[m.end() :]

    level = None
    m = _LEVEL_RE.match(s)
    if m:
        level = _norm_level(m.group(1))
        s = s[m.end() :]

    tag = None
    m = _TAG_RE.match(s)
    if m:
        tag = m.group(1)
        s = m.group(2) or ""

    body = _strip_decor(s)
    if not body:
        return None

    # 1. tag lines: [seppia:perf] and friends
    if tag:
        tlow = tag.lower()
        if tlow in ("seppia:perf", "perf", "seppia.perf", "seppia_perf"):
            ev = _parse_perf(body, ts, tag)
            return ev
        return {
            "kind": "tag",
            "tag": tag,
            "msg": body.strip(),
            "ts": ts,
            "level": level,
        }

    # 2. warn / error
    if level in ("warn", "error"):
        return {"kind": "level", "level": level, "msg": body.strip(), "ts": ts}

    low = body.lower()
    try:
        # 3. per-request lines
        if _START_RE.match(body) and "id=" in body:
            ev = _parse_request_start(body, ts, level)
            if ev:
                return ev
        if _CHAT_RE.match(body) and "id=" in body:
            ev = _parse_request_done(body, ts, level)
            if ev:
                return ev
        if _REQ_RE.match(body) and "id=" in body:
            ev = _parse_summary(body, ts, level)
            if ev:
                return ev

        # 4. startup lines
        ev = _parse_drafter_loaded(body, ts, level)
        if ev:
            return ev
        ev = _parse_kv_grow(body, ts, level)
        if ev:
            return ev
        if "ready" in low and _READY_RE.search(body):
            ev = _parse_ready(body, ts, level)
            if ev:
                return ev
        ev = _parse_banner(body, ts, level)
        if ev:
            return ev
    except (TypeError, ValueError, IndexError, KeyError, AttributeError, OverflowError):
        return None
    return None


def parse_line(line: str) -> Optional[Dict[str, Any]]:
    """Parse one raw engine log line into an event dict, or ``None``.

    Never raises.  See ``LOG-TELEMETRY.md`` for every event shape.
    """
    try:
        return _parse_line(line)
    except Exception:  # belt and braces: parsing must never take the app down
        return None


def parse_lines(lines: Iterable[str]) -> List[Dict[str, Any]]:
    """All non-``None`` events from an iterable of raw lines (str or bytes)."""
    out: List[Dict[str, Any]] = []
    try:
        iterator = iter(lines)
    except TypeError:
        return out
    for line in iterator:
        ev = parse_line(line)
        if ev is not None:
            out.append(ev)
    return out


# ---------------------------------------------------------------------------
# Public: startup block
# ---------------------------------------------------------------------------


def _empty_banner() -> Dict[str, Any]:
    return {
        "model": None,
        "dense": None,
        "expert": None,
        "kv": None,
        "gpu": None,
        "sm": None,
        "vram_gb": None,
        "ctx": None,
        "drafter": None,
        "parking_gb": None,
        "listen": None,
    }


def _empty_drafter() -> Dict[str, Any]:
    return {
        "kind": None,
        "layers": None,
        "block": None,
        "ring": None,
        "format": None,
        "draft_ws_mib": None,
        "commit_ws_mib": None,
        "scratch_mib": None,
        "heap_mib": None,
    }


def _empty_kv_grow() -> Dict[str, Any]:
    return {
        "mapped_tokens": None,
        "max_tokens": None,
        "mapped_mib": None,
        "total_mib": None,
    }


def parse_startup(lines: Iterable[str]) -> Dict[str, Any]:
    """Walk the startup section and return banner/drafter/kv-grow/ready info.

    Always returns the same shape; missing pieces are ``None`` (the nested
    dicts themselves are never ``None``, so callers can index safely).
    Later lines win (a log can hold more than one boot).
    """
    banner = _empty_banner()
    drafter = _empty_drafter()
    kv_grow = _empty_kv_grow()
    ready_s: Optional[float] = None

    for ev in parse_lines(lines):
        if ev.get("kind") != "startup":
            continue
        what = ev.get("what")
        if what == "ready":
            if ev.get("ready_s") is not None:
                ready_s = ev["ready_s"]
        elif what == "drafter_loaded":
            drafter["kind"] = ev.get("name")
            for key in ("layers", "block", "ring", "format", "draft_ws_mib",
                        "commit_ws_mib", "scratch_mib", "heap_mib"):
                val = ev.get(key)
                if val is not None:
                    drafter[key] = val
        elif what == "kv_grow":
            for key in ("mapped_tokens", "max_tokens", "mapped_mib", "total_mib"):
                val = ev.get(key)
                if val is not None:
                    kv_grow[key] = val
        elif what == "banner_model":
            for key in ("model", "dense", "expert", "kv"):
                val = ev.get(key)
                if val is not None:
                    banner[key] = val
        elif what == "banner_gpu":
            for key in ("gpu", "sm", "vram_gb", "ctx"):
                val = ev.get(key)
                if val is not None:
                    banner[key] = val
        elif what == "banner_drafter":
            for key in ("drafter", "parking_gb"):
                val = ev.get(key)
                if val is not None:
                    banner[key] = val
        elif what == "banner_listen":
            if ev.get("listen"):
                banner["listen"] = ev["listen"]

    return {
        "ready_s": ready_s,
        "banner": banner,
        "drafter": drafter,
        "kv_grow": kv_grow,
    }


# ---------------------------------------------------------------------------
# Public: per-request records
# ---------------------------------------------------------------------------


_RECORD_KEYS = (
    "ts",
    "id",
    "prompt",
    "completion",
    "finish",
    "queued_s",
    "ttft_s",
    "tok_s",
    "accept_per_round",
    "prefill_s",
    "decode_s",
    "total_s",
    "reuse",
    "reused",
    "prefilled",
    "generated",
)

#: perf -> record field mapping (perf keys with a different record name)
_PERF_TO_RECORD = (
    ("accept_per_round", "accept_per_round"),
    ("prefill_s", "prefill_s"),
    ("decode_s", "decode_s"),
    ("total_s", "total_s"),
    ("reuse", "reuse"),
    ("reused", "reused"),
    ("prefilled", "prefilled"),
    ("generated", "generated"),
)


def _new_record(rid: str) -> Dict[str, Any]:
    return {key: None for key in _RECORD_KEYS} | {"id": rid}


def parse_requests(lines: Iterable[str]) -> List[Dict[str, Any]]:
    """Merge request_start / request_done / perf / summary into finished records.

    * records are keyed by request id and returned in first-seen order;
    * a record is "finished" when a ``chat`` line or a ``request`` (summary)
      line was seen for it -- a lone ``start`` (in-flight request, or a log
      truncated before completion) is not reported;
    * a ``[seppia:perf]`` line carries **no id** in the engine's output, so it
      is attached by adjacency: the newest ``chat`` record that does not have
      perf data yet, else the most recently **started** request id (``chat``
      lines trail the next request's ``start`` by one, so they must never
      move that pointer);
    * missing ``start``, interleaved requests and duplicated perf lines are all
      tolerated; values are last-wins, ``ttft_s`` keeps the ``chat`` value.
    """
    records: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    finished: set = set()
    last_started: Optional[str] = None   # only `start` moves this pointer
    last_done: Optional[str] = None

    def rec(rid: str) -> Dict[str, Any]:
        r = records.get(rid)
        if r is None:
            r = _new_record(rid)
            records[rid] = r
            order.append(rid)
        return r

    for ev in parse_lines(lines):
        kind = ev.get("kind")

        if kind == "request_start":
            rid = ev.get("id")
            if not rid:
                continue
            r = rec(rid)
            if r["prompt"] is None and ev.get("prompt") is not None:
                r["prompt"] = ev.get("prompt")
            if r["ts"] is None and ev.get("ts") is not None:
                r["ts"] = ev.get("ts")
            last_started = rid

        elif kind == "request_done":
            rid = ev.get("id")
            if not rid:
                continue
            r = rec(rid)
            for key in ("prompt", "completion", "finish", "queued_s", "ttft_s", "tok_s"):
                val = ev.get(key)
                if val is not None:
                    r[key] = val
            if r["ts"] is None and ev.get("ts") is not None:
                r["ts"] = ev.get("ts")
            finished.add(rid)
            last_done = rid              # NOT last_started: this line is emitted after the
                                         # next request has already started, so it must not
                                         # steal that request's perf line (off-by-one bug).

        elif kind == "summary":
            rid = ev.get("id")
            if not rid:
                continue
            r = rec(rid)
            for key in ("reuse", "reused", "prefilled", "generated", "prefill_s", "decode_s"):
                val = ev.get(key)
                if val is not None:
                    r[key] = val
            if r["ts"] is None and ev.get("ts") is not None:
                r["ts"] = ev.get("ts")
            finished.add(rid)

        elif kind == "perf":
            rid = ev.get("id")
            if not rid:
                # adjacency: prefer the newest completed-but-perf-less record
                if last_done is not None:
                    cand = records.get(last_done)
                    if cand is not None and cand.get("accept_per_round") is None:
                        rid = last_done
                if not rid:
                    rid = last_started
            if not rid:
                continue
            r = rec(rid)
            for src, dst in _PERF_TO_RECORD:
                val = ev.get(src)
                if val is not None:
                    r[dst] = val
            if r["ttft_s"] is None and ev.get("ttft_s") is not None:
                r["ttft_s"] = ev.get("ttft_s")

    return [records[rid] for rid in order if rid in finished]


# ---------------------------------------------------------------------------
# Public: last-seen kernel flags
# ---------------------------------------------------------------------------


def perf_flags(events: Iterable[Any]) -> Dict[str, Any]:
    """The LAST seen kernel-flag dict, raw values plus boolean ``*_on`` helpers.

    Accepts event dicts (from :func:`parse_line`) and/or raw perf lines.
    With no perf line seen, every flag is ``None`` and every ``*_on`` is
    ``False`` (the shape is stable so a dashboard can always render it).
    """
    last: Optional[Dict[str, Any]] = None
    try:
        iterator = iter(events)
    except TypeError:
        iterator = iter(())
    for ev in iterator:
        if isinstance(ev, str):
            parsed = parse_line(ev)
            if parsed and parsed.get("kind") == "perf":
                last = parsed
        elif isinstance(ev, dict) and ev.get("kind") == "perf":
            last = ev

    out: Dict[str, Any] = {key: None for key in FLAG_KEYS}
    out["kv_format"] = None
    if last is not None:
        flags = last.get("flags") or {}
        if isinstance(flags, dict):
            for key, val in flags.items():
                if not isinstance(key, str):
                    continue
                key = key.lower()
                if key in ("id", "ts", "level", "tag"):
                    continue
                out[key] = val
        kvf = last.get("kv_format")
        if kvf is not None:
            out["kv_format"] = kvf
        elif isinstance(flags, dict) and flags.get("kv_format") is not None:
            out["kv_format"] = flags.get("kv_format")

    for key in [k for k in out if k != "kv_format"]:
        if not key.endswith("_on") and (key + "_on") not in out:
            out[key + "_on"] = _flag_on(out.get(key))
    return out


# ---------------------------------------------------------------------------
# Tiny CLI: python logparse.py <logfile> [...]
# ---------------------------------------------------------------------------

if __name__ == "__main__":  # pragma: no cover - manual inspection helper
    import json
    import sys

    for path in sys.argv[1:]:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.readlines()
        print("=" * 70)
        print(path)
        print("-- startup --")
        print(json.dumps(parse_startup(raw), indent=2))
        print("-- requests --")
        print(json.dumps(parse_requests(raw), indent=2))
        print("-- perf flags --")
        print(json.dumps(perf_flags(parse_lines(raw)), indent=2))
