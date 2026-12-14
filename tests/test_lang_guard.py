#!/usr/bin/env python3
"""Tests for the CONTRACT-5 suite-side language leak filter in server.py.

    python tests/test_lang_guard.py

Covers: is_leak_char ranges, LanguageLeakFilter (Greek reply stripped, non-Greek
answer untouched, CJK dominant answer untouched, fenced code and «...»/“...” quotes
verbatim, incremental streaming == whole-text result, short answers flushed by
finish()), filter_chat_json(), and the profile field defaults/round-trip.
"""

from __future__ import annotations

import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from server import (  # noqa: E402
    LAUNCH_DEFAULTS,
    LanguageLeakFilter,
    filter_chat_json,
    is_leak_char,
    normalize_launch,
)


def run_filter(text, chunks=None):
    f = LanguageLeakFilter()
    if chunks is None:
        out = f.feed(text) + f.finish()
    else:
        out = ""
        pos = 0
        for n in chunks:
            out += f.feed(text[pos:pos + n])
            pos += n
        out += f.feed(text[pos:]) + f.finish() if pos < len(text) else f.finish()
    return out, f


# --------------------------------------------------------------------------- units

def test_leak_char_ranges():
    for ch in "客传统かなカナ한ая":
        assert is_leak_char(ch), ch
    for ch in "αΩάΐaZ0 .,;:!?()-«»":
        assert not is_leak_char(ch), ch


def test_greek_reply_stripped():
    src = "Ναι, βεβαίως! Θα σου εξηγήσω τη 传统 έννοια του KV cache και τον 客 χαρακτήρα."
    out, f = run_filter(src)
    assert "传统" not in out and "客" not in out
    # everything else intact
    assert out == "Ναι, βεβαίως! Θα σου εξηγήσω τη  έννοια του KV cache και τον  χαρακτήρα."
    assert f.report() == {"active": True, "removed": 3, "chars": "传统客"}


def test_greek_reply_cyrillic_stripped():
    src = "Η Καλλονή είναι στο όμορφο νησί, αλλά γράφουμε σωστά \u041a\u0430\u043bλόνι."  # Кал (Cyrillic) + λόνι
    out, f = run_filter(src)
    assert out == "Η Καλλονή είναι στο όμορφο νησί, αλλά γράφουμε σωστά λόνι."
    assert f.report()["removed"] == 3 and f.report()["chars"] == "Кал"


def test_clean_greek_reply_unchanged():
    src = "Καλημέρα! Πώς μπορώ να σε βοηθήσω σήμερα; 😊"
    out, f = run_filter(src)
    assert out == src
    rep = f.report()
    assert rep == {"active": True, "removed": 0, "chars": ""}


def test_chinese_reply_untouched():
    src = "这是中文回答，完全不应该被修改。"
    out, f = run_filter(src)
    assert out == src
    assert f.report() is None


def test_english_reply_untouched():
    src = "Sure, here is a short answer about RTX 3090 tuning and KV cache settings."
    out, f = run_filter(src)
    assert out == src
    assert f.report() is None


def test_fenced_code_verbatim():
    src = ("Ορίστε παράδειγμα:\n```python\nκώδικας = '客 伝統'\nprint(κώδικας)\n```\n"
           "Τέλος 开始 απάντησης.")
    out, f = run_filter(src)
    assert "κώδικας = '客 伝統'" in out
    assert "开始" not in out
    assert f.report()["removed"] == 2


def test_quotes_verbatim():
    src = "Η λέξη «客» σημαίνει 손님, ενώ “传统” σημαίνει παράδοση."
    out, f = run_filter(src)
    assert "«客»" in out and "“传统”" in out
    assert "손님" not in out
    assert out == "Η λέξη «客» σημαίνει , ενώ “传统” σημαίνει παράδοση."
    assert f.report()["removed"] == 2 and f.report()["chars"] == "손님"


def test_streaming_matches_whole_text():
    src = "Καλημέρα! Δώσε μου λίγο χρόνο να 训练 σκεφτώ σωστά, και θα καταλάβω το 客."
    whole, f1 = run_filter(src)
    for size in (1, 2, 3, 5, 7, 11):
        chunks = [size] * (len(src) // size + 1)
        part, f2 = run_filter(src, chunks)
        assert part == whole, (size, part, whole)
        assert f2.report() == f1.report()


def test_decision_buffers_prefix_until_enough_letters():
    f = LanguageLeakFilter()
    assert f.feed("Καλημέρα") == ""            # 8 letters but wait for DECIDE_LETTERS window
    out = f.feed("! Πώς είσαι σήμερα;")
    assert out.startswith("Καλημέρα! Πώς") and isinstance(out, str)
    tail = f.feed(" 客 καλά;") + f.finish()
    assert tail == "  καλά;" or tail.startswith("  καλά")
    assert "客" not in out + tail


def test_short_greek_reply_flushed_by_finish():
    out, f = run_filter("Γεια σου 客!")
    assert out == "Γεια σου !"
    assert f.report()["removed"] == 1


def test_filter_chat_json_cleans_message():
    data = {"choices": [{"index": 0, "message": {"role": "assistant",
            "content": "Αυτό είναι ένα δείγμα με 传统 μέσα και τίποτα άλλο."}, "finish_reason": "stop"}]}
    rep = filter_chat_json(data)
    assert data["choices"][0]["message"]["content"] == "Αυτό είναι ένα δείγμα με  μέσα και τίποτα άλλο."
    assert rep == {"active": True, "removed": 2, "chars": "传统"}


def test_filter_chat_json_non_greek_untouched():
    data = {"choices": [{"message": {"role": "assistant", "content": "这是中文回答。"}}]}
    rep = filter_chat_json(data)
    assert data["choices"][0]["message"]["content"] == "这是中文回答。"
    assert rep is None


def test_filter_chat_json_no_choices():
    assert filter_chat_json({"error": "x"}) is None


def test_extra_eq_whitespace_only_greek():
    # a reply already clean, plus multi-line markdown
    src = "# Τίτλος\n\nΗ **παράδοση** είναι σημαντική.\n\n- σημείο 1\n- σημείο 2\n"
    out, f = run_filter(src, [2, 2, 3, 4, 5])
    assert out == src and f.report()["removed"] == 0


# --------------------------------------------------------------------------- profile field

def test_profile_field_default_none():
    assert "language_guard_filter" in LAUNCH_DEFAULTS
    assert LAUNCH_DEFAULTS["language_guard_filter"] is None


def test_profile_field_round_trip():
    p = normalize_launch({"language_guard_filter": True})
    assert p["language_guard_filter"] is True
    p2 = normalize_launch({"language_guard_filter": "false"})
    assert p2["language_guard_filter"] is False
    p3 = normalize_launch({})
    assert p3["language_guard_filter"] is None
    p4 = normalize_launch({"language_guard_filter": "junk"})
    assert p4["language_guard_filter"] is None


def test_profile_field_emits_no_argv_flag():
    argv = server.build_argv(normalize_launch({"language_guard_filter": True, "port": 8014}))
    assert not any("guard" in str(a) for a in argv)


# --------------------------------------------------------------------------- runner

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
