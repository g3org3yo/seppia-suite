# <img src="assets/seppia-256.png" width="40" height="40" alt=""> Seppia Suite — launcher + telemetry dashboard

[![Release](https://img.shields.io/github/v/release/g3org3yo/seppia-suite?sort=semver)](https://github.com/g3org3yo/seppia-suite/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

A **companion app** for the official [seppia](https://github.com/sfumato-ai/seppia) engine
(sfumato-ai's single-binary Qwen4 serving stack): a local FastAPI supervisor plus a browser dashboard
that starts the engine, streams chat through it and keeps real per-request telemetry.

**This is not a fork.** Nothing in `..\win`, `..\dist`, `..\linux` or the `START-*.bat` files is
touched — the suite folder is the only place it writes, so updating the official engine is a plain
file swap and can never conflict.

```
<seppia install>\
├─ win\bin\seppia.exe          ← official, untouched
├─ dist\, linux\, START-*.bat  ← official, untouched
└─ <suite folder>\             ← this repository
```

![Launch tab](docs/screenshots/launch-onclose.png)

## Why a companion repository, not a fork

The official seppia ships as a **release archive** (`seppia-windows-x86_64-cu134.zip` ≈ 573 MB +
`SHA256SUMS.txt`; the sources live in [sfumato-ai/seppia](https://github.com/sfumato-ai/seppia) and
are built into those archives by CI). A fork of the source tree would drag the whole engine into
every clone and turn each upstream update into a merge, while the binary install people actually run
is an extracted archive that no git checkout reproduces. Keeping the suite in its own repository
gives a clean history of its own changes, releases and issues, while the engine stays a plain folder
that upstream can replace at will.

## Requirements

| | |
|---|---|
| OS | Windows 10/11 x64 — **Linux is untested** (the job object, console guard and launcher are Windows-specific) |
| GPU | NVIDIA, ~22 GB VRAM for a 35B-A3B at 262K context (RTX 3090 tested) |
| Engine | an extracted official `seppia` release (v0.6.4 tested) |
| Python | 3.10+ — or let `setup.bat` build a local `.venv` |

## Install

Either clone this repository or download the packaged `seppia-suite-vX.Y.Z.zip` from the
[releases page](https://github.com/g3org3yo/seppia-suite/releases) together with its
`SHA256SUMS.txt`.

1. Download the official release and verify it against `SHA256SUMS.txt`:

   ```powershell
   (Get-FileHash .\seppia-windows-x86_64-cu134.zip -Algorithm SHA256).Hash
   ```

2. Extract it anywhere, e.g. `D:\seppia` (expects `win\bin\seppia.exe`).

3. Put this folder **inside** that install (`D:\seppia\<any name>\`) — or keep it elsewhere and point
   at the install once.

4. Run the setup: it finds the engine, creates `.venv` and installs the backend dependencies.

   ```powershell
   setup.bat
   :: suite not next to the engine?
   setup.bat -SetHome D:\seppia -SetModels D:\models
   ```

5. Start it:

   ```powershell
   Start_Seppia_Launcher.bat        # or:  python server.py
   ```

Browser: <http://127.0.0.1:8470/> — one origin for the UI, the engine and the telemetry. The
dashboard API has **no authentication**; it binds `127.0.0.1` only and must not be exposed to a LAN
or the internet.

### Desktop shortcut with the icon

A `.bat` file cannot carry an icon of its own in Windows, so the suite ships a small script that
creates a shortcut next to `Start_Seppia_Launcher.bat` wearing `assets\seppia.ico`:

```powershell
powershell -ExecutionPolicy Bypass -File .\tools\create_shortcut.ps1            # Desktop
powershell -ExecutionPolicy Bypass -File .\tools\create_shortcut.ps1 -StartMenu # + Start Menu
powershell -ExecutionPolicy Bypass -File .\tools\create_shortcut.ps1 -Remove    # delete them
```

`setup.bat -Shortcut` does the same at the end of a setup run. The shortcut starts the console
minimised and opens the dashboard; drag it to the taskbar to pin it. The same icon is the dashboard's
favicon. Want to point your own shortcut at the `.bat`? Shortcut → Properties → *Change Icon* →
`assets\seppia.ico`.

| icon | |
|---|---|
| `assets/seppia.ico` | 7 sizes, 16→256 px — shortcuts and taskbar |
| `assets/seppia-256.png` | source render, used in this README |
| `webui/favicon.ico` | 16/32/48/64 px for the browser tab |

## How the suite finds the engine and the models

Resolved at startup, first hit wins; the chosen source is logged
(`seppia suite starting: … exe=… (folder next to the suite)`) and reported by `setup.bat -CheckOnly`.
`server.py`'s resolver hard-codes no drive letter (the UI's demo payload uses `C:/models/…`
placeholders).

| order | engine (`seppia.exe`) | models (`*.gguf`) |
|---|---|---|
| 1 | `SEPPIA_ENGINE_EXE` env | `SEPPIA_MODELS` env |
| 2 | `SEPPIA_HOME` → `win\bin\seppia.exe` / `bin\seppia` | `models_root` in the config |
| 3 | `engine_exe` / `seppia_home` in `config\launcher_config.json` | `<install>\..\Models` (next to the install) |
| 4 | folder next to the suite: `..\win\bin\seppia.exe` | `<suite folder>\models` |
| 5 | `..\seppia\win\bin\seppia.exe` (one level up) | `%USERPROFILE%\Models` |
| 6 | `seppia.exe` on `PATH` | — |

## Files

| path | role |
|---|---|
| `server.py` | FastAPI supervisor + proxy + telemetry (port 8470) |
| `logparse.py` | stdlib parser for the engine's own log lines (the only source of accept/queued/reuse/kernel flags) |
| `lifecycle.py` | job object (kill-on-close), shutdown guard, dashboard heartbeat — no orphaned `seppia.exe` by default |
| `minmax.py` | MIN/MAX telemetry: COLD/HOT split, session vs all-time, persisted to `telemetry_minmax_history.json` |
| `webui/` | dashboard (`index.html`, `app.js`, `app.css`, `tokens.css`, `icons.svg`, `favicon.ico`, `fonts/`) |
| `config/launcher_config.json` | **your** config (schema 2) + `ui` switches — atomic writes, `.bak` kept, gitignored; seeded on first run from detected GGUFs |
| `config/*.example.json` | the committed template with placeholder model paths |
| `setup.ps1`, `setup.bat` | engine discovery, `.venv` creation, dependency install (`-CheckOnly`, `-SetHome`, `-SetModels`, `-SkipVenv`, `-Shortcut`) |
| `Start_Seppia_Launcher.bat` | picks a working interpreter, starts the backend, waits for it, opens the dashboard |
| `assets/seppia.ico`, `assets/seppia-256.png` | the suite's icon: shortcut/taskbar (.ico, 7 sizes) and the README render |
| `tools/create_shortcut.ps1` | makes (or `-Remove`s) the Desktop / Start Menu shortcut that wears the icon |
| `docs/screenshots/` | the images embedded above and in the MIN/MAX section |
| `logs/` | `suite.log` + one `engine-<timestamp>.log` per launch (gitignored) |
| `telemetry_minmax_history.json` | all-time MIN/MAX ceilings/floors, survives restarts (gitignored) |
| `CONTRACT.md`, `CONTRACT-2.md`, `CONTRACT-3.md`, `CONTRACT-4.md` | the API/state contract the backend and the UI both implement |
| `config/profiles/qwen4-langlock.example.json`, `config/profiles/heretic-langlock.example.json` | language-drift profiles (sampling defaults + language-lock system prompt), see [Language drift](#language-drift-cjk-code-switching) |
| `tests/test_logparse.py`, `tests/test_lifecycle.py`, `tests/test_minmax.py`, `tests/test_sampling.py` | 31/31, 16/16, 22/22, 22/22 tests — plain `python tests\<file>.py`, no pytest |

## Language drift (CJK code-switching)

Qwen4-35B-A3B sometimes drops Chinese/Japanese tokens into free-form prose, more often at
loose sampling and about twice as often in thinking mode. The engine resolves sampling as
`built-in → GGUF general.sampling.* metadata → CLI flags → per-request API field`, and the
Qwen4 GGUF ships the card's *thinking-mode* metadata (`temperature 1.0`, `top_p 0.95`,
`top_k 20`) — so without flags every request samples at temperature 1.0. The profile
fields below append the matching `seppia.exe serve` flags (only when set) and are listed
in [CONTRACT-4.md](CONTRACT-4.md); the Launch tab has a **Sampling** block with the same ten
inputs plus a **System prompt** box.

| Launch field | engine flag | notes |
|---|---|---|
| temperature | `--temperature` | 0–2 |
| top_p / top_k / min_p | `--top-p` / `--top-k` / `--min-p` | `top_k 0` = off, `min_p 0` = off |
| presence_penalty / frequency_penalty | `--presence-penalty` / `--frequency-penalty` | 0 = off; the card's 1.5 for non-thinking is suspected of *causing* mixing |
| repeat_penalty / repeat_last_n | `--repeat-penalty` / `--repeat-last-n` | 1 = off; window in tokens (−1 prompt+gen, 0 all generated) |
| enable_thinking | request field `enable_thinking` | `on`/`off` = default applied by `/api/chat`; blank = client decides |
| System prompt | system message | `/api/chat` prepends it **only when the request has no system message** |

Two ready profiles (the examples use placeholder paths; copy/adapt them in the Launch tab):

| profile | model | values | prompt |
|---|---|---|---|
| **Qwen4 Lang-Lock 262K** (`qwen4-langlock`) | stock Qwen4-35B-A3B | `temperature 0.4`, `top_p 0.9`, `top_k 20`, `min_p 0.05`, `presence_penalty 0`, `frequency_penalty 0`, `repeat_penalty 1.05`, `repeat_last_n 1024`, thinking = client decides | 4 rules: Greeklish (Latin-letter Greek) counts as GREEK → reply in Greek script, never Greeklish; Greek only with Greek letters (no Latin glued into a Greek word); never mix scripts / no CJK anywhere; code verbatim |
| **Heretic Lang-Lock 262K** (`heretic-langlock`) | Qwen4-35B-A3B Heretic | `temperature 0.55`, `top_p 0.92`, `top_k 20`, `min_p 0.05`, `presence_penalty 0`, `frequency_penalty 0`, `repeat_penalty 1.05`, `repeat_last_n 1024`, thinking = off by default | same Greeklish/no-mixed-script rules, persona-first ("Speak in your usual voice and character; keep it fully. The only lock is language: …") |

Try it: Launch tab → load **Qwen4 Lang-Lock 262K** → **Start engine** → the engine command
line now carries `--temperature 0.4 --top-p 0.9 --min-p 0.05 --presence-penalty 0
--frequency-penalty 0 --repeat-penalty 1.05 --top-k 20 --repeat-last-n 1024`. The engine
log at startup prints the effective sampling. Writing to the engine **directly** (e.g. Hermes
`seppia-local` on `:8014/v1`) bypasses the system-prompt/thinking guard — send your own
system message there, or per-request `"temperature": 0.4, "repeat_penalty": 1.05,
"enable_thinking": false` (all accepted by `/v1/chat/completions`).

What to expect (measured with the stock Qwen4-35B-A3B, 10 Greeklish prompts, non-thinking):
- Short conversational Greeklish prompts are usually answered cleanly in Greek script; the guard
  now reliably recognises Greeklish as Greek (the first prompt version sometimes answered such
  messages in English with "I'm not sure what language this is").
- Long, fact-heavy answers still leak: 3–7 of 10 answers contained a CJK/Cyrillic character or a
  Latin fragment glued into a Greek word — at `temperature` 0.0 / 0.2 / 0.4 / 0.7 (4 / 3 / 7 / 4),
  i.e. lowering temperature does **not** fix it, and `repeat_penalty` far above ~1.1 or the card's
  `presence_penalty 1.5` make output worse. A longer Greeklish-aware prompt scored 8/20 leaking
  answers vs 10/20 for the short one — better, not clean. Turning thinking off helps short answers
  but is not a cure.

The real fix is a 17.7 MiB rank-37 LoRA on `lm_head` for Qwen4-35B-A3B —
[LPFchan/Qwen4-35B-A3B-Multilingual-Fix-LoRA](https://huggingface.co/LPFchan/Qwen4-35B-A3B-Multilingual-Fix-LoRA)
(Apache-2.0, GGUF adapter for llama.cpp `--lora`, model card reports Greek Hanzi-mixing 35% → 0%).
`seppia.exe serve --help-all` (v0.6.4) has **no LoRA/adapter flag**, so the suite cannot load it;
the engine also caps per-request `logit_bias` at 1 024 token IDs, far too few to ban CJK. Until the
engine gains `--lora`, treat Language drift as a model defect: short answers are safe, long Greek
answers should be re-rolled, and for the Heretic finetune the adapter's fit is untested.

## Troubleshooting

**"backend did not start. See logs\suite.log" with an empty log.** The `.bat` used to call whatever
`python` came first on `PATH`; on some machines that is the Microsoft Store stub
(`%LOCALAPPDATA%\Microsoft\WindowsApps\python.exe`), which exits immediately and writes nothing, so
the log stays empty. The launcher now probes candidates in order — `.\.venv\Scripts\python.exe`,
Hermes' bundled `python-*`, Hermes venvs, then `python` / `py -3` — and keeps the first one that
passes `import fastapi, uvicorn, requests, psutil`. A local `.venv` (about 15 MB) sits next to the
code and is **gitignored**, so the suite needs no interpreter outside its own folder but the repo
stays clean. To recreate it: `py -3 -m venv .venv` then
`.venv\Scripts\python.exe -m pip install fastapi uvicorn requests psutil` — or just run `setup.bat`.

The `seppia-suite-server` console window *is* the backend; closing it triggers
`cleanup(console:ctrl_close)`. Prefer the dashboard's **Quit launcher** button.

## Closing the launcher cleanly

The dashboard is a browser tab; the supervisor is the process behind it. Every close path stops the
engine so ~21 GiB of VRAM go back to the desktop instead of an orphaned `seppia.exe`:

| trigger | mechanism |
|---|---|
| `Quit launcher` button | `POST /api/quit` → stop the engine, flush telemetry, exit |
| tab/window closed (`X`) | the page sends `POST /api/ui/bye` on `pagehide`, which arms a stop after `min(ui.close_grace_s, 5 s)`; the regular 2 s heartbeat keeps a *live* tab from ever arming it — heartbeat silence alone never stops the engine |
| `Ctrl+C`, console closed, logoff | `lifecycle.ShutdownGuard` (atexit + SIGINT/SIGTERM + `SetConsoleCtrlHandler`) |
| task-manager kill of the supervisor | the engine lives in a **Job Object** with `KILL_ON_JOB_CLOSE`, so the kernel kills the tree when the supervisor dies |

Switches live in `config/launcher_config.json → ui` (Launch tab):

| key | default | meaning |
|---|---|---|
| `stop_engine_on_exit` | `true` | master switch for every close path; `false` leaves the engine running |
| `stop_on_close_force` | `false` | `false` waits up to 10 s for an in-flight reply, then stops anyway |
| `close_grace_s` | `20` | heartbeat grace before a *bye*-armed stop fires (capped at 5 s) |

The engine is put in the job object **only when `stop_engine_on_exit` is on at spawn time**, because a
job member cannot be detached: with the switch off the engine is deliberately left outside the job so
it really does outlive the launcher (verified: supervisor force-killed → engine still resident). The
graceful paths (`/api/quit`, `Ctrl+C`, uvicorn shutdown) honour the switch live either way.

Every cleanup logs one line in `logs/suite.log`, e.g.
`cleanup(ui-closed): engine stopped pid=21552 gone=True vram_released=True free=23640 MiB`.

## Min / Max telemetry

`GET /api/minmax[?scope=session|all]` (also embedded in `/api/state → minmax`) returns, for every
metric, `min`/`max`/`last`/`n` split three ways: **COLD**, **HOT** and **ALL**.

![MIN/MAX, this session](docs/screenshots/minmax-session.png)

![MIN/MAX, all-time](docs/screenshots/minmax-alltime.png)

* **Class rule (deterministic):** `cold` = the request had no prefix-cache hit (`reused` is 0 or
  unknown — first pass after a launch/reload); `hot` = `reused > 0`. The rule is rendered verbatim
  in the UI and carried in the payload as `rule`.
* **Session** starts when the launcher process starts and is **not** reset by an engine restart;
  `POST /api/minmax/reset` clears it explicitly. **All-time** is persisted in
  `telemetry_minmax_history.json` (atomic `tmp` + `os.replace`), keeps the extremes across every
  run and counts `sessions`.
* GPU metrics (`vram_used_mib`, `gpu_util_pct`, `gpu_temp_c`, `gpu_power_w`, `sm_clock_mhz`) are
  sampled only while the engine owns the card, so the idle-desktop baseline never becomes the
  all-time VRAM minimum; they feed `ALL` only (they are not per-request, so no COLD/HOT split).

The MIN/MAX screenshots above are real captures (the all-time card holds 8 requests across 7
sessions, COLD and HOT both populated); the Launch screenshot was taken in the dashboard's demo mode
(`?mock=1`) so no local model paths appear in the published images.

## HTTP API

| method | path | purpose |
|---|---|---|
| GET | `/api/state` | the whole dashboard state (2 s poll) |
| GET | `/api/config`, `/api/profiles`, `/api/models` | config + detected GGUFs (shards grouped) |
| PUT | `/api/config` | save the config (atomic, `.bak` kept) |
| POST | `/api/profiles` | create a launch profile |
| GET/PUT/DELETE | `/api/profiles/{id}` | read / update / delete one profile |
| POST | `/api/engine/start`, `/api/engine/stop`, `/api/engine/restart` | engine lifecycle |
| POST | `/api/chat` | streaming proxy with a server-side SSE tap (chat tab, any OpenAI client) |
| GET | `/api/session`, `/api/history?limit=N` | session percentiles, last 50 requests |
| GET | `/api/minmax[?scope=session\|all]`, POST `/api/minmax/reset` | MIN/MAX per metric (COLD/HOT/ALL × session/all-time) |
| GET | `/api/lifecycle` | job object, shutdown guard, heartbeat state, orphan check |
| POST | `/api/ui/heartbeat`, `/api/ui/bye`, `/api/quit` | dashboard liveness + clean launcher shutdown |
| GET | `/api/logs` | engine log tail |
| GET | `/api/events` | server-sent log/state event stream |
| GET | `/api/metrics` | flat metric snapshot (cheap poll) |
| GET | `/api/gpu` | nvidia-smi sample (clocks, fan, throttle, PCIe, processes) |
| ANY | `/api/proxy/<path>` | pass-through to the engine (models, stats, messages, responses) |

The suite's own `/api/*` is unauthenticated and loopback-only. `/health` on the *engine* is open;
everything else there needs the API key, which the suite injects when one is configured.

## Telemetry: where each number comes from

| number | source |
|---|---|
| decode / prefill tok/s, TTFT, context, VRAM | engine `/v1/stats` |
| accept per round, queue wait, prefix reuse, kernel flags | engine **log** lines (`chat id=`, `[seppia:perf]`) — not in the API |
| drafter workspaces (draft/commit/scratch/heap) | engine log `dflash2: loaded …` line |
| KV grow mapping (16,384/262,144 tok · 120/850 MiB) | engine log `kv-grow VMM …` line |
| per-layer quant map, sm count, min_confidence, vision/edit | engine `/v1/stats` |
| SM/mem clock, fan, throttle reasons, PCIe gen×width | `nvidia-smi` (WDDM hides per-process VRAM — the card says so instead of guessing) |
| session p50/p95, request history | computed by the suite from its own proxy (a pump thread records even if the client hangs up) |

## Known engine quirks the code works around

* `last_request.finish` says `"cancelled"` on successful requests — ignored, the real
  `finish_reason` from the stream is used.
* Per-request log lines are emitted at the default `INFO` level too; `DEBUG` is not required.
* `taskkill` exits with `rc=255` even when the process dies — treated as noise.
* Greek Windows codepage breaks subprocess readers — every `subprocess` call uses `errors="replace"`.
* `nvidia-smi` omits fields the driver does not support — probed once, missing fields are `null`.

## Updating the official seppia

The suite never touches the engine, so an update is a file operation:

1. stop the suite (dashboard → **Quit launcher**) and confirm the VRAM is free;
2. download the new release, verify it against `SHA256SUMS.txt`;
3. extract it over the install folder — the suite folder stays where it is;
4. `setup.bat -CheckOnly` prints the resolved engine path and `seppia --version`;
5. start again.

`config\`, `logs\` and `telemetry_minmax_history.json` live inside the suite folder, so profiles,
UI switches and all-time MIN/MAX survive the update. If a release changes the engine log format,
`python tests\test_logparse.py` is the first thing to run.

## What is *not* in this repository

`config/launcher_config.json` (it holds your model paths), `config/profiles/*.json`, `logs/`,
`telemetry_minmax_history.json` (plus the `.corrupt.*` dumps), `.venv/`, `__pycache__/`,
`*.bak` / `*.old` — all gitignored, see `.gitignore`. The engine needs no API key by default; if you
set one, it stays in your local config and is never committed.

## License

The suite's own code (this repository) is © Georgios Kaukas, MIT — see [LICENSE](LICENSE). Use it,
fork it, ship it. The `seppia` engine is **not** part of this repository and stays under its authors'
license (BUSL-1.1 in v0.6.4). Download it from the official source; nothing binary is redistributed
here.
