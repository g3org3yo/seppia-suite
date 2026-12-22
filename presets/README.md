# Seppia Launch presets — Qwen4-35B-A3B across RTX 30 / 40 / 50 tiers

Starter **Launch profiles** for Qwen4-35B-A3B (MoE, 35B total / 3B active, hybrid Gated-DeltaNet +
full attention, native MTP) on consumer RTX 30/40/50 cards, in the exact schema this suite persists
(`config/launcher_config.json -> profiles`, mirrored to `config/profiles/<id>.json`).

| Artifact | Purpose |
|---|---|
| `presets/qwen4-*.json` | 6 canonical starter profiles (flat profile objects, **placeholder paths**) |
| `presets/import_presets.py` | stdlib validator (dry-run default); `--apply` POSTs them to the running suite |
| `presets/README.md` | this guide: schema, per-tier choices, measured vs reference benchmarks, gotchas |

**Evidence labels used everywhere below**

- **[C] confirmed** — engine/vendor source (GitHub URL, upstream docs, or the local
  `seppia.exe serve --help-all` output) or this repo's `server.py`.
- **[R] reported** — community issue / benchmark with URL; not reproduced here.
- **[M] measured** — produced on this machine during the 2026-12-22 session and reproducible from
  `logs/engine-20261222-*.log`.
- **[I] inferred** — adapted to the Seppia schema or extrapolated; **not measured**.

---

## 1. The canonical presets (6)

One profile per VRAM tier. Nothing here overwrites an existing profile: the ids are new and the
active profile is never touched by the importer.

