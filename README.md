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

![Dashboard — Chat tab](docs/screenshots/dashboard-chat.png)

![Launch tab — GPU presets](docs/screenshots/launch-presets.png)

**TL;DR** — point the official seppia engine at a browser: start/stop it, pick a GPU preset,
chat through it, and watch real per-request telemetry while it runs. Close the tab and the
engine dies with it — no orphaned `seppia.exe` holding ~21 GiB of VRAM.

### Features

- 🚀 **Launcher** — start / stop / restart the engine from the dashboard, or zero-window via `.vbs`
- 📊 **Live telemetry** — decode/prefill tok/s, TTFT, VRAM, GPU temp/power/clocks, KV-cache reuse, COLD/HOT split, session + all-time MIN/MAX
- 🎛️ **GPU presets** — six Qwen4-35B-A3B launch profiles, one per VRAM tier (8 → 32 GB)
- 🔒 **Clean lifecycle** — Windows Job Object + dashboard heartbeat: closing the tab frees VRAM, killing the supervisor kills the engine
- 🧬 **Q6_K LoRA merge tools** — patch the Multilingual-Fix adapter into the model's `lm_head`, originals untouched
- 🛡️ **Language guard** — optional suite-side filter for CJK/Cyrillic leaks in Greek replies
- ✅ **109 tests**, plain Python — no pytest needed

