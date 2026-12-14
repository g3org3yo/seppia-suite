# CONTRACT-4 — sampling defaults + language guard (language drift / CJK code-switching)

Status: implemented in `server.py` (`LAUNCH_DEFAULTS`, `normalize_launch`, `build_argv`,
`apply_chat_guard`), surfaced in the Launch tab, covered by `tests/test_sampling.py`.
Additive: a profile that leaves every new field blank produces the exact same engine
command line as before this contract.

## Why

`seppia.exe serve --help-all` exposes sampling flags and the engine resolves sampling as
`built-in -> GGUF general.sampling.* metadata -> CLI flags -> per-request API field`
(upstream `src/serve/openai.cpp`, documented in upstream `docs/CLI.md`). The Qwen4 GGUF
ships metadata `temperature=1.0, top_p=0.95, top_k=20` — the model card's *thinking-mode*
numbers — so with no flags the engine samples at temperature 1.0 on every request that
doesn't override it. Community reports on Qwen4-35B-A3B tie language drift / CJK tokens
in free-form prose to that loose sampling (thinking mode roughly doubles the rate) and
note that the card's non-thinking `presence_penalty=1.5` is itself a suspected
contributor. Lower temperature does not remove the failure, but it keeps the top-1
token in front; a mild `repeat_penalty` and `presence_penalty=0` avoid adding pressure.

## Profile fields (all optional, default `null` = flag not passed)

| field | CLI flag | range | notes |
|---|---|---|---|
| `temperature` | `--temperature` | 0–2 | rounded to 2 decimals |
| `top_p` | `--top-p` | (0, 1] | 0 clamps to 0.001 |
| `top_k` | `--top-k` | 0–1 000 000 | 0 = off |
| `min_p` | `--min-p` | 0–1 | |
| `presence_penalty` | `--presence-penalty` | −2–2 | 0 = off |
| `frequency_penalty` | `--frequency-penalty` | −2–2 | 0 = off |
| `repeat_penalty` | `--repeat-penalty` | (0, 10] | 1 = off |
| `repeat_last_n` | `--repeat-last-n` | −1–1 000 000 | −1 prompt+gen, 0 all gen, >0 window |
| `enable_thinking` | (request field) | `null`/`true`/`false` | `/api/chat` only, see below |
| `system_prompt` | (system message) | text, max 8000 chars | `/api/chat` only, see below |

Junk values (`"hot"`, `NaN`, booleans for numeric fields) coerce to `null`; out-of-range
numbers are clamped. Unknown keys still survive `normalize_launch` (forward compatibility).

## `apply_chat_guard` on `/api/chat`

- `system_prompt` is prepended as `{"role":"system"}` **only when** the request carries no
  `system` or `developer` message. Requests from agent clients (Hermes, OpenCode, the
  OpenAI SDK) carry their own system prompt and are left byte-identical.
- `enable_thinking` (bool) fills the request field only when the request has neither
  `enable_thinking` nor `chat_template_kwargs.enable_thinking`.
- `/api/chat` forwards the body to the engine unchanged apart from the above; direct
  clients of `:8014/v1` are outside the guard entirely (per-request fields are theirs).

## Shipped profiles (`config/profiles/*.example.json`)

| id | model | temperature / top_p / top_k / min_p | penalties | thinking | prompt |
|---|---|---|---|---|---|
| `qwen4-langlock` | Qwen4-35B-A3B (stock) | 0.4 / 0.9 / 20 / 0.05 | presence 0, frequency 0, repeat 1.05, window 1024 | client decides | 4 rules: Greeklish = Greek → Greek script; Greek only with Greek letters; no mixed scripts/CJK; code verbatim |
| `heretic-langlock` | Qwen4-35B-A3B Heretic | 0.55 / 0.92 / 20 / 0.05 | presence 0, frequency 0, repeat 1.05, window 1024 | off by default | same rules, persona-first |

## Measured on the stock model (v1.1.1 prompt + sampling)

- 10 Greeklish prompts, `enable_thinking=false`, `max_tokens` 380: leaking answers (any CJK/Cyrillic
  char or a Latin fragment glued into a Greek word) at `temperature` 0.0 / 0.2 / 0.4 / 0.7 =
  4 / 3 / 7 / 4 of 10. Greedy decoding leaks too → sampling cannot fix the defect.
- Prompt A/B (20 samples each, T 0.4, min_p 0.05): the first short prompt 10/20 leaking answers
  (including one English "I'm not sure what language this is" for Greeklish), the Greeklish-aware
  prompt 8/20 (0 in one 4-sample non-thinking run, 6 CJK + 5 mixed-script words over 20).
- Short conversational Greeklish prompts ("wraia opote milame etsi.") answered cleanly in both
  profiles; long fact-heavy answers leak in both. Leaks are a property of the model weights.
- Engine limit v0.6.4: `serve --help-all` has no LoRA/adapter flag and `logit_bias` is capped at
  1 024 token IDs per request, so the community Multilingual-Fix LoRA for Qwen4-35B-A3B (lm_head,
  17.7 MiB, Apache-2.0, llama.cpp `--lora`) cannot be loaded through seppia today.

Both keep the 3090 262K launch shape (`dense=int8,kv=seal2`, `dflash2`, ctx 262144,
port 8014). Examples use placeholder model paths; local copies live in
`config/launcher_config.json` (mirrored to `config/profiles/<id>.json` on save).

## Non-goals

- No engine-side changes: every behaviour is an existing `seppia.exe` flag or request field.
- No automatic rewriting/regeneration of replies that leak a CJK token.
