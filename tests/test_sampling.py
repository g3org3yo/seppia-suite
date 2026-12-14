#!/usr/bin/env python3
"""Tests for the CONTRACT-4 sampling + language-guard fields in server.py.

    python tests/test_sampling.py
    python -m pytest tests/test_sampling.py -q      # if pytest happens to exist

Covers: LAUNCH_DEFAULTS has the ten new keys and defaults them to None (so nothing
changes for profiles that don't use them), normalize_launch coercion/clamping,
build_argv emitting one flag per set value and ZERO flags when blank, profile
round-trip (a profile dict keeps its values through normalize_launch), and the
pure /api/chat guard: system prompt prepended only when the request has no
system/developer message, enable_thinking filled only when the request is silent.
"""

from __future__ import annotations

import copy
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from server import (  # noqa: E402
    LAUNCH_DEFAULTS,
    apply_chat_guard,
    build_argv,
    normalize_launch,
)

NEW_KEYS = (
    "temperature", "top_p", "top_k", "min_p", "presence_penalty",
    "frequency_penalty", "repeat_penalty", "repeat_last_n",
    "enable_thinking", "system_prompt",
)
FLAGS = (
    "--temperature", "--top-p", "--top-k", "--min-p", "--presence-penalty",
    "--frequency-penalty", "--repeat-penalty", "--repeat-last-n",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _argv(cfg: dict):
    return build_argv(normalize_launch(cfg))


def _flag_value(argv, flag):
    if flag not in argv:
        return None
    i = argv.index(flag)
    return argv[i + 1] if i + 1 < len(argv) else None


def _base():
    return {"model_path": "C:/models/model.gguf"}


# ---------------------------------------------------------------------------
# 1. defaults
# ---------------------------------------------------------------------------

def test_defaults_present_and_none():
    for k in NEW_KEYS:
        assert k in LAUNCH_DEFAULTS, f"LAUNCH_DEFAULTS missing {k}"
        assert LAUNCH_DEFAULTS[k] is None, f"LAUNCH_DEFAULTS[{k}] should default to None"
    cfg = normalize_launch(_base())
    for k in NEW_KEYS:
        assert cfg[k] is None, f"normalize_launch should default {k} to None, got {cfg[k]!r}"


def test_unknown_keys_survive_by_design():
    # normalize_launch is forward-compatible on purpose: a preset written by a newer
    # build keeps its unknown keys, and build_argv never turns them into flags by itself.
    cfg = normalize_launch(dict(_base(), bogus_sampling_key=1.5))
    assert cfg["bogus_sampling_key"] == 1.5
    assert "--bogus-sampling-key" not in build_argv(cfg)


# ---------------------------------------------------------------------------
# 2. coercion / clamping
# ---------------------------------------------------------------------------

def test_strings_and_numbers_coerced():
    cfg = normalize_launch(dict(
        _base(),
        temperature="0.5", top_p="0.9", top_k="20", min_p="0.02",
        presence_penalty="0.1", frequency_penalty="-0.25",
        repeat_penalty="1.05", repeat_last_n="512",
        enable_thinking="off",
        system_prompt="  Always answer in Greek.  ",
    ))
    assert cfg["temperature"] == 0.5
    assert cfg["top_p"] == 0.9
    assert cfg["top_k"] == 20 and isinstance(cfg["top_k"], int)
    assert cfg["min_p"] == 0.02
    assert cfg["presence_penalty"] == 0.1
    assert cfg["frequency_penalty"] == -0.25
    assert cfg["repeat_penalty"] == 1.05
    assert cfg["repeat_last_n"] == 512
    assert cfg["enable_thinking"] is False
    assert cfg["system_prompt"] == "Always answer in Greek."


def test_blank_strings_are_none():
    cfg = normalize_launch(dict(
        _base(), temperature="", top_p="  ", top_k="", repeat_penalty="",
        enable_thinking="", system_prompt="   ",
    ))
    for k in ("temperature", "top_p", "top_k", "repeat_penalty", "enable_thinking", "system_prompt"):
        assert cfg[k] is None, f"{k} should be None for blank input, got {cfg[k]!r}"


def test_junk_and_bools_are_none():
    cfg = normalize_launch(dict(
        _base(), temperature="hot", top_k="many", repeat_penalty=True,
        top_p="nan", enable_thinking="probably",
    ))
    for k in ("temperature", "top_k", "repeat_penalty", "top_p", "enable_thinking"):
        assert cfg[k] is None, f"{k} should ignore junk, got {cfg[k]!r}"


def test_ranges_clamped():
    cfg = normalize_launch(dict(
        _base(),
        temperature=9,                 # -> 2.0
        top_p=0,                       # open lower bound -> 0.001
        min_p=5,                       # -> 1.0
        presence_penalty=-9,           # -> -2.0
        frequency_penalty=9,           # -> 2.0
        repeat_penalty=0,              # open lower bound -> 0.001
        repeat_last_n=-99,             # -> -1 (everything except output)
        top_k=-5,                      # -> 0 (off)
    ))
    assert cfg["temperature"] == 2.0
    assert cfg["top_p"] == 0.001
    assert cfg["min_p"] == 1.0
    assert cfg["presence_penalty"] == -2.0
    assert cfg["frequency_penalty"] == 2.0
    assert cfg["repeat_penalty"] == 0.001
    assert cfg["repeat_last_n"] == -1
    assert cfg["top_k"] == 0


def test_enable_thinking_variants():
    for raw, want in (("on", True), ("true", True), ("1", True), (True, True),
                      ("off", False), ("false", False), ("0", False), (False, False),
                      ("", None), (None, None), ("maybe", None)):
        assert normalize_launch(dict(_base(), enable_thinking=raw))["enable_thinking"] is want, raw


def test_system_prompt_truncated():
    long_prompt = "x" * 9000
    assert len(normalize_launch(dict(_base(), system_prompt=long_prompt))["system_prompt"]) == 8000


# ---------------------------------------------------------------------------
# 3. build_argv
# ---------------------------------------------------------------------------

def test_no_sampling_fields_emits_no_sampling_flags():
    argv = normalize_launch(_base())
    argv = build_argv(argv)
    assert not set(argv) & set(FLAGS), "blank sampling fields must not emit any flag"
    for bad in ("nan", "none", "null"):
        assert bad not in [a.lower() for a in argv]


def test_flags_emitted_for_set_values():
    cfg = normalize_launch(dict(
        _base(), temperature=0.45, top_p=0.9, top_k=20, min_p=0.02,
        presence_penalty=0.0, frequency_penalty=0.0,
        repeat_penalty=1.05, repeat_last_n=0,
    ))
    argv = build_argv(cfg)
    assert _flag_value(argv, "--temperature") == "0.45"
    assert _flag_value(argv, "--top-p") == "0.9"
    assert _flag_value(argv, "--top-k") == "20"
    assert _flag_value(argv, "--min-p") == "0.02"
    assert _flag_value(argv, "--presence-penalty") == "0"
    assert _flag_value(argv, "--frequency-penalty") == "0"
    assert _flag_value(argv, "--repeat-penalty") == "1.05"
    assert _flag_value(argv, "--repeat-last-n") == "0"


def test_partial_sampling_only_emits_what_is_set():
    cfg = normalize_launch(dict(_base(), temperature=0.5, repeat_penalty=1.05))
    argv = build_argv(cfg)
    assert "--temperature" in argv and "--repeat-penalty" in argv
    for flag in ("--top-p", "--top-k", "--min-p", "--presence-penalty",
                 "--frequency-penalty", "--repeat-last-n"):
        assert flag not in argv, f"{flag} must not be emitted when blank"


def test_argv_tail_still_has_port_and_device():
    cfg = normalize_launch(dict(_base(), temperature=0.5))
    argv = build_argv(cfg)
    assert argv[1] == "serve" and argv[2] == "C:/models/model.gguf"
    assert "--device" in argv and "--port" in argv


# ---------------------------------------------------------------------------
# 4. profile round-trip
# ---------------------------------------------------------------------------

def test_profile_round_trip_keeps_values():
    profile = normalize_launch(dict(
        _base(), id="qwen4-langlock", name="Qwen4 Lang-Lock",
        temperature=0.45, top_p=0.9, top_k=20, min_p=0.02,
        presence_penalty=0.0, frequency_penalty=0.0,
        repeat_penalty=1.05, repeat_last_n=0,
        enable_thinking=None,
        system_prompt="Always reply in the language of the user's last message.",
    ))
    again = normalize_launch(copy.deepcopy(profile))
    for k in NEW_KEYS:
        assert again[k] == profile[k], f"round-trip changed {k}: {profile[k]!r} -> {again[k]!r}"


# ---------------------------------------------------------------------------
# 5. /api/chat language guard
# ---------------------------------------------------------------------------

def test_guard_prepends_system_prompt_when_absent():
    body = {"messages": [{"role": "user", "content": "γεια"}]}
    out = apply_chat_guard(body, {"system_prompt": "Write only in Greek."})
    assert out is body
    assert out["messages"][0] == {"role": "system", "content": "Write only in Greek."}
    assert out["messages"][1]["content"] == "γεια"
    assert len(out["messages"]) == 2


def test_guard_leaves_existing_system_message_alone():
    orig = [{"role": "system", "content": "Hermes prompt"}, {"role": "user", "content": "hi"}]
    body = {"messages": list(orig)}
    apply_chat_guard(body, {"system_prompt": "OTHER"})
    assert body["messages"] == orig


def test_guard_treats_developer_role_as_system():
    body = {"messages": [{"role": "developer", "content": "dev rules"}, {"role": "user", "content": "hi"}]}
    apply_chat_guard(body, {"system_prompt": "OTHER"})
    assert len(body["messages"]) == 2 and body["messages"][0]["role"] == "developer"


def test_guard_noop_without_profile_values():
    body = {"messages": [{"role": "user", "content": "x"}]}
    snap = copy.deepcopy(body)
    apply_chat_guard(body, {})
    apply_chat_guard(body, None)
    apply_chat_guard(body, {"system_prompt": "   ", "enable_thinking": None})
    assert body == snap


def test_guard_noop_when_messages_missing():
    body = {"prompt": "raw completions"}
    apply_chat_guard(body, {"system_prompt": "S"})
    assert "messages" not in body


def test_guard_enable_thinking_injected_when_silent():
    body = {"messages": [{"role": "user", "content": "x"}]}
    apply_chat_guard(body, {"enable_thinking": False})
    assert body["enable_thinking"] is False


def test_guard_enable_thinking_respects_client_choice():
    body = {"messages": [], "enable_thinking": True}
    apply_chat_guard(body, {"enable_thinking": False})
    assert body["enable_thinking"] is True


def test_guard_enable_thinking_respects_chat_template_kwargs():
    body = {"messages": [], "chat_template_kwargs": {"enable_thinking": True}}
    apply_chat_guard(body, {"enable_thinking": False})
    assert "enable_thinking" not in body
    assert body["chat_template_kwargs"]["enable_thinking"] is True


def test_guard_both_fields_together():
    body = {"messages": [{"role": "user", "content": "hi"}]}
    apply_chat_guard(body, {"system_prompt": "Lock language.", "enable_thinking": True})
    assert body["messages"][0]["content"] == "Lock language."
    assert body["enable_thinking"] is True


# ---------------------------------------------------------------------------
# runner
# ---------------------------------------------------------------------------

def _main():
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"  PASS  {name}")
        except Exception:
            failed += 1
            print(f"  FAIL  {name}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(_main())