Measured on an RTX 3090 over 334 real requests: hybrid drafter averages **264.9 tok/s** decode
at 262K context ([Benchmarks](#benchmarks) — vendor/reference numbers are kept separate, never mixed in).

## Contents

- [Why a companion repository, not a fork](#why-a-companion-repository-not-a-fork)
- [Requirements](#requirements) · [Install](#install) · [Desktop shortcut](#desktop-shortcut-with-the-icon)
- [Zero-window launch](#zero-window-launch) · [Engine & model discovery](#how-the-suite-finds-the-engine-and-the-models)
- [Launch presets](#launch-presets-qwen4-across-gpu-tiers) · [Benchmarks](#benchmarks) · [Gotchas](#before-you-download--gotchas)
- [Files](#files) · [Language drift & the LoRA merge](#language-drift-cjk-code-switching)
- [Troubleshooting](#troubleshooting) · [Clean shutdown](#closing-the-launcher-cleanly) · [MIN/MAX telemetry](#min--max-telemetry)
- [HTTP API](#http-api) · [Telemetry sources](#telemetry-where-each-number-comes-from) · [Engine quirks](#known-engine-quirks-the-code-works-around)
- [Updating seppia](#updating-the-official-seppia) · [License](#license)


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
   Launch_Seppia_Hidden.vbs          # zero-window start: no console, opens the dashboard
   Start_Seppia_Launcher.bat         # same start, with a visible progress window
   python server.py                  # or run the backend directly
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

## Zero-window launch

`Launch_Seppia_Hidden.vbs` double-click: it runs `Start_Seppia_Launcher.bat` with window style 0 and
returns immediately, so no cmd / Windows Terminal window ever appears.

| step | file | what it does |
|---|---|---|
| 1 | `Launch_Seppia_Hidden.vbs` | `WScript.Shell.Run "<bat>", 0, False` — hidden, does not wait |
| 2 | `Start_Seppia_Launcher.bat` | probes a Python that can `import fastapi, uvicorn, requests, psutil` (skips the Store stub); runs `spawn_server.py`; on failure pauses and prints the last log lines |
| 3 | `spawn_server.py` | if `:8470` already answers → open the dashboard, exit 0 (never a second server). Else rotate `logs/suite.console.log` at ~5 MiB (one `.1` kept), spawn `server.py` detached with `CREATE_NO_WINDOW \| CREATE_NEW_PROCESS_GROUP`, echo the new console-log lines while waiting (≤ 40 s) for the port, open `http://127.0.0.1:8470/` via `os.startfile`, exit 0 |
| 4 | `server.py` | FastAPI supervisor on `:8470`; own bind guard: `[suite] port 8470 is already in use — another suite instance is running; exiting without binding.` |

Why `CREATE_NO_WINDOW`: the earlier `start /min` path inherited a console and left a hidden Windows
Terminal / cmd (conhost) window hosting the backend after the launcher exited. Spawning with
`CREATE_NO_WINDOW` gives the server *no* console at all (verified: `:8470` alive, no cmd / conhost /
WindowsTerminal child), while its stdout+stderr still land in `logs/suite.console.log`.

Dashboard liveness: the page posts `POST /api/ui/heartbeat` every 2 s, re-arms on `pageshow`
(bfcache back/forward reload) so a reload never looks like a closed tab, and sends `POST /api/ui/bye`
on `pagehide`. A second launch of the launcher reuses the running server (same pid) and just opens
the browser.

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

## Launch presets (Qwen4 across GPU tiers)

`presets/` ships **6 starter Launch profiles** for Qwen4-35B-A3B, one per VRAM tier, in the same
schema this suite persists (`profiles[]` / `PUT /api/config`), with placeholder paths only:

| preset | tier | `engine_profile` | dense / kv | ctx | drafter |
|---|---|---|---|---|---|
| `qwen4-8gb-entry` | 8 GB (experimental) | `auto` | int8 / seal2 | 65536 | dflash2 |
| `qwen4-12gb` | 12 GB (3060 12G, 3080 Ti, 4070S, 5070 …) | `auto` | int8 / seal2 | 131072 | dflash2 |
| `qwen4-16gb` | 16 GB (4060 Ti 16G, 4080, 5080 …) | `auto` | int8 / seal2 | 131072 | dflash2 |
| `qwen4-24gb-ampere` | 24 GB (3090 / 3090 Ti) | `3090` | int8 / seal2 | 262144 | hybrid |
| `qwen4-24gb-ada` | 24 GB (4090) | `4090` | int8 / seal2 | 262144 | hybrid |
| `qwen4-32gb-blackwell` | 32 GB (5090) | `5090` | fp8 / fp8 | 262144 | hybrid |

```powershell
python presets\import_presets.py                  # validate only (dry-run, no network)
python presets\import_presets.py --apply          # POST new ids to the running dashboard (:8470)
python presets\import_presets.py --apply --update # also PUT ids that already exist
```

Every preset keeps the reference profile's sampling (`temperature 0.55`, `top_p 0.92`, `top_k 20`,
`min_p 0.05`, `repeat_penalty 1.05`, `repeat_last_n 1024`, `enable_thinking: false`,
`language_guard_filter: true`). Edit `model_path`, `drafter_path`, `extra_args` (the `--suffix-corpus`
placeholder on the hybrid presets) and `ctx` for your machine. Importing never edits the active
profile or `default_profile_id`, never contacts the engine, and never deletes profiles. If you
imported the earlier 9-preset drop, the five **superseded ids** — `qwen4-12gb-ampere`,
`qwen4-12gb-ada`, `qwen4-12gb-blackwell`, `qwen4-16gb-ada`, `qwen4-16gb-blackwell` — are manual
cleanup only: delete them yourself in the Launch tab (the importer never deletes profiles).
Schema field map, per-tier reasoning, evidence labels and the full source list:
**[presets/README.md](presets/README.md)**.

## Benchmarks

Two different things — keep them apart.

### Measured (this repo's machine) — RTX 3090, `seppia v0.6.4`, 2026-12-22

Qwen4-35B-A3B UD-IQ4_XS + MLangFix lm_head merge (29.84 GiB, two shards), `dense=int8`,
`kv=seal2`, `ctx 262144`, `kv_grow on`, `engine_profile 3090`, one request at a time, prompts
39K–63K tokens (multi-turn agent traffic, not a benchmark suite). Source:
`logs/engine-20261222-*.log` (334 requests) via `logparse.parse_requests`.

| drafter | requests | mean decode tok/s | median | p10–p90 | avg TTFT | KV reuse |
|---|---:|---:|---:|---|---:|---:|
| `hybrid` (DFlash2 + suffix) | 258 | 264.9 | 248.4 | 197.7–354.3 | 2.68 s | 85 % |
| `dflash2` | 72 | 233.8 | 226.8 | 185.3–294.1 | 3.72 s | 75 % |
| `mtp` | 2 | 180.5 | — | — | 0.36 s | 0 % |
| `suffix` | 2 | 180.6 | — | — | 0.32 s | 0 % |
| **plain (no drafter)** | **0** | — | — | — | — | — |

*Not a controlled A/B*: workload mix and KV warmth differ per request; `mtp` / `suffix` are 2 cold
requests each (anecdote). **No no-drafter run exists locally → draft vs no-draft is unmeasured here.**
The six-request window behind the dashboard screenshot (avg decode 209.5 tok/s, range 152.1–265.0,
avg TTFT 2.57 s, KV hit 65 %) is requests 1–6 of `logs/engine-20261222-031039.log` — verified.

### Reference (vendor / community) — not measured here

| Source | GPU | Mode | KV / ctx | Decode tok/s (All Short+Code) | 224K decode |
|---|---|---|---:|---:|---:|
| seppia README v0.8.0 [C] | RTX 3090 | hybrid | int8 / 262K | 455.5 | 386.0 |
| seppia README v0.8.0 [C] | RTX 3090 | hybrid | seal2 / 512K | 436.0 | 329.4 |
| seppia README v0.8.0 [C] | RTX 3090 | native MTP | int8 / 262K | 361.9 | 273.0 |
| seppia README v0.8.0 [C] | RTX 3090 | plain | int8 / 262K | 207.1 | 189.0 |
| seppia README v0.8.0 [C] | RTX 4090 | hybrid | int8 / 262K | 579.4 | 461.6 |
| seppia README v0.8.0 [C] | RTX 4090 | hybrid | seal2 / 512K | 564.0 | 470.5 |
| seppia README v0.8.0 [C] | RTX 4090 | native MTP | int8 / 262K | 468.6 | 416.1 |
| seppia README v0.8.0 [C] | RTX 4090 | plain | int8 / 262K | 253.7 | 229.2 |
| seppia README v0.8.0 [C] | RTX 3090 | LRU spill, 16 GiB | seal2 / 131K | 470.9 (15.2 GiB peak) | — |
| seppia README v0.8.0 [C] | RTX 3090 | LRU spill, 12 GiB | seal2 / 131K | 280.9 (11.2 GiB peak) | — |
| seppia README v0.8.0 [C] | RTX 3090 / 4090 | short ctx: plain / DSpark / DFlash2 | — | 156.2 / 223.3 / 246.0 · 207.9 / 290.3 / 337.3 | — |
| lifeidle community report [R] | RTX 4080 SUPER 16 GB | v0.6.3, DFlash2, ctx 8192, 14gb cap | seal2 | 127.5 decode / 100.03 e2e | — |
| seppia #395 [R] | RTX 5070 12 GB | v0.8.0, 1M ctx request | — | 110–122 (vs ~200 on v0.7.0) | — |

The vendor rows are **v0.8.0** with CUDA Graphs + Mega-Graph, `temperature=0.0`, the vendor bench
suite; the local rows are **v0.6.4** with `temperature 0.55` and real prompt traffic — the two are not
apples-to-apples. Full vendor tables (Math / Code / Agent / 16K & 224K prefill), KV-fidelity table
and community sources: [presets/README.md](presets/README.md).

## Before you download / gotchas

* **The model does not fit 24 GiB.** UD-IQ4_XS is ~29.84 GiB across two shards (20.5 GB + 11.5 GB);
  every non-5090 preset depends on the engine's MoE expert LRU cache spilling experts to pinned host
  RAM (`--vram-budget auto`: vendor 16 GiB → 470.9 tok/s at 15.2 GiB peak, 12 GiB → 280.9 tok/s at
  11.2 GiB peak).
* **Windows 11 RAM / pin limits.** The expert LRU cache + PLE table pin ~16 GiB of host RAM
  (`32+ GiB` recommended on Linux, `48–64 GiB` on Windows because WDDM pin limits are stricter). On a
  32 GB Windows box cap it: `env {"SEPPIA_HOST_PIN_LIMIT_MB": "5600"}` (the 4080 SUPER report [R]) or
  `--moe-host-mb`. Default Windows limit is `min(50 % RAM, RAM − 4 GiB)`.
* **Windows 11 console / launcher.** Use `Launch_Seppia_Hidden.vbs`; the backend runs detached with
  `CREATE_NO_WINDOW`, so there is no console to close and no hidden Windows Terminal left behind.
  Server output goes to `logs/suite.console.log` (rotated at ~5 MiB). Greek Windows codepage is
  handled (`errors="replace"` on every subprocess read); `nvidia-smi` fields the driver lacks are
  `null`, not guessed.
* **v0.8.0 known issues** (not visible on the v0.6.4 local engine — check before upgrading):
  #395 (12 GiB: the planner reserves 1M-context KV headroom and leaves only 52–58/256 expert slots,
  110–122 tok/s, prefix reuse never hits), #377 (v0.8 decode slower than v0.7; 127/256 slots on v0.7),
  #385 (seal prefill ~4× slower, prefix reuse never hits), #386 (v0.8.0 long-generation decode
  regression on sm_86 20 GB), #360 (growable KV can leave a single decode slot on 24 GiB), #370
  (planner fail-closes a 1M config).
* **RTX 5060 Ti 16 GB on Windows**: prompts over ~100K tokens hit `cudaErrorIllegalAddress` in
  v0.6.2–v0.6.4 (#116) — verify the engine version or lower `ctx`.
* **8 GB (3060 Ti / 4060 / 5060 …) is experimental** — no vendor figure at all; `ctx 65536` and
  `seal2` are inferences from the 12 GiB row. `sm_75` cards are unsupported.
* **No machine paths in the repo.** Presets ship `C:/models/your-model/...` placeholders and
  `import_presets.py` warns about them; the committed config templates use `C:/models/...` too.
* **No fabricated clocks.** The v0.6.4 engine log carries no per-request timestamp, so the REQUEST
  HISTORY `TIME` column shows `—` (elapsed time is in the tooltip) instead of an invented time.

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
| `Start_Seppia_Launcher.bat` | picks a working interpreter (probes `.venv`, hermes Pythons, `python`, `py -3`), runs `spawn_server.py`, pauses with the log tail on failure |
| `spawn_server.py` | headless launcher: duplicate-instance guard, console-log rotation (~5 MiB), detached `server.py` with `CREATE_NO_WINDOW`, live log tail, opens the dashboard |
| `Launch_Seppia_Hidden.vbs` | zero-window start: runs `Start_Seppia_Launcher.bat` hidden and returns at once |
| `presets/` | Qwen4 GPU-tier Launch presets (`qwen4-*.json`), `import_presets.py` (validator + optional `/api/profiles` import), `README.md` (schema, per-tier tuning, measured vs reference benchmarks) |
| `assets/seppia.ico`, `assets/seppia-256.png` | the suite's icon: shortcut/taskbar (.ico, 7 sizes) and the README render |
| `tools/create_shortcut.ps1` | makes (or `-Remove`s) the Desktop / Start Menu shortcut that wears the icon |
| `tools/merge_lora_q6k.py`, `tools/q6k_quant.py` | merge the Q6_K `lm_head` LoRA into a copy of a GGUF shard (see [Language drift](#language-drift-cjk-code-switching)) |
| `docs/screenshots/` | the images embedded above and in the MIN/MAX section |
| `logs/` | `suite.log` + one `engine-<timestamp>.log` per launch (gitignored) |
| `telemetry_minmax_history.json` | all-time MIN/MAX ceilings/floors, survives restarts (gitignored) |
| `CONTRACT.md`, `CONTRACT-2.md`, `CONTRACT-3.md`, `CONTRACT-4.md`, `CONTRACT-5.md` | the API/state contract the backend and the UI both implement |
| `config/profiles/*.example.json` | language-drift profiles — `qwen4-langlock`, `heretic-langlock`, `qwen4-mlangfix`, `heretic-mlangfix` (sampling defaults + language-lock prompt + `language_guard_filter`), see [Language drift](#language-drift-cjk-code-switching) |
| `tests/test_logparse.py`, `tests/test_lifecycle.py`, `tests/test_minmax.py`, `tests/test_sampling.py`, `tests/test_lang_guard.py` | 31/31, 16/16, 22/22, 22/22, 18/18 tests — plain `python tests\<file>.py`, no pytest |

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
| language_guard_filter | *(suite-side, no engine flag)* | `on` = `/api/chat` strips stray CJK/Cyrillic characters from replies written in Greek (see below) |

Two ready profiles (the examples use placeholder paths; copy/adapt them in the Launch tab):

| profile | model | values | prompt |
|---|---|---|---|
| **Qwen4 Lang-Lock 262K** (`qwen4-langlock`) | stock Qwen4-35B-A3B | `temperature 0.4`, `top_p 0.9`, `top_k 20`, `min_p 0.05`, `presence_penalty 0`, `frequency_penalty 0`, `repeat_penalty 1.05`, `repeat_last_n 1024`, thinking = client decides | 4 rules: Greeklish (Latin-letter Greek) counts as GREEK → reply in Greek script, never Greeklish; Greek only with Greek letters (no Latin glued into a Greek word); never mix scripts / no CJK anywhere; code verbatim |
| **Heretic Lang-Lock 262K** (`heretic-langlock`) | Qwen4-35B-A3B Heretic | `temperature 0.55`, `top_p 0.92`, `top_k 20`, `min_p 0.05`, `presence_penalty 0`, `frequency_penalty 0`, `repeat_penalty 1.05`, `repeat_last_n 1024`, thinking = off by default | same Greeklish/no-mixed-script rules, persona-first ("Speak in your usual voice and character; keep it fully. The only lock is language: …") |
| **Qwen4 MLangFix 262K** (`qwen4-mlangfix`) | Qwen4-35B-A3B with the merged `lm_head` LoRA | same as `qwen4-langlock` | same prompt as `qwen4-langlock`; point `model_path` at the patched copy's shard 1 |
| **Heretic MLangFix 262K** (`heretic-mlangfix`) | Qwen4-35B-A3B Heretic with the merged `lm_head` LoRA | same as `heretic-langlock` | same prompt as `heretic-langlock`; point `model_path` at the patched copy's shard 1 |

All four enable `language_guard_filter` (CONTRACT-5).

Try it: Launch tab → load **Qwen4 Lang-Lock 262K** → **Start engine** → the engine command
line now carries `--temperature 0.4 --top-p 0.9 --min-p 0.05 --presence-penalty 0
--frequency-penalty 0 --repeat-penalty 1.05 --top-k 20 --repeat-last-n 1024`. The engine
log at startup prints the effective sampling. Writing to the engine **directly** (e.g. Hermes
`seppia-local` on `:8014/v1`) bypasses the system-prompt/thinking guard — send your own
system message there, or per-request `"temperature": 0.4, "repeat_penalty": 1.05,
"enable_thinking": false` (all accepted by `/v1/chat/completions`).

What to expect (10 Greeklish prompts, `enable_thinking=false`, `max_tokens` 380, stock
Qwen4-35B-A3B vs the same model with the `lm_head` LoRA merged; "leaking" = answer contains any
Cyrillic/CJK character, same regex on both sides):

| temperature | stock Qwen4 | Qwen4 + Multilingual-Fix LoRA merged |
|---|---|---|
| 0.0 | 3 / 10 | 1 / 10 |
| 0.2 | 3 / 10 | 1 / 10 |
| 0.4 | 5 / 10 | 0 / 10 |
| 0.7 | 3 / 10 | 0 / 10 |

- Short conversational Greeklish prompts are usually answered cleanly in Greek script; the guard
  now reliably recognises Greeklish as Greek (the first prompt version sometimes answered such
  messages in English with "I'm not sure what language this is").
- Long, fact-heavy answers still leak on the stock model: 3–7 of 10 answers contained a CJK/Cyrillic
  character or a Latin fragment glued into a Greek word — lowering temperature does **not** fix it,
  and `repeat_penalty` far above ~1.1 or the card's `presence_penalty 1.5` make output worse.
  A longer Greeklish-aware prompt scored 8/20 leaking answers vs 10/20 for the short one — better,
  not clean. Turning thinking off helps short answers but is not a cure. A second stock run at
  temperature 0.4 leaked 3/10 (run-to-run variance).
- With the LoRA merged, the temperature 0.4 profile leaks 0/10 and the decode speed is unchanged
  (165–174 tok/s mean across the four temperatures on an RTX 3090 with DFlash2 @ 262K `seal2`,
  vs 149–172 tok/s for the unpatched model on the same harness — variance, the tensor shapes
  and the Q6_K quant are identical).
- A few residual leaks remain at low temperature (e.g. `冲突`, `кен`) and Latin letters glued
  inside Greek words; that is what the optional suite-side filter below is for.

### Level 1 — the weight-level fix: merge the lm_head LoRA into a copy of the GGUF

`seppia.exe serve --help-all` (v0.6.4) has no `--lora` flag and caps per-request `logit_bias` at
1 024 token IDs, so the 17.7 MiB rank-37 adapter
[LPFchan/Qwen4-35B-A3B-Multilingual-Fix-LoRA](https://huggingface.co/LPFchan/Qwen4-35B-A3B-Multilingual-Fix-LoRA)
(Apache-2.0) is merged permanently into the LM head (`output.weight`) of a **copy** of the model:

- The LoRA touches only `output.weight`, which is **Q6_K** in these `UD-IQ4_XS` files — not f16.
  `gguf-py` cannot quantize Q6_K and `llama-export-lora` wants an unquantized base, so
  `tools/merge_lora_q6k.py` dequantizes the Q6_K rows, adds `alpha/rank * B @ A`, and requantizes
  the same bytes in place (same offsets, same shard split, zero header changes).
  `tools/q6k_quant.py` is a vectorised port of `quantize_row_q6_K_ref` / `make_qx_quants`
  (`rmse_type=1`) from `ggml/src/ggml-quants.c`.
- gguf-py gotcha: `tensor.shape` is in ggml order `[ne0, ne1]`, while `tensor.data` is the reversed
  C-order array — `lora_a` is `(rank, in_dim)`, `lora_b` is `(out_dim, rank)`, and
  `delta = lora_b @ lora_a * alpha / rank`. Pairing them the other way round yields a scrambled
  delta and a visibly degraded model (the bench catches it).
- Run it (the original folder is only read):
  ```
  # copy the model folder (both shards) to a new one, e.g. models/Qwen4-35B/UD-IQ4_XS-MLangFix
  python tools/merge_lora_q6k.py \
      models/Qwen4-35B/UD-IQ4_XS-MLangFix/Qwen4-35B-A3B-...-00001-of-00002.gguf \
      models/Qwen4-35B/Multilingual-Fix-LoRA/qwen4-35b-a3b-multilingual-fix.gguf
  ```
  On a 248 320 × 2 048 head this takes ~1.7 min (1 986 560 blocks) and ends with a verification
  against the merged float weights (`rel_rms_err ≈ 0.0177`, `cos ≈ 0.99988` — the Q6_K requant
  noise). Point a profile's `model_path` at the copied shard 1 and launch as usual. The adapter
  needs a recent `llama.cpp`/`gguf` package (`pip install gguf numpy`) on the machine that merges;
  the patched model itself is plain GGUF and runs on the stock engine.
- The same merge applies cleanly to the Heretic finetune too — its `output.weight` is also Q6_K
  `[2048, 248320]` at the same offset and byte size. Bench on the Heretic model (same 10
  prompts, Heretic profile prompt): leaking answers at temperature 0.4 **5/10 → 0/10**, at
  temperature 0.7 **3/10 → 1/10**; decode speed unchanged (147 vs 151 tok/s at 0.4, 164 vs
  170 tok/s at 0.7, DFlash2, 262K `seal2`).

### Level 2 — optional suite-side filter (`language_guard_filter`, CONTRACT-5)

`language_guard_filter` is an optional profile field (blank = off, no engine flag). When it is
`on`, `/api/chat` cleans replies before they reach the browser: see
[CONTRACT-5.md](CONTRACT-5.md). The two Lang-Lock profiles enable it. It is a safety net for the
residual leaks, not a replacement for the merged weights.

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
`cleanup(console:ctrl_close)`. Prefer the dashboard's **Quit launcher** button. With the default
`Launch_Seppia_Hidden.vbs` / `spawn_server.py` chain there is no console window at all: the backend's
stdout+stderr go to `logs\suite.console.log`, and it stops via **Quit launcher**, the tab-close
grace, or the job object (see [Zero-window launch](#zero-window-launch)).

## Closing the launcher cleanly

The dashboard is a browser tab; the supervisor is the process behind it. Every close path stops the
engine so ~21 GiB of VRAM go back to the desktop instead of an orphaned `seppia.exe`:

![On Close settings — stop engine when the launcher closes](docs/screenshots/launch-onclose.png)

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

REQUEST HISTORY rows are read back from the engine log (`chat id=` / `[seppia:perf]` lines), so they
cover proxy **and** direct `:8014` traffic and survive an engine restart; `session_snapshot()` falls
back to the log when the proxy has not seen a request yet. The `TIME` column shows only a real
engine-log timestamp (`HH:MM:SS`) — the v0.6.4 engine log has none for per-request lines, so it
renders `—`; elapsed seconds are in the tooltip. The **activity feed** is a 200-entry in-memory ring
buffer (`seq`, `ts`, `turn`, `kind`, …) exposed as `activity` in `/api/state`; after a fresh start it
is seeded from the engine log, and server-side `seq` keeps ordering stable across reloads.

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
