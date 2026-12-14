# CONTRACT-5 — suite-side language leak filter (optional, per profile)

Status: implemented in `server.py` (`LEAK_RANGES`, `is_leak_char`, `LanguageLeakFilter`,
`filter_chat_json`, wired into `/api/chat` for both streaming and non-streaming replies),
surfaced in the Launch tab as `language_guard_filter`, covered by `tests/test_lang_guard.py`.
Additive: a profile with `language_guard_filter` blank/`null` produces exactly the same
engine command line and byte-identical replies as before this contract.

## Why

The weight-level fix (merging the rank-37 `Multilingual-Fix` LoRA into the `output.weight`
LM head of a GGUF copy, see README "Level 1") removes almost all CJK drift, but a benchmark of
10 Greeklish prompts × 4 temperatures still showed 1/10 leaking answers at temperature 0.0 and
0.2 (e.g. `冲突`, `кен`). `seppia.exe` v0.6.4 has no runtime `--lora` and caps `logit_bias`
at 1 024 token IDs, so the suite adds a small, opt-in, post-hoc character filter on `/api/chat`
as the second layer.

## Profile field

| field | type | default | effect |
|---|---|---|---|
| `language_guard_filter` | `null` / `true` / `false` | `null` (off) | `/api/chat` cleans replies whose dominant script is Greek |

- No engine flag: `build_argv` ignores it.
- `normalize_launch` coerces junk (`"hot"`, numbers out of range, objects) to `null`;
  `"true"`/`"false"`/`1`/`0` accepted like `enable_thinking`.
- Launch tab → **Language guard filter** select (`off` / `on`); auto-saved by the same
  `change` listeners as the sampling fields.
- Enabled (`true`) in the four shipped profiles `qwen4-langlock`, `heretic-langlock`,
  `qwen4-mlangfix`, `heretic-mlangfix` (`config/profiles/*.example.json`); the example JSON
  files document the field.

## Behaviour

1. **Script decision from the reply itself** — the filter waits until it has seen
   `DECIDE_LETTERS = 12` Greek/Latin letters (buffered, nothing dropped), then:
   - `greek` if there are at least 4 Greek letters and Greek letters ≥ Latin letters,
   - otherwise `pass` → the reply is passed through byte-identical, untouched.
   A reply written in Chinese, Japanese, Korean, Russian or English is therefore never
   modified, and a one-line answer such as `Ναι.` (fewer than 4 Greek letters) is never touched
   either.
2. **Greek reply cleaning** — every character in these ranges is removed:
   Cyrillic U+0400–U+052F, CJK radicals U+2E80–U+2EFF, Hiragana/Katakana U+3040–U+30FF and
   U+31F0–U+31FF, CJK extension A U+3400–U+4DBF, CJK unified U+4E00–U+9FFF, Hangul syllables
   U+AC00–U+D7AF, CJK compatibility U+F900–U+FAFF, CJK extensions B–F U+20000–U+2FA1F.
   Greek, Latin, digits, punctuation, emoji and all other scripts are kept.
3. **Verbatim regions** — fenced code blocks (`` ``` `` … `` ``` ``) and Greek/typographic
   quotes (`«…»`, `“…”`) are passed through without removal, so a reply that explains a CJK
   character inside a code sample or quote stays correct. Inline backticks are *not* special
   (only the triple-backtick fence toggles).
4. **Removed report** — when at least one character was removed:
   - streaming: the filter emits, right before the final `data: [DONE]`, a synthetic SSE
     event `event: language_guard` with `data: {"x_language_guard": {"active": true,
     "removed": N, "chars": "<distinct removed chars>"}}`;
   - non-streaming: the JSON body gets `"x_language_guard": {"active": true, "removed": N,
     "chars": "…"}` added.
   Nothing is added when the reply was clean or not Greek. The web UI shows a muted note
   under the bubble: `language guard: removed N stray character(s) (…) from the Greek reply`.
5. **Streaming implementation** — `/api/chat` parses each engine SSE line, cleans
   `choices[0].delta.content` through the incremental `LanguageLeakFilter` (buffering the
   first few deltas until the script decision), re-emits the chunk, and flushes the tail
   plus the `language_guard` event at `[DONE]`. The telemetry tap (`record_chat_tap`) still
   sees the original engine stream untouched.
6. **No retry / no rewriting**: text is never regenerated; the stray characters are simply
   removed from the text stream — the surrounding Greek sentence stays intact.
   This is intentional: a dropped character is cheap, a regenerated reply is slow and
   non-deterministic.

## Not covered (known limits)

- Latin letters glued inside a Greek word (e.g. `τοκoποίηση` with Latin `o`) are **not**
  touched — the filter only removes foreign-script characters.
- A reply that starts in Latin-heavy markdown and only later turns Greek is judged on its
  first 12 letters; if those are mostly Latin (`pass`) it is left untouched.
- Direct clients of the engine (`:8014/v1`, e.g. Hermes `seppia-local`, OpenCode) bypass
  `/api/chat` and the filter entirely; they see the raw model output.
- Non-streaming replies are cleaned as a whole; streaming replies are cleaned per delta
  with the same state machine, verified by `tests/test_lang_guard.py` for chunk sizes
  1/2/3/5/7/11.
