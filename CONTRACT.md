# Seppia Suite — internal build contract

Everything in this folder is standalone. **Never modify anything outside the suite folder.**
The official seppia install (`..\win\`, `..\dist\`, `..\START-*.bat`) is read-only for us: we only *exec* it.

## Layout

```
<seppia install>\<any name>\
  Start_Seppia_Launcher.bat     one-click: starts suite server, opens browser
  server.py                     suite backend (FastAPI/uvicorn) + engine supervisor + API proxy
  webui/                        static dashboard (tokens.css, app.css, app.js, index.html, icons.svg, fonts/)
  config/
    launcher_config.json        last-used settings (auto-written by the suite)
    profiles/*.json             saved presets (one file per profile)
  logs/
    suite.log                   suite server log
    engine-<timestamp>.log      one file per engine launch (raw seppia stdout/stderr)
  README.md
```

## Suite backend contract (port 8470 by default)

The browser never talks to seppia directly; it talks to the suite, which proxies.
That keeps one origin (no CORS), hides the engine port, and lets the suite inject telemetry.

| Method | Path | Purpose | Response |
|---|---|---|---|
| GET  | `/` | dashboard static | HTML |
| GET  | `/api/state` | one-shot full state | see STATE below |
| GET  | `/api/events` | SSE stream of state + new log lines | `event: state` / `event: log` |
| POST | `/api/engine/start` | start engine with body = launch config | `{ok, pid, port}` |
| POST | `/api/engine/stop` | graceful stop | `{ok}` |
| POST | `/api/engine/restart` | stop + start last config | `{ok}` |
| GET  | `/api/models` | autodetected models on disk | `{models:[{id,name,path,gguf_bytes,shards,drafters:[...],heretic:bool}]}` |
| GET  | `/api/config` | current launcher config | config JSON |
| PUT  | `/api/config` | patch + persist launcher config | config JSON |
| GET  | `/api/profiles` | list saved profiles | `{profiles:[{id,name,updated,config}]}` |
| POST | `/api/profiles` | save profile `{name, config}` | `{id}` |
| DELETE | `/api/profiles/{id}` | delete profile | `{ok}` |
| GET  | `/api/logs?tail=N` | recent engine log lines | `{lines:[...]}` |
| GET  | `/api/gpu` | nvidia-smi telemetry | `{name,vram_used_mib,vram_total_mib,util_pct,temp_c,power_w}` |
| GET  | `/api/metrics` | decode tok/s + acceptance, scraped from engine | `{tps_decode,tps_prefill,accept,drafted,accepted}` |
| POST | `/api/chat` | proxy to engine `/v1/chat/completions` (stream passthrough) | SSE |
| ANY  | `/api/proxy/{path}` | raw passthrough to engine | upstream response |

## STATE object

```json
{
  "engine": {"running": true, "pid": 12345, "port": 8014, "ready": true, "busy": false,
             "model": "qwen4-35b-a3b", "model_path": "...",
             "quant": "dense=int8 expert=iq4_xs/q4_k kv=seal2", "ctx": 262144, "drafter": "dflash2",
             "started_at": "2026-12-14T09:00:00", "uptime_s": 42, "ready_s": 11.3,
             "last_error": null},
  "gpu": {"name": "NVIDIA GeForce RTX 3090", "vram_used_bytes": 22206537728,
          "vram_total_bytes": 25769279488, "util_pct": 14, "temp_c": 36,
          "power_w": 25.1, "power_limit_w": 350.0},
  "system": {"cpu_name": "...", "cpu_pct": 12.8, "ram_used_bytes": 0, "ram_total_bytes": 0},
  "kv": {"format": "seal2", "bytes": 25231360, "used_tokens": 54, "max_tokens": 262144},
  "last_request": {"prompt_tokens": 30, "generated_tokens": 25, "ttft_s": 0.49,
                   "prefill_tok_s": 60.9, "decode_tok_s": 222.8, "decode_s": 0.108,
                   "spec_rounds": 7, "spec_accepted_tokens": 17, "spec_tokens_per_round": 3.43,
                   "reuse": "none", "finish": "stop"},
  "parking": {"host_slots": 0, "host_bytes": 0, "host_budget_bytes": 7738500096},
  "queue": {"running": false, "waiting": 0, "max_queue": 4},
  "config": {...},
  "profiles_count": 3
}
```

## Real engine surface (verified against a live server — do not invent more)

| URL | Auth | Note |
|---|---|---|
| `GET /health` | open | `{status, model, waiting, running, max_queue}` — the ONLY unauthenticated route |
| `GET /v1/models`, `/v1/models/{id}` | key | `max_model_len`, `input_modalities` |
| `POST /v1/chat/completions` | key | stream + non-stream; `reasoning_content` deltas |
| `POST /v1/messages`, `/v1/messages/count_tokens` | key | Anthropic-compatible |
| `POST /v1/responses` | key | OpenAI Responses API |
| `GET /v1/stats` | key | **the** telemetry endpoint: gpu, system, kv, queue, parking, last_request |
| `GET /v1/logs` | key | `{logs:[{seq,time,level,msg}]}`, ignores since/limit → de-dupe on `seq` |

Does **not** exist: `/v1/completions`, `/v1/embeddings`, `/tokenize`, `/metrics`, `/props`, `/slots`, `/api/*`, `/openapi.json`, `/ws`.
`--api-key` is optional; when set, the suite sends `Authorization: Bearer <key>` on every `/v1/*` call and keeps `/health` open.

Telemetry mapping for the UI:
- decode speed → `last_request.decode_tok_s`; prompt speed → `prefill_tok_s`; TTFT → `ttft_s`
- **acceptance rate does not exist** — show `spec_tokens_per_round` + `spec_accepted_tokens`/`spec_rounds`
- VRAM → `gpu.vram_used_bytes` / `vram_total_bytes`; context → `kv.used_tokens` / `kv.max_tokens` / `kv.format`
- `last_request.finish == "cancelled"` happens on **successful** requests — never surface it as an error


## Launch config (persisted, also the body of POST /api/engine/start)

```json
{
  "id": "default",
  "name": "Qwen4 262K DFlash2",
  "model_path": "C:/models/your-model/your-model-00001-of-00002.gguf",
  "drafter": "dflash2",
  "drafter_path": "C:/models/your-drafter",
  "quant": {"kv": "seal2"},
  "ctx": 262144,
  "host": "127.0.0.1",
  "port": 8014,
  "embed_host": true,
  "kv_grow": true,
  "vram_budget": null,
  "vision": "auto",
  "device": 0,
  "log_level": "INFO",
  "extra_args": [],
  "auto_open_dashboard": true,
  "minimize_launcher": true
}
```

## Rules

- Engine child process: started with `<seppia install>\win\bin\seppia.exe`, cwd = that bin dir (it needs its DLLs). The path is resolved at startup (env → config → sibling folder → PATH), never hard-coded.
- Ready = `/health` returns `{"status":"ok"}` **and** a log line `ready in` was seen. Timeout 180 s, then report `last_error` with the tail of the log.
- Stop = `CTRL_BREAK` first, `terminate()` after 5 s, `kill()` after 10 s. Always verify VRAM released.
- Never run two engines: `start` while running returns HTTP 409 with the current pid.
- Log ring buffer: last 2000 lines in memory, full stream to `logs/engine-*.log`.
- All UI strings in **English**.
