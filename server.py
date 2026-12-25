#!/usr/bin/env python3
"""
Seppia Suite backend - single-file FastAPI app.

Owns:
  * the engine supervisor (start / readiness / stop / VRAM accounting)
  * launch-profile persistence (config/launcher_config.json, atomic writes)
  * model discovery (a models folder next to the engine, *.gguf shard grouping)
  * the dashboard API (/api/*) and a streaming chat proxy
  * static hosting of webui/

Run with:  python server.py     ->  http://127.0.0.1:8470
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import queue
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import psutil
import requests
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

# --------------------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent                   # ...\seppia_custom_suite
PROJECTS_DIR = BASE_DIR.parent                               # the folder the suite was dropped into


def _env_path(*names: str) -> Optional[Path]:
    """First non-empty environment variable among `names`, as a Path."""
    for name in names:
        value = os.environ.get(name)
        if value and value.strip():
            return Path(value.strip().strip('"').strip("'")).expanduser()
    return None


def _config_hint(key: str) -> Optional[Path]:
    """Read one top-level key straight from the config file.

    The engine path has to be known before the config subsystem has loaded (it validates and
    migrates the file), so this is a deliberately dumb peek that never raises.
    """
    try:
        raw = json.loads((BASE_DIR / "config" / "launcher_config.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    value = raw.get(key) if isinstance(raw, dict) else None
    if isinstance(value, str) and value.strip():
        return Path(value.strip().strip('"')).expanduser()
    return None


def _engine_candidates() -> List[Tuple[Path, str]]:
    """Where the official engine may live, in priority order, each with a human explanation.

    The suite is a companion app: it has to find an existing official install by itself instead
    of hard-coding somebody's drive letter. Override any time with SEPPIA_HOME / SEPPIA_ENGINE_EXE
    or the `seppia_home` / `engine_exe` keys in config/launcher_config.json.
    """
    out: List[Tuple[Path, str]] = []
    exe_env = _env_path("SEPPIA_ENGINE_EXE")
    if exe_env:
        out.append((exe_env, "env SEPPIA_ENGINE_EXE"))
    home_env = _env_path("SEPPIA_HOME", "SEPPIA_DIR", "SEPPIA_ROOT")
    if home_env:
        out.append((home_env / "win" / "bin" / "seppia.exe", "env SEPPIA_HOME (windows)"))
        out.append((home_env / "bin" / "seppia", "env SEPPIA_HOME (linux)"))
    for key, suffix in (("engine_exe", None), ("seppia_home", ("win", "bin", "seppia.exe")),
                        ("seppia_home", ("bin", "seppia"))):
        hinted = _config_hint(key)
        if hinted:
            out.append((hinted if suffix is None else hinted.joinpath(*suffix), f"config {key}"))
    # side by side: ...\seppia\seppia_custom_suite  ->  ...\seppia\win\bin\seppia.exe
    out.append((PROJECTS_DIR / "win" / "bin" / "seppia.exe", "folder next to the suite"))
    out.append((PROJECTS_DIR / "bin" / "seppia", "folder next to the suite"))
    # one level up: ...\seppia\<suite>\  ->  ...\seppia\seppia\win\bin\seppia.exe
    out.append((PROJECTS_DIR.parent / "seppia" / "win" / "bin" / "seppia.exe", "parent folder"))
    found = shutil.which("seppia.exe") or shutil.which("seppia")
    if found:
        out.append((Path(found), "PATH"))
    return out


def _models_candidates() -> List[Tuple[Path, str]]:
    """Where the *.gguf files may live, in priority order."""
    out: List[Tuple[Path, str]] = []
    env_models = _env_path("SEPPIA_MODELS", "SEPPIA_MODELS_ROOT")
    if env_models:
        out.append((env_models, "env SEPPIA_MODELS"))
    hinted = _config_hint("models_root")
    if hinted:
        out.append((hinted, "config models_root"))
    out.append((PROJECTS_DIR.parent / "Models", "folder next to the engine"))
    out.append((PROJECTS_DIR / "models", "inside the suite"))
    out.append((Path.home() / "Models", "home folder"))
    return out


def _resolve(candidates: List[Tuple[Path, str]]) -> Tuple[Path, str]:
    for path, source in candidates:
        try:
            if path.exists():
                return path, source
        except OSError:
            continue
    return candidates[0][0], "default (not found: set SEPPIA_HOME)"


ENGINE_EXE, ENGINE_SOURCE = _resolve(_engine_candidates())
ENGINE_DIR = ENGINE_EXE.parent
MODELS_ROOT, MODELS_SOURCE = _resolve(_models_candidates())

CONFIG_DIR = BASE_DIR / "config"
PROFILES_DIR = CONFIG_DIR / "profiles"
LOGS_DIR = BASE_DIR / "logs"
WEBUI_DIR = BASE_DIR / "webui"
CONFIG_FILE = CONFIG_DIR / "launcher_config.json"
CONFIG_BAK = CONFIG_DIR / "launcher_config.json.bak"
SUITE_LOG = LOGS_DIR / "suite.log"
TELEMETRY_HISTORY = BASE_DIR / "telemetry_minmax_history.json"

# Optional sibling modules (CONTRACT-3). The suite must keep booting when one of them is missing
# — e.g. a half-copied tree — so both imports are guarded and degrade to inert behaviour.
try:
    from lifecycle import EngineJob, ShutdownGuard, UiHeartbeat     # noqa: F401
    _HAVE_LIFECYCLE = True
except Exception:                                                   # pragma: no cover
    EngineJob = ShutdownGuard = UiHeartbeat = None                  # type: ignore
    _HAVE_LIFECYCLE = False

try:
    from minmax import MinMax                                       # noqa: F401
    _HAVE_MINMAX = True
except Exception:                                                   # pragma: no cover
    MinMax = None                                                   # type: ignore
    _HAVE_MINMAX = False

SUITE_HOST = "127.0.0.1"
SUITE_PORT = 8470
SCHEMA_VERSION = 2          # v2 = CONTRACT-2 telemetry + launch fields

RING_MAX = 2000            # in-memory engine log lines
READY_TIMEOUT_S = 180      # engine readiness budget
VRAM_FREE_TARGET_MIB = 20000
VRAM_WAIT_S = 30
GPU_CACHE_TTL = 1.0        # a 2 s UI poll must not hammer nvidia-smi
MODELS_CACHE_TTL = 10.0

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# --------------------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------------------

LOG = logging.getLogger("suite")


def setup_logging() -> None:
    for d in (CONFIG_DIR, PROFILES_DIR, LOGS_DIR):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    LOG.setLevel(logging.INFO)
    if LOG.handlers:
        return
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    try:
        if SUITE_LOG.exists() and SUITE_LOG.stat().st_size > 5 * 1024 * 1024:
            os.replace(SUITE_LOG, SUITE_LOG.with_suffix(".log.1"))
        fh = logging.FileHandler(SUITE_LOG, encoding="utf-8")
        fh.setFormatter(fmt)
        LOG.addHandler(fh)
    except OSError:
        pass
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    LOG.addHandler(sh)


def prune_engine_logs(keep: int = 40) -> None:
    """Keep the newest `keep` engine-*.log files (they grow without bound otherwise)."""
    try:
        files = sorted(LOGS_DIR.glob("engine-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    for old in files[keep:]:
        try:
            old.unlink()
        except OSError:
            pass


# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------

def now_hms() -> str:
    t = datetime.now()
    return t.strftime("%H:%M:%S.") + f"{t.microsecond // 1000:03d}"


def iso_now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def atomic_write_json(path: Path, obj: Any) -> None:
    """Write JSON atomically: tmp -> fsync -> os.replace. UTF-8 without BOM, indent=2."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
    tmp = path.parent / (path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    if path.exists():
        try:
            shutil.copy2(path, path.parent / (path.name + ".bak"))
        except OSError:
            pass
    os.replace(tmp, path)


def read_json(path: Path) -> Optional[Any]:
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def slugify(s: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", str(s or "")).strip("-").lower()
    return s or "item"


def as_int(v: Any, default: Optional[int] = None) -> Optional[int]:
    try:
        if v is None or v == "":
            return default
        return int(v)
    except (TypeError, ValueError):
        return default


SHARD_RE = re.compile(r"^(?P<base>.+)-(?P<idx>\d{5})-of-(?P<total>\d{5})$")


def strip_shard_suffix(stem: str) -> str:
    m = SHARD_RE.match(stem)
    return m.group("base") if m else stem


def model_display_name(path: str) -> str:
    try:
        return strip_shard_suffix(Path(path).stem)
    except (TypeError, ValueError):
        return str(path)


# --------------------------------------------------------------------------------------
# nvidia-smi + system sampling (cached 1 s)
# --------------------------------------------------------------------------------------

_GPU_LOCK = threading.Lock()
_GPU_CACHE: Dict[str, Any] = {"t": 0.0, "data": None}
_CPU_NAME: Optional[str] = None

# Extended nvidia-smi surface: (state key, nvidia-smi field). The installed driver decides
# which of these exist, so we probe once with a single comma query and drop whatever it
# rejects. An unsupported field is null in the state, never guessed.
NV_FIELDS: List[Tuple[str, str]] = [
    ("name", "name"),
    ("vram_used_mib", "memory.used"),
    ("vram_total_mib", "memory.total"),
    ("util_pct", "utilization.gpu"),
    ("temp_c", "temperature.gpu"),
    ("power_w", "power.draw"),
    ("power_limit_w", "power.limit"),
    ("clocks_sm_mhz", "clocks.current.sm"),
    ("clocks_mem_mhz", "clocks.current.memory"),
    ("fan_pct", "fan.speed"),
    ("throttle", "clocks_throttle_reasons.active"),
    ("pcie_gen", "pcie.link.gen.current"),
    ("pcie_width", "pcie.link.width.current"),
    # rated link capability: NVML downclocks *_current to Gen1 at idle, so the headline
    # figure must come from *_max or the dashboard reads "Gen1 x16" whenever the GPU rests.
    ("pcie_gen_max", "pcie.link.gen.max"),
    ("pcie_width_max", "pcie.link.width.max"),
]
NV_REQUIRED = ("name", "memory.used", "memory.total")

# NVML clocks_throttle_reasons.active bitmask -> (bit index, reason name)
THROTTLE_BITS: List[Tuple[int, str]] = [
    (0, "gpu_idle"), (1, "app_clocks"), (2, "sw_power_cap"), (3, "hw_slowdown"),
    (4, "sync_boost"), (5, "sw_thermal"), (6, "hw_thermal"), (7, "hw_power_brake"),
    (8, "display_clock"),
]

_NV_PROBE: Dict[str, Any] = {"fields": None, "tried": False}
_NV_LOCK = threading.Lock()


def _num(s: Any) -> Optional[float]:
    txt = str(s).strip() if s is not None else ""
    if not txt or txt.upper().startswith("N/A") or txt.lower() == "none":
        return None
    try:
        return float(txt)
    except (TypeError, ValueError):
        return None


def _nv_int(v: Any) -> Optional[int]:
    n = _num(v)
    return None if n is None else int(round(n))


def _nv_run(args: List[str], timeout: float = 5.0) -> Optional[subprocess.CompletedProcess]:
    """One nvidia-smi call: no console window, never raise on cp1253 console bytes."""
    try:
        return subprocess.run(["nvidia-smi", *args], capture_output=True, text=True,
                              timeout=timeout, errors="replace",
                              creationflags=CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        return None


def nv_supported_fields() -> List[str]:
    """nvidia-smi fields this driver accepts (probed once per process, then cached)."""
    if _NV_PROBE["fields"] is not None:
        return list(_NV_PROBE["fields"])
    with _NV_LOCK:
        if _NV_PROBE["fields"] is not None:
            return list(_NV_PROBE["fields"])
        if _NV_PROBE["tried"]:
            return []
        _NV_PROBE["tried"] = True
        fields = [f for _, f in NV_FIELDS]
        while fields:
            r = _nv_run(["--query-gpu=" + ",".join(fields), "--format=csv,noheader,nounits"])
            if r is None:
                fields = []
                break
            if r.returncode == 0 and (r.stdout or "").strip():
                _NV_PROBE["fields"] = list(fields)
                LOG.info("nvidia-smi fields accepted: %s", ",".join(fields))
                return list(fields)
            blob = (r.stdout or "") + " " + (r.stderr or "")
            bad = next((f for f in fields if f in blob and f not in NV_REQUIRED), None)
            if bad is None:
                droppable = [f for f in fields if f not in NV_REQUIRED]
                if not droppable:
                    fields = []
                    break
                bad = droppable[-1]
            LOG.warning("nvidia-smi rejected field %r - dropping it", bad)
            fields = [f for f in fields if f != bad]
        _NV_PROBE["fields"] = list(fields)
        if not fields:
            LOG.warning("nvidia-smi exposes no queryable fields on this host")
        return list(fields)


def decode_throttle(raw: Any) -> Tuple[Optional[str], Optional[str]]:
    """clocks_throttle_reasons.active hex bitmask -> ("gpu_idle, sw_power_cap", "0x...")."""
    if raw is None:
        return None, None
    s = str(raw).strip().strip("[]").strip()
    if not s or s.upper().startswith("N/A") or "not supported" in s.lower():
        return None, None
    try:
        mask = int(s, 16) if s.lower().startswith("0x") else int(s, 0)
    except ValueError:
        return s, None                      # driver already answered with words: pass through
    names = [n for bit, n in THROTTLE_BITS if mask & (1 << bit)]
    known = 0
    for bit, _ in THROTTLE_BITS:
        known |= 1 << bit
    extra = mask & ~known
    if extra:
        names.append(f"0x{extra:x}")
    return (", ".join(names) if names else "none"), s


def _nv_procs(limit: int = 24) -> List[Dict[str, Any]]:
    """--query-compute-apps=pid,process_name,used_memory -> [{pid,name,vram_mib}]."""
    r = _nv_run(["--query-compute-apps=pid,process_name,used_memory",
                 "--format=csv,noheader,nounits"], timeout=4.0)
    if r is None or r.returncode != 0:
        return []
    procs: List[Dict[str, Any]] = []
    for line in (r.stdout or "").replace("\r", "").split("\n"):
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        used = parts[-1]
        procs.append({"pid": pid,
                      "name": ",".join(parts[1:-1]),
                      "vram_mib": None if used.upper().startswith("N/A") else _nv_int(used)})
        if len(procs) >= limit:
            break
    # WDDM reports [N/A] memory for every process; when *some* row has a real number,
    # the null-memory rows are desktop noise and get dropped.
    measured = [p for p in procs if p.get("vram_mib")]
    return measured if measured else procs


def _read_gpu() -> Optional[Dict[str, Any]]:
    fields = nv_supported_fields()
    if not fields:
        return None
    r = _nv_run(["--query-gpu=" + ",".join(fields), "--format=csv,noheader,nounits"])
    if r is None or r.returncode != 0:
        return None
    lines = [ln for ln in (r.stdout or "").replace("\r", "").split("\n") if ln.strip()]
    if not lines:
        return None
    raw = [p.strip() for p in lines[0].split(",")]
    extra = len(raw) - len(fields)
    if extra > 0:                           # the GPU name itself contained commas
        raw = [", ".join(raw[:1 + extra])] + raw[1 + extra:]
    if len(raw) != len(fields):
        return None
    row = dict(zip(fields, raw))

    out: Dict[str, Any] = {}
    for key, field in NV_FIELDS:
        if field not in row:
            out[key] = None
            continue
        val = row[field]
        if key == "name":
            out[key] = val or None
        elif key == "throttle":
            thr, mask = decode_throttle(val)
            out["throttle"] = thr
            out["throttle_mask"] = mask
            out["throttle_reasons"] = [n for n in (thr or "").split(", ")
                                       if n and n != "none"]
        elif key in ("vram_used_mib", "vram_total_mib", "util_pct", "temp_c",
                     "fan_pct", "pcie_gen", "pcie_width", "pcie_gen_max", "pcie_width_max"):
            out[key] = _nv_int(val)
        else:
            n = _num(val)
            out[key] = None if n is None else round(n, 1)
    out.setdefault("throttle", None)
    out.setdefault("throttle_mask", None)
    out.setdefault("throttle_reasons", [])
    out["procs"] = _nv_procs()
    out["sampled_at"] = iso_now()
    return out


def gpu_sample(max_age: float = GPU_CACHE_TTL) -> Optional[Dict[str, Any]]:
    """One nvidia-smi reading, cached `max_age` seconds so UI polling stays cheap."""
    with _GPU_LOCK:
        cached = _GPU_CACHE["data"]
        if cached is not None and (time.time() - _GPU_CACHE["t"]) <= max_age:
            return cached
        try:
            data = _read_gpu()
        except Exception as exc:            # never let a driver quirk kill a poll
            LOG.warning("nvidia-smi sample failed: %s", exc)
            data = None
        _GPU_CACHE["data"] = data
        _GPU_CACHE["t"] = time.time()
        return data


def free_vram_mib(fresh: bool = True) -> Optional[int]:
    s = gpu_sample(max_age=0.0 if fresh else GPU_CACHE_TTL)
    if not s or s.get("vram_total_mib") is None or s.get("vram_used_mib") is None:
        return None
    return int(s["vram_total_mib"] - s["vram_used_mib"])


def cpu_name() -> str:
    global _CPU_NAME
    if _CPU_NAME:
        return _CPU_NAME
    name = ""
    if os.name == "nt":
        try:  # readable CPU name even while the engine is down
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
                name = str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
        except Exception:
            name = ""
    if not name:
        try:
            name = platform.uname().processor or ""
        except Exception:
            name = ""
    if not name or name in ("x86_64", "AMD64"):
        name = os.environ.get("PROCESSOR_IDENTIFIER") or name or "CPU"
    _CPU_NAME = name
    return name


def system_sample() -> Dict[str, Any]:
    try:
        vm = psutil.virtual_memory()
        try:
            sw = psutil.swap_memory()
        except Exception:
            sw = None
        return {
            "cpu_name": cpu_name(),
            "cpu_pct": round(psutil.cpu_percent(interval=None), 1),
            "ram_used_bytes": int(vm.total - vm.available),
            "ram_total_bytes": int(vm.total),
            "swap_used_bytes": int(sw.used) if sw is not None else None,
            "swap_total_bytes": int(sw.total) if sw is not None else None,
        }
    except Exception:
        return {"cpu_name": cpu_name(), "cpu_pct": 0.0, "ram_used_bytes": 0,
                "ram_total_bytes": 0, "swap_used_bytes": None, "swap_total_bytes": None}


def gpu_state_from_smi() -> Dict[str, Any]:
    s = gpu_sample() or {}
    used = s.get("vram_used_mib")
    total = s.get("vram_total_mib")

    def b(mib):
        return None if mib is None else int(mib) * 1024 * 1024

    return {
        "name": s.get("name"),
        "vram_used_bytes": b(used),
        "vram_total_bytes": b(total),
        "util_pct": s.get("util_pct", 0),
        "temp_c": s.get("temp_c"),
        "power_w": s.get("power_w"),
        "power_limit_w": s.get("power_limit_w"),
        # ---- extended NVML surface (null when the driver does not report it) ----
        "clocks_sm_mhz": s.get("clocks_sm_mhz"),
        "clocks_mem_mhz": s.get("clocks_mem_mhz"),
        "fan_pct": s.get("fan_pct"),
        "throttle": s.get("throttle"),
        "throttle_mask": s.get("throttle_mask"),
        "throttle_reasons": s.get("throttle_reasons") or [],
        "pcie_gen": s.get("pcie_gen"),
        "pcie_width": s.get("pcie_width"),
        "pcie_gen_max": s.get("pcie_gen_max"),
        "pcie_width_max": s.get("pcie_width_max"),
        "procs": s.get("procs") or [],
    }


# --------------------------------------------------------------------------------------
# Model discovery
# --------------------------------------------------------------------------------------

_MODELS_LOCK = threading.Lock()
_MODELS_CACHE: Dict[str, Any] = {"t": 0.0, "data": None}

# mmproj-* = vision tower sidecar, imatrix-* = quant calibration matrix, mtp-* = MTP drafter
# head. None of them is a loadable base model, so they never become a "model" entry.
SIDECAR_PREFIXES = ("mmproj-", "imatrix-", "mtp-")


def scan_models(force: bool = False) -> List[Dict[str, Any]]:
    with _MODELS_LOCK:
        if (not force and _MODELS_CACHE["data"] is not None
                and (time.time() - _MODELS_CACHE["t"]) < MODELS_CACHE_TTL):
            return _MODELS_CACHE["data"]

    found: List[Dict[str, Any]] = []
    root = MODELS_ROOT
    if root.is_dir():
        entries: Dict[str, Dict[str, Any]] = {}   # abs path -> {size, base, ...}
        for dirpath, dirnames, filenames in os.walk(root):
            try:
                depth = len(Path(dirpath).relative_to(root).parts)
            except ValueError:
                depth = 0
            if depth >= 4:
                dirnames[:] = []
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for fn in filenames:
                if not fn.lower().endswith(".gguf"):
                    continue
                low = fn.lower()
                if low.startswith(SIDECAR_PREFIXES):
                    continue
                full = Path(dirpath) / fn
                try:
                    size = full.stat().st_size
                except OSError:
                    continue
                entries[str(full)] = {"size": size, "path": full}

        # group shards: "<base>-00001-of-00002.gguf" + "<base>-00002-of-00002.gguf"
        heads: Dict[str, Dict[str, Any]] = {}
        for p, info in entries.items():
            stem = Path(p).stem
            m = SHARD_RE.match(stem)
            if m:
                if int(m.group("idx")) != 1:
                    continue
                key = str(Path(p).parent / m.group("base"))
                heads[key] = {"path": p, "shards": 0, "bytes": 0}
            else:
                key = str(Path(p).with_suffix(""))
                heads[key] = {"path": p, "shards": 1, "bytes": info["size"]}

        for p, info in entries.items():
            stem = Path(p).stem
            m = SHARD_RE.match(stem)
            if not m:
                continue
            key = str(Path(p).parent / m.group("base"))
            if key in heads:
                heads[key]["shards"] += 1
                heads[key]["bytes"] += info["size"]

        used_ids: Dict[str, int] = {}
        for key, h in heads.items():
            p = Path(h["path"])
            base = strip_shard_suffix(p.stem)
            mid = slugify(base)
            if mid in used_ids:
                used_ids[mid] += 1
                mid = f"{mid}-{used_ids[mid]}"
            else:
                used_ids[mid] = 1

            drafters: List[str] = []
            for d in (p.parent, p.parent.parent):
                try:
                    if not d.is_dir():
                        continue
                    for child in d.iterdir():
                        if child.is_dir() and "dflash2" in child.name.lower():
                            drafters.append(child.as_posix())
                except OSError:
                    continue
            # de-duplicate, keep order
            seen = set()
            drafters = [x for x in drafters if not (x in seen or seen.add(x))]

            found.append({
                "id": mid,
                "name": base,
                "path": p.as_posix(),
                "gguf_bytes": int(h["bytes"]),
                "shards": max(1, int(h["shards"])),
                "drafters": drafters,
                "heretic": "heretic" in p.as_posix().lower(),
            })

    found.sort(key=lambda m: m["name"].lower())
    with _MODELS_LOCK:
        _MODELS_CACHE["data"] = found
        _MODELS_CACHE["t"] = time.time()
    return found


# --------------------------------------------------------------------------------------
# Launch config schema + persistence
# --------------------------------------------------------------------------------------

LAUNCH_DEFAULTS: Dict[str, Any] = {
    "id": "default",
    "name": "Default",
    "model_path": "",
    "drafter": "dflash2",
    "drafter_path": None,
    "quant": {"kv": "seal2"},
    "ctx": 32768,
    "max_model_len": None,
    "host": "127.0.0.1",
    "port": 8013,
    "embed_host": True,
    "kv_grow": True,
    "vram_budget": None,
    "vision": "auto",
    "device": 0,
    "log_level": "INFO",
    "no_banner": False,        # keep the banner: it carries the "ready in <n> s" line
    "api_key": None,
    "extra_args": [],
    "env": {},
    "auto_open_dashboard": True,
    "minimize_launcher": True,
    # ---- CONTRACT-2 launch fields -------------------------------------------------
    "engine_profile": "3090",   # --profile : auto|3090|4090|5090|none
    "prefill_chunk": None,      # --prefill-chunk N
    "min_confidence": None,     # --min-confidence F  (0..1)
    "draft_tokens": None,       # --draft-tokens N    (1..16)
    "moe_host_mb": None,        # --moe-host-mb  "auto"|MiB|"off"
    "max_queue": 4,             # --max-queue N
    "kv_host_budget": None,     # --kv-host-budget "auto"|"8gb"
    "kv_disk": None,            # --kv-disk off|auto|DIR
    "kv_disk_budget": None,     # --kv-disk-budget SIZE
    # ---- schema 4: sampling + language guard (CONTRACT-4) --------------------------
    # None everywhere = "do not pass the flag": the engine falls back to the GGUF's
    # general.sampling.* metadata (Qwen4 ships temperature=1.0, top_p=0.95, top_k=20).
    "temperature": None,        # --temperature F        [0, 2]
    "top_p": None,              # --top-p F              (0, 1]
    "top_k": None,              # --top-k N              0 = off
    "min_p": None,              # --min-p F              [0, 1]
    "presence_penalty": None,   # --presence-penalty F   [-2, 2]
    "frequency_penalty": None,  # --frequency-penalty F  [-2, 2]
    "repeat_penalty": None,     # --repeat-penalty F     > 0, 1 = off
    "repeat_last_n": None,      # --repeat-last-n N      -1 prompt+gen, 0 all gen, >0 window
    "enable_thinking": None,    # None = client decides; True/False = default injected by /api/chat
    "system_prompt": None,      # /api/chat adds it as the system message when the request has none
    "language_guard_filter": None,  # CONTRACT-5: /api/chat strips stray CJK/Cyrillic chars from Greek replies
}

# Keys added by CONTRACT-2: an existing config file gains these without touching anything
# the user already set (log_level included - we never silently upgrade INFO to DEBUG).
V2_LAUNCH_KEYS: Dict[str, Any] = {
    "engine_profile": "3090",
    "prefill_chunk": None,
    "min_confidence": None,
    "draft_tokens": None,
    "moe_host_mb": None,
    "max_queue": 4,
    "kv_host_budget": None,
    "kv_disk": None,
    "kv_disk_budget": None,
}

CONFIG_LOCK = threading.RLock()


def _opt_float(v: Any, lo: float, hi: float, nd: int = 3, open_lo: bool = False) -> Optional[float]:
    """None/''/bool/NaN -> None; otherwise clamp into [lo, hi] and round (CONTRACT-4)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str) and not v.strip():
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:                                   # NaN
        return None
    step = 10.0 ** (-nd)
    if open_lo and f <= lo:
        f = lo + step
    f = max(lo, min(hi, f))
    return round(f, nd)


def _opt_int(v: Any, lo: int, hi: int) -> Optional[int]:
    """None/''/bool/NaN -> None; otherwise round and clamp into [lo, hi] (CONTRACT-4)."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, str) and not v.strip():
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f:
        return None
    return max(lo, min(hi, int(round(f))))


def _opt_bool(v: Any) -> Optional[bool]:
    """True/False/'on'/'off'/'true'/'false'/'1'/'0' -> bool; anything else -> None."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("on", "true", "1", "yes"): return True
        if s in ("off", "false", "0", "no"): return False
    return None


def _opt_text(v: Any, limit: int = 8000) -> Optional[str]:
    if not isinstance(v, str):
        return None
    s = v.strip()
    return s[:limit] if s else None


def normalize_launch(raw: Optional[Dict[str, Any]], pid: Optional[str] = None) -> Dict[str, Any]:
    """Defaults as a code-side dict; unknown keys survive (a newer/older preset still loads)."""
    out = dict(LAUNCH_DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            out[k] = v
    if pid:
        out["id"] = pid
    if not isinstance(out.get("quant"), (dict, str)):
        out["quant"] = {"kv": "seal2"}
    if not isinstance(out.get("extra_args"), list):
        out["extra_args"] = []
    if not isinstance(out.get("env"), dict):
        out["env"] = {}
    out["port"] = as_int(out.get("port"), 8013) or 8013
    out["ctx"] = as_int(out.get("ctx"), 32768) or 32768
    out["device"] = as_int(out.get("device"), 0)
    out["vram_budget"] = out.get("vram_budget") or None
    out["drafter_path"] = out.get("drafter_path") or None
    out["api_key"] = out.get("api_key") or None

    # ---- CONTRACT-2 launch fields (coerced, never invented) ------------------------
    prof = out.get("engine_profile")
    out["engine_profile"] = str(prof).strip().lower() if isinstance(prof, str) and prof.strip() else None
    pre = as_int(out.get("prefill_chunk"), None)
    out["prefill_chunk"] = pre if pre and pre > 0 else None
    mc = out.get("min_confidence")
    try:
        mc = None if mc in (None, "", "auto") else float(mc)
    except (TypeError, ValueError):
        mc = None
    out["min_confidence"] = None if mc is None else max(0.0, min(1.0, round(mc, 4)))
    dt = as_int(out.get("draft_tokens"), None)
    out["draft_tokens"] = None if dt is None else max(1, min(16, dt))
    mq = as_int(out.get("max_queue"), 4)
    out["max_queue"] = max(0, min(64, mq if mq is not None else 4))
    moe = out.get("moe_host_mb")
    if isinstance(moe, str):
        moe = moe.strip() or None
    out["moe_host_mb"] = moe
    out["kv_host_budget"] = out.get("kv_host_budget") or None
    out["kv_disk"] = out.get("kv_disk") or None
    out["kv_disk_budget"] = out.get("kv_disk_budget") or None

    # ---- schema 4: sampling + language guard (CONTRACT-4) ---------------------------
    out["temperature"] = _opt_float(out.get("temperature"), 0.0, 2.0, 2)
    out["top_p"] = _opt_float(out.get("top_p"), 0.0, 1.0, 3, open_lo=True)
    out["top_k"] = _opt_int(out.get("top_k"), 0, 1000000)
    out["min_p"] = _opt_float(out.get("min_p"), 0.0, 1.0, 3)
    out["presence_penalty"] = _opt_float(out.get("presence_penalty"), -2.0, 2.0, 3)
    out["frequency_penalty"] = _opt_float(out.get("frequency_penalty"), -2.0, 2.0, 3)
    out["repeat_penalty"] = _opt_float(out.get("repeat_penalty"), 0.0, 10.0, 3, open_lo=True)
    out["repeat_last_n"] = _opt_int(out.get("repeat_last_n"), -1, 1000000)
    out["enable_thinking"] = _opt_bool(out.get("enable_thinking"))
    out["system_prompt"] = _opt_text(out.get("system_prompt"))
    out["language_guard_filter"] = _opt_bool(out.get("language_guard_filter"))
    return out


def quant_arg(quant: Any) -> str:
    """{'dense': 'int8', 'kv': 'seal2'} -> 'dense=int8,kv=seal2' (stable component order)."""
    if isinstance(quant, str):
        return quant.strip()
    if not isinstance(quant, dict):
        return ""
    order = ["dense", "exl3_dense", "expert", "draft", "kv", "vision"]
    parts = []
    for k in order:
        v = quant.get(k)
        if v not in (None, "", False):
            parts.append(f"{k}={v}")
    for k, v in quant.items():
        if k not in order and v not in (None, "", False):
            parts.append(f"{k}={v}")
    return ",".join(parts)


def _fmt_size(v: Any) -> str:
    if isinstance(v, bool) or v is None:
        return ""
    if isinstance(v, (int, float)):
        # numeric budgets are GB (the engine spells them '22gb'); strings are verbatim
        return f"{v:g}gb"
    return str(v).strip()


def build_argv(cfg: Dict[str, Any]) -> List[str]:
    argv: List[str] = [str(ENGINE_EXE), "serve", str(cfg.get("model_path") or "")]
    q = quant_arg(cfg.get("quant"))
    if q:
        argv += ["--quant", q]
    ctx = cfg.get("ctx")
    if ctx not in (None, "", "auto"):
        argv += ["--ctx", str(as_int(ctx, 8192))]
    if cfg.get("max_model_len") not in (None, "", "auto"):
        argv += ["--max-model-len", str(as_int(cfg["max_model_len"], 0) or "")]
    if cfg.get("drafter"):
        argv += ["--drafter", str(cfg["drafter"])]
    if cfg.get("drafter_path"):
        argv += ["--drafter-path", str(cfg["drafter_path"])]
    if cfg.get("host"):
        argv += ["--host", str(cfg["host"])]
    if cfg.get("port"):
        argv += ["--port", str(as_int(cfg["port"], 8013))]

    embed = cfg.get("embed_host")
    if embed is True:
        argv += ["--embed-host"]
    elif embed is False:
        argv += ["--no-embed-host"]
    elif isinstance(embed, str) and embed.strip():
        argv += ["--embed-host", embed.strip()]

    grow = cfg.get("kv_grow")
    if grow is True:
        argv += ["--kv-grow", "on"]
    elif grow is False:
        argv += ["--no-kv-grow"]
    elif isinstance(grow, str) and grow.strip():
        argv += ["--kv-grow", grow.strip()]

    if cfg.get("vram_budget") not in (None, ""):
        size = _fmt_size(cfg["vram_budget"])
        if size:
            argv += ["--vram-budget", size]

    vision = cfg.get("vision")
    if vision is True:
        argv += ["--vision", "on"]
    elif vision is False:
        argv += ["--no-vision"]
    elif isinstance(vision, str) and vision.strip():
        argv += ["--vision", vision.strip()]

    dev = cfg.get("device")
    if dev is not None and dev != "":
        d = as_int(dev, None)
        if d is not None:
            argv += ["--device", str(d)]

    # ---- CONTRACT-2 launch fields -------------------------------------------------
    profile = cfg.get("engine_profile")
    if isinstance(profile, str) and profile.strip():
        argv += ["--profile", profile.strip().lower()]
    pre_chunk = as_int(cfg.get("prefill_chunk"), None)
    if pre_chunk:
        argv += ["--prefill-chunk", str(pre_chunk)]
    mconf = cfg.get("min_confidence")
    if mconf not in (None, ""):
        try:
            argv += ["--min-confidence", f"{float(mconf):g}"]
        except (TypeError, ValueError):
            pass
    draft_tokens = as_int(cfg.get("draft_tokens"), None)
    if draft_tokens:
        argv += ["--draft-tokens", str(draft_tokens)]
    moe = cfg.get("moe_host_mb")
    if moe not in (None, "", False):
        if isinstance(moe, bool):
            pass
        elif isinstance(moe, (int, float)):
            argv += ["--moe-host-mb", str(int(moe))]
        elif str(moe).strip():
            argv += ["--moe-host-mb", str(moe).strip()]
    kv_host = cfg.get("kv_host_budget")
    if kv_host not in (None, "", False):
        if isinstance(kv_host, bool):
            pass
        elif isinstance(kv_host, (int, float)):
            argv += ["--kv-host-budget", f"{kv_host:g}gb"]
        elif str(kv_host).strip():
            argv += ["--kv-host-budget", str(kv_host).strip()]
    kv_disk = cfg.get("kv_disk")
    if kv_disk not in (None, "", False):
        if isinstance(kv_disk, bool):
            pass
        elif str(kv_disk).strip():
            argv += ["--kv-disk", str(kv_disk).strip()]
    kv_disk_budget = cfg.get("kv_disk_budget")
    if kv_disk_budget not in (None, "", False):
        if isinstance(kv_disk_budget, (int, float)) and not isinstance(kv_disk_budget, bool):
            argv += ["--kv-disk-budget", f"{kv_disk_budget:g}gb"]
        elif isinstance(kv_disk_budget, str) and kv_disk_budget.strip():
            argv += ["--kv-disk-budget", kv_disk_budget.strip()]
    max_queue = as_int(cfg.get("max_queue"), None)
    if max_queue is not None and max_queue >= 0:
        argv += ["--max-queue", str(max_queue)]

    # ---- schema 4: sampling defaults (CONTRACT-4) ----------------------------------
    # Only flags whose value is set are emitted, so a profile with none of them is
    # byte-identical to what the launcher produced before this section existed.
    for key, flag in (("temperature", "--temperature"), ("top_p", "--top-p"),
                      ("min_p", "--min-p"), ("presence_penalty", "--presence-penalty"),
                      ("frequency_penalty", "--frequency-penalty"),
                      ("repeat_penalty", "--repeat-penalty")):
        val = cfg.get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            argv += [flag, f"{float(val):g}"]
        except (TypeError, ValueError):
            pass
    for key, flag in (("top_k", "--top-k"), ("repeat_last_n", "--repeat-last-n")):
        iv = as_int(cfg.get(key), None)
        if iv is not None:
            argv += [flag, str(iv)]

    if cfg.get("log_level"):
        argv += ["--log-level", str(cfg["log_level"])]
    if cfg.get("no_banner"):
        argv += ["--no-banner"]
    if cfg.get("api_key"):
        argv += ["--api-key", str(cfg["api_key"])]

    for extra in (cfg.get("extra_args") or []):
        if extra is None or str(extra) == "":
            continue
        argv.append(str(extra))
    return argv


def default_ui() -> Dict[str, Any]:
    return {
        "theme": "dark",
        "sidebar_collapsed": False,
        "last_tab": "profiles",
        # CONTRACT-3: closing the dashboard (X) or quitting the launcher stops the engine so the
        # ~21 GiB of VRAM/RAM go back to the desktop instead of an orphaned supervisor holding it.
        "stop_engine_on_exit": True,     # master switch for every close path
        "stop_on_close_force": False,    # False = let an in-flight reply finish first (bounded wait)
        "close_grace_s": 20,             # how long a lost dashboard heartbeat waits before stopping
    }



def _seed_config() -> Dict[str, Any]:
    """First-run defaults built from the models actually on disk."""
    models = scan_models(force=True)
    stock = None
    heretic = None
    for m in models:
        low = m["path"].lower()
        if heretic is None and "heretic" in low and "swift" in low:
            heretic = m
        if stock is None and "qwen4" in low and "heretic" not in low:
            stock = m
    if heretic is None:
        heretic = next((m for m in models if m["heretic"]), None)
    if stock is None:
        stock = next((m for m in models if not m["heretic"]), None)
    any_drafter = next((d for m in models for d in m.get("drafters", [])), None)

    def drafter_for(m):
        if m and m.get("drafters"):
            return m["drafters"][0]
        return any_drafter

    profiles = []
    if heretic:
        cfg = normalize_launch({
            "id": "default",
            "name": "Qwen4 262K DFlash2",
            "model_path": heretic["path"],
            "drafter": "dflash2",
            "drafter_path": drafter_for(heretic),
            "quant": {"dense": "int8", "kv": "seal2"},
            "ctx": 262144,
            "host": "127.0.0.1",
            "port": 8014,
            "embed_host": True,
            "kv_grow": True,
            "vram_budget": None,
            "vision": "auto",
            "device": 0,
            "log_level": "DEBUG",        # per-request lines appear at INFO too; DEBUG just adds more
            "engine_profile": "3090",   # tested serving profile for this machine
            "prefill_chunk": 2048,
            "min_confidence": 0.8,
            "max_queue": 4,
            "extra_args": [],
        }, "default")
        cfg["created"] = iso_now()
        cfg["updated"] = cfg["created"]
        cfg["last_launched"] = None
        cfg["launch_count"] = 0
        profiles.append(cfg)
    if stock:
        cfg = normalize_launch({
            "id": "stock-32k",
            "name": "Stock 32K",
            "model_path": stock["path"],
            "drafter": "dflash2",
            "drafter_path": drafter_for(stock),
            "quant": {"kv": "seal2"},
            "ctx": 32768,
            "host": "127.0.0.1",
            "port": 8013,
            "embed_host": True,
            "kv_grow": True,
            "vram_budget": None,
            "vision": "auto",
            "device": 0,
            "log_level": "DEBUG",        # per-request lines appear at INFO too; DEBUG just adds more
            "engine_profile": "3090",
            "prefill_chunk": 2048,
            "max_queue": 4,
            "extra_args": [],
        }, "stock-32k")
        cfg["created"] = iso_now()
        cfg["updated"] = cfg["created"]
        cfg["last_launched"] = None
        cfg["launch_count"] = 0
        profiles.append(cfg)

    default_id = profiles[0]["id"] if profiles else None
    return {
        "schema_version": SCHEMA_VERSION,
        "server": {"host": SUITE_HOST, "port": SUITE_PORT},
        "profiles": profiles,
        "default_profile_id": default_id,
        "ui": default_ui(),
    }


_CONFIG_MIGRATED_LOGGED = False


def _normalize_config(cfg: Optional[Dict[str, Any]], seed_if_empty: bool = True) -> Dict[str, Any]:
    global _CONFIG_MIGRATED_LOGGED
    if not isinstance(cfg, dict):
        return _seed_config() if seed_if_empty else _empty_config()
    cfg.setdefault("schema_version", SCHEMA_VERSION)
    server = cfg.get("server")
    if not isinstance(server, dict):
        server = {"host": SUITE_HOST, "port": SUITE_PORT}
    server.setdefault("host", SUITE_HOST)
    server["port"] = as_int(server.get("port"), SUITE_PORT)
    cfg["server"] = server
    ui = cfg.get("ui")
    if not isinstance(ui, dict):
        ui = default_ui()
    # schema-3 migration: close/cleanup switches. Existing choices are never overwritten.
    for key, val in default_ui().items():
        ui.setdefault(key, val)
    try:
        ui["close_grace_s"] = max(5, min(300, as_int(ui.get("close_grace_s"), 20)))
    except Exception:
        ui["close_grace_s"] = 20
    ui["stop_engine_on_exit"] = bool(ui.get("stop_engine_on_exit", True))
    ui["stop_on_close_force"] = bool(ui.get("stop_on_close_force", False))
    cfg["ui"] = ui
    profiles = cfg.get("profiles")
    if not isinstance(profiles, list):
        profiles = []
    clean = []
    for i, p in enumerate(profiles):
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or f"profile-{i + 1}")
        # migration to schema v2: add the CONTRACT-2 launch keys where the file predates
        # them. Values already present are never touched (no silent INFO -> DEBUG upgrade).
        added = [k for k in V2_LAUNCH_KEYS if k not in p]
        if "log_level" not in p:
            added.append("log_level")
        if added and not _CONFIG_MIGRATED_LOGGED:
            LOG.info("launcher config migrated to schema v2 for profile %s (+%s)",
                     pid, ",".join(added))
            _CONFIG_MIGRATED_LOGGED = True
        np = normalize_launch(p, pid)
        if "log_level" not in p:
            np["log_level"] = "DEBUG"
        np["name"] = str(p.get("name") or pid)
        np["updated"] = p.get("updated") or iso_now()
        np.setdefault("created", np["updated"])
        np.setdefault("last_launched", None)
        np.setdefault("launch_count", 0)
        clean.append(np)
    cfg["profiles"] = clean
    ids = [p["id"] for p in clean]
    if cfg.get("default_profile_id") not in ids:
        cfg["default_profile_id"] = ids[0] if ids else None
    return cfg


def _empty_config() -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "server": {"host": SUITE_HOST, "port": SUITE_PORT},
        "profiles": [],
        "default_profile_id": None,
        "ui": default_ui(),
    }


def load_config(force_seed: bool = True) -> Dict[str, Any]:
    """Read fresh from disk on every call; seed on first run; fall back to .bak on corruption."""
    with CONFIG_LOCK:
        raw = read_json(CONFIG_FILE)
        if raw is None:
            bak = read_json(CONFIG_BAK)
            if bak is not None:
                LOG.warning("launcher_config.json unreadable, recovered from .bak")
                raw = bak
            elif CONFIG_FILE.exists():
                LOG.warning("launcher_config.json unreadable, reseeding defaults")
        if raw is None:
            if not force_seed:
                return _empty_config()
            cfg = _seed_config()
            try:
                save_config(cfg, _already_locked=True)
                LOG.info("seeded launcher_config.json with %d profile(s)", len(cfg["profiles"]))
            except OSError as exc:
                LOG.error("could not write launcher config: %s", exc)
            return cfg
        return _normalize_config(raw)


def save_config(cfg: Dict[str, Any], _already_locked: bool = False) -> Dict[str, Any]:
    def _do():
        cfg["schema_version"] = SCHEMA_VERSION
        atomic_write_json(CONFIG_FILE, cfg)
        # mirror each profile to config/profiles/<id>.json (read-only export, CONTRACT layout)
        keep = set()
        for p in cfg.get("profiles", []):
            name = f"{p['id']}.json"
            keep.add(name)
            try:
                atomic_write_json(PROFILES_DIR / name, p)
            except OSError as exc:
                LOG.warning("profile mirror write failed (%s): %s", name, exc)
        try:
            for f in PROFILES_DIR.glob("*.json"):
                if f.name.endswith(".example.json"):
                    continue  # committed templates, not mirrored profiles
                if f.name not in keep:
                    f.unlink()
            for f in PROFILES_DIR.glob("*.json.bak"):
                if f.name.endswith(".example.json.bak"):
                    continue
                if f.name[:-4] not in keep:
                    f.unlink()
        except OSError:
            pass

    if _already_locked:
        _do()
        return cfg
    with CONFIG_LOCK:
        _do()
        return cfg


def find_profile(cfg: Dict[str, Any], pid: Optional[str]) -> Optional[Dict[str, Any]]:
    if not pid:
        return None
    for p in cfg.get("profiles", []):
        if p.get("id") == pid:
            return p
    return None


def default_profile(cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    p = find_profile(cfg, cfg.get("default_profile_id"))
    if p:
        return p
    profs = cfg.get("profiles") or []
    return profs[0] if profs else None


# --------------------------------------------------------------------------------------
# logparse (optional module, owned by the log-parser agent - imported defensively)
# --------------------------------------------------------------------------------------

try:                                    # pragma: no cover - optional dependency
    import logparse                      # type: ignore
except Exception as _lp_exc:             # a broken/missing parser must never break the suite
    logparse = None
    _LOGPARSE_IMPORT_ERROR: Optional[str] = f"{type(_lp_exc).__name__}: {_lp_exc}"
else:
    _LOGPARSE_IMPORT_ERROR = None


# --------------------------------------------------------------------------------------
# Incremental engine-log statistics (DEBUG per-request telemetry)
# --------------------------------------------------------------------------------------

LOG_PREFIX_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2}\.\d{3})\]\s*(?:\[(\w+)\]\s*)?(.*)$")
DRAFTER_RE = re.compile(
    r"(?P<kind>[A-Za-z0-9_]+):\s+loaded\s+(?P<layers>\d+)\s+layers,\s*block=(?P<block>\d+),\s*"
    r"ring=(?P<ring>\d+),\s*format=(?P<format>[A-Za-z0-9_]+),\s*"
    r"draft_ws=(?P<draft_ws>[\d.]+)\s*MiB,\s*commit_ws=(?P<commit_ws>[\d.]+)\s*MiB,\s*"
    r"scratch=(?P<scratch>[\d.]+)\s*MiB,\s*heap=(?P<heap>[\d.]+)\s*MiB")
KVGROW_RE = re.compile(
    r"kv-grow VMM\s+(?P<mapped>\d+)/(?P<total>\d+)\s+tokens mapped\s*"
    r"\((?P<used>\d+)/(?P<budget>\d+)\s*MiB\)")
READY_RE = re.compile(r"ready in\s+(?P<secs>[\d.]+)\s*s")
VERSION_RE = re.compile(r"seppia v(?P<ver>[\d.]+)")
BANNER_MODEL_RE = re.compile(r"model\s+(?P<id>\S+)\s*\|\s*(?P<rest>.+)$")
BANNER_GPU_RE = re.compile(r"gpu\s+(?P<name>.+?)\s*\(sm_(?P<sm>\d+),\s*(?P<gb>[\d.]+)\s*GB\)\s*\|\s*(?P<tok>[\d,]+)\s*tok")
BANNER_DRAFTER_RE = re.compile(r"drafter\s+(?P<name>.+?)\s*\|\s*parking\s+(?P<gb>[\d.]+)\s*GB")
REQ_START_RE = re.compile(r"^start id=(?P<id>\S+)\s+prompt=(?P<prompt>\d+)")
REQ_PERF_RE = re.compile(r"^\[seppia:perf\]\s*(?P<body>.+)$")
REQ_DONE_RE = re.compile(r"^request id=(?P<id>\S+)\s*(?P<body>.*)$")
REQ_CHAT_RE = re.compile(r"^chat id=(?P<id>\S+)\s*(?P<body>.*)$")
KV_RE = re.compile(r"(\w+)=([^\s]+)")
FLAG_RE = re.compile(r"(\w+)=(ON(?:\([^)]*\))?|OFF(?:\([^)]*\))?|N/A)")


def _f(v: Any) -> Optional[float]:
    return _num(v)


def _i(v: Any) -> Optional[int]:
    n = _num(v)
    return None if n is None else int(round(n))


EMPTY_DRAFTER: Dict[str, Any] = {
    "kind": None, "layers": None, "block": None, "ring": None, "format": None,
    "draft_ws_mib": None, "commit_ws_mib": None, "scratch_mib": None, "heap_mib": None,
    "min_confidence": None,
}


class LogWatcher:
    """Tail the engine log with a byte offset and reduce it to startup + per-request stats.

    Never re-reads the whole file on a poll: it keeps `offset` and only consumes the bytes
    that appeared since the previous pass (capped per pass so a poll cannot block).
    """

    MAX_READ = 256 * 1024        # bytes per refresh
    MAX_STARTUP_SCAN = 512 * 1024
    MAX_TAIL_SCAN = 256 * 1024   # bytes re-parsed when looking up one request id

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    # ---- lifecycle ------------------------------------------------------------
    def reset(self, path: Optional[Path] = None) -> None:
        with self._lock:
            self.path: Optional[Path] = Path(path) if path else None
            self.offset = 0
            self.startup_done = False
            self.last_t = 0.0
            self.lines_seen = 0
            self.last: Optional[Dict[str, Any]] = None
            self.flags: Dict[str, Any] = {}
            self.errors = 0
            self.warns = 0
            self.count = 0
            self.drafter = dict(EMPTY_DRAFTER)
            self.kv_grow = {"grow_mapped_tokens": None, "grow_mapped_total_tokens": None,
                            "grow_mapped_bytes": None, "grow_budget_bytes": None}
            self.banner: Dict[str, Any] = {}
            self._req: Dict[str, Any] = {}
            self._saw_ready = False
            self._last_perf_t = 0.0
            self._logparse_seen = 0

    def attach(self, path: Optional[Path]) -> None:
        self.reset(path)

    # ---- reading --------------------------------------------------------------
    def refresh(self, ready: bool = False, max_age: float = 1.0, force: bool = False) -> None:
        with self._lock:
            path = self.path
            if path is None:
                return
            now = time.time()
            if not force and (now - self.last_t) < max_age:
                return
            self.last_t = now
            try:
                size = path.stat().st_size
            except OSError:
                return
            if size < self.offset:                  # truncated or replaced
                self.offset = 0
                self.startup_done = False
            if self.offset == 0 and size > 4 * self.MAX_READ:
                self.offset = max(0, size - 2 * self.MAX_READ)   # never walk a huge old log
            if size == self.offset:
                if ready and not self.startup_done:
                    self._startup_pass()
                return
            try:
                with open(path, "rb") as f:
                    f.seek(self.offset)
                    blob = f.read(self.MAX_READ)
            except OSError:
                return
            cut = blob.rfind(b"\n")
            if cut < 0:
                return                              # no complete line yet
            chunk, consumed = blob[:cut + 1], cut + 1
            for line in chunk.decode("utf-8", "replace").split("\n"):
                self._feed(line)
            self.offset += consumed
            if ready and not self.startup_done:
                self._startup_pass()

    def _startup_pass(self) -> None:
        """One-off scan of the launch log head once the engine reports ready."""
        path = self.path
        self.startup_done = True
        if path is None:
            return
        try:
            with open(path, "rb") as f:
                head = f.read(self.MAX_STARTUP_SCAN)
        except OSError:
            return
        raw = head.decode("utf-8", "replace").split("\n")
        for line in raw:
            self._feed_startup(self._strip_prefix(line))
        if logparse is not None:
            try:
                self._merge_startup(logparse.parse_startup(raw))
            except Exception as exc:
                LOG.warning("logparse.parse_startup failed: %s", exc)

    @staticmethod
    def _strip_prefix(line: str) -> str:
        line = line.rstrip("\r\n")
        m = LOG_PREFIX_RE.match(line)
        if m:
            return m.group(3).strip()
        return line.strip()

    # ---- line handling --------------------------------------------------------
    def _feed(self, raw_line: str) -> None:
        line = raw_line.rstrip("\r\n")
        if not line.strip() or line.startswith("# "):
            return
        self.lines_seen += 1
        lvl = ""
        m = LOG_PREFIX_RE.match(line)
        if m:
            lvl, line = (m.group(2) or "").lower(), m.group(3)
        line = line.strip()
        if not line:
            return
        low = line.lower()
        if lvl == "error" or low.startswith("error") or "[error]" in low:
            self.errors += 1
        elif lvl == "warn" or low.startswith("warn") or "[warn]" in low:
            self.warns += 1

        self._feed_startup(line)
        if logparse is not None:
            try:
                ev = logparse.parse_line(line)
            except Exception:
                ev = None
            if isinstance(ev, dict) and self._apply_event(ev):
                return
        self._feed_request(line)

    def _feed_startup(self, line: str) -> bool:
        hit = False
        m = DRAFTER_RE.search(line)
        if m:
            self.drafter = {
                "kind": m.group("kind"),
                "layers": int(m.group("layers")),
                "block": int(m.group("block")),
                "ring": int(m.group("ring")),
                "format": m.group("format"),
                "draft_ws_mib": float(m.group("draft_ws")),
                "commit_ws_mib": float(m.group("commit_ws")),
                "scratch_mib": float(m.group("scratch")),
                "heap_mib": float(m.group("heap")),
                "min_confidence": self.drafter.get("min_confidence"),
            }
            hit = True
        m = KVGROW_RE.search(line)
        if m:
            mib = 1024 * 1024
            self.kv_grow = {
                "grow_mapped_tokens": int(m.group("mapped")),
                "grow_mapped_total_tokens": int(m.group("total")),
                "grow_mapped_bytes": int(m.group("used")) * mib,
                "grow_budget_bytes": int(m.group("budget")) * mib,
            }
            hit = True
        m = VERSION_RE.search(line)
        if m:
            self.banner["version"] = m.group("ver")
            hit = True
        if "ready in" in line:
            m = READY_RE.search(line)
            if m:
                self.banner["ready_s"] = float(m.group("secs"))
                self._saw_ready = True
                hit = True
        m = BANNER_MODEL_RE.search(line)
        if m and "|" in m.group("rest"):
            self.banner["model"] = m.group("id")
            self.banner["model_detail"] = m.group("rest").strip()
            hit = True
        m = BANNER_GPU_RE.search(line)
        if m:
            self.banner["gpu"] = m.group("name").strip()
            self.banner["sm"] = int(m.group("sm"))
            self.banner["vram_gb"] = float(m.group("gb"))
            self.banner["ctx_tokens"] = _i(m.group("tok").replace(",", ""))
            hit = True
        m = BANNER_DRAFTER_RE.search(line)
        if m:
            self.banner["drafter_name"] = m.group("name").strip()
            self.banner["parking_gb"] = float(m.group("gb"))
            hit = True
        return hit

    def _feed_request(self, line: str) -> None:
        m = REQ_START_RE.match(line)
        if m:
            self._req = {"id": m.group("id"), "prompt_tokens": int(m.group("prompt")),
                         "started_wall": time.time()}
            return

        m = REQ_PERF_RE.match(line)
        if m:
            body = m.group("body")
            kv = dict(KV_RE.findall(body))
            flags: Dict[str, Any] = {}
            for key, val in FLAG_RE.findall(body):
                flags[key] = val
            if flags:
                self.flags = flags
            d = self._req if self._req else {"id": None}
            d.setdefault("id", None)
            if kv.get("accept"):
                accept = _f(str(kv["accept"]).split("/")[0])
                if accept is not None:
                    d["accept"] = round(accept, 3)
                    d["tokens_per_round"] = round(accept, 3)
            for src, dst in (("prefill", "prefill_s"), ("decode", "decode_s"),
                             ("ttft", "ttft_s"), ("total", "total_s")):
                if kv.get(src) is not None:
                    d[dst] = _f(str(kv[src]).rstrip("s"))
            if kv.get("prefilled") is not None:
                d["prefilled"] = _i(kv["prefilled"])
            if kv.get("generated") is not None:
                d["generated"] = _i(kv["generated"])
            if kv.get("reused") is not None:
                d["reused"] = _i(kv["reused"])
            if kv.get("reuse"):
                d["reuse"] = kv["reuse"]
            for key in ("kv_format", "park_tokens", "kv_reuse"):
                if kv.get(key) is not None:
                    d[key] = kv[key]
            self._req = d
            return

        m = REQ_DONE_RE.match(line)
        if m:
            rid, body = m.group("id"), m.group("body")
            kv = dict(KV_RE.findall(body))
            d = self._req if self._req.get("id") == rid else {"id": rid}
            for key in ("reuse", "kv_reuse"):
                if kv.get(key):
                    d[key] = kv[key]
            for key, dst in (("reused", "reused"), ("prefilled", "prefilled"),
                             ("generated", "generated")):
                if kv.get(key) is not None:
                    d[dst] = _i(kv[key])
            for key, dst in (("prefill_s", "prefill_s"), ("decode_s", "decode_s")):
                if kv.get(key) is not None:
                    d[dst] = _f(kv[key])
            if kv.get("park_tokens") is not None:
                d["park_tokens"] = _i(kv["park_tokens"])
            self._req = d
            return

        m = REQ_CHAT_RE.match(line)
        if m:
            rid, body = m.group("id"), m.group("body")
            kv = dict(KV_RE.findall(body))
            d = self._req if self._req.get("id") == rid else {}
            self._emit_row(rid, {
                "prompt_tokens": _i(kv.get("prompt")) if kv.get("prompt") is not None else d.get("prompt_tokens"),
                "generated_tokens": _i(kv.get("completion")) if kv.get("completion") is not None else d.get("generated"),
                "finish": kv.get("finish"),
                "queued_s": _f(kv.get("queued_s")),
                "ttft_s": _f(kv.get("ttft_s")) if kv.get("ttft_s") is not None else d.get("ttft_s"),
                "tok_s": _f(kv.get("tok_s")),
                "prefill_s": d.get("prefill_s"),
                "decode_s": d.get("decode_s"),
                "total_s": d.get("total_s"),
                "accept": d.get("accept"),
                "reuse": d.get("reuse") or kv.get("reuse"),
                "reused": d.get("reused"),
            })
            return

    def _apply_event(self, ev: Dict[str, Any]) -> bool:
        """Consume one logparse event. True = the line was request/perf telemetry."""
        kind = ev.get("kind")
        if kind == "request_start":
            self._req = {"id": ev.get("id"), "prompt_tokens": ev.get("prompt"),
                         "started_wall": time.time()}
            return True
        if kind == "perf":
            d = self._req if self._req else {"id": ev.get("id")}
            accept = ev.get("accept_per_round")
            if accept is not None:
                d["accept"] = round(float(accept), 3)
                d["tokens_per_round"] = d["accept"]
            for key in ("prefill_s", "decode_s", "ttft_s", "total_s"):
                if ev.get(key) is not None:
                    d[key] = round(float(ev[key]), 3)
            for key in ("reuse", "reused", "prefilled", "generated", "kv_format"):
                if ev.get(key) is not None:
                    d[key] = ev[key]
            self._req = d
            try:
                self.flags = logparse.perf_flags([ev])     # stable shape, raw + *_on
            except Exception:
                pass
            return True
        if kind == "summary":
            d = self._req if self._req.get("id") == ev.get("id") else dict(self._req or {})
            for key in ("reuse", "reused", "prefilled", "generated", "prefill_s", "decode_s"):
                if ev.get(key) is not None:
                    d[key] = ev[key]
            self._req = d
            return True
        if kind == "request_done":
            self._emit_row(ev.get("id"), {
                "prompt_tokens": ev.get("prompt") if ev.get("prompt") is not None
                else self._req.get("prompt_tokens"),
                "generated_tokens": ev.get("completion") if ev.get("completion") is not None
                else self._req.get("generated"),
                "finish": ev.get("finish"),
                "queued_s": ev.get("queued_s"),
                "ttft_s": ev.get("ttft_s") if ev.get("ttft_s") is not None
                else self._req.get("ttft_s"),
                "tok_s": ev.get("tok_s"),
                "prefill_s": self._req.get("prefill_s"),
                "decode_s": self._req.get("decode_s"),
                "total_s": self._req.get("total_s"),
                "accept": self._req.get("accept"),
                "reuse": self._req.get("reuse"),
                "reused": self._req.get("reused"),
            })
            return True
        if kind == "startup":
            what = ev.get("what")
            if what == "drafter_loaded":
                merged = dict(self.drafter)
                merged["kind"] = ev.get("name") or merged.get("kind")
                for key in ("layers", "block", "ring", "format", "draft_ws_mib",
                            "commit_ws_mib", "scratch_mib", "heap_mib"):
                    if ev.get(key) is not None:
                        merged[key] = ev[key]
                self.drafter = merged
            elif what == "kv_grow":
                mib = 1024 * 1024
                if ev.get("mapped_tokens") is not None:
                    self.kv_grow["grow_mapped_tokens"] = int(ev["mapped_tokens"])
                if ev.get("max_tokens") is not None:
                    self.kv_grow["grow_mapped_total_tokens"] = int(ev["max_tokens"])
                if ev.get("mapped_mib") is not None:
                    self.kv_grow["grow_mapped_bytes"] = int(float(ev["mapped_mib"]) * mib)
                if ev.get("total_mib") is not None:
                    self.kv_grow["grow_budget_bytes"] = int(float(ev["total_mib"]) * mib)
            elif what == "ready" and ev.get("ready_s") is not None:
                self.banner["ready_s"] = ev["ready_s"]
                self._saw_ready = True
            self._logparse_seen += 1
            return False                     # let the regex path keep the banner rich
        return False

    def _emit_row(self, rid: Optional[str], vals: Dict[str, Any]) -> None:
        row: Dict[str, Any] = {
            "id": rid,
            "prompt_tokens": vals.get("prompt_tokens"),
            "generated_tokens": vals.get("generated_tokens"),
            "finish": vals.get("finish"),
            "queued_s": vals.get("queued_s"),
            "ttft_s": vals.get("ttft_s"),
            "tok_s": vals.get("tok_s"),
            "prefill_s": vals.get("prefill_s"),
            "decode_s": vals.get("decode_s"),
            "total_s": vals.get("total_s"),
            "accept": vals.get("accept"),
            "tokens_per_round": vals.get("accept"),
            "reuse": vals.get("reuse"),
            "reused": vals.get("reused"),
            "kv_format": (self.flags or {}).get("kv_format"),
            "ts": iso_now(),
        }
        gen, acc = row.get("generated_tokens"), row.get("accept")
        if gen and acc:
            try:
                row["rounds"] = int(round(gen / float(acc)))
            except (TypeError, ValueError, ZeroDivisionError):
                row["rounds"] = None
        self.count += 1
        self.last = {k: v for k, v in row.items() if v is not None}
        self._last_perf_t = time.time()
        self._req = {}

    def _merge_startup(self, data: Dict[str, Any]) -> None:
        """Fold logparse.parse_startup() output in; our regex values win where present."""
        if not isinstance(data, dict):
            return
        drafter = data.get("drafter")
        if isinstance(drafter, dict):
            merged = dict(self.drafter)
            merged.update({k: v for k, v in drafter.items() if v is not None})
            self.drafter = merged
        kv = data.get("kv_grow")
        if isinstance(kv, dict):
            mib = 1024 * 1024
            for src, dst, scale in (("mapped_tokens", "grow_mapped_tokens", 1),
                                    ("max_tokens", "grow_mapped_total_tokens", 1),
                                    ("mapped_mib", "grow_mapped_bytes", mib),
                                    ("total_mib", "grow_budget_bytes", mib)):
                if kv.get(src) is not None and self.kv_grow.get(dst) is None:
                    self.kv_grow[dst] = int(float(kv[src]) * scale)
        banner = data.get("banner")
        if isinstance(banner, dict):
            for key, val in banner.items():
                if val is not None and self.banner.get(key) is None:
                    self.banner[key] = val
        if data.get("ready_s") is not None:
            self.banner.setdefault("ready_s", data["ready_s"])
            self._saw_ready = True
        self._logparse_seen += 1

    # ---- outputs --------------------------------------------------------------
    def best_tokens_per_round(self, max_age: float = 30.0) -> Optional[float]:
        """Most recent accept value, if it is recent enough to belong to this request."""
        with self._lock:
            if self.last and (time.time() - self._last_perf_t) <= max_age:
                val = self.last.get("tokens_per_round") or self.last.get("accept")
                if val is not None:
                    return round(float(val), 3)
        return None

    def latest_last(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return dict(self.last) if self.last else None

    def find_record(self, rid: Optional[str], timeout_s: float = 1.5) -> Optional[Dict[str, Any]]:
        """Exact per-request record from the log, matched by the engine's own request id.

        The log lines arrive a beat after the last SSE chunk, so this polls briefly; it is
        only ever called from the chat pump thread after the stream has ended. Matching on
        the id removes every adjacency heuristic (which shifted accept/queued by one request
        whenever a new one had already started before the previous line was flushed).
        """
        if logparse is None or not rid:
            return None
        deadline = time.time() + timeout_s
        while True:
            rec = self._scan_for(rid)
            if rec is not None or time.time() >= deadline:
                return rec
            time.sleep(0.15)

    def _scan_for(self, rid: str) -> Optional[Dict[str, Any]]:
        path = self.path
        if path is None:
            return None
        try:
            size = path.stat().st_size
            with open(path, "rb") as f:
                f.seek(max(0, size - self.MAX_TAIL_SCAN))
                blob = f.read()
        except OSError:
            return None
        raw = blob.decode("utf-8", "replace").split("\n")
        try:
            for rec in logparse.parse_requests(raw):
                if rec.get("id") == rid:
                    return rec
        except Exception as exc:
            LOG.warning("logparse.parse_requests failed: %s", exc)
        return None

    def recent_requests(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        """Every finished per-request record in the active engine log, oldest -> newest.

        This is the recovery source for REQUEST HISTORY / activity: it covers requests that
        bypassed the :8014 proxy (direct clients, e.g. the Hermes seppia-local provider)
        and it survives a suite restart, because it is re-parsed from the log file on every call.
        `limit=None` returns every record (used for true sequence numbering); a positive limit
        keeps only the newest N.
        """
        if logparse is None:
            return []
        path = self.path
        if path is None:
            return []
        try:
            size = path.stat().st_size
            with open(path, "rb") as f:
                f.seek(max(0, size - 8 * 1024 * 1024))   # a session log; 8 MiB tail is ample
                blob = f.read()
        except OSError:
            return []
        raw = blob.decode("utf-8", "replace").split("\n")
        try:
            recs = logparse.parse_requests(raw)
        except Exception as exc:
            LOG.warning("logparse.parse_requests failed: %s", exc)
            return []
        return recs[-limit:] if limit else recs

    def snapshot_drafter(self, min_confidence: Optional[float] = None) -> Dict[str, Any]:
        with self._lock:
            out = dict(self.drafter)
            out["min_confidence"] = out.get("min_confidence") if out.get("min_confidence") is not None else min_confidence
            return out

    def snapshot_kv(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self.kv_grow)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "last": dict(self.last) if self.last else None,
                "flags": dict(self.flags),
                "count": self.count,
                "errors": self.errors,
                "warns": self.warns,
                "lines": self.lines_seen,
                "log_file": str(self.path) if self.path else None,
                "banner": dict(self.banner),
                "parsed_by_logparse": self._logparse_seen,
            }


LOGWATCH = LogWatcher()


# --------------------------------------------------------------------------------------
# Session + history (computed by the suite from its own chat proxy, never by a client)
# --------------------------------------------------------------------------------------

HISTORY_MAX = 50
PCT_SAMPLES = 1000


def _percentile(values: List[float], p: float) -> Optional[float]:
    """Nearest-rank percentile over the collected samples; None below 2 samples."""
    n = len(values)
    if n < 2:
        return None
    ordered = sorted(values)
    k = max(1, math.ceil(p / 100.0 * n))
    return round(ordered[min(k, n) - 1], 3)


def _avg(values: List[float]) -> Optional[float]:
    vals = [v for v in values if isinstance(v, (int, float)) and math.isfinite(v)]
    if not vals:
        return None
    return round(sum(vals) / len(vals), 3)


class SessionTracker:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.reset()

    def reset(self, started_at: Optional[str] = None) -> None:
        with self._lock:
            self.started_at = started_at or iso_now()
            self.requests = 0
            self.errors = 0
            self.prompt_tokens = 0
            self.generated_tokens = 0
            self.total_s = 0.0
            self.decode: deque = deque(maxlen=PCT_SAMPLES)
            self.ttft: deque = deque(maxlen=PCT_SAMPLES)
            self.tpr: deque = deque(maxlen=PCT_SAMPLES)
            self.history: deque = deque(maxlen=HISTORY_MAX)
            self.seq = 0

    def record(self, row: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            self.seq += 1
            row = dict(row)
            row["seq"] = self.seq
            row.setdefault("ts", iso_now())
            self.history.append(row)
            self.requests += 1
            if row.get("finish") == "error":
                self.errors += 1
            self.prompt_tokens += int(row.get("prompt_tokens") or 0)
            self.generated_tokens += int(row.get("generated_tokens") or 0)
            self.total_s += float(row.get("duration_s") or 0.0)
            for field, bucket in (("decode_tok_s", self.decode), ("ttft_s", self.ttft),
                                  ("tokens_per_round", self.tpr)):
                val = row.get(field)
                if isinstance(val, (int, float)) and math.isfinite(val):
                    bucket.append(float(val))
            return row

    def history_list(self, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self.history)[::-1]        # newest first
        if limit is not None and limit > 0:
            return items[:limit]
        return items

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            dec, ttf, tpr = list(self.decode), list(self.ttft), list(self.tpr)
            return {
                "requests": self.requests,
                "errors": self.errors,
                "prompt_tokens": self.prompt_tokens,
                "generated_tokens": self.generated_tokens,
                "total_s": round(self.total_s, 3),
                "decode_avg": _avg(dec),
                "decode_p50": _percentile(dec, 50),
                "decode_p95": _percentile(dec, 95),
                "ttft_avg": _avg(ttf),
                "ttft_p50": _percentile(ttf, 50),
                "ttft_p95": _percentile(ttf, 95),
                "tokens_per_round_avg": _avg(tpr),
                "started_at": self.started_at,
                "samples": {"decode": len(dec), "ttft": len(ttf), "tpr": len(tpr)},
            }


SESSION = SessionTracker()


# --------------------------------------------------------------------------------------
# Engine supervisor
# --------------------------------------------------------------------------------------

LEVEL_RE = re.compile(r"^\[(\d{2}:\d{2}:\d{2}\.\d{3})\]\s*(?:\[(\w+)\]\s*)?(.*)$")


class EngineBusy(Exception):
    def __init__(self, pid: Optional[int]):
        super().__init__("engine already running")
        self.pid = pid


class EngineStartError(Exception):
    pass


class EngineSupervisor:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.proc: Optional[subprocess.Popen] = None
        self.pid: Optional[int] = None
        self.host = "127.0.0.1"
        self.port: Optional[int] = None
        self.api_key: Optional[str] = None
        self.config: Optional[Dict[str, Any]] = None
        self.argv: List[str] = []
        self.log_path: Optional[Path] = None
        self.started_at: Optional[datetime] = None
        self.ready = False
        self.ready_s: Optional[float] = None
        # Adopted-external-engine support: attached to an engine started outside this process.
        # `running()` stays False (we own no child), so stop-on-exit never kills it; only the
        # snapshot reflects it as live for the dashboard/telemetry.
        self.adopted = False
        self._adopt_probe: tuple = (0.0, False)
        self.last_error: Optional[str] = None
        self.ring: deque = deque(maxlen=RING_MAX)
        self._seq = 0
        self._ready_line = False
        self._exit_code: Optional[int] = None
        self._reader: Optional[threading.Thread] = None
        self._watcher: Optional[threading.Thread] = None
        self._stopping = False
        self._stats_lock = threading.Lock()
        self._stats_cache: Dict[str, Any] = {"t": 0.0, "data": None}
        self._models_lock = threading.Lock()
        self._models_cache: Dict[str, Any] = {"t": 0.0, "base": None, "info": {}}

    # ---- state ---------------------------------------------------------------
    def running(self) -> bool:
        p = self.proc
        return bool(p is not None and p.poll() is None)

    def adopt(self, host: str, port: int, log_path: Optional[Path] = None,
              api_key: Optional[str] = None, config: Optional[Dict[str, Any]] = None) -> bool:
        """Attach to an engine already running on `host:port` (started outside this process).

        We take NO ownership: self.proc stays None, so stop-on-exit / job-object cleanup will
        not kill an engine we didn't start. This restores LOG TELEMETRY and the log-derived
        REQUEST HISTORY / activity / session after a dashboard (:8470) restart.
        """
        with self._lock:
            self.adopted = True
            self.host = host
            self.port = port
            if api_key is not None:
                self.api_key = api_key
            if config is not None:
                self.config = config
            self.log_path = log_path
            self.started_at = datetime.now()
        if log_path is not None:
            try:
                LOGWATCH.attach(log_path)
            except Exception as exc:
                LOG.warning("adopt: log attach failed: %s", exc)
        try:
            SESSION.reset(iso_now())          # fresh in-memory session; log-derived history still recovers
        except Exception:
            pass
        return True

    def adopted_live(self) -> bool:
        """Cheap, cached liveness of an adopted external engine (does NOT make running() true)."""
        if not self.adopted:
            return False
        now = time.time()
        last_t, last_v = self._adopt_probe
        if now - last_t < 2.0:
            return last_v
        base = self._base()
        ok = False
        if base:
            try:
                ok = requests.get(f"{base}/health", timeout=1.0).status_code == 200
            except (requests.RequestException, ValueError):
                ok = False
        self._adopt_probe = (now, ok)
        return ok

    def log_tail(self, n: int = 20) -> str:
        with self._lock:
            items = list(self.ring)[-n:]
        return "\n".join(e["msg"] for e in items)

    def logs_tail(self, n: int) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(self.ring)
        return items[-n:] if n > 0 else []

    def logs_since(self, seq: int) -> List[Dict[str, Any]]:
        with self._lock:
            return [e for e in self.ring if e["seq"] > seq]

    def _append(self, line: str) -> None:
        line = line.rstrip("\r\n")
        if not line.strip():
            return
        m = LEVEL_RE.match(line)
        if m:
            t, lvl, msg = m.group(1), (m.group(2) or "info").lower(), m.group(3).strip()
        else:
            t, lvl, msg = now_hms(), "info", line.strip()
            low = msg.lower()
            if "error" in low and lvl == "info":
                lvl = "error"
            elif "warn" in low:
                lvl = "warn"
        with self._lock:
            self._seq += 1
            entry = {"seq": self._seq, "time": t, "level": lvl, "msg": msg}
            self.ring.append(entry)
            if "ready in" in msg.lower():
                self._ready_line = True

    # ---- engine HTTP ---------------------------------------------------------
    def _base(self) -> Optional[str]:
        with self._lock:
            host, port = self.host, self.port
        if not port:
            return None
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return f"http://{host}:{port}"

    def _headers(self) -> Dict[str, str]:
        key = self.api_key
        return {"Authorization": f"Bearer {key}"} if key else {}

    def health(self) -> Optional[Dict[str, Any]]:
        base = self._base()
        if not base:
            return None
        try:
            r = requests.get(f"{base}/health", timeout=1.5)
            if r.status_code == 200:
                return r.json()
        except (requests.RequestException, ValueError):
            return None
        return None

    def stats(self, max_age: float = 0.5) -> Optional[Dict[str, Any]]:
        """Engine /v1/stats, cached `max_age` s so a 2 s UI poll cannot pile up calls."""
        with self._stats_lock:
            cached = self._stats_cache["data"]
            if cached is not None and (time.time() - self._stats_cache["t"]) <= max_age:
                return cached
        base = self._base()
        data: Optional[Dict[str, Any]] = None
        if base:
            try:
                r = requests.get(f"{base}/v1/stats", headers=self._headers(), timeout=2.0)
                if r.status_code == 200:
                    data = r.json()
            except (requests.RequestException, ValueError):
                data = None
        with self._stats_lock:
            self._stats_cache["data"] = data
            self._stats_cache["t"] = time.time()
        return data

    def engine_logs(self) -> List[Dict[str, Any]]:
        base = self._base()
        if not base:
            return []
        try:
            r = requests.get(f"{base}/v1/logs", headers=self._headers(), timeout=2.0)
            if r.status_code == 200:
                data = r.json()
                logs = data.get("logs") if isinstance(data, dict) else None
                if isinstance(logs, list):
                    return [x for x in logs if isinstance(x, dict)]
        except (requests.RequestException, ValueError):
            return []
        return []

    def model_id(self) -> Optional[str]:
        """Model id as served, from /health (open) - no auth needed."""
        h = self.health()
        if h and h.get("model"):
            return str(h["model"])
        return None

    def model_info(self, max_age: float = 10.0) -> Dict[str, Any]:
        """{id, max_model_len, modalities} from /v1/models, cached per endpoint."""
        base = self._base()
        if not base:
            return {}
        with self._models_lock:
            c = self._models_cache
            if c.get("base") == base and c.get("info") and (time.time() - c["t"]) <= max_age:
                return dict(c["info"])
        info: Dict[str, Any] = {}
        try:
            r = requests.get(f"{base}/v1/models", headers=self._headers(), timeout=2.0)
            if r.status_code == 200:
                data = (r.json() or {}).get("data") or []
                if data and isinstance(data[0], dict):
                    m = data[0]
                    info = {
                        "id": m.get("id"),
                        "max_model_len": m.get("max_model_len"),
                        "modalities": m.get("input_modalities") or m.get("modalities"),
                    }
        except (requests.RequestException, ValueError, TypeError):
            info = {}
        if info:
            with self._models_lock:
                self._models_cache = {"t": time.time(), "base": base, "info": dict(info)}
        return info

    # ---- lifecycle -----------------------------------------------------------
    def _reset_state(self) -> None:
        with self._lock:
            self.proc = None
            self.pid = None
            self.ready = False
            self.ready_s = None
            self.started_at = None
            self._ready_line = False
            self._seq = 0
            self.ring.clear()
            self._exit_code = None

    def start(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        cfg = normalize_launch(cfg)
        model_path = Path(str(cfg.get("model_path") or ""))
        if not str(cfg.get("model_path") or "").strip():
            raise EngineStartError("no model path in the launch config")
        if not model_path.exists():
            raise EngineStartError(f"model not found at {model_path}")
        if not ENGINE_EXE.exists():
            raise EngineStartError(
                f"seppia.exe not found at {ENGINE_EXE} (found via: {ENGINE_SOURCE}). "
                "Install the official release and either put this suite next to it, or set "
                "SEPPIA_HOME / the `seppia_home` key in config/launcher_config.json.")

        with self._lock:
            if self.running():
                raise EngineBusy(self.pid)
            host = str(cfg.get("host") or "127.0.0.1")
            port = as_int(cfg.get("port"), 8013) or 8013

            # refuse to start onto a port that something else already answers on
            try:
                with socket.create_connection((host if host not in ("0.0.0.0", "::") else "127.0.0.1", port),
                                              timeout=0.4):
                    raise EngineStartError(f"port {port} is already in use - choose another port")
            except (OSError, socket.timeout):
                pass

            argv = build_argv(cfg)
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            log_path = LOGS_DIR / f"engine-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"

            env = {k: v for k, v in os.environ.items() if not k.upper().startswith("SEPPIA_")}
            for k, v in (cfg.get("env") or {}).items():
                env[str(k)] = str(v)

            self._reset_state()
            self._stopping = False
            self.last_error = None
            self.config = cfg
            self.argv = argv
            self.host = host
            self.port = port
            self.api_key = cfg.get("api_key") or None
            self.log_path = log_path
            try:
                with open(log_path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(f"# seppia suite engine log  {iso_now()}\n")
                    f.write(f"# profile   {cfg.get('id')} / {cfg.get('name')}\n")
                    f.write(f"# exe       {ENGINE_EXE}\n")
                    f.write(f"# cwd       {ENGINE_DIR}\n")
                    f.write(f"# listen    {host}:{port}\n")
                    f.write(f"# argv      {subprocess.list2cmdline(argv)}\n")
                    if cfg.get("env"):
                        f.write(f"# env       {json.dumps(cfg['env'])}\n")
                    f.write("# --- engine output ---\n")
            except OSError as exc:
                LOG.warning("cannot write engine log %s: %s", log_path, exc)

            LOG.info("engine start: profile=%s port=%s model=%s", cfg.get("id"), port, model_path.name)
            LOG.info("engine argv: %s", subprocess.list2cmdline(argv))
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=str(ENGINE_DIR),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    env=env,
                    creationflags=CREATE_NO_WINDOW,
                )
            except OSError as exc:
                self.last_error = f"failed to spawn engine: {exc}"
                LOG.error(self.last_error)
                raise EngineStartError(self.last_error)

            self.proc = proc
            self.pid = proc.pid
            self.started_at = datetime.now()
            # Put the engine in the kill-on-close job *before* it can allocate VRAM, so even a
            # hard kill of this supervisor frees the card. Only when the user wants the engine
            # stopped on close: a job member cannot be detached, so assigning it would make the
            # "leave engine running" switch impossible to honour.
            stop_on_close = bool(_ui_settings().get("stop_engine_on_exit", True))
            if SUITE_JOB is not None and stop_on_close:
                try:
                    if SUITE_JOB.assign(proc.pid):
                        LOG.info("engine pid %s assigned to kill-on-close job object", proc.pid)
                    else:
                        LOG.warning("job object refused engine pid %s: %s", proc.pid,
                                    (SUITE_JOB.status() or {}).get("error"))
                except Exception as exc:
                    LOG.warning("job object assign failed: %s", exc)
            elif SUITE_JOB is not None:
                LOG.info("engine pid %s left out of the kill-on-close job "
                         "(ui.stop_engine_on_exit = false)", proc.pid)

            self._append(f"suite: started {ENGINE_EXE.name} pid={proc.pid} on {host}:{port}")

            # a new engine = a new session: history, percentiles and log stats start clean
            SESSION.reset(iso_now())
            LOGWATCH.attach(log_path)

            self._reader = threading.Thread(target=self._pump, args=(proc, log_path),
                                            name="engine-stdout", daemon=True)
            self._reader.start()
            self._watcher = threading.Thread(target=self._await_ready, args=(proc,),
                                             name="engine-ready", daemon=True)
            self._watcher.start()

            return {"ok": True, "pid": proc.pid, "port": port,
                    "log": str(log_path), "argv": argv}

    def _pump(self, proc: subprocess.Popen, log_path: Path) -> None:
        fh = None
        try:
            fh = open(log_path, "a", encoding="utf-8", errors="replace", newline="\n")
        except OSError:
            fh = None
        try:
            if proc.stdout is None:
                return
            for raw in proc.stdout:
                self._append(raw)
                if fh is not None:
                    try:
                        fh.write(raw if raw.endswith("\n") else raw + "\n")
                        fh.flush()
                    except (OSError, ValueError):
                        pass
        except (ValueError, OSError):
            pass
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass
            code = proc.poll()
            with self._lock:
                self._exit_code = code
            if code is not None and not self._stopping:
                self._append(f"suite: engine exited with code {code}")

    def _await_ready(self, proc: subprocess.Popen) -> None:
        started = time.time()
        deadline = started + READY_TIMEOUT_S
        no_banner = bool((self.config or {}).get("no_banner"))
        ok_count = 0
        while time.time() < deadline:
            if self._stopping:
                return
            if proc.poll() is not None:
                self.ready = False
                self.last_error = (f"engine exited with code {proc.returncode} before becoming ready. "
                                   f"Last log lines:\n{self.log_tail(20)}")
                LOG.error("engine exited early (code %s)", proc.returncode)
                return
            h = self.health()
            if h and str(h.get("status", "")).lower() == "ok":
                if self._ready_line:
                    self.ready = True
                    self.ready_s = round(time.time() - started, 1)
                    LOG.info("engine ready in %s s (pid %s)", self.ready_s, self.pid)
                    self._append(f"suite: engine ready in {self.ready_s} s")
                    # startup data (drafter workspaces, kv-grow mapping, banner) lands here
                    try:
                        LOGWATCH.refresh(ready=True, force=True)
                    except Exception as exc:
                        LOG.warning("startup log parse failed: %s", exc)
                    return
                if no_banner:
                    # --no-banner suppresses the banner, so the 'ready in' line never appears.
                    # Two consecutive healthy polls stand in for it.
                    ok_count += 1
                    if ok_count >= 2:
                        self.ready = True
                        self.ready_s = round(time.time() - started, 1)
                        LOG.info("engine ready in %s s (pid %s, no-banner)", self.ready_s, self.pid)
                        try:
                            LOGWATCH.refresh(ready=True, force=True)
                        except Exception as exc:
                            LOG.warning("startup log parse failed: %s", exc)
                        return
            else:
                ok_count = 0
            time.sleep(0.5)

        if self._stopping:
            return
        self.last_error = (f"engine did not become ready within {READY_TIMEOUT_S} s. "
                           f"Last log lines:\n{self.log_tail(20)}")
        LOG.error("engine readiness timeout after %s s", READY_TIMEOUT_S)
        self._kill_tree(self.pid)

    def _kill_tree(self, pid: Optional[int]) -> str:
        if not pid:
            return ""
        out = ""
        try:
            r = subprocess.run(f"taskkill /PID {int(pid)} /T /F", shell=True,
                               capture_output=True, text=True, timeout=20,
                               errors="replace",
                               creationflags=CREATE_NO_WINDOW)
            txt = ((r.stdout or "") + (r.stderr or "")).strip().replace("\n", " | ")
            out = f"rc={r.returncode} {txt}".strip()
        except (OSError, subprocess.SubprocessError) as exc:
            out = f"taskkill failed: {exc}"
        LOG.info("taskkill /PID %s /T /F -> %s", pid, out)
        return out

    def pid_alive(self, pid: Optional[int]) -> bool:
        if not pid:
            return False
        try:
            p = psutil.Process(int(pid))
            return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
        except (psutil.Error, ValueError):
            return False

    def seppia_pids(self) -> List[int]:
        """PIDs of any seppia.exe processes still alive (orphan sweep)."""
        pids: List[int] = []
        if os.name != "nt":
            return pids
        try:
            out = subprocess.run('tasklist /FI "IMAGENAME eq seppia.exe" /FO CSV /NH',
                                 shell=True, capture_output=True, text=True, timeout=15,
                                 errors="replace",
                                 creationflags=CREATE_NO_WINDOW)
            for line in (out.stdout or "").splitlines():
                if "seppia.exe" not in line.lower():
                    continue
                parts = [p.strip().strip('"') for p in line.split(",")]
                if len(parts) >= 2:
                    try:
                        pids.append(int(parts[1]))
                    except ValueError:
                        pass
        except (OSError, subprocess.SubprocessError):
            pass
        return pids

    def stop(self, vram_timeout: int = VRAM_WAIT_S) -> Dict[str, Any]:
        with self._lock:
            proc, pid = self.proc, self.pid
            was_running = bool(proc is not None and proc.poll() is None) or (pid is not None)
            self._stopping = True
        if not was_running:
            with self._lock:
                self._stopping = False
            return {"ok": True, "was_running": False, "pid": None,
                    "vram_free_mib": free_vram_mib(), "vram_released": True}

        free_before = free_vram_mib()
        LOG.info("engine stop requested (pid=%s)", pid)

        # 1. optional graceful terminate - give it a short window only, so the root is still
        #    alive when taskkill /T has to enumerate the tree.
        graceful = False
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (subprocess.TimeoutExpired, OSError):
                pass
            try:
                graceful = proc.poll() is not None
            except OSError:
                graceful = False

        # 2. authoritative: seppia spawns children, kill the whole tree (and sweep
        #    anything left behind in step 4)
        kill_out = self._kill_tree(pid)

        # 3. wait for our pid to disappear
        gone = False
        deadline = time.time() + 15
        while time.time() < deadline:
            if not self.pid_alive(pid):
                gone = True
                break
            time.sleep(0.25)
        if not gone and proc is not None:
            try:
                proc.kill()
            except OSError:
                pass

        # 4. orphan sweep: any seppia.exe left at this point is a stranded child of ours
        leftovers = self.seppia_pids()
        if leftovers:
            LOG.warning("orphan seppia processes after tree kill: %s", leftovers)
            try:
                subprocess.run("taskkill /IM seppia.exe /T /F", shell=True, capture_output=True,
                               text=True, timeout=20, errors="replace",
                               creationflags=CREATE_NO_WINDOW)
            except (OSError, subprocess.SubprocessError):
                pass
            time.sleep(0.5)
        leftovers_after = self.seppia_pids()

        # 5. wait for VRAM to come back
        vram_free = free_vram_mib()
        t0 = time.time()
        while (vram_free is None or vram_free < VRAM_FREE_TARGET_MIB) and (time.time() - t0) < vram_timeout:
            time.sleep(0.5)
            vram_free = free_vram_mib()
        waited = round(time.time() - t0, 1)
        released = vram_free is not None and vram_free >= VRAM_FREE_TARGET_MIB

        with self._lock:
            self._stopping = False
            self.proc = None
            self.ready = False
            self.pid = None
        LOG.info("engine stopped: pid=%s gone=%s leftovers=%s vram_free=%.0f MiB (released=%s, waited=%ss)",
                 pid, gone, leftovers_after, vram_free or -1, released, waited)
        result = {
            "ok": True,
            "was_running": True,
            "pid": pid,
            "graceful": graceful,
            "taskkill": kill_out,
            "process_gone": gone and not leftovers_after,
            "orphans_killed": leftovers,
            "vram_free_mib_before": free_before,
            "vram_free_mib_after": vram_free,
            "vram_released": released,
            "waited_s": waited,
        }
        self._append(f"suite: engine stopped (pid {pid}), free VRAM {vram_free} MiB")
        return result

    # ---- state snapshot ------------------------------------------------------
    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            running = self.running()
            pid = self.pid
            port = self.port
            ready = self.ready and running
            started = self.started_at
            ready_s = self.ready_s
            last_error = self.last_error
            cfg = self.config
            argv = list(self.argv)
        # An adopted external engine (started outside this process) counts as live for the
        # dashboard; running() stays False so we never stop an engine we don't own.
        if not (running and ready) and self.adopted and self.adopted_live():
            running = True
            ready = True
        uptime = int((datetime.now() - started).total_seconds()) if (running and started) else 0
        return {
            "running": running,
            "pid": pid if running else None,
            "port": port,
            "ready": ready,
            "started_at": started.isoformat(timespec="seconds") if (running and started) else None,
            "uptime_s": uptime,
            "ready_s": ready_s,
            "last_error": last_error,
            "config": cfg,
            "argv": argv,
        }


ENGINE = EngineSupervisor()


# --------------------------------------------------------------------------------------
# Process lifecycle + persisted min/max telemetry (CONTRACT-3)
#
# Why a job object: the dashboard is a browser tab and the supervisor is a console process. If
# that console is killed (X on the window, TerminateProcess, logoff) Windows runs neither atexit
# nor a Python signal handler, and the engine child would survive holding ~21 GiB of VRAM. A Job
# Object with KILL_ON_JOB_CLOSE is the only mechanism the OS honours on that path.
# --------------------------------------------------------------------------------------

MINMAX = None
if _HAVE_MINMAX:
    try:
        MINMAX = MinMax(TELEMETRY_HISTORY)
        LOG.info("min/max telemetry attached: %s", TELEMETRY_HISTORY)
    except Exception as exc:                       # pragma: no cover
        LOG.warning("min/max telemetry disabled (init failed): %s", exc)

# Request ids already folded into MINMAX (dedupe between the chat-tap path and the
# log-recovery path, and across suite restarts -- the all-time scope persists).
# Dict used as an insertion-ordered set: key order == first-seen order, so the
# 20k cap evicts the OLDEST ids, never arbitrary ones.
_MINMAX_SEEN_PATH = BASE_DIR / "telemetry_minmax_seen_ids.json"
_MINMAX_SEEN: dict = {}
_MINMAX_SEEN_LOCK = threading.Lock()
_MINMAX_SAVE_LOCK = threading.Lock()
_MINMAX_SEEN_LOADED = False
_MINMAX_SEEN_NEW = 0


def _minmax_load_seen() -> None:
    global _MINMAX_SEEN_LOADED
    with _MINMAX_SEEN_LOCK:
        if _MINMAX_SEEN_LOADED:
            return
        try:
            data = json.loads(_MINMAX_SEEN_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                for x in data[-20000:]:
                    _MINMAX_SEEN[str(x)] = None
        except Exception:
            pass
        _MINMAX_SEEN_LOADED = True


def _minmax_save_seen(force: bool = False) -> None:
    global _MINMAX_SEEN_NEW
    with _MINMAX_SAVE_LOCK:
        with _MINMAX_SEEN_LOCK:
            if _MINMAX_SEEN_NEW < 50 and not force:
                return
            _MINMAX_SEEN_NEW = 0
            keep = list(_MINMAX_SEEN)[-20000:]   # insertion order: oldest evicted first
        try:
            tmp = _MINMAX_SEEN_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(keep), encoding="utf-8")
            os.replace(tmp, _MINMAX_SEEN_PATH)
        except Exception:
            pass


def _minmax_observe_once(row: Dict[str, Any], rid: Any) -> None:
    """Deduplicate and observe atomically against concurrent polls and proxy completions."""
    global _MINMAX_SEEN_NEW
    if MINMAX is None or not rid:
        return
    _minmax_load_seen()
    with _MINMAX_SEEN_LOCK:
        if rid in _MINMAX_SEEN:
            return
        _MINMAX_SEEN[rid] = None
        _MINMAX_SEEN_NEW += 1
        try:
            MINMAX.observe_row(row)
        except Exception as exc:
            LOG.warning("minmax.observe_row failed: %s", exc)
    _minmax_save_seen()


def _minmax_ingest_log_rows(rows: List[Dict[str, Any]]) -> None:
    """Fold log-recovered history rows into MINMAX once each (proxy + direct :8014 traffic)."""
    if MINMAX is None or not rows:
        return
    for row in rows:
        _minmax_observe_once(row, row.get("id"))

SUITE_JOB = None
if _HAVE_LIFECYCLE and EngineJob is not None:
    try:
        SUITE_JOB = EngineJob()
        if not getattr(SUITE_JOB, "available", False):
            LOG.warning("job object unavailable: %s", (SUITE_JOB.status() or {}).get("error"))
    except Exception as exc:                       # pragma: no cover
        LOG.warning("job object disabled: %s", exc)
        SUITE_JOB = None
elif not _HAVE_LIFECYCLE:
    LOG.warning("lifecycle module missing: hard-kill cleanup and UI heartbeat are off")

GUARD = None
HEARTBEAT = None


def _ui_settings() -> Dict[str, Any]:
    try:
        return load_config(force_seed=False).get("ui") or {}
    except Exception:
        return {}


def _engine_busy() -> bool:
    try:
        return bool(((ENGINE.stats() or {}).get("queue") or {}).get("running"))
    except Exception:
        return False


def cleanup_engine(reason: str) -> Dict[str, Any]:
    """Stop the engine and release VRAM. Idempotent and safe from any thread/exit path."""
    ui = _ui_settings()
    out: Dict[str, Any] = {
        "reason": reason,
        "stop_engine_on_exit": bool(ui.get("stop_engine_on_exit", True)),
        "engine_stopped": False,
    }
    if not out["stop_engine_on_exit"]:
        LOG.info("cleanup(%s): engine left running (ui.stop_engine_on_exit = false)", reason)
        out["skipped"] = "toggle-off"
    elif not ENGINE.running():
        LOG.info("cleanup(%s): engine already stopped", reason)
        out["engine_stopped"] = True
        out["already"] = True
    else:
        # graceful-then-force: ENGINE.stop() terminates, then taskkill /T /F sweeps the tree and
        # the orphan pass, so a hung engine cannot keep the card busy.
        if _engine_busy() and not bool(ui.get("stop_on_close_force", False)):
            deadline = time.time() + min(10.0, float(ui.get("close_grace_s") or 20))
            while time.time() < deadline and _engine_busy():
                time.sleep(0.25)
            LOG.info("cleanup(%s): in-flight reply waited out (busy=%s)", reason, _engine_busy())
        try:
            res = ENGINE.stop(vram_timeout=10)
            out.update({k: res.get(k) for k in ("pid", "process_gone", "vram_released",
                                                "vram_free_mib_before", "vram_free_mib_after",
                                                "waited_s", "orphans_killed")})
            out["engine_stopped"] = bool(res.get("ok", True))
            LOG.info("cleanup(%s): engine stopped pid=%s gone=%s vram_released=%s free=%s MiB",
                     reason, res.get("pid"), res.get("process_gone"),
                     res.get("vram_released"), res.get("vram_free_mib_after"))
        except Exception as exc:
            out["engine_stopped"] = False
            out["error"] = str(exc)
            LOG.warning("cleanup(%s): engine stop failed: %s", reason, exc)
    if SUITE_JOB is not None:
        try:
            out["job"] = SUITE_JOB.status()
            if out["stop_engine_on_exit"]:
                SUITE_JOB.close()
            else:
                # closing the job handle would kill a member (KILL_ON_JOB_CLOSE), so leave it:
                # the engine outlives this call, but it still dies when this process exits.
                out["job_left_open"] = True
                LOG.info("cleanup(%s): job handle left open; the engine dies with this process", reason)
        except Exception:
            pass
    if MINMAX is not None:
        try:
            MINMAX.shutdown()
        except Exception:
            pass
    try:
        _minmax_save_seen(force=True)
    except Exception:
        pass
    out["at"] = iso_now()
    return out


def _on_ui_dead() -> None:
    LOG.info("dashboard window closed (heartbeat lost): stopping the engine")
    cleanup_engine("ui-closed")


def lifecycle_state() -> Dict[str, Any]:
    hb = HEARTBEAT.status() if HEARTBEAT is not None else None
    own_pid = ENGINE.snapshot().get("pid")
    try:
        leftovers = [p for p in ENGINE.seppia_pids() if p != own_pid] if hasattr(ENGINE, "seppia_pids") else []
    except Exception:
        leftovers = []
    return {
        "available": _HAVE_LIFECYCLE,
        "job": (SUITE_JOB.status() if SUITE_JOB is not None else None),
        "guard": (GUARD.status() if GUARD is not None else None),
        "heartbeat": hb,
        "ui": {k: _ui_settings().get(k) for k in
               ("stop_engine_on_exit", "stop_on_close_force", "close_grace_s")},
        "engine_pid": own_pid,
        "orphans": leftovers,
    }



# --------------------------------------------------------------------------------------
# State aggregation
# --------------------------------------------------------------------------------------

ZERO_LAST_REQUEST = {
    "prompt_tokens": 0, "generated_tokens": 0, "ttft_s": 0.0,
    "prefill_tok_s": 0.0, "decode_tok_s": 0.0, "decode_s": 0.0,
    "spec_rounds": 0, "spec_accepted_tokens": 0, "spec_tokens_per_round": 0.0,
    "reuse": "none", "finish": None,
}


def _map_last_request(lr: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = dict(ZERO_LAST_REQUEST)
    if isinstance(lr, dict):
        for k in out:
            if k in lr and lr[k] is not None:
                out[k] = lr[k]
    return out


def _round_or_none(v: Any, nd: int = 3) -> Optional[float]:
    n = _num(v)
    return None if n is None else round(n, nd)


def build_state() -> Dict[str, Any]:
    snap = ENGINE.snapshot()
    live = bool(snap["running"] and snap["ready"])
    try:
        stats: Optional[Dict[str, Any]] = ENGINE.stats() if live else None
    except Exception as exc:
        LOG.warning("engine stats failed: %s", exc)
        stats = None

    # incremental DEBUG-log reduction (1 s cache: cheap enough for a 2 s UI poll)
    try:
        LOGWATCH.refresh(ready=live)
    except Exception as exc:
        LOG.warning("engine log parse failed: %s", exc)

    cfg = snap["config"] or {}
    if not cfg:
        try:
            p = default_profile(load_config())
            cfg = p or {}
        except Exception:
            cfg = {}

    model_info: Dict[str, Any] = {}
    if live:
        try:
            model_info = ENGINE.model_info()
        except Exception:
            model_info = {}

    kv_grow = LOGWATCH.snapshot_kv()
    drafter_block = LOGWATCH.snapshot_drafter()
    if stats:
        d_in = stats.get("drafter") or {}
        if d_in.get("kind") and not drafter_block.get("kind"):
            drafter_block["kind"] = d_in.get("kind")
        if d_in.get("min_confidence") is not None:
            drafter_block["min_confidence"] = _round_or_none(d_in.get("min_confidence"))
    if not drafter_block.get("kind"):
        drafter_block["kind"] = cfg.get("drafter") or None

    # ---- GPU: nvidia-smi surface first, engine numbers win where it reports them ----
    smi = gpu_sample() or {}
    gpu = gpu_state_from_smi()
    if gpu.get("procs") and snap.get("pid"):
        for pr in gpu["procs"]:
            if isinstance(pr, dict) and pr.get("pid") == snap["pid"]:
                pr["engine"] = True          # our own child, whatever the driver calls it
    precision = None
    if stats:
        gpu_in = stats.get("gpu") or {}
        for key in ("name", "vram_used_bytes", "vram_total_bytes", "util_pct",
                    "temp_c", "power_w", "power_limit_w"):
            if gpu_in.get(key) is not None:
                gpu[key] = gpu_in[key]
        sys_in = stats.get("system") or {}
        sys_local = system_sample()
        system = {
            "cpu_name": sys_in.get("cpu_name") or sys_local.get("cpu_name"),
            "cpu_pct": _round_or_none(sys_in.get("cpu_pct"), 1) if sys_in.get("cpu_pct") is not None
            else sys_local.get("cpu_pct"),
            "ram_used_bytes": sys_in.get("ram_used_bytes"),
            "ram_total_bytes": sys_in.get("ram_total_bytes"),
            "swap_used_bytes": sys_in.get("swap_used_bytes"),
            "swap_total_bytes": sys_in.get("swap_total_bytes"),
        }
        kv_in = stats.get("kv") or {}
        kv = {
            "format": kv_in.get("format"),
            "bytes": kv_in.get("bytes"),
            "used_tokens": kv_in.get("used_tokens"),
            "max_tokens": kv_in.get("max_tokens"),
        }
        last_request = _map_last_request(stats.get("last_request"))
        queue_in = stats.get("queue") or {}
        queue = {
            "running": bool(queue_in.get("running", False)),
            "waiting": queue_in.get("waiting", 0),
            "max_queue": queue_in.get("max_queue", 0),
        }
        busy = bool(queue["running"])
        model_id = stats.get("model") or model_info.get("id") or ENGINE.model_id()
        precision = stats.get("precision")
    else:
        system = system_sample()
        kv = {"format": None, "bytes": 0, "used_tokens": 0, "max_tokens": 0}
        last_request = dict(ZERO_LAST_REQUEST)
        queue = {"running": False, "waiting": 0, "max_queue": 0}
        busy = False
        if live:
            h = ENGINE.health() or {}
            busy = bool(h.get("running", False))
            queue["waiting"] = h.get("waiting", 0)
            queue["max_queue"] = h.get("max_queue", 0)
            model_id = h.get("model")
        else:
            model_id = None

    # the engine stamps a request it never cancelled as "cancelled" on its stats block;
    # our own DEBUG-log reduction holds the real finish_reason, so prefer that one.
    log_last = LOGWATCH.latest_last() or {}
    if last_request.get("finish") in (None, "cancelled") and \
            log_last.get("finish") not in (None, "cancelled"):
        last_request["finish"] = log_last["finish"]

    kv["grow_mapped_tokens"] = kv_grow.get("grow_mapped_tokens")
    kv["grow_mapped_bytes"] = kv_grow.get("grow_mapped_bytes")
    kv["grow_mapped_total_tokens"] = kv_grow.get("grow_mapped_total_tokens")
    kv["grow_budget_bytes"] = kv_grow.get("grow_budget_bytes")

    park_raw = (stats.get("parking") or {}) if stats else {}
    park_host = park_raw.get("host") or {}
    park_disk = park_raw.get("disk")
    parking = {
        # flat legacy keys (CONTRACT v1) ...
        "host_slots": park_host.get("slots_used", 0),
        "host_bytes": park_host.get("used_bytes", 0),
        "host_budget_bytes": park_host.get("budget_bytes", 0),
        # ... and the CONTRACT-2 nested shape
        "host": {
            "slots_used": park_host.get("slots_used", 0),
            "used_bytes": park_host.get("used_bytes", 0),
            "budget_bytes": park_host.get("budget_bytes", 0),
        },
        "disk": ({
            "used_bytes": park_disk.get("used_bytes"),
            "budget_bytes": park_disk.get("budget_bytes"),
            "dir": park_disk.get("dir"),
        } if isinstance(park_disk, dict) else None),
    }

    model_path = str(cfg.get("model_path") or "")
    quant = precision or quant_arg(cfg.get("quant"))
    ctx = as_int(cfg.get("ctx"), 0) or (kv.get("max_tokens") or 0)
    stats_gpu = (stats.get("gpu") or {}) if stats else {}

    engine_obj = {
        "running": bool(snap["running"]),
        "pid": snap["pid"],
        "port": snap["port"],
        "ready": bool(snap["ready"]),
        "busy": busy,
        "model": model_id or (model_display_name(model_path) if model_path else None),
        "model_path": model_path or None,
        "quant": quant or None,
        "ctx": ctx,
        "drafter": cfg.get("drafter"),
        "started_at": snap["started_at"],
        "uptime_s": snap["uptime_s"],
        "ready_s": snap["ready_s"],
        "last_error": snap["last_error"],
        # ---- CONTRACT-2 telemetry ------------------------------------------------
        "precision": precision or None,
        "dense_map": (stats or {}).get("dense"),
        "cc": stats_gpu.get("cc"),
        "sms": stats_gpu.get("sms"),
        "prefill_chunk": (stats or {}).get("prefill_chunk_tokens") if stats else cfg.get("prefill_chunk"),
        "min_confidence": _round_or_none(drafter_block.get("min_confidence")),
        "has_vision": (stats or {}).get("has_vision") if stats else None,
        "edit": (stats or {}).get("edit") if stats else None,
        "profile": cfg.get("engine_profile"),
        "log_level": cfg.get("log_level"),     # DEBUG is what fills logstats
        "max_model_len": model_info.get("max_model_len") if model_info.get("max_model_len") is not None
        else cfg.get("max_model_len"),
        "modalities": model_info.get("modalities"),
    }

    nvidia = {
        "name": gpu.get("name"),
        "util_pct": gpu.get("util_pct"),
        "temp_c": gpu.get("temp_c"),
        "power_w": gpu.get("power_w"),
        "power_limit_w": gpu.get("power_limit_w"),
        "clocks_sm_mhz": gpu.get("clocks_sm_mhz"),
        "clocks_mem_mhz": gpu.get("clocks_mem_mhz"),
        "fan_pct": gpu.get("fan_pct"),
        "throttle": gpu.get("throttle"),
        "throttle_mask": gpu.get("throttle_mask"),
        "throttle_reasons": gpu.get("throttle_reasons") or [],
        "pcie_gen": gpu.get("pcie_gen"),
        "pcie_width": gpu.get("pcie_width"),
        "pcie_gen_max": gpu.get("pcie_gen_max"),
        "pcie_width_max": gpu.get("pcie_width_max"),
        "procs": gpu.get("procs") or [],
        "sampled_at": smi.get("sampled_at"),
    }

    state = {
        "engine": engine_obj,
        "gpu": gpu,
        "nvidia": nvidia,
        "system": system,
        "kv": kv,
        "last_request": last_request,
        "parking": parking,
        "queue": queue,
        "drafter": drafter_block,
        "logstats": LOGWATCH.snapshot(),
        "session": session_snapshot(),
        "history": merged_history(),
        "config": cfg,
        "profiles_count": None,
        "lifecycle": lifecycle_state(),
        # Strata-style monitor surface: derived phase + the live activity ring buffer.
        "live": {
            "phase": engine_phase(snap, busy, queue),
            "running": bool(snap["running"]),
            "ready": bool(snap["ready"]),
            "busy": bool(busy),
            "queued": int(queue.get("waiting") or 0),
        },
        "activity": activity_with_log_fallback(),
    }
    # GPU/system samples only count while the engine is actually loaded and serving: sampling the
    # idle desktop or the engine's pre-load moment would pin the all-time VRAM minimum there.
    if MINMAX is not None and snap["running"] and snap["ready"]:
        try:
            MINMAX.observe_sample({
                "vram_used_mib": smi.get("vram_used_mib"),
                "gpu_util_pct": gpu.get("util_pct"),
                "gpu_temp_c": gpu.get("temp_c"),
                "gpu_power_w": gpu.get("power_w"),
                "sm_clock_mhz": gpu.get("clocks_sm_mhz"),
            })
        except Exception as exc:
            LOG.warning("minmax.observe_sample failed: %s", exc)
        state["minmax"] = MINMAX.snapshot()
    elif MINMAX is not None:
        state["minmax"] = MINMAX.snapshot()
    else:
        state["minmax"] = None

    try:
        state["profiles_count"] = len(load_config().get("profiles") or [])
    except Exception:
        state["profiles_count"] = 0
    return state


def merged_logs(tail: int) -> List[Dict[str, Any]]:
    own = ENGINE.logs_tail(RING_MAX)
    seen_seq = {e["seq"] for e in own}
    seen_msg = {e["msg"] for e in own}
    extra: List[Dict[str, Any]] = []
    if ENGINE.running():
        for e in ENGINE.engine_logs():
            seq = e.get("seq")
            msg = str(e.get("msg") or "")
            if seq in seen_seq or msg in seen_msg:
                continue
            seen_seq.add(seq)
            seen_msg.add(msg)
            extra.append({
                "seq": seq if isinstance(seq, int) else 0,
                "time": e.get("time") or "",
                "level": str(e.get("level") or "info").lower(),
                "msg": msg,
            })
    merged = own + extra
    merged.sort(key=lambda x: (x.get("seq") or 0))
    return merged[-tail:] if tail > 0 else merged


# --------------------------------------------------------------------------------------
# Launch-config resolution for /api/engine/start
# --------------------------------------------------------------------------------------

class BadRequest(Exception):
    pass


def resolve_launch_config(payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    cfg = load_config()
    payload = payload if isinstance(payload, dict) else {}

    base: Optional[Dict[str, Any]] = None
    if payload.get("profile_id"):
        base = find_profile(cfg, str(payload["profile_id"]))
        if base is None:
            raise BadRequest(f"no profile with id {payload['profile_id']}")
    elif isinstance(payload.get("config"), dict):
        base = payload["config"]
    elif payload.get("model_path"):
        base = payload
    elif payload:
        # a bare patch: merge over the default profile
        base = dict(default_profile(cfg) or {})
        base.update(payload)
    else:
        base = default_profile(cfg)
        if base is None:
            raise BadRequest("no profiles saved yet - save a profile first")

    merged = normalize_launch(base)
    merged["model_path"] = str(merged.get("model_path") or "")
    if not merged["model_path"]:
        raise BadRequest("no model path in the launch config")
    if not Path(merged["model_path"]).exists():
        raise BadRequest(f"model not found at {merged['model_path']}")
    port = as_int(merged.get("port"), 0)
    if not port or not (1 <= port <= 65535):
        raise BadRequest(f"port must be 1-65535, got {merged.get('port')}")
    ctx = as_int(merged.get("ctx"), 0)
    if not ctx or ctx < 512:
        raise BadRequest(f"ctx must be >= 512, got {merged.get('ctx')}")
    merged["port"] = port
    merged["ctx"] = ctx
    return merged


def _mark_profile_launched(profile_id: Optional[str]) -> None:
    if not profile_id:
        return
    try:
        cfg = load_config()
        p = find_profile(cfg, profile_id)
        if p is None:
            return
        p["last_launched"] = iso_now()
        p["launch_count"] = int(p.get("launch_count") or 0) + 1
        save_config(cfg)
    except Exception as exc:  # never let bookkeeping break a launch
        LOG.warning("could not record launch in profile %s: %s", profile_id, exc)


# --------------------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------------------

setup_logging()
try:
    WEBUI_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
prune_engine_logs()
LOG.info("seppia suite starting: base=%s exe=%s (%s) models=%s (%s)",
         BASE_DIR, ENGINE_EXE, ENGINE_SOURCE, MODELS_ROOT, MODELS_SOURCE)
if logparse is None:
    LOG.info("logparse not importable (%s) - using the built-in log reduction", _LOGPARSE_IMPORT_ERROR)
else:
    LOG.info("logparse loaded from %s", getattr(logparse, "__file__", "?"))

app = FastAPI(title="Seppia Suite", version="1.0.0", docs_url=None, redoc_url=None, openapi_url=None)


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception):
    LOG.exception("unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"error": f"internal error: {exc}"})


def _adopt_external_engine() -> None:
    """If an engine is already answering on the configured port (started outside this process —
    e.g. after a hard dashboard restart while the engine kept running), attach to it: set
    host/port, attach the log watcher to its newest engine-*.log, so LOG TELEMETRY + the
    log-derived REQUEST HISTORY / activity / session are restored. No ownership is taken, so
    this never stops the engine. Skips cleanly when no external engine is present (normal flow)."""
    try:
        if ENGINE.running() or (ENGINE.adopted and LOGWATCH.path is not None):
            return
        cfg = load_config()
        active = None
        aid = cfg.get("default_profile_id")
        for p in cfg.get("profiles") or []:
            if p.get("id") == aid:
                active = p
                break
        if active is None and (cfg.get("profiles") or []):
            active = cfg["profiles"][0]
        port = as_int((active or {}).get("port") or (cfg.get("server") or {}).get("port"), 8014) or 8014
        host = (active or {}).get("host") or (cfg.get("server") or {}).get("host") or "127.0.0.1"
        try:
            if requests.get(f"http://{host}:{port}/health", timeout=1.5).status_code != 200:
                return                       # no external engine here; normal start flow applies
        except (requests.RequestException, ValueError):
            return
        newest = None
        try:
            cands = sorted(LOGS_DIR.glob("engine-*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
            if cands:
                newest = cands[0]
        except OSError:
            pass
        ENGINE.adopt(host=host, port=port, log_path=newest,
                     api_key=(active or {}).get("api_key"), config=dict(active or {}))
        LOG.info("adopted external engine %s:%s (log=%s); telemetry + history recovered",
                 host, port, newest)
    except Exception as exc:
        LOG.warning("adopt external engine failed: %s", exc)


@app.on_event("startup")
def _on_startup():
    global GUARD, HEARTBEAT
    ui = _ui_settings()
    if GUARD is None and ShutdownGuard is not None:
        try:
            GUARD = ShutdownGuard(cleanup_engine, name="seppia-suite")
            LOG.info("shutdown guard installed: %s", GUARD.install())
        except Exception as exc:
            LOG.warning("shutdown guard failed: %s", exc)
            GUARD = None
    if HEARTBEAT is None and UiHeartbeat is not None:
        try:
            grace = float(ui.get("close_grace_s") or 20)
            HEARTBEAT = UiHeartbeat(grace_s=grace, on_dead=_on_ui_dead)
            HEARTBEAT.start()
            LOG.info("ui heartbeat armed (grace %.0f s, stop_engine_on_exit=%s)",
                     grace, bool(ui.get("stop_engine_on_exit", True)))
        except Exception as exc:
            LOG.warning("ui heartbeat failed: %s", exc)
            HEARTBEAT = None
    _adopt_external_engine()


@app.on_event("shutdown")
def _on_shutdown():
    LOG.info("suite shutting down - %s", "stopping engine if we own it"
             if _ui_settings().get("stop_engine_on_exit", True) else "engine left running (toggle off)")
    if HEARTBEAT is not None:
        try:
            HEARTBEAT.stop()
        except Exception:
            pass
    try:
        res = GUARD.run_once("uvicorn-shutdown") if GUARD is not None else cleanup_engine("uvicorn-shutdown")
        LOG.info("shutdown cleanup: %s", {k: res.get(k) for k in
                 ("reason", "engine_stopped", "pid", "vram_released", "skipped")})
    except Exception as exc:
        LOG.warning("engine stop during shutdown failed: %s", exc)


# ---- state ---------------------------------------------------------------------------

@app.get("/api/state")
def api_state():
    try:
        return JSONResponse(build_state())
    except Exception as exc:
        LOG.exception("state build failed")
        return JSONResponse(status_code=200, content={
            "engine": {"running": False, "pid": None, "port": None, "ready": False, "busy": False,
                       "model": None, "model_path": None, "quant": None, "ctx": 0, "drafter": None,
                       "started_at": None, "uptime_s": 0, "ready_s": None,
                       "last_error": f"state build failed: {exc}",
                       "precision": None, "dense_map": None, "cc": None, "sms": None,
                       "prefill_chunk": None, "min_confidence": None, "has_vision": None,
                       "edit": None, "profile": None, "max_model_len": None, "modalities": None},
            "gpu": gpu_state_from_smi(), "nvidia": {}, "system": system_sample(),
            "kv": {"format": None, "bytes": 0, "used_tokens": 0, "max_tokens": 0,
                   "grow_mapped_tokens": None, "grow_mapped_bytes": None},
            "last_request": dict(ZERO_LAST_REQUEST),
            "parking": {"host_slots": 0, "host_bytes": 0, "host_budget_bytes": 0,
                        "host": {"slots_used": 0, "used_bytes": 0, "budget_bytes": 0},
                        "disk": None},
            "queue": {"running": False, "waiting": 0, "max_queue": 0},
            "drafter": dict(EMPTY_DRAFTER),
            "logstats": {"last": None, "flags": {}, "count": 0, "errors": 0, "warns": 0},
            "session": SESSION.snapshot(),
            "history": SESSION.history_list(),
            "config": {}, "profiles_count": 0,
        })


@app.get("/api/events")
async def api_events(request: Request):
    async def gen():
        last_seq = 0
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    state = await asyncio.to_thread(build_state)
                    yield f"event: state\ndata: {json.dumps(state)}\n\n"
                except Exception as exc:
                    yield f"event: error\ndata: {json.dumps({'error': str(exc)})}\n\n"
                for entry in ENGINE.logs_since(last_seq):
                    last_seq = entry["seq"]
                    yield f"event: log\ndata: {json.dumps(entry)}\n\n"
                await asyncio.sleep(2)
        except asyncio.CancelledError:
            return

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                                      "X-Accel-Buffering": "no"})


# ---- engine control ------------------------------------------------------------------

@app.post("/api/engine/start")
def api_engine_start(payload: Optional[Dict[str, Any]] = None):
    if ENGINE.running():
        return JSONResponse(status_code=409, content={"error": "engine already running", "pid": ENGINE.pid})
    try:
        cfg = resolve_launch_config(payload)
    except BadRequest as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    try:
        info = ENGINE.start(cfg)
    except EngineBusy as exc:
        return JSONResponse(status_code=409, content={"error": "engine already running", "pid": exc.pid})
    except EngineStartError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    except Exception as exc:
        LOG.exception("engine start failed")
        return JSONResponse(status_code=500, content={"error": f"engine start failed: {exc}"})
    _mark_profile_launched(cfg.get("id"))
    return {"ok": True, "pid": info["pid"], "port": info["port"]}


@app.post("/api/engine/stop")
def api_engine_stop():
    try:
        return ENGINE.stop()
    except Exception as exc:
        LOG.exception("engine stop failed")
        return JSONResponse(status_code=500, content={"error": f"engine stop failed: {exc}"})


# ---- lifecycle + min/max (CONTRACT-3) ------------------------------------------------

@app.get("/api/lifecycle")
def api_lifecycle():
    return JSONResponse(lifecycle_state())


@app.get("/api/minmax")
def api_minmax(scope: Optional[str] = None):
    if MINMAX is None:
        return JSONResponse({"rule": "min/max telemetry unavailable (minmax.py missing)",
                             "session": None, "all": None,
                             "persist": {"durable": False, "path": str(TELEMETRY_HISTORY)}})
    doc = MINMAX.snapshot()
    if scope in ("session", "all"):
        return JSONResponse({scope: doc.get(scope), "rule": doc.get("rule"),
                             "persist": doc.get("persist")})
    return JSONResponse(doc)


@app.post("/api/minmax/reset")
def api_minmax_reset(scope: str = "session"):
    if MINMAX is None:
        return JSONResponse(status_code=503, content={"error": "min/max unavailable"})
    if scope == "session":
        LOG.info("min/max session reset by request")
        return JSONResponse({"ok": True, "session": MINMAX.reset_session()})
    return JSONResponse(status_code=400, content={"error": "only scope=session can be reset"})


@app.post("/api/ui/heartbeat")
async def api_ui_heartbeat(request: Request):
    body: Dict[str, Any] = {}
    try:
        raw = await request.body()
        if raw:
            parsed = json.loads(raw.decode("utf-8"))
            if isinstance(parsed, dict):
                body = parsed
    except Exception:
        body = {}
    if HEARTBEAT is None:
        return JSONResponse({"ok": False, "error": "heartbeat unavailable"})
    return JSONResponse(HEARTBEAT.beat(client=body.get("client")))


@app.post("/api/ui/bye")
def api_ui_bye():
    if HEARTBEAT is None:
        return JSONResponse({"ok": False, "error": "heartbeat unavailable"})
    LOG.info("dashboard sent bye (pagehide): arming close cleanup")
    return JSONResponse(HEARTBEAT.beat(bye=True))


@app.post("/api/quit")
def api_quit():
    """Quit the whole launcher: stop the engine, flush telemetry, then exit this process."""
    res = cleanup_engine("api-quit")
    LOG.info("launcher quit: %s", {k: res.get(k) for k in
             ("engine_stopped", "pid", "vram_released", "skipped")})
    threading.Timer(0.4, lambda: os._exit(0)).start()
    return JSONResponse({"ok": True, "cleanup": res})



@app.post("/api/engine/restart")
def api_engine_restart(payload: Optional[Dict[str, Any]] = None):
    cfg = None
    try:
        cfg = resolve_launch_config(payload) if payload else (ENGINE.config or resolve_launch_config(None))
    except BadRequest as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})

    def worker():
        try:
            ENGINE.stop()
            ENGINE.start(cfg)
        except Exception as exc:
            LOG.exception("restart failed")
            ENGINE.last_error = f"restart failed: {exc}"

    threading.Thread(target=worker, name="engine-restart", daemon=True).start()
    return {"ok": True, "restarting": True, "pid": ENGINE.pid, "port": cfg.get("port")}


# ---- models --------------------------------------------------------------------------

@app.get("/api/models")
def api_models(refresh: bool = False):
    try:
        models = scan_models(force=bool(refresh))
        return {"models": models, "root": MODELS_ROOT.as_posix()}
    except Exception as exc:
        LOG.exception("model scan failed")
        return {"models": [], "root": MODELS_ROOT.as_posix(), "error": str(exc)}


# ---- config --------------------------------------------------------------------------

@app.get("/api/config")
def api_config_get():
    try:
        cfg = load_config()
        # Flat view for the launcher form: the active profile's launch fields on top of the
        # document, so the UI gets model_path/drafter/ctx/port without digging into arrays.
        view = dict(cfg)
        active = None
        active_id = cfg.get("default_profile_id")
        for p in cfg.get("profiles") or []:
            if p.get("id") == active_id:
                active = p
                break
        if active is None and (cfg.get("profiles") or []):
            active = cfg["profiles"][0]
        if isinstance(active, dict):
            for k, v in active.items():
                view[k] = v
            view["active_profile_id"] = active.get("id")
        srv = cfg.get("server") or {}
        if not view.get("host"):
            view["host"] = srv.get("host") or "127.0.0.1"
        if not view.get("port"):
            view["port"] = srv.get("port") or 8014
        return JSONResponse(view)
    except Exception as exc:
        LOG.exception("config load failed")
        return JSONResponse(status_code=500, content={"error": f"config load failed: {exc}"})


@app.put("/api/config")
async def api_config_put(request: Request):
    try:
        patch = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "body must be JSON"})
    if not isinstance(patch, dict):
        return JSONResponse(status_code=400, content={"error": "body must be a JSON object"})
    try:
        with CONFIG_LOCK:
            cfg = load_config()
            for k, v in patch.items():
                if k in ("server", "ui") and isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
            cfg = _normalize_config(cfg)
            save_config(cfg, _already_locked=True)
        return JSONResponse(cfg)
    except Exception as exc:
        LOG.exception("config save failed")
        return JSONResponse(status_code=500, content={"error": f"config save failed: {exc}"})


def _profile_view(p: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": p.get("id"), "name": p.get("name"), "updated": p.get("updated"), "config": p}


@app.get("/api/profiles")
def api_profiles():
    try:
        cfg = load_config()
        return {"profiles": [_profile_view(p) for p in cfg.get("profiles", [])],
                "default_profile_id": cfg.get("default_profile_id")}
    except Exception as exc:
        LOG.exception("profiles list failed")
        return {"profiles": [], "error": str(exc)}


@app.get("/api/profiles/{pid}")
def api_profile_get(pid: str):
    cfg = load_config()
    p = find_profile(cfg, pid)
    if p is None:
        return JSONResponse(status_code=404, content={"error": f"no profile with id {pid}"})
    return JSONResponse(_profile_view(p))


@app.post("/api/profiles")
async def api_profile_create(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "body must be JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "body must be a JSON object"})
    name = str(body.get("name") or "").strip() or "Untitled profile"
    raw = body.get("config") if isinstance(body.get("config"), dict) else {}
    try:
        with CONFIG_LOCK:
            cfg = load_config()
            ids = {p.get("id") for p in cfg.get("profiles", [])}
            base = slugify(body.get("id") or name)
            new_id, n = base, 1
            while new_id in ids:
                n += 1
                new_id = f"{base}-{n}"
            prof = normalize_launch(raw, new_id)
            prof["name"] = name
            prof["created"] = iso_now()
            prof["updated"] = prof["created"]
            prof["last_launched"] = None
            prof["launch_count"] = 0
            cfg.setdefault("profiles", []).append(prof)
            if not cfg.get("default_profile_id"):
                cfg["default_profile_id"] = new_id
            save_config(cfg, _already_locked=True)
        return {"id": new_id}
    except Exception as exc:
        LOG.exception("profile create failed")
        return JSONResponse(status_code=500, content={"error": f"profile create failed: {exc}"})


@app.put("/api/profiles/{pid}")
async def api_profile_update(pid: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"error": "body must be JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "body must be a JSON object"})
    try:
        with CONFIG_LOCK:
            cfg = load_config()
            p = find_profile(cfg, pid)
            if p is None:
                return JSONResponse(status_code=404, content={"error": f"no profile with id {pid}"})
            if isinstance(body.get("config"), dict):
                merged = dict(p)
                merged.update(body["config"])
                merged["id"] = pid
                p.update(normalize_launch(merged, pid))
            if body.get("name"):
                p["name"] = str(body["name"])
            p["updated"] = iso_now()
            save_config(cfg, _already_locked=True)
        return {"ok": True, "id": pid}
    except Exception as exc:
        LOG.exception("profile update failed")
        return JSONResponse(status_code=500, content={"error": f"profile update failed: {exc}"})


@app.delete("/api/profiles/{pid}")
def api_profile_delete(pid: str):
    try:
        with CONFIG_LOCK:
            cfg = load_config()
            profs = cfg.get("profiles") or []
            keep = [p for p in profs if p.get("id") != pid]
            if len(keep) == len(profs):
                return JSONResponse(status_code=404, content={"error": f"no profile with id {pid}"})
            cfg["profiles"] = keep
            if cfg.get("default_profile_id") == pid:
                cfg["default_profile_id"] = keep[0]["id"] if keep else None
            save_config(cfg, _already_locked=True)
        return {"ok": True}
    except Exception as exc:
        LOG.exception("profile delete failed")
        return JSONResponse(status_code=500, content={"error": f"profile delete failed: {exc}"})


# ---- logs / telemetry ----------------------------------------------------------------

@app.get("/api/logs")
def api_logs(tail: int = 200):
    try:
        n = max(1, min(as_int(tail, 200) or 200, RING_MAX))
        return {"lines": merged_logs(n), "running": ENGINE.running()}
    except Exception as exc:
        LOG.exception("logs failed")
        return {"lines": [], "running": False, "error": str(exc)}


@app.get("/api/gpu")
def api_gpu():
    try:
        s = gpu_sample() or {}
        return {
            "name": s.get("name"),
            "vram_used_mib": s.get("vram_used_mib"),
            "vram_total_mib": s.get("vram_total_mib"),
            "util_pct": s.get("util_pct"),
            "temp_c": s.get("temp_c"),
            "power_w": s.get("power_w"),
            "power_limit_w": s.get("power_limit_w"),
            # extended NVML surface (null when the driver does not report it)
            "clocks_sm_mhz": s.get("clocks_sm_mhz"),
            "clocks_mem_mhz": s.get("clocks_mem_mhz"),
            "fan_pct": s.get("fan_pct"),
            "throttle": s.get("throttle"),
            "throttle_mask": s.get("throttle_mask"),
            "throttle_reasons": s.get("throttle_reasons") or [],
            "pcie_gen": s.get("pcie_gen"),
            "pcie_width": s.get("pcie_width"),
            "pcie_gen_max": s.get("pcie_gen_max"),
            "pcie_width_max": s.get("pcie_width_max"),
            "procs": s.get("procs") or [],
            "sampled_at": s.get("sampled_at"),
        }
    except Exception as exc:
        return JSONResponse(status_code=200, content={"error": str(exc), "name": None,
                                                     "vram_used_mib": None, "vram_total_mib": None,
                                                     "util_pct": None, "temp_c": None, "power_w": None})


@app.get("/api/session")
def api_session():
    try:
        return JSONResponse(SESSION.snapshot())
    except Exception as exc:
        LOG.exception("session snapshot failed")
        return JSONResponse(status_code=500, content={"error": f"session snapshot failed: {exc}"})


@app.get("/api/history")
def api_history(limit: int = 50):
    try:
        n = max(1, min(as_int(limit, 50) or 50, HISTORY_MAX))
        items = SESSION.history_list(n)
        return JSONResponse({"history": items, "count": len(items),
                             "max": HISTORY_MAX, "session": SESSION.snapshot()})
    except Exception as exc:
        LOG.exception("history read failed")
        return JSONResponse(status_code=500, content={"error": f"history read failed: {exc}"})


@app.get("/api/metrics")
def api_metrics():
    st = ENGINE.stats() if ENGINE.running() else None
    lr = (st or {}).get("last_request") or {}
    return {
        "tps_decode": lr.get("decode_tok_s", 0.0),
        "tps_prefill": lr.get("prefill_tok_s", 0.0),
        "accept": lr.get("spec_tokens_per_round", 0.0),
        "drafted": lr.get("spec_rounds", 0),
        "accepted": lr.get("spec_accepted_tokens", 0),
    }


# ---- chat + raw proxy ----------------------------------------------------------------

_MODEL_ID_CACHE: Dict[str, Any] = {"t": 0.0, "id": None}


# --------------------------------------------------------------------------------------
# Live activity ring buffer (Strata-style step stream). One small event per observable
# step of a chat turn: reasoning start, reply start, tool call, and a consolidated
# "done" row carrying the real perf numbers once the request finishes. The dashboard
# renders these above Request History; `turn` links the phases of one request together.
# --------------------------------------------------------------------------------------

ACTIVITY_MAX = 200
_ACTIVITY: "deque[Dict[str, Any]]" = deque(maxlen=ACTIVITY_MAX)
_ACTIVITY_LOCK = threading.Lock()
_ACTIVITY_SEQ = [0]


def activity_push(kind: str, turn: Optional[str] = None, **fields: Any) -> int:
    with _ACTIVITY_LOCK:
        _ACTIVITY_SEQ[0] += 1
        ev: Dict[str, Any] = {"seq": _ACTIVITY_SEQ[0], "ts": iso_now(),
                              "turn": turn, "kind": kind}
        for k, v in fields.items():
            if v is not None:
                ev[k] = v
        _ACTIVITY.append(ev)
        return ev["seq"]


def activity_list(limit: int = ACTIVITY_MAX) -> List[Dict[str, Any]]:
    with _ACTIVITY_LOCK:
        items = list(_ACTIVITY)
    return items[-limit:] if limit and limit < len(items) else items


def engine_phase(snap: Dict[str, Any], busy: bool, queue: Dict[str, Any]) -> str:
    """Idle / Unloaded / Loading / Queued / Generating / Error - derived only from fields
    :8014 actually reports (running/ready/busy/queue). No invented prefill-vs-decode split."""
    if snap.get("last_error"):
        return "error"
    if not snap.get("running"):
        return "unloaded"
    if not snap.get("ready"):
        return "loading"
    if busy and (queue.get("waiting") or 0) > 0:
        return "queued"
    if busy:
        return "generating"
    return "idle"


def _log_row(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Map one logparse request record onto the suite's history-row shape."""
    gen = _i(rec.get("generated"))
    if gen is None:
        gen = _i(rec.get("completion"))
    prefill_s = _f(rec.get("prefill_s"))
    prefilled = _i(rec.get("prefilled"))
    prefill_tok_s = round(prefilled / prefill_s, 1) if (prefilled and prefill_s and prefill_s > 0) else None
    ts_raw = rec.get("ts")
    ts_val = None
    if ts_raw:
        m = re.match(r"^(\d{1,2}:\d{2}:\d{2})", str(ts_raw).strip())
        ts_val = m.group(1) if m else None   # real engine-log timestamp only; never invented
    return {
        "ts": ts_val,
        "id": rec.get("id"),
        "prompt_tokens": _i(rec.get("prompt")),
        "generated_tokens": gen,
        "ttft_s": _f(rec.get("ttft_s")),
        "prefill_tok_s": prefill_tok_s,
        "decode_tok_s": _f(rec.get("tok_s")),
        "duration_s": _f(rec.get("total_s")),
        "tokens_per_round": _f(rec.get("accept_per_round")),
        "queued_s": _f(rec.get("queued_s")),
        "finish": rec.get("finish") or "stop",
        "reuse": rec.get("reuse"),
        "reused": _i(rec.get("reused")),
        "source": "log",
    }


def merged_history() -> List[Dict[str, Any]]:
    """REQUEST HISTORY from the engine log (covers proxy + direct :8014 traffic, survives restart).

    Falls back to the in-memory session rows only when the log yields nothing (e.g. before the
    first request is flushed). Newest first, capped at HISTORY_MAX — same contract as before.
    """
    rows = [_log_row(r) for r in LOGWATCH.recent_requests(None)]
    rows = [r for r in rows if r.get("id")]
    if rows:
        _minmax_ingest_log_rows(rows)   # fold log-recovered traffic into MINMAX once each
        for idx, row in enumerate(rows, start=1):   # true sequence number, oldest request = 1
            row["seq"] = idx
        rows.reverse()                    # newest first
        return rows[:HISTORY_MAX]
    return SESSION.history_list()


def session_snapshot() -> Dict[str, Any]:
    """SESSION card: real tracker when the proxy saw requests, else derived from the log."""
    snap = SESSION.snapshot()
    if snap.get("requests"):
        return snap
    rows = [_log_row(r) for r in LOGWATCH.recent_requests(HISTORY_MAX)]
    if not rows:
        return snap
    dec = [r["decode_tok_s"] for r in rows if isinstance(r["decode_tok_s"], (int, float))]
    ttf = [r["ttft_s"] for r in rows if isinstance(r["ttft_s"], (int, float))]
    avg = lambda xs: round(sum(xs) / len(xs), 3) if xs else None
    out = dict(snap)
    out.update({
        "requests": len(rows),
        "errors": sum(1 for r in rows if r.get("finish") == "error"),
        "prompt_tokens": sum(r["prompt_tokens"] or 0 for r in rows),
        "generated_tokens": sum(r["generated_tokens"] or 0 for r in rows),
        "total_s": round(sum(r["duration_s"] or 0 for r in rows), 3),
        "decode_avg": avg(dec),
        "ttft_avg": avg(ttf),
        "samples": {"decode": len(dec), "ttft": len(ttf), "tpr": 0},
        "source": "log",
    })
    return out


def activity_with_log_fallback() -> List[Dict[str, Any]]:
    """Live activity ring buffer; when empty (fresh start / proxy bypassed), seed `done`
    rows from the engine log so the feed reflects real requests instead of showing nothing.
    thought/reply/tool onsets remain proxy-only — the log has no token-phase granularity."""
    acts = activity_list()
    if acts:
        return acts
    rows = [_log_row(r) for r in LOGWATCH.recent_requests(ACTIVITY_MAX)]
    out = []
    for i, r in enumerate(reversed(rows)):          # oldest first -> increasing seq
        out.append({
            "seq": i + 1, "ts": None, "turn": (r.get("id") or "")[:8], "kind": "done",
            "id": r.get("id"), "finish": r.get("finish"),
            "prompt_tokens": r.get("prompt_tokens"), "generated_tokens": r.get("generated_tokens"),
            "ttft_s": r.get("ttft_s"), "decode_tok_s": r.get("decode_tok_s"),
            "tokens_per_round": r.get("tokens_per_round"), "reused": r.get("reused"),
        })
    return out[-ACTIVITY_MAX:]


class ChatTap:
    """Server-side SSE tap: what this suite's own proxy saw, never what a client claims.

    Feed it every SSE line the engine emitted; it accumulates the real `usage`, the real
    `finish_reason` and the time-to-first-token.
    """

    def __init__(self) -> None:
        self.t0 = time.perf_counter()
        self.first_token_at: Optional[float] = None
        self.tokens = 0
        self.usage: Dict[str, Any] = {}
        self.finish: Optional[str] = None
        self.saw_done = False
        self.id: Optional[str] = None      # the engine's chatcmpl id: exact log correlation
        self.turn = os.urandom(4).hex()    # links this request's activity rows together
        self._saw_thought = False
        self._saw_reply = False
        self._tools_seen: set = set()

    def feed(self, line: str) -> str:
        """-> 'usage_only' (swallow), 'data' (forward), 'done' (forward) or 'ignore'."""
        line = line.strip()
        if not line.startswith("data:"):
            return "ignore"
        payload = line[5:].strip()
        if not payload:
            return "ignore"
        if payload == "[DONE]":
            self.saw_done = True
            return "done"
        try:
            obj = json.loads(payload)
        except ValueError:
            return "data"
        if not isinstance(obj, dict):
            return "data"
        if self.id is None:
            rid = obj.get("id")
            if isinstance(rid, str) and rid:
                self.id = rid
        usage = obj.get("usage")
        if isinstance(usage, dict) and usage:
            self.usage = usage
        choices = obj.get("choices")
        usage_only = isinstance(choices, list) and not choices and bool(self.usage)
        if isinstance(choices, list):
            for ch in choices:
                if not isinstance(ch, dict):
                    continue
                delta = ch.get("delta") if isinstance(ch.get("delta"), dict) else {}
                reasoning = delta.get("reasoning_content")
                content = delta.get("content")
                if isinstance(reasoning, str) and reasoning:
                    if self.first_token_at is None:
                        self.first_token_at = time.perf_counter()
                    self.tokens += 1
                    if not self._saw_thought:
                        self._saw_thought = True
                        activity_push("thought", turn=self.turn)
                if isinstance(content, str) and content:
                    if self.first_token_at is None:
                        self.first_token_at = time.perf_counter()
                    self.tokens += 1
                    if not self._saw_reply:
                        self._saw_reply = True
                        activity_push("reply", turn=self.turn)
                tcs = delta.get("tool_calls")
                if isinstance(tcs, list):
                    for tc in tcs:
                        if not isinstance(tc, dict):
                            continue
                        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                        key = fn.get("name") or tc.get("id")
                        if key and key not in self._tools_seen:
                            self._tools_seen.add(key)
                            activity_push("tool", turn=self.turn, name=fn.get("name"))
                fr = ch.get("finish_reason")
                if fr:
                    self.finish = _finish_label(fr)
        return "usage_only" if usage_only else "data"


def _finish_label(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    txt = str(raw).strip().lower()
    return txt or None


def record_chat_tap(tap: ChatTap, stats_before: int, error: Optional[str] = None,
                    client_gone: bool = False) -> Optional[Dict[str, Any]]:
    """Turn one tap into a history row + session totals (called once per request)."""
    try:
        LOGWATCH.refresh(force=True)
    except Exception:
        pass
    # Exact match first: the tap knows the engine's chatcmpl id, and the log carries the same
    # id. Only when that fails do we fall back to "a new record appeared since we started".
    exact = LOGWATCH.find_record(getattr(tap, "id", None)) or {}
    last = LOGWATCH.latest_last() or {}
    correlated = bool(last) and LOGWATCH.count > stats_before
    src: Dict[str, Any] = exact or (last if correlated else {})

    duration = getattr(tap, "frozen_duration", None)
    if not isinstance(duration, (int, float)):
        duration = round(max(0.0, time.perf_counter() - tap.t0), 3)
    usage = tap.usage or {}
    prompt_tokens = _i(usage.get("prompt_tokens"))
    generated = _i(usage.get("completion_tokens"))
    if generated is None:
        generated = tap.tokens or _i(src.get("generated_tokens"))
    if prompt_tokens is None:
        prompt_tokens = _i(src.get("prompt_tokens"))

    ttft = round(max(0.0, tap.first_token_at - tap.t0), 3) if tap.first_token_at else None
    if ttft is None and src.get("ttft_s") is not None:
        ttft = _f(src.get("ttft_s"))

    decode_tok_s: Optional[float] = None
    if generated and duration > 0:
        if ttft is not None and duration > ttft:
            decode_s = max(1e-6, duration - ttft)
            decode_tok_s = (generated - 1) / decode_s if generated > 1 else generated / decode_s
        else:
            decode_tok_s = generated / duration
        decode_tok_s = round(decode_tok_s, 1)
    elif src:
        decode_tok_s = _f(src.get("tok_s")) or (
            round(float(src["generated_tokens"]) / float(src["decode_s"]), 1)
            if src.get("generated_tokens") and src.get("decode_s") else None)

    prefill_tok_s = round(prompt_tokens / ttft, 1) if (prompt_tokens and ttft and ttft > 0) else None
    if prefill_tok_s is None and src.get("prompt_tokens") and src.get("prefill_s"):
        prefill_tok_s = round(float(src["prompt_tokens"]) / float(src["prefill_s"]), 1)

    tpr = _round_or_none(src.get("tokens_per_round")) or _round_or_none(src.get("accept_per_round"))
    if tpr is None:
        try:
            lr = (ENGINE.stats() or {}).get("last_request") or {}
            tpr = _round_or_none(lr.get("spec_tokens_per_round"))
        except Exception:
            tpr = None

    queued_s: Optional[float] = None
    if src.get("queued_s") is not None:
        queued_s = _f(src.get("queued_s"))

    if error:
        finish = "error"
    elif tap.finish:
        finish = tap.finish
    elif client_gone:
        finish = "cancelled"          # the client really did hang up, not the engine
    elif tap.saw_done:
        finish = "stop"
    else:
        finish = "error"

    row = {
        "ts": iso_now(),
        "prompt_tokens": prompt_tokens,
        "generated_tokens": generated,
        "ttft_s": ttft,
        "prefill_tok_s": prefill_tok_s,
        "decode_tok_s": decode_tok_s,
        "duration_s": duration,
        "tokens_per_round": tpr,
        "queued_s": queued_s,
        "finish": finish,
        # cold/hot classification source (CONTRACT-3): `reused` = prefix tokens served from cache
        "reuse": src.get("reuse"),
        "reused": _i(src.get("reused")),
    }
    if error:
        row["error"] = str(error)[:200]
    recorded = SESSION.record(row)
    if MINMAX is not None:
        _rid = (exact or {}).get("id") or getattr(tap, "id", None)
        if _rid:
            _minmax_observe_once(recorded, _rid)
    try:
        activity_push("done", turn=getattr(tap, "turn", None), id=tap.id,
                      finish=row.get("finish"), prompt_tokens=prompt_tokens,
                      generated_tokens=generated, ttft_s=ttft, decode_tok_s=decode_tok_s,
                      prefill_tok_s=prefill_tok_s, tokens_per_round=tpr,
                      reused=row.get("reused"), reuse=row.get("reuse"),
                      duration_s=duration, error=row.get("error"))
    except Exception as exc:
        LOG.debug("activity done push failed: %s", exc)
    return recorded



def engine_model_id() -> Optional[str]:
    now = time.time()
    if _MODEL_ID_CACHE["id"] and (now - _MODEL_ID_CACHE["t"]) < 10:
        return _MODEL_ID_CACHE["id"]
    mid = ENGINE.model_id()
    base = ENGINE._base()
    if not mid and base:
        try:
            r = requests.get(f"{base}/v1/models", headers=ENGINE._headers(), timeout=2.0)
            if r.status_code == 200:
                data = (r.json() or {}).get("data") or []
                if data and isinstance(data[0], dict):
                    mid = data[0].get("id")
        except (requests.RequestException, ValueError):
            mid = None
    if mid:
        _MODEL_ID_CACHE["id"] = mid
        _MODEL_ID_CACHE["t"] = now
    return mid


def apply_chat_guard(body: Dict[str, Any], prof: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """CONTRACT-4 language guard for /api/chat (pure, so tests can drive it directly).

    `system_prompt` is prepended as a system message ONLY when the request has no
    system/developer message of its own; `enable_thinking` fills in the request field
    only when neither `enable_thinking` nor `chat_template_kwargs.enable_thinking`
    is present. Both are no-ops when the profile leaves them None.
    """
    if not isinstance(body, dict) or not isinstance(prof, dict):
        return body
    sys_prompt = prof.get("system_prompt")
    if isinstance(sys_prompt, str) and sys_prompt.strip():
        msgs = body.get("messages")
        if isinstance(msgs, list) and not any(
                isinstance(m, dict) and str(m.get("role", "")).lower() in ("system", "developer")
                for m in msgs):
            body["messages"] = [{"role": "system", "content": sys_prompt.strip()}] + msgs
    think_default = prof.get("enable_thinking")
    if isinstance(think_default, bool):
        ctk = body.get("chat_template_kwargs")
        has_kw = isinstance(ctk, dict) and ctk.get("enable_thinking") is not None
        if "enable_thinking" not in body and not has_kw:
            body["enable_thinking"] = think_default
    return body


# ---- CONTRACT-5: suite-side language leak filter (optional, per profile) --------------

LEAK_RANGES = (
    (0x0400, 0x052F),    # Cyrillic (+ supplement)
    (0x2E80, 0x2EFF),    # CJK radicals supplement
    (0x3040, 0x30FF),    # Hiragana / Katakana
    (0x31F0, 0x31FF),    # Katakana phonetic extension
    (0x3400, 0x4DBF),    # CJK unified ideographs extension A
    (0x4E00, 0x9FFF),    # CJK unified ideographs
    (0xAC00, 0xD7AF),    # Hangul syllables
    (0xF900, 0xFAFF),    # CJK compatibility ideographs
    (0x20000, 0x2FA1F),  # CJK extensions B-F
)


def is_leak_char(ch: str) -> bool:
    """True for scripts that are never legitimately mixed into a Greek reply."""
    o = ord(ch)
    return any(lo <= o <= hi for lo, hi in LEAK_RANGES)


def _is_greek_letter(ch: str) -> bool:
    o = ord(ch)
    return 0x0370 <= o <= 0x03FF or 0x1F00 <= o <= 0x1FFF


def _is_latin_letter(ch: str) -> bool:
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z")


class LanguageLeakFilter:
    """Strip stray CJK/Cyrillic characters from replies that are written in Greek.

    * The reply's dominant script is decided from the reply itself: once DECIDE_LETTERS
      letters have arrived, a mostly-Greek reply is "greek", anything else passes through
      untouched (so answers genuinely written in Chinese/Japanese/Korean or Russian are
      never damaged).
    * Fenced code blocks (``` ... ```) and «...» / “...” quotes are left verbatim.
    * Incremental for SSE streaming: feed(delta_text) returns the cleaned delta ("" while
      the opening characters are still buffered for the script decision); finish() flushes.
    """

    DECIDE_LETTERS = 12

    def __init__(self) -> None:
        self.mode: Optional[str] = None      # None | "greek" | "pass"
        self.pending = ""
        self.removed: List[str] = []
        self._backticks = 0
        self._in_fence = False
        self._quote: Optional[str] = None

    @staticmethod
    def _counts(text: str) -> Tuple[int, int]:
        g = l = 0
        for ch in text:
            if _is_greek_letter(ch):
                g += 1
            elif _is_latin_letter(ch):
                l += 1
        return g, l

    def _decide(self, text: str) -> str:
        g, l = self._counts(text)
        return "greek" if g >= 4 and g >= l else "pass"

    def feed(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return text if isinstance(text, str) else ""
        if self.mode is None:
            self.pending += text
            g, l = self._counts(self.pending)
            if g + l < self.DECIDE_LETTERS:
                return ""
            self.mode = self._decide(self.pending)
            chunk, self.pending = self.pending, ""
            return self._process(chunk)
        return self._process(text)

    def finish(self) -> str:
        if self.mode is None:
            self.mode = self._decide(self.pending) if self.pending else "pass"
        chunk, self.pending = self.pending, ""
        return self._process(chunk) if chunk else ""

    def _process(self, text: str) -> str:
        if self.mode != "greek" or not text:
            return text
        out: List[str] = []
        for ch in text:
            if ch == "`":
                self._backticks += 1
                out.append(ch)
                if self._backticks == 3:
                    self._in_fence = not self._in_fence
                    self._backticks = 0
                continue
            self._backticks = 0
            if self._quote is None and ch in ("«", "“"):
                self._quote = "»" if ch == "«" else "”"
            elif self._quote is not None and ch == self._quote:
                self._quote = None
            elif not self._in_fence and self._quote is None and is_leak_char(ch):
                self.removed.append(ch)
                continue
            out.append(ch)
        return "".join(out)

    def report(self) -> Optional[Dict[str, Any]]:
        if self.mode != "greek":
            return None
        return {"active": True, "removed": len(self.removed),
                "chars": "".join(dict.fromkeys(self.removed))}


def filter_chat_json(data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Apply LanguageLeakFilter in place to a non-stream chat.completion JSON body."""
    choices = data.get("choices")
    if not isinstance(choices, list):
        return None
    f = LanguageLeakFilter()
    seen = False
    for ch in choices:
        if not isinstance(ch, dict):
            continue
        msg = ch.get("message")
        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
            seen = True
            msg["content"] = f.feed(msg["content"]) + f.finish()
    if not seen:
        return None
    return f.report()


@app.post("/api/chat")
async def api_chat(request: Request):
    if not ENGINE.running():
        return JSONResponse(status_code=503, content={"error": "engine not running"})
    raw = await request.body()
    try:
        body = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        return JSONResponse(status_code=400, content={"error": "body must be JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"error": "body must be a JSON object"})
    if not body.get("model"):
        mid = engine_model_id()
        if mid:
            body["model"] = mid
    # CONTRACT-4 language guard: the running profile can supply a system prompt and a
    # thinking default for plain /api/chat callers (the dashboard chat, curl, quick scripts).
    # A request that already carries its own system/developer message is left untouched, so
    # agent clients (Hermes, OpenCode, OpenAI SDK) keep full control of their own prompt.
    apply_chat_guard(body, ENGINE.config if isinstance(ENGINE.config, dict) else None)
    # CONTRACT-5: optional suite-side filter — strips stray CJK/Cyrillic chars from Greek replies
    guard_on = bool((ENGINE.config or {}).get("language_guard_filter")) if isinstance(ENGINE.config, dict) else False
    stream = body.get("stream", True)
    body["stream"] = bool(stream)
    inject_usage = False
    if stream:
        # Ask the engine for its final usage chunk. When *we* injected the request the suite
        # consumes that chunk for its own telemetry and never forwards it, so the client
        # stream stays byte-identical; when the client asked for it, it gets it.
        opts = body.get("stream_options")
        opts = dict(opts) if isinstance(opts, dict) else {}
        inject_usage = not bool(opts.get("include_usage"))
        opts["include_usage"] = True
        body["stream_options"] = opts

    base = ENGINE._base()
    if not base:
        return JSONResponse(status_code=503, content={"error": "engine not running"})
    url = f"{base}/v1/chat/completions"
    headers = {"Content-Type": "application/json"}
    if ENGINE.api_key:
        headers["Authorization"] = f"Bearer {ENGINE.api_key}"

    if not stream:
        tap = ChatTap()
        stats_before = LOGWATCH.count
        try:
            r = requests.post(url, data=json.dumps(body).encode("utf-8"), headers=headers,
                              timeout=(10, 600))
            ctype = r.headers.get("Content-Type", "application/json")
            out_content = r.content
            try:
                data = r.json()
                if isinstance(data, dict):
                    usage = data.get("usage")
                    if isinstance(usage, dict):
                        tap.usage = usage
                    choices = data.get("choices")
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        fr = choices[0].get("finish_reason")
                        if fr:
                            tap.finish = _finish_label(fr)
                if guard_on and r.status_code < 400 and isinstance(data, dict):
                    rep = filter_chat_json(data)
                    if rep is not None:
                        data["x_language_guard"] = rep
                        out_content = json.dumps(data, ensure_ascii=False).encode("utf-8")
                        ctype = "application/json"
            except ValueError:
                pass
            if r.status_code >= 400:
                record_chat_tap(tap, stats_before, error=f"engine returned {r.status_code}")
            elif tap.finish or tap.usage:
                record_chat_tap(tap, stats_before)
            return Response(content=out_content, status_code=r.status_code, media_type=ctype)
        except requests.RequestException as exc:
            record_chat_tap(tap, stats_before, error=f"engine request failed: {exc}")
            return JSONResponse(status_code=502, content={"error": f"engine request failed: {exc}"})

    def gen():
        tap = ChatTap()
        stats_before = LOGWATCH.count
        q: "queue.Queue" = queue.Queue()
        stop = object()

        guard = LanguageLeakFilter() if guard_on else None
        tmpl: Dict[str, Any] = {"id": "chatcmpl-seppia-guard", "object": "chat.completion.chunk",
                                "created": int(time.time()), "model": body.get("model") or ""}

        def guard_flush_tail() -> None:
            """Emit text still buffered by the filter, then the guard report (if anything was removed)."""
            if guard is None:
                return
            tail_txt = guard.finish()
            if tail_txt:
                chunk = dict(tmpl)
                chunk["choices"] = [{"index": 0, "delta": {"content": tail_txt}, "finish_reason": None}]
                q.put("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n")
            rep = guard.report()
            if rep and rep.get("removed"):
                q.put("event: language_guard\n")
                q.put("data: " + json.dumps({"x_language_guard": rep}, ensure_ascii=False) + "\n\n")

        def forward(line: str) -> None:
            """Forward one SSE data line; with the guard on, delta content is cleaned before it is sent."""
            verdict = tap.feed(line)
            if guard is None:
                if verdict == "usage_only" and inject_usage:
                    return          # telemetry-only chunk: never surface it
                q.put(line + "\n")
                return
            if verdict == "usage_only" and inject_usage:
                return
            payload = line.split("data:", 1)[1].strip()
            if payload == "[DONE]":
                guard_flush_tail()
                q.put(line + "\n")
                return
            try:
                obj = json.loads(payload)
            except ValueError:
                q.put(line + "\n")
                return
            if isinstance(obj, dict):
                for k in ("id", "created", "model", "system_fingerprint"):
                    if obj.get(k) is not None:
                        tmpl[k] = obj[k]
                choices = obj.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    delta = choices[0].get("delta")
                    if isinstance(delta, dict) and isinstance(delta.get("content"), str):
                        delta["content"] = guard.feed(delta["content"])
                        q.put("data: " + json.dumps(obj, ensure_ascii=False) + "\n")
                        return
            q.put(line + "\n")

        def pump() -> None:
            """Drain the engine stream in our own thread, then record the request there.

            The client-facing generator is not a reliable place to record from: when the
            socket closes, uvicorn abandons the generator and its `finally` may never run
            (proved with `curl -o /dev/null`, which silently cost us every row). The pump
            always reaches its end, so a finished request can never vanish from history.
            """
            resp = None
            err: Optional[str] = None
            buf = ""
            saw_done = False
            try:
                resp = requests.post(url, data=json.dumps(body).encode("utf-8"),
                                     headers=headers, stream=True, timeout=(10, 900))
                if resp.status_code >= 400:
                    detail = ""
                    try:
                        detail = resp.text
                    except Exception:
                        detail = ""
                    err = f"engine returned {resp.status_code}"
                    q.put(f"data: {json.dumps({'error': err, 'detail': detail})}\n\n")
                    q.put("data: [DONE]\n\n")
                    return
                for raw_chunk in resp.iter_content(chunk_size=None):
                    if not raw_chunk:
                        continue
                    buf += raw_chunk.decode("utf-8", "replace")
                    while "\n" in buf:
                        line, buf = buf.split("\n", 1)
                        if line.strip().startswith("data:"):
                            forward(line)
                            if line.strip() == "data: [DONE]":
                                saw_done = True
                        else:
                            q.put(line + "\n")
                tail = buf.strip()
                if tail:
                    if tail.startswith("data:"):
                        forward(tail)
                        if tail.strip() == "data: [DONE]":
                            saw_done = True
                    else:
                        q.put(tail + "\n")
                if guard is not None and not saw_done:
                    guard_flush_tail()
                    q.put("data: [DONE]\n\n")
            except requests.RequestException as exc:
                err = f"engine stream failed: {exc}"
                q.put(f"data: {json.dumps({'error': err})}\n\n")
                q.put("data: [DONE]\n\n")
            except Exception as exc:                      # never let a proxy bug hide a row
                err = f"proxy stream failed: {exc}"
                LOG.exception("chat pump failed")
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                try:
                    if err:
                        record_chat_tap(tap, stats_before, error=err)
                    else:
                        record_chat_tap(tap, stats_before)
                except Exception:
                    LOG.exception("chat record failed")
                q.put(stop)

        threading.Thread(target=pump, name="chat-pump", daemon=True).start()

        try:
            while True:
                item = q.get()
                if item is stop:
                    return
                yield item
        except (GeneratorExit, asyncio.CancelledError):
            # the client hung up; the pump keeps draining and still records the request
            raise

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "Connection": "keep-alive",
                                      "X-Accel-Buffering": "no"})


@app.api_route("/api/proxy/{path:path}",
               methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def api_proxy(path: str, request: Request):
    if not ENGINE.running():
        return JSONResponse(status_code=503, content={"error": "engine not running"})
    base = ENGINE._base()
    if not base:
        return JSONResponse(status_code=503, content={"error": "engine not running"})
    url = f"{base}/{path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    raw = await request.body()
    headers = {"Content-Type": request.headers.get("content-type", "application/json")}
    if ENGINE.api_key:
        headers["Authorization"] = f"Bearer {ENGINE.api_key}"
    method = request.method
    try:
        r = requests.request(method, url, data=raw if raw else None, headers=headers,
                             timeout=(10, 600))
    except requests.RequestException as exc:
        return JSONResponse(status_code=502, content={"error": f"engine request failed: {exc}"})
    return Response(content=r.content, status_code=r.status_code,
                    media_type=r.headers.get("Content-Type", "application/json"))


# ---- static dashboard ----------------------------------------------------------------

@app.get("/")
def index():
    idx = WEBUI_DIR / "index.html"
    if idx.is_file():
        return FileResponse(idx, media_type="text/html")
    return HTMLResponse(
        "<!doctype html><html><head><meta charset='utf-8'><title>Seppia Suite</title></head>"
        "<body style='font:14px/1.6 system-ui;padding:40px;background:#111;color:#ddd'>"
        "<h1>Seppia Suite</h1><p>dashboard not built yet</p>"
        "<p>The backend is running. Drop the dashboard files into "
        f"<code>{WEBUI_DIR}</code> and reload.</p>"
        "<p>API: <a style='color:#8cf' href='/api/state'>/api/state</a></p>"
        "</body></html>",
        status_code=200,
    )


if WEBUI_DIR.is_dir():
    app.mount("/", StaticFiles(directory=str(WEBUI_DIR), html=True), name="webui")


# --------------------------------------------------------------------------------------

if __name__ == "__main__":
    import socket as _socket

    _busy = False
    try:
        with _socket.create_connection(("127.0.0.1", SUITE_PORT), timeout=0.5):
            _busy = True
    except OSError:
        pass
    if _busy:
        print(f"[suite] port {SUITE_PORT} is already in use — another suite instance is running; exiting without binding.", flush=True)
        raise SystemExit(0)
    try:
        uvicorn.run(app, host=SUITE_HOST, port=SUITE_PORT, log_level="info")
    except OSError as exc:
        print(f"[suite] FATAL: could not bind {SUITE_HOST}:{SUITE_PORT}: {exc}", flush=True)
        raise SystemExit(1)