| File | Tier | Target cards | `engine_profile` | `dense`/`kv` | `ctx` | `drafter` | `vram_budget` | Basis |
|---|---|---|---|---|---|---|---|---|
| `qwen4-8gb-entry.json` | 8 GB | 3060 Ti, 3070, 4060, 5060 | `auto` | int8 / seal2 | 65536 | dflash2 | `auto` | [I] no vendor 8 GB figure (engine targets 12–32 GB); ctx halved from the 12 GiB recommendation; heavy expert spill expected [R #9249] |
| `qwen4-12gb.json` | 12 GB | 3060 12G, 3080 Ti, 3080 12G, 4070, 4070S, 4070 Ti, 5070 | `auto` | int8 / seal2 | 131072 | dflash2 | `auto` | [C] 12 GiB README row (280.9 tok/s, 11.2 GiB peak); ctx fixed instead of `auto` so the KV-growth reserve stays bounded |
| `qwen4-16gb.json` | 16 GB | 4060 Ti 16G, 4080, 4070 Ti Super, 5080, 5070 Ti, 5060 Ti 16G (see gotcha) | `auto` | int8 / seal2 | 131072 | dflash2 | `auto` | [C] 16 GiB README row (470.9 tok/s, 15.2 GiB peak) + the only published 16 GB Seppia report (4080 SUPER, ctx 8192) [R] |
| `qwen4-24gb-ampere.json` | 24 GB | 3090, 3090 Ti | `3090` | int8 / seal2 | 262144 | hybrid | engine (`auto`) | [C] README 3090 hybrid table + reference profile parity |
| `qwen4-24gb-ada.json` | 24 GB | 4090 | `4090` | int8 / seal2 | 262144 | hybrid | engine (`auto`) | [C] README 4090 hybrid table (seal2 512K: 564.0 / 470.5; int8 262K: 579.4 / 461.6) |
| `qwen4-32gb-blackwell.json` | 32 GB | 5090 | `5090` | fp8 / fp8 | 262144 | hybrid | engine (`auto`) | [C] `5090` profile defaults (fp8/fp8, 262144, prefill 4096, embed_host off, vision on) + hybrid |

Why `auto` on 8/12/16 GB: the vendor ships `--profile` presets only for `3090`, `4090` and `5090`
(plus `auto` / `none`); on any other 30/40/50 card `auto` lets the engine derive dense/KV/kernels from
its GPU `Facts` (sm, VRAM), and the preset's explicit `quant` + `ctx` + `vram_budget` override the
rest [C: `docs/CLI.md` + local `serve --help-all`].

### How to edit a preset for your machine (4 fields)

Every shipped preset carries placeholders (`C:/models/your-model/...`) — **no hardcoded machine path
in the repo**. `import_presets.py` warns while they are present and still validates.

| Field | What to put there |
|---|---|
| `model_path` | your Qwen4 GGUF shard 1, e.g. `D:/models/Qwen4-35B/UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf` |
| `drafter_path` | the DFlash2 checkpoint dir (e.g. `D:/models/Qwen4-35B/DFlash2`); the engine also looks for `<MODEL>/dflash2` or `<MODEL>-DFlash2` when it is empty [C] |
| `extra_args` | on the three `hybrid` presets it holds `["--suffix-corpus", "C:/models/your-suffix-corpus.bin"]` — point it at your corpus (built with `seppia suffix-build`) or drop it and set `drafter: "dflash2"` |
| `ctx` | your context ceiling. 65536 / 131072 / 262144 as shipped; raise only after confirming VRAM headroom and (on v0.8.0) the expert-slot count in the startup banner — see the 12 GiB issue below |

Optional knobs, all `null` = engine default in the shipped files: `vram_budget` (e.g. `"14gb"` to
cap below the card's full VRAM), `moe_host_mb` (MoE experts parked in host RAM), `kv_host_budget`,
`min_confidence` (engine default 0.8), `draft_tokens` (engine default 7), `prefill_chunk`,
`kv_grow`, `embed_host`, `vision` ("auto" discovers the `mmproj-*.gguf` sidecar), and the `env` dict
(e.g. `{"SEPPIA_HOST_PIN_LIMIT_MB": "5600"}` on a 32 GB Windows box [R]).

Sampling is identical to the reference profile on every tier (temperature 0.55, top_p 0.92, top_k 20,
min_p 0.05, repeat_penalty 1.05, repeat_last_n 1024, `enable_thinking: false`,
`language_guard_filter: true`, same system prompt) — sampling is model-bound, not VRAM-bound [I];
no source reviewed gives GPU-tier-specific sampling for Qwen4.

### Import

```powershell
python presets/import_presets.py                  # validate only (no network, no engine)
python presets/import_presets.py --print-argv     # also show the serve argv per preset
python presets/import_presets.py --apply          # POST new ids to the suite at 127.0.0.1:8470
python presets/import_presets.py --apply --update # PUT presets whose id already exists
```

`--apply` only adds ids (or updates them with `--update`), never edits `default_profile_id`, never
touches the active profile, and **never deletes** a profile. If you imported the earlier 9-preset
drop, delete the five superseded ids yourself in the Launch tab:
`qwen4-12gb-ampere`, `qwen4-12gb-ada`, `qwen4-12gb-blackwell`, `qwen4-16gb-ada`,
`qwen4-16gb-blackwell` (they were split by architecture although the engine picks the same values
through `auto`; the repo now ships one profile per VRAM tier).

`import_presets.py` never contacts the engine on `:8014`; the only network call is the optional
`/api/profiles` request to the dashboard.

---

## 2. Where profiles live in the suite [C]

Source: `server.py` — `LAUNCH_DEFAULTS` (~line 700), `normalize_launch()` (~line 816),
`build_argv()` (~line 900), `save_config()` (~line 1234), profiles API (~lines 2990–3520).

| Concern | Where | Detail |
|---|---|---|
| Storage | `config/launcher_config.json` (gitignored) | `profiles[]`, `default_profile_id`, config-level keys |
| Mirror | `config/profiles/<id>.json` | written by `save_config()` as a read-only export; **not** a loader |
| Validation | `normalize_launch()` + `build_argv()` | fills defaults from `LAUNCH_DEFAULTS`, coerces/clamps known fields, **keeps unknown keys**; `build_argv()` only emits flags for non-null fields, so `null` = engine default |
| API | `GET/POST /api/profiles`, `GET/PUT/DELETE /api/profiles/{id}`, `GET/PUT /api/config` | POST body `{"id"?, "name", "config": {...}}`; a missing id is slugified from the name |
| UI | `webui/app.js` | the profile editor exposes only a subset of fields; `engine_profile`, `prefill_chunk`, `min_confidence`, `draft_tokens`, `moe_host_mb`, `kv_host_budget`, `kv_disk` exist in the schema and `build_argv()` but have **no form input** — presets rely on the JSON schema |

### Field map (profile key → engine flag) [C: `server.py` + local `seppia.exe serve --help-all`]

| Profile key | Flag | Allowed values / notes |
|---|---|---|
| `engine_profile` | `--profile` | `auto`, `3090`, `4090`, `5090`, `none` (suite default `"3090"`, `null` = pass nothing) |
| `quant` | `--quant` | dict: `dense` ∈ {`bf16`,`fp8`,`int8`,`int4`}; `kv` ∈ {`bf16`,`fp8`,`int8`,`seal4`,`seal42`,`seal3`,`seal2`} for Qwen4; `draft` ∈ {`int4`,`int8`,`bf16`}; `vision` ∈ {`auto`,`bf16`,`fp8`,`int8`,`int4`,`w4a8`}; `exl3_dense` ∈ {`native`,`q8_0`} |
| `ctx` | `--ctx` | int ≥ 16, or `"auto"` |
| `drafter` | `--drafter` | `auto`, `none`, `dspark`, `dflash2`, `mtp`, `suffix`, `hybrid` |
| `drafter_path` | `--drafter-path` | DFlash2 / MTP checkpoint dir |
| `extra_args` | appended verbatim | here: `--suffix-corpus <file>` for `hybrid` |
| `embed_host` | `--embed-host` / `--no-embed-host` | `true` / `false` / string / `null` |
| `kv_grow` | `--kv-grow on` / `--no-kv-grow` | `true` / `false` / string |
| `kv_host_budget` | `--kv-host-budget` | SIZE or `auto` (engine default `auto`) |
| `vram_budget` | `--vram-budget` | SIZE (`12gb`) or `"auto"`; numbers render as `"<n>gb"` |
| `vision` | `--vision` | `auto` / `on` / `off` / path to `mmproj-*.gguf` |
| `prefill_chunk` | `--prefill-chunk` | int (profile default 2048; 4096 on the `5090` profile) |
| `min_confidence` | `--min-confidence` | 0..1, engine default **0.8** (`null` = default) |
| `draft_tokens` | `--draft-tokens` | 1..16, engine default **7** (clamped per drafter) |
| `moe_host_mb` | `--moe-host-mb` | MiB / SIZE / `auto` / `off` |
| `kv_disk`, `kv_disk_budget` | `--kv-disk`, `--kv-disk-budget` | `off`/`auto`/DIR, SIZE |
| `max_queue` | `--max-queue` | 0..64, default 4 |
| `env` | child process env | e.g. `SEPPIA_HOST_PIN_LIMIT_MB` |
| sampling: `temperature`, `top_p`, `top_k`, `min_p`, `presence_penalty`, `frequency_penalty`, `repeat_penalty`, `repeat_last_n`, `enable_thinking`, `system_prompt`, `language_guard_filter` | `--temperature` … | schema 2, unchanged from the reference profile |

---

## 3. Engine facts behind the choices

### 3.1 Version note — local engine is **v0.6.4**, upstream docs describe **v0.8.0**

The local binary (`..\win\bin\seppia.exe --version`) reports **v0.6.4**; its `serve --help-all` is the
source of every flag/enum in this folder [C]. The upstream README, `docs/CLI.md`, `DESIGN.md`,
benchmark tables and the issue tracker describe **v0.8.0** [C/R]. Consequences:

- All vendor benchmark numbers quoted in §5 are **v0.8.0** figures and are **not** directly comparable
  with the local measurements ([M], v0.6.4).
- The issue references in §6 (#395, #377, #360, #370, #385, #386) are v0.8.0 regressions; they are
  listed so an upgrade does not surprise you, not because the local engine shows them.

### 3.2 Flags / limits [C]

- Supported GPUs: RTX 30/40/50 (`sm_86`, `sm_89`, `sm_120`/`sm_120a`); `sm_75` unsupported (v0.8.0 README).
- `--quant kv=…`: `k8v4`, `int4`, `fp4`, `tq4`, `tq3` are Inkling-2-Mini only; **Qwen4 rejects
  `kv=k8v4`** and supports `bf16, fp8, int8, seal4, seal42, seal3, seal2`.
- `SEPPIA_HOST_PIN_LIMIT_MB` defaults: `min(75 % RAM, RAM − 4 GiB)` on Linux, `min(50 % RAM, RAM − 4 GiB)`
  on Windows.
- `--vram-budget` default `auto`; accepts `auto/off/none/0` or a size in `(0, 1024gb]`.

### 3.3 Vendor GPU profiles (`--profile`) [C: upstream `docs/CLI.md`]

| Profile | `dense` | `kv` | `ctx` | `prefill_chunk` | `drafter` | `embed_host` | `vision` | Notable kernel paths |
|---|---|---:|---|---:|---|---|---|---|
| `3090` | int8 | `k8v4` (Inkling2) / `int8` (Qwen4) | auto (≤ 512K) | 2048 | dspark | on | off | `moe_down_nvfp4=split_k`, `moe_down_mxfp8=fused_persistent`, `prefill_gemm=heuristic`, `sliding_prefill=whole_chunk` |
| `4090` | int8 | `k8v4` / `int8` (Qwen4) | auto (≤ 512K) | 2048 | dspark | on | off | `moe_down_mxfp8=split_k`, `prefill_gemm=pinned_algo`, `sliding_prefill=split_1024_l2` |
| `5090` | fp8 | fp8 | 262144 | 4096 | dspark | off | on | `moe_down_*=fused_persistent`, `moe_mma=block_scaled_120a` (sm_120a), `pdl=on`, `sliding_prefill=split_1024_l2` |
| `auto` (≥ 30 GiB) | fp8 (or bf16) | fp8 (or int8) | 65536 | 2048 on 30–47 GiB / 4096 on ≥ 48 GiB | dspark | off | on | auto from GPU `Facts` |
| `auto` (< 30 GiB) | int8 | `k8v4` / `int8` (Qwen4) | auto (≤ 512K) | 2048 | dspark | on | off | auto from GPU `Facts` |
| `none` | bf16 | fp8 (or int8) | 65536 | 2048 | none | off | on | unoptimized baseline |

### 3.4 Architecture deltas (Ampere / Ada / Blackwell) [C: upstream `DESIGN.md` §5.1]

| Fact | Ampere `sm_86` | Ada `sm_89` | Blackwell `sm_120` / `sm_120a` |
|---|---|---|---|
| FP8 decode | **software** decode only (`has_fp8` gates hardware) | hardware | hardware |
| `has_clusters` (multi-CTA) | false | false | false |
| `has_block_scaled_mma` | no | no | only when `cc == 120` **and** built `sm_120a` (`SEPPIA_HAS_SM120A`) |
| `pdl` (programmatic dependent launch) | no | no | yes (`pdl=on` in the `5090` profile) |
| Vendor profile applied | `3090`: int8 dense, int8 KV (Qwen4), prefill 2048 | `4090`: int8 dense, int8 KV (Qwen4), pinned prefill GEMM, split-1024 L2 sliding prefill | `5090`: fp8 dense, fp8 KV, 262144 ctx, prefill 4096, PDL, block-scaled MMA, vision on, embed_host off |
| Practical consequence | keep `dense=int8` (vendor default) | `dense=int8` default; `fp8` dense possible [I] | `dense=int8` via `auto` (< 30 GiB); `dense=fp8`/`mxfp8` an optional experiment [I]; `mxfp8` prefill uses `sm_120` cuBLASLt `VEC32_UE8M0` (+3 % speed, 5.6× lower KL vs BF16 per README) |

---

## 4. Benchmarks — Measured (this machine) vs reference (vendor / community)

### 4.1 [M] Measured locally — RTX 3090, `seppia v0.6.4`, 2026-12-22 session

Conditions: one RTX 3090 24 GB, Windows 11, model `Qwen4-35B-A3B` UD-IQ4_XS + MLangFix lm_head merge
(29.84 GiB across two shards), `engine_profile 3090`, `dense=int8`, `kv=seal2`, `ctx 262144`,
`kv_grow on`, one request at a time, prompts 39K–63K tokens (multi-turn agent-style traffic, not a
benchmark suite). Source: `logs/engine-20261222-*.log` parsed with `logparse.parse_requests`.
Decode = engine-reported tok/s; TTFT = time to first token; KV reuse = `reused / prompt` summed.

| `drafter` | requests | mean decode tok/s | median | p10–p90 | min–max | avg TTFT | KV reuse |
|---|---:|---:|---:|---|---|---:|---:|
| `hybrid` (DFlash2 + suffix) | 258 | 264.9 | 248.4 | 197.7–354.3 | 89.0–617.4 | 2.68 s | 85 % |
| `dflash2` | 72 | 233.8 | 226.8 | 185.3–294.1 | 149.4–351.0 | 3.72 s | 75 % |
| `mtp` | 2 | 180.5 | — | — | 146.8–214.2 | 0.36 s | 0 % |
| `suffix` | 2 | 180.6 | — | — | 155.2–206.0 | 0.32 s | 0 % |
| **plain (no drafter)** | **0** | — | — | — | — | — | — |
| **all requests** | **334** | **257.2** | — | — | 89.0–617.4 | 2.88 s | 83 % |

**Read this honestly:**

- **Not a controlled A/B.** Prompt length, workload mix and KV-cache warmth differ between requests;
  the `mtp` and `suffix` rows are **2 requests each, cold cache** (0 % reuse) — anecdote, not a verdict.
- **No-drafter ("plain") was never run → draft vs no-draft is unmeasured here.** The only Plain column
  available is the vendor one below (§4.2), and it is v0.8.0.
- The 6-request window that matches the dashboard screenshot (6 req · avg decode 209.5 tok/s ·
  range 152.1–265.0 · avg TTFT 2.57 s · KV hit 65 %) is requests 1–6 of
  `logs/engine-20261222-031039.log`: prompts 39,132–63,455 tokens, `drafter=hybrid`, first request
  cold (`reused=0`), the other five extended prefixes (`reuse=extend`). KV hit is **65 %** as
  `sum(reused)/sum(prompt)` and 62 % averaged per request — the dashboard's 65 % is the summed one.
- The engine log carries **no per-request wall-clock timestamp** (v0.6.4), so REQUEST HISTORY shows
  `—` in the TIME column for these rows; elapsed time is the tooltip value.
- Windows host RAM was not the bottleneck in these runs; the pin-limit env var was not set.

### 4.2 [C] Vendor reference — seppia v0.8.0 README (RTX 4090 / 3090, 24 GiB)

`Qwen4-35B-A3B UD-IQ4_XS`, CUDA Graphs + Mega-Graph on, 0 register spills across `sm_86`/`sm_89`/`sm_120a`,
`temperature=0.0`, `bench.py` (All Short+Code / Math / Code (HE) / Agent / 16K Prefill / 224K Prefill / 224K Decode):

| GPU | Mode | KV | Ctx | All Short+Code | Math | Code (HE) | Agent | 224K Prefill | 224K Decode |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| 4090 | Hybrid DFlash2+Suffix | int8 | 262K | **579.4** | 793.3 | **1,108.4** | 443.8 | 17,231 | 461.6 |
| 4090 | Hybrid DFlash2+Suffix | seal2 | 512K | 564.0 | **835.0** | 904.8 | **483.3** | 16,025 | **470.5** |
| 4090 | Native MTP | int8 | 262K | 468.6 | 559.7 | 823.4 | 411.8 | 17,360 | 416.1 |
| 4090 | Plain | int8 | 262K | 253.7 | 256.5 | 257.1 | 240.4 | **17,752** | 229.2 |
| 3090 | Hybrid DFlash2+Suffix | int8 | 262K | **455.5** | **659.8** | **790.5** | **350.2** | **8,080** | **386.0** |
| 3090 | Hybrid DFlash2+Suffix | seal2 | 512K | 436.0 | 639.5 | 719.8 | 347.8 | 7,362 | 329.4 |
| 3090 | Native MTP | int8 | 262K | 361.9 | 418.5 | 635.0 | 317.0 | 7,789 | 273.0 |
| 3090 | Plain | int8 | 262K | 207.1 | 209.1 | 209.5 | 198.4 | **7,879** | 189.0 |
| 3090 | `llama.cpp b12977` Plain | q8_0 | 262K | 101.8 | 114.7 | 88.2 | 76.1 | 2,716 | 36.4 |

Short-context drafter comparison (tok/s; Plain / DSpark Short / DFlash2 Short / DFlash2 Code / DFlash2 Math):

| GPU | Plain | DSpark | DFlash2 | Prefill 4K |
|---|---:|---:|---:|---:|
| RTX PRO 6000 (sm_120) | 283.6 | 402.4 | 472.6 | 19,906 |
| RTX 4090 | 207.9 | 290.3 | 337.3 | 14,202 |
| RTX 3090 | 156.2 | 223.3 | 246.0 | 6,460 |

Per-expert LRU spill (`--vram-budget auto`, `kv=seal2`, `--ctx 131072`, RTX 3090, bit-exact logits):

| VRAM cap | Decode tok/s | Expert-cache hit rate | Peak VRAM |
|---|---:|---:|---:|
| 16 GiB | **470.9** | 95–98 % | 15.2 GiB |
| 12 GiB | **280.9** | 83–91 % | 11.2 GiB |

Host RAM floor [C]: the GPU expert LRU cache + PLE table pin ~16 GiB of host RAM — `32+ GiB` system
RAM recommended on Linux, `48–64 GiB` on Windows (stricter WDDM pin limits); cap with
`SEPPIA_HOST_PIN_LIMIT_MB`.

KV fidelity (`seal2`): 2.41 bits/val, 4.82 GiB KV @ 1M (Inkling-2-Mini measurement), 4K mean KL
0.004645, top-1 match 97.06 %, 0 spec violations — vendor's pick for "max context (`512K–1M+` on
24 GiB, `12/16 GiB` cards)" [C]. There is **no vendor tok/s figure for a 32 GiB 5090**; its quickstart
is the NVFP4 checkpoint + `--drafter hybrid` + `--quant dense=fp8,kv=fp8 --ctx 140000` [C].

### 4.3 [R] Community reports

| Source | Card | Setup | Result |
|---|---|---|---|
| <https://github.com/lifeidle/qwen4-35b-a3b-benchmarks> (`assets/community/rtx4080super-seppia/README.md`) | RTX 4080 SUPER 16 GB, 32 GB RAM, Windows | Seppia v0.6.3, UD-IQ4_XS + DFlash2, ctx 8192, `kv=seal2`, `--vram-budget 14gb`, `--moe-host-mb 4000`, `SEPPIA_HOST_PIN_LIMIT_MB=5600` | 100.03 tok/s end-to-end, 127.5 decode |
| <https://github.com/Niko1221/Strata/issues/9249> | RTX 4060 Laptop 8 GB | **Strata, not Seppia**: dual-level drafting DFlash2 + suffix, fp16 KV, KV in pinned RAM, per-layer expert cache | 100K ctx, ~91.5 tok/s decode, 88.2 % expert-cache hit |
| <https://github.com/sfumato-ai/seppia/issues/395> | RTX 5070 12 GiB (sm_120), v0.8.0 | 1M ctx request | Planner reserves KV-growth headroom → only 52–58/256 expert slots resident → ~110–122 tok/s vs ~200 on v0.7.0; prefix reuse never hits |
| <https://github.com/sfumato-ai/seppia/issues/116> | RTX 5060 Ti 16 GB (Windows), v0.6.2 / v0.6.4 | prompt > ~100K tokens | `cudaErrorIllegalAddress`; 95,832-token prompt OK (16/16 needle, 21,592 tok/s prefill, ~100 tok/s decode), ~190K crashes; a 5090 on the same box ran 1M-token prompts fine |
| linked from #395 | — | — | #360 (growable KV can leave one decode slot on 24 GiB), #370 (v0.8.0 planner fail-closes a 1M config), #377 (v0.8 decode slower than v0.7; 127/256 slots cached on v0.7), #385 (seal prefill ~4× slower, prefix reuse never hits), #386 (v0.8.0 long-generation decode regression on sm_86 20 GB) |

---

## 5. Before you download / gotchas

- **Windows 11 RAM & pin limits.** The engine pins host RAM for the MoE expert cache + PLE table
  (~16 GiB at 24 GiB-class settings). On Windows WDDM pin limits are stricter: 48–64 GiB system RAM is
  the vendor recommendation, 32 GiB works only with a cap — set `env: {"SEPPIA_HOST_PIN_LIMIT_MB":
  "5600"}`-style limits as in the 4080 SUPER report [R]. Default Windows limit is
  `min(50 % RAM, RAM − 4 GiB)` [C].
- **The model is ~29.84 GiB on disk** (two GGUF shards; 20.5 GB + 11.5 GB) — it does **not** fit a
  24 GiB card. Every non-5090 preset relies on the engine's MoE expert LRU cache spilling experts to
  pinned host RAM (`--vram-budget auto`), which is exactly what the 12/16 GiB vendor rows measure;
  expect expert-cache-hit-rate-sensitive decode throughput. Do not set `vram_budget` above your card's
  real free VRAM.
- **Don't raise `ctx` blindly.** With `--ctx` large the KV-growth reserve steals VRAM from the expert
  cache (v0.8.0 issue #395: 1M request on 12 GiB → 52–58/256 slots, 110–122 tok/s). After a launch,
  read the startup banner line `qwen4: moe-cache N/256 slots ...` and compare; if N is small, lower
  `ctx` (the shipped 12/16 GB presets use the vendor-benchmarked 131072).
- **`hybrid` needs a suffix corpus.** `--drafter hybrid` = DFlash2 + suffix drafter; the shipped
  24/32 GB presets pass `--suffix-corpus <placeholder>` in `extra_args`. Build the corpus with
  `seppia suffix-build`, or switch `drafter` to `dflash2` and empty `extra_args`.
- **No hardcoded machine paths.** Presets ship with `C:/models/your-...` placeholders; the validator
  prints a `warn` per placeholder and refuses a non-placeholder `model_path` that does not exist.
- **Engine log has no request clock (v0.6.4).** REQUEST HISTORY TIME shows `—`; the tooltip shows
  elapsed. Do not fabricate clock values.
- **12 GB / 16 GB presets are untested on this machine** (no such GPU here): their numbers come from
  the vendor README and community reports, not from a local run.
- **RTX 5060 Ti 16 GB on Windows**: prompts above ~100K tokens hit a `cudaErrorIllegalAddress` in
  v0.6.2–v0.6.4 engine builds (#116; 95,832 tokens passed, ~190K crashed). Confirm you are on a newer
  engine before serving prompts over ~100K on that card, or lower `ctx` to 65536 [R].
- **8 GB is experimental**, no vendor figure at all; the only 8 GB data point is Strata (#9249).
- **sm_75 (GTX 16xx / RTX 20xx) is not supported** by the engine at all.
- **Importing presets never modifies your active profile or `default_profile_id`.**
- **v0.8.0 upgrade caution.** If you upgrade the engine from v0.6.4 to v0.8.0, re-check the expert-slot
  banner and issues #395 / #377 / #385 / #386 before trusting old `ctx` values.

---

## 6. Unconfirmed / open items

- **No controlled draft-vs-no-draft A/B** exists (local or in this repo). The `mtp`/`suffix` local rows
  are 2 cold requests each; vendor Plain numbers are v0.8.0 on different conditions.
- **No local measurement on Ada or Blackwell** (3090 only). All 12/16 GB and 5090 claims are vendor /
  community references or inference.
- **8 GB tier**: `ctx 65536` + `seal2` + `auto` budget is an inference from the 12 GiB row.
- **5090 (32 GB) preset**: no vendor tok/s for a 32 GiB 5090 with the UD-IQ4_XS GGUF; vendor quickstart
  uses NVFP4 at `ctx 140000`, the preset uses the `5090` profile defaults at `ctx 262144`.
- **`dense=fp8` on Ada/Blackwell below 30 GiB**, `hybrid` on 12/16 GB, and per-tier sampling tweaks are
  inferences [I], untested.
- **Issues #360/#370/#377/#385/#386** are cited by title only from the links in #395 (not fetched
  individually).
- **v0.6.4 vs v0.8.0 flag drift**: the flags/enums here come from the local v0.6.4 `serve --help-all`;
  the v0.8.0 CLI may add or rename options — verify after upgrading.

## Sources

- <https://github.com/sfumato-ai/seppia> — README: GPU support, LRU 12/16 GiB rows, host-RAM floor, benchmark tables, KV fidelity table, quickstarts
- <https://github.com/sfumato-ai/seppia/blob/main/docs/CLI.md> — profile table, quant enums, defaults, env table
- <https://github.com/sfumato-ai/seppia/blob/main/DESIGN.md> — GPU Facts, Qwen4 graph, per-expert LRU cache
- <https://github.com/sfumato-ai/seppia/issues/395> · <https://github.com/sfumato-ai/seppia/issues/116>
- <https://github.com/Niko1221/Strata/issues/9249>
- <https://github.com/lifeidle/qwen4-35b-a3b-benchmarks> (`assets/community/rtx4080super-seppia/`, `assets/community/rtx4060ti-16gb-basalt/`)
- Local: `..\win\bin\seppia.exe serve --help-all` (v0.6.4); `server.py`; `logs/engine-20261222-*.log`
