# Seppia Suite — CONTRACT v2 (telemetry expansion)

Additive to `CONTRACT.md`. The base STATE object stays; these fields are **added**.
Both sides (backend `server.py`, frontend `webui/`) implement exactly this.

## engine (additions)
```
precision         "dense=int8 expert=iq4_xs/q4_k kv=seal2"   # /v1/stats.precision
dense_map         "wproj0-2:q5_k,wproj3:q8_0,..."            # /v1/stats.dense (per-layer quant map, may be long)
cc                86          # compute capability  /v1/stats.gpu.cc
sms               82          # SM count            /v1/stats.gpu.sms
prefill_chunk     2048        # /v1/stats.prefill_chunk_tokens
min_confidence    0.8         # /v1/stats.drafter.min_confidence
has_vision        true        # /v1/stats.has_vision
edit              "none"      # /v1/stats.edit
profile           "3090"      # from launch config (--profile), null if not set
max_model_len     262144      # /v1/models
modalities        ["text","image"]
```

## system
```
cpu_name, cpu_pct, ram_used_bytes, ram_total_bytes, swap_used_bytes, swap_total_bytes   # /v1/stats.system
```

## kv (additions)
```
grow_mapped_tokens  16384     # parsed from log "kv-grow VMM 16384/262144 tokens mapped"
grow_mapped_bytes   125829120 # parsed from the same line "(120/850 MiB)"
```

## parking
```
host: {slots_used, used_bytes, budget_bytes}
disk: null | {used_bytes, budget_bytes, dir}
```

## drafter  (parsed from the engine log at startup; null fields if not found)
```
kind "dflash2", layers 5, block 8, ring 2048, format "int8",
draft_ws_mib 0.73, commit_ws_mib 46.0, scratch_mib 46.0, heap_mib 446.6
```
Source line: `dflash2: loaded 5 layers, block=8, ring=2048, format=int8, draft_ws=0.73 MiB, commit_ws=46.00 MiB, scratch=46.00 MiB, heap=446.6 MiB`

## nvidia  (nvidia-smi, extended — 1 s cache, `--format=csv,noheader,nounits`)
```
name, util_pct, temp_c, power_w, power_limit_w,
clocks_sm_mhz, clocks_mem_mhz, fan_pct,
throttle        # "none" or active reasons, from --query-gpu=clocks_throttle_reasons.active (bitmask hex → names)
pcie_gen, pcie_width
procs: [{pid, name, vram_mib}]   # nvidia-smi --query-compute-apps=pid,process_name,used_memory
```
If a field is unsupported on the driver it must be `null`, never guessed.

## session  (computed BY THE SUITE, not the engine — accumulate per successful request)
```
requests, prompt_tokens, generated_tokens, total_s,
decode_avg, decode_p50, decode_p95, ttft_avg, ttft_p50, ttft_p95,
tokens_per_round_avg, started_at
```
Computed from the suite's own request history (the proxy sees every request). Reset when a new engine starts.

## history  (ring buffer, last 50 completed requests, newest first)
```
[{seq, ts, prompt_tokens, generated_tokens, ttft_s, prefill_tok_s, decode_tok_s,
  duration_s, tokens_per_round, finish}]
```
`finish` = the stream's real `finish_reason` ("stop"/"length"/"error"), never the engine's misleading `"cancelled"`.

## logstats  (parsed per-request log lines — see LOG-TELEMETRY.md)
Provider may be `null` when the log gives nothing. Shape is decided by the log-parser agent;
the UI must render whatever keys exist as a generic key/value list plus explicit cards for
known keys (`accept`, `accept_rate`, `kv_reuse`, `park_tokens`, `rounds`).

**Correction (verified live):** the per-request lines (`chat id=…`, `[seppia:perf]`,
`request id=…`) are emitted at the default `INFO` level as well — `DEBUG` is *not* required.


## Launch fields (additions to the launch config — both sides)

```
engine_profile   "3090" | "4090" | "5090" | "auto" | "none"   -> --profile
prefill_chunk    2048|1024|4096|null                          -> --prefill-chunk
min_confidence   0.0..1.0 | null                              -> --min-confidence
draft_tokens     1..16 | null                                 -> --draft-tokens
moe_host_mb      "auto" | number | null                       -> --moe-host-mb
max_queue        4                                            -> --max-queue
kv_host_budget   "auto" | "8gb" | null                        -> --kv-host-budget
kv_disk          "off" | "auto" | null                        -> --kv-disk
log_level        default "DEBUG" for new profiles (DEBUG is what unlocks per-request telemetry)
```

Default profiles must ship `log_level: "DEBUG"` and `engine_profile: "3090"`, because DEBUG is the
only way to get `accept`, `queued_s` and the kernel-flag line, and `--profile 3090` is the tested
serving profile for this machine.

> Correction (verified live 2026-12-14): per-request lines are emitted at the default `INFO`
> level as well — `DEBUG` is *not* required. See CONTRACT-3 for the current telemetry contract.

---

## CONTRACT-3 additions (implemented)

### `/api/state` extra keys

```jsonc
"lifecycle": {
  "available": true,
  "job": {"available": true, "assigned": true, "pid": 21552, "error": null},
  "guard": {"installed": true, "ran": false, "reason": null},
  "heartbeat": {"last_beat": "ISO", "age_s": 1.2, "grace_s": 20.0, "armed": true,
                "fired": false, "beats": 412, "byes": 0, "clients": 1},
  "ui": {"stop_engine_on_exit": true, "stop_on_close_force": false, "close_grace_s": 20},
  "engine_pid": 21552,
  "orphans": []
},
"minmax": {"rule": "...", "session": {...}, "all": {...}, "persist": {...}}
```

### `ui` config keys (schema stays 2, keys are additive)

| key | default | effect |
|---|---|---|
| `stop_engine_on_exit` | `true` | master switch for `ui-closed`, `uvicorn-shutdown`, `api-quit`, guard and job object |
| `stop_on_close_force` | `false` | `false` = wait up to 10 s for an in-flight reply before stopping |
| `close_grace_s` | `20` | heartbeat silence before a close is assumed (clamped 5…300) |

### New endpoints

| method | path | returns |
|---|---|---|
| GET | `/api/minmax` | full document (`rule`, `session`, `all`, `persist`) |
| GET | `/api/minmax?scope=session\|all` | one scope + `rule` + `persist` |
| POST | `/api/minmax/reset` | `{"ok":true,"session":{...}}` — session only, all-time is permanent |
| GET | `/api/lifecycle` | the `lifecycle` block above |
| POST | `/api/ui/heartbeat` | `{"client":"..."}` → heartbeat status |
| POST | `/api/ui/bye` | heartbeat armed for immediate close (5 s cap) |
| POST | `/api/quit` | stops the engine, flushes telemetry, exits the process |

Per-request history rows gained `reuse` (str) and `reused` (int) — the cold/hot classifier reads
`reused`: `0`/missing → `cold`, `> 0` → `hot`.


