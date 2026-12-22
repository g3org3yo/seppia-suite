#!/usr/bin/env python3
"""Validate (and optionally import) Seppia Launch-profile presets.

The presets in this folder are flat profile objects in the same schema that
server.py persists in config/launcher_config.json -> "profiles" and mirrors to
config/profiles/<id>.json.  Nothing here talks to the engine (:8014); the only
network call is the optional import into the running Seppia Suite dashboard
(default http://127.0.0.1:8470, POST/PUT /api/profiles).

Usage:
    python presets/import_presets.py                 # validate only (default)
    python presets/import_presets.py --print-argv    # also show the serve args
    python presets/import_presets.py --apply         # POST new profiles
    python presets/import_presets.py --apply --update  # also PUT existing ids

The shipped presets carry placeholder paths (C:/models/your-model/...) so no
machine-specific path is baked into the repo; validation warns about them and
you edit model_path / drafter_path / extra_args before the first launch.

Import never touches the active profile: it only adds new profile ids (or,
with --update, updates a preset id that already exists).  It never deletes a
profile either - remove superseded ids yourself from the Launch tab.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import urllib.error
import urllib.request

# ---------------------------------------------------------------------------
# Schema knowledge (from server.py LAUNCH_DEFAULTS + engine `serve --help-all`)
# ---------------------------------------------------------------------------
LAUNCH_DEFAULTS = {
    "model_path": None, "drafter": "dflash2", "drafter_path": None,
    "quant": {"kv": "seal2"}, "ctx": 32768, "max_model_len": None,
    "host": "127.0.0.1", "port": 8013, "embed_host": True, "kv_grow": True,
    "vram_budget": None, "vision": "auto", "device": 0, "log_level": "INFO",
    "no_banner": False, "api_key": None, "extra_args": [], "env": {},
    "auto_open_dashboard": True, "minimize_launcher": True,
    "engine_profile": "3090", "prefill_chunk": None, "min_confidence": None,
    "draft_tokens": None, "moe_host_mb": None, "max_queue": 4,
    "kv_host_budget": None, "kv_disk": None, "kv_disk_budget": None,
    "temperature": None, "top_p": None, "top_k": None, "min_p": None,
    "presence_penalty": None, "frequency_penalty": None,
    "repeat_penalty": None, "repeat_last_n": None, "enable_thinking": None,
    "system_prompt": None, "language_guard_filter": None,
}
BOOKKEEPING = ("created", "updated", "last_launched", "launch_count")

VALID_DRAFTER = {"auto", "none", "dspark", "dflash2", "mtp", "suffix", "hybrid"}
VALID_ENGINE_PROFILE = {"auto", "3090", "4090", "5090", "none"}
VALID_DENSE = {"bf16", "fp8", "int8", "int4"}
VALID_KV_QWEN4 = {"bf16", "fp8", "int8", "seal4", "seal42", "seal3", "seal2"}
VALID_KV_INKLING2 = VALID_KV_QWEN4 | {"k8v4", "int4", "fp4", "tq4", "tq3"}
VALID_DRAFT_QUANT = {"int4", "int8", "bf16"}
VALID_VISION_QUANT = {"auto", "bf16", "fp8", "int8", "int4", "w4a8"}


PLACEHOLDER_TOKENS = ("your-model", "your-drafter", "your-suffix-corpus")


def placeholders(p: dict) -> list:
    """Paths still holding the starter placeholder (C:/models/your-model/...)."""
    found = []
    for key in ("model_path", "drafter_path"):
        val = p.get(key)
        if isinstance(val, str) and any(t in val for t in PLACEHOLDER_TOKENS):
            found.append(f"{key}={val}")
    for i, extra in enumerate(p.get("extra_args") or []):
        if isinstance(extra, str) and any(t in extra for t in PLACEHOLDER_TOKENS):
            found.append(f"extra_args[{i}]={extra}")
    return found


def validate(p: dict, name: str) -> "tuple[list, list]":
    """Returns (errors, warnings).  Warnings never block validation."""
    errs: list = []
    warns: list = []
    if not isinstance(p.get("id"), str) or not p.get("id").strip():
        errs.append("id must be a non-empty string")
    if not isinstance(p.get("name"), str) or not p.get("name").strip():
        errs.append("name must be a non-empty string")
    mp = p.get("model_path")
    if not isinstance(mp, str) or not mp.strip():
        errs.append("model_path is required")
    elif any(t in mp for t in PLACEHOLDER_TOKENS):
        warns.append(f"model_path is a placeholder - edit it before launching: {mp}")
    elif not os.path.exists(mp):
        errs.append(f"model_path does not exist on this machine: {mp}")
    if p.get("drafter") in ("dflash2", "hybrid") and not p.get("drafter_path"):
        warns.append("drafter_path is empty - the engine will only search <MODEL>/dflash2 or <MODEL>-DFlash2")

    d = p.get("drafter", "dflash2")
    if d not in VALID_DRAFTER:
        errs.append(f"drafter={d!r} not in {sorted(VALID_DRAFTER)}")
    ep = p.get("engine_profile", "3090")
    if ep is not None and ep not in VALID_ENGINE_PROFILE:
        errs.append(f"engine_profile={ep!r} not in {sorted(VALID_ENGINE_PROFILE)}")

    q = p.get("quant", {"kv": "seal2"})
    if isinstance(q, str):
        pass  # allowed by server: quant_arg passes strings verbatim
    elif isinstance(q, dict):
        if "dense" in q and q["dense"] not in VALID_DENSE:
            errs.append(f"quant.dense={q['dense']!r} not in {sorted(VALID_DENSE)}")
        # Presets target Qwen4: k8v4/int4/fp4/tq4/tq3 are Inkling-2-Mini only.
        if "kv" in q and q["kv"] not in VALID_KV_QWEN4:
            errs.append(f"quant.kv={q['kv']!r} not valid for Qwen4 (allowed: {sorted(VALID_KV_QWEN4)})")
        if "draft" in q and q["draft"] not in VALID_DRAFT_QUANT:
            errs.append(f"quant.draft={q['draft']!r} not in {sorted(VALID_DRAFT_QUANT)}")
        if "vision" in q and q["vision"] not in VALID_VISION_QUANT:
            errs.append(f"quant.vision={q['vision']!r} not in {sorted(VALID_VISION_QUANT)}")
    else:
        errs.append("quant must be a dict or string")

    ctx = p.get("ctx")
    if not isinstance(ctx, int) or isinstance(ctx, bool) or ctx < 16:
        errs.append(f"ctx must be an integer >= 16 (got {ctx!r})")

    vb = p.get("vram_budget")
    if vb is not None and not (isinstance(vb, (int, float)) or isinstance(vb, str)):
        errs.append(f"vram_budget must be a number/string/null (got {vb!r})")

    for k in ("embed_host", "kv_grow", "no_banner", "enable_thinking", "language_guard_filter"):
        v = p.get(k)
        if v is not None and not isinstance(v, (bool, str)):
            errs.append(f"{k} must be bool/string/null (got {v!r})")
    for k, lo, hi in (("temperature", 0, 2), ("top_p", 0, 1), ("min_p", 0, 1),
                      ("presence_penalty", -2, 2), ("frequency_penalty", -2, 2),
                      ("min_confidence", 0, 1)):
        v = p.get(k)
        if v is not None and not (isinstance(v, (int, float)) and lo <= float(v) <= hi):
            errs.append(f"{k}={v!r} outside [{lo}, {hi}]")
    for k in ("top_k", "repeat_last_n", "prefill_chunk", "draft_tokens"):
        v = p.get(k)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool)):
            errs.append(f"{k} must be an int or null (got {v!r})")
    if not isinstance(p.get("extra_args", []), list):
        errs.append("extra_args must be a list")
    if not isinstance(p.get("env", {}), dict):
        errs.append("env must be an object")
    return errs, warns


def fmt_size(v) -> str:
    if isinstance(v, bool) or v is None:
        return ""
    if isinstance(v, (int, float)):
        return f"{v:g}gb"
    return str(v).strip()


def quant_arg(q) -> str:
    if isinstance(q, str):
        return q.strip()
    if not isinstance(q, dict):
        return ""
    order = ["dense", "exl3_dense", "expert", "draft", "kv", "vision"]
    parts = [f"{k}={q[k]}" for k in order if q.get(k) not in (None, "", False)]
    parts += [f"{k}={v}" for k, v in q.items() if k not in order and v not in (None, "", False)]
    return ",".join(parts)


def serve_argv(p: dict) -> list:
    """Display-only mirror of server.build_argv (python side) for the preset."""
    a = ["seppia.exe", "serve", str(p.get("model_path") or "")]
    q = quant_arg(p.get("quant"))
    if q:
        a += ["--quant", q]
    if p.get("ctx") not in (None, "", "auto"):
        a += ["--ctx", str(p["ctx"])]
    if p.get("drafter"):
        a += ["--drafter", str(p["drafter"])]
    if p.get("drafter_path"):
        a += ["--drafter-path", str(p["drafter_path"])]
    if p.get("host"):
        a += ["--host", str(p["host"])]
    if p.get("port"):
        a += ["--port", str(p["port"])]
    e = p.get("embed_host")
    if e is True:
        a += ["--embed-host"]
    elif e is False:
        a += ["--no-embed-host"]
    elif isinstance(e, str) and e.strip():
        a += ["--embed-host", e.strip()]
    g = p.get("kv_grow")
    if g is True:
        a += ["--kv-grow", "on"]
    elif g is False:
        a += ["--no-kv-grow"]
    elif isinstance(g, str) and g.strip():
        a += ["--kv-grow", g.strip()]
    if p.get("vram_budget") not in (None, ""):
        s = fmt_size(p["vram_budget"])
        if s:
            a += ["--vram-budget", s]
    v = p.get("vision")
    if v is True:
        a += ["--vision", "on"]
    elif v is False:
        a += ["--no-vision"]
    elif isinstance(v, str) and v.strip():
        a += ["--vision", v.strip()]
    if p.get("device") is not None:
        a += ["--device", str(p["device"])]
    if isinstance(p.get("engine_profile"), str) and p["engine_profile"].strip():
        a += ["--profile", p["engine_profile"].strip().lower()]
    if p.get("prefill_chunk"):
        a += ["--prefill-chunk", str(p["prefill_chunk"])]
    if p.get("min_confidence") not in (None, ""):
        a += ["--min-confidence", f"{float(p['min_confidence']):g}"]
    if p.get("draft_tokens"):
        a += ["--draft-tokens", str(p["draft_tokens"])]
    if p.get("moe_host_mb") not in (None, "", False):
        a += ["--moe-host-mb", str(p["moe_host_mb"])]
    if p.get("kv_host_budget") not in (None, "", False):
        a += ["--kv-host-budget", str(p["kv_host_budget"])]
    if p.get("kv_disk") not in (None, "", False):
        a += ["--kv-disk", str(p["kv_disk"])]
    if p.get("kv_disk_budget") not in (None, "", False):
        a += ["--kv-disk-budget", str(p["kv_disk_budget"])]
    if p.get("max_queue") is not None:
        a += ["--max-queue", str(p["max_queue"])]
    for key, flag in (("temperature", "--temperature"), ("top_p", "--top-p"),
                      ("min_p", "--min-p"), ("presence_penalty", "--presence-penalty"),
                      ("frequency_penalty", "--frequency-penalty"),
                      ("repeat_penalty", "--repeat-penalty")):
        val = p.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                a += [flag, f"{float(val):g}"]
            except (TypeError, ValueError):
                pass
    for key, flag in (("top_k", "--top-k"), ("repeat_last_n", "--repeat-last-n")):
        if p.get(key) is not None:
            a += [flag, str(p[key])]
    if p.get("log_level"):
        a += ["--log-level", str(p["log_level"])]
    if p.get("no_banner"):
        a += ["--no-banner"]
    for extra in p.get("extra_args") or []:
        if extra is not None and str(extra) != "":
            a.append(str(extra))
    return a


def http_json(method: str, url: str, payload=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        body = r.read().decode("utf-8", "replace")
    return json.loads(body) if body.strip() else {}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--print-argv", action="store_true", help="show the serve argv per preset")
    ap.add_argument("--apply", action="store_true", help="import into the running suite via /api/profiles")
    ap.add_argument("--update", action="store_true", help="with --apply: PUT presets whose id already exists")
    ap.add_argument("--url", default="http://127.0.0.1:8470", help="suite base URL")
    args = ap.parse_args()

    files = sorted(glob.glob(os.path.join(args.dir, "*.json")))
    if not files:
        print("no preset .json files found in", args.dir)
        return 2

    print(f"validating {len(files)} preset(s) in {args.dir}")
    presets, bad = [], 0
    for fn in files:
        try:
            p = json.load(open(fn, encoding="utf-8"))
        except Exception as exc:
            print(f"FAIL {os.path.basename(fn)}: {exc}")
            bad += 1
            continue
        errs, warns = validate(p, os.path.basename(fn))
        if errs:
            bad += 1
            print(f"FAIL {os.path.basename(fn)}")
            for e in errs:
                print("   -", e)
            continue
        for w in warns:
            print(f"warn {os.path.basename(fn)}: {w}")
        presets.append(p)
        q = p.get("quant") or {}
        print(f"ok   {p['id']:<22} {p.get('engine_profile'):<5} "
              f"dense={q.get('dense', '-'):<4} kv={q.get('kv', '-'):<5} "
              f"ctx={p.get('ctx'):<7} drafter={p.get('drafter'):<7} "
              f"vram={p.get('vram_budget') or 'auto(engine)'}")
        if args.print_argv:
            print("     argv:", " ".join(serve_argv(p)))
    if bad:
        print(f"\n{bad} preset(s) invalid - nothing imported")
        return 1
    print(f"\nall {len(presets)} preset(s) valid")

    if not args.apply:
        print("dry-run only (use --apply to import into the suite at %s)" % args.url)
        return 0

    base = args.url.rstrip("/")
    try:
        existing = {x.get("id") for x in http_json("GET", base + "/api/profiles").get("profiles", [])}
    except Exception as exc:
        print(f"cannot reach {base}: {exc}")
        return 3

    print(f"suite reachable, {len(existing)} profile(s) currently saved")
    created = updated = skipped = 0
    for p in presets:
        pid = p["id"]
        cfg = {k: v for k, v in p.items() if k not in ("id", "name") + BOOKKEEPING}
        payload = {"id": pid, "name": p["name"], "config": cfg}
        try:
            if pid in existing:
                if not args.update:
                    print(f"skip {pid} (exists)")
                    skipped += 1
                    continue
                res = http_json("PUT", f"{base}/api/profiles/{pid}",
                                {"name": p["name"], "config": cfg})
                updated += 1
            else:
                res = http_json("POST", base + "/api/profiles", payload)
                pid = res.get("id", pid)
                created += 1
            print(f"ok   {pid} -> {res}")
        except urllib.error.HTTPError as exc:
            print(f"FAIL {pid}: HTTP {exc.code} {exc.read().decode('utf-8', 'replace')[:300]}")
            bad += 1
        except Exception as exc:
            print(f"FAIL {pid}: {exc}")
            bad += 1
    print(f"\ncreated={created} updated={updated} skipped={skipped} failed={bad}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
