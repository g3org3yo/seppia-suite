#!/usr/bin/env python3
"""Tests for minmax.py -- plain-python runnable AND pytest compatible.

    python tests/test_minmax.py
    python -m pytest tests/test_minmax.py -q      # if pytest happens to exist

Covers CONTRACT-3 section B: the cold/hot split (``reused`` driven), missing /
``None`` ``reused`` (cold + class-unknown), ``observe_sample`` never touching
the cold/hot buckets, contract rounding, session vs all-time isolation,
all-time extremes surviving a reload from disk, ``sessions`` incrementing once
per process start, corrupt-JSON recovery, debouncing and the guarantee that no
``.tmp`` file is ever left behind.
"""

from __future__ import annotations

import json
import sys
import tempfile
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import minmax  # noqa: E402
from minmax import METRICS, RULE, MinMax  # noqa: E402

HISTORY_NAME = "telemetry_minmax_history.json"
ROW_METRICS = minmax.ROW_METRICS
SAMPLE_METRICS = minmax.SAMPLE_METRICS
ALL_METRICS = tuple(METRICS)
NODE_KEYS = {"n", "min", "max", "last", "at_min", "at_max"}
SCOPE_KEYS = {"started_at", "requests", "samples", "counts", "rows"}
ALL_SCOPE_KEYS = SCOPE_KEYS | {"sessions"}   # CONTRACT-3: only all-time carries sessions
ROW_KEYS = {"metric", "label", "unit", "direction", "all", "cold", "hot"}
PERSIST_KEYS = {"path", "version", "updated", "writes", "durable", "corrupt_recovered"}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def row(**kw):
    """A chat history row shaped like server.py's ``record_chat_tap`` output."""
    base = {
        "ts": "2026-12-14T11:00:00",
        "prompt_tokens": 30,
        "generated_tokens": 46,
        "ttft_s": 0.553,
        "prefill_tok_s": 54.2,
        "decode_tok_s": 211.0,
        "duration_s": 0.77,
        "tokens_per_round": 3.6,
        "queued_s": 0.0,
        "finish": "stop",
        "model_id": "qwen4-35b-a3b",
    }
    base.update(kw)
    return base


def tmp_path() -> Path:
    """A fresh history path in a private temp dir (dir outlives the call)."""
    d = tempfile.mkdtemp(prefix="minmax-test-")
    return Path(d) / HISTORY_NAME


def open_at(path: Path, **kw) -> MinMax:
    """MinMax with writes on every observe and no timer thread."""
    kw.setdefault("flush_s", 0.0)
    return MinMax(path, **kw)


def rows_of(block: dict) -> dict:
    return {r["metric"]: r for r in block["rows"]}


def leftovers(path: Path):
    """Any temp file the atomic writer could have left next to ``path``."""
    return sorted(p.name for p in path.parent.glob("*.tmp"))


def cleanup(path: Path) -> None:
    for p in path.parent.glob("*"):
        try:
            p.unlink()
        except OSError:
            pass
    try:
        path.parent.rmdir()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 1. Contract surface
# ---------------------------------------------------------------------------


def test_metrics_contract():
    assert RULE == (
        "cold = reused==0 (no prefix-cache hit) · hot = reused>0 (prefix cache reused)"
    ), RULE
    assert tuple(METRICS) == (
        "decode_tok_s",
        "prefill_tok_s",
        "ttft_s",
        "tokens_per_round",
        "queued_s",
        "duration_s",
        "vram_used_mib",
        "gpu_util_pct",
        "gpu_temp_c",
        "gpu_power_w",
        "sm_clock_mhz",
    ), tuple(METRICS)
    for metric, meta in METRICS.items():
        assert set(meta) == {"label", "unit", "direction"}, (metric, meta)
        assert meta["direction"] in ("high", "low"), (metric, meta)
        assert isinstance(meta["label"], str) and meta["label"], metric
        assert isinstance(meta["unit"], str) and meta["unit"], metric
    assert METRICS["decode_tok_s"]["label"] == "decode"
    assert METRICS["prefill_tok_s"]["label"] == "prefill"
    assert METRICS["decode_tok_s"]["unit"] == "tok/s"
    assert set(ROW_METRICS) | set(SAMPLE_METRICS) == set(METRICS)
    assert not set(ROW_METRICS) & set(SAMPLE_METRICS)
    return f"{len(METRICS)} metrics, rule verbatim"


def test_snapshot_shape_frozen():
    path = tmp_path()
    mm = open_at(path)
    try:
        snap = mm.snapshot()
        assert set(snap) == {"rule", "session", "all", "persist"}, set(snap)
        assert snap["rule"] == RULE
        for scope in ("session", "all"):
            block = snap[scope]
            expected = SCOPE_KEYS if scope == "session" else ALL_SCOPE_KEYS
            assert set(block) == expected, (scope, set(block))
            assert isinstance(block["started_at"], str) and block["started_at"]
            assert isinstance(block["requests"], int) and isinstance(block["samples"], int)
            if scope == "all":
                assert block["sessions"] == 1, block["sessions"]
            assert set(block["counts"]) == {"all", "cold", "hot"}, block["counts"]
            assert [r["metric"] for r in block["rows"]] == list(METRICS)
            for r in block["rows"]:
                assert set(r) == ROW_KEYS, set(r)
                for cls in ("all", "cold", "hot"):
                    assert set(r[cls]) == NODE_KEYS, (r["metric"], cls)
                    assert r[cls]["n"] == 0
                    # n == 0 -> all four numbers null
                    assert r[cls]["min"] is None and r[cls]["max"] is None
                    assert r[cls]["last"] is None
        persist = snap["persist"]
        assert set(persist) == PERSIST_KEYS, set(persist)
        assert persist["path"] == str(path)
        assert persist["version"] == 1
        assert persist["writes"] == 0
        assert persist["durable"] is False
        assert persist["corrupt_recovered"] is False
        assert snap["session"]["started_at"] == mm.session_started_at
        # the whole document must be JSON-serialisable as-is
        json.dumps(snap)
        return "snapshot keys exactly as CONTRACT-3"
    finally:
        mm.shutdown()
        cleanup(path)


# ---------------------------------------------------------------------------
# 2. Cold / hot
# ---------------------------------------------------------------------------


def test_cold_hot_split():
    path = tmp_path()
    mm = open_at(path)
    try:
        # cold: reused == 0 (no prefix-cache hit)
        mm.observe_row(row(reused=0, decode_tok_s=210.0, ts="2026-12-14T11:00:01"))
        mm.observe_row(row(reused=0, decode_tok_s=230.0, ts="2026-12-14T11:00:02"))
        # hot: reused > 0 (the engine reused cached prefix tokens)
        mm.observe_row(row(reused=512, decode_tok_s=290.0, ts="2026-12-14T11:00:03"))
        mm.observe_row(row(reused=1024, decode_tok_s=280.0, ts="2026-12-14T11:00:04"))

        block = mm.snapshot()["session"]
        assert block["requests"] == 4, block["requests"]
        assert block["counts"] == {"all": 4, "cold": 2, "hot": 2}, block["counts"]

        dec = rows_of(block)["decode_tok_s"]
        assert dec["cold"] == {
            "n": 2,
            "min": 210.0,
            "max": 230.0,
            "last": 230.0,
            "at_min": "2026-12-14T11:00:01",
            "at_max": "2026-12-14T11:00:02",
        }, dec["cold"]
        assert dec["hot"] == {
            "n": 2,
            "min": 280.0,                                # 2nd hot row lowered the floor
            "max": 290.0,                                # set by the 1st hot row
            "last": 280.0,
            "at_min": "2026-12-14T11:00:04",
            "at_max": "2026-12-14T11:00:03",
        }, dec["hot"]
        assert dec["all"] == {
            "n": 4,
            "min": 210.0,
            "max": 290.0,
            "last": 280.0,
            "at_min": "2026-12-14T11:00:01",
            "at_max": "2026-12-14T11:00:03",
        }, dec["all"]

        # every row-metric is split the same way
        for metric in ROW_METRICS:
            node = rows_of(block)[metric]
            assert node["cold"]["n"] == 2 and node["hot"]["n"] == 2, metric
        # sample metrics stay empty for rows
        for metric in SAMPLE_METRICS:
            node = rows_of(block)[metric]
            assert node["all"]["n"] == 0 and node["cold"]["n"] == 0, metric
        return "cold 2 / hot 2, per-class extremes + timestamps"
    finally:
        mm.shutdown()
        cleanup(path)


def test_missing_reused_is_cold_and_class_unknown():
    path = tmp_path()
    mm = open_at(path)
    try:
        # (a) the key is simply absent
        absent = row()
        absent.pop("reused", None)
        assert mm.classify_row(absent) == {"class": "cold", "reused": None, "known": False}
        # (b) present but None
        none_row = row(reused=None)
        assert mm.classify_row(none_row) == {"class": "cold", "reused": None, "known": False}
        # (c) present but not a number at all
        assert mm.classify_row(row(reused="n/a"))["known"] is False
        # (d) a real zero / positive count is known
        assert mm.classify_row(row(reused=0)) == {"class": "cold", "reused": 0, "known": True}
        assert mm.classify_row(row(reused="768")) == {"class": "hot", "reused": 768, "known": True}

        mm.observe_row(absent)
        mm.observe_row(none_row)
        mm.observe_row(row(reused=0))
        mm.observe_row(row(reused=256))

        block = mm.snapshot()["session"]
        # unknown -> cold, so counts always add up
        assert block["counts"] == {"all": 4, "cold": 3, "hot": 1}, block["counts"]
        dec = rows_of(block)["decode_tok_s"]
        assert dec["cold"]["n"] == 3, dec["cold"]
        assert dec["hot"]["n"] == 1, dec["hot"]
        assert block["counts"]["cold"] + block["counts"]["hot"] == block["counts"]["all"]
        return "missing/None/NaN reused -> cold + class_known false"
    finally:
        mm.shutdown()
        cleanup(path)


# ---------------------------------------------------------------------------
# 3. Samples are engine-wide
# ---------------------------------------------------------------------------


def test_observe_sample_never_touches_cold_hot():
    path = tmp_path()
    mm = open_at(path)
    try:
        mm.observe_sample(
            {
                "vram_used_mib": 21234.0,
                "gpu_util_pct": 97.0,
                "gpu_temp_c": 61,
                "gpu_power_w": 331.2,
                "sm_clock_mhz": 1935,
            }
        )
        mm.observe_sample({"gpu_util_pct": 12.5, "gpu_temp_c": 44, "vram_used_mib": 9000})
        snap = mm.snapshot()
        block = snap["session"]
        assert block["samples"] == 2, block["samples"]
        assert block["requests"] == 0, block["requests"]
        assert block["counts"] == {"all": 0, "cold": 0, "hot": 0}, block["counts"]
        by_metric = rows_of(block)
        for metric in SAMPLE_METRICS:
            node = by_metric[metric]
            present_in_both = {"vram_used_mib", "gpu_util_pct", "gpu_temp_c"}
            expected_n = 2 if metric in present_in_both else 1
            assert node["all"]["n"] == expected_n, (metric, node["all"])
            assert node["cold"] == {
                "n": 0,
                "min": None,
                "max": None,
                "last": None,
                "at_min": None,
                "at_max": None,
            }, (metric, node["cold"])
            assert node["hot"]["n"] == 0, (metric, node["hot"])
        for metric in ROW_METRICS:
            assert by_metric[metric]["all"]["n"] == 0, metric
        assert by_metric["gpu_util_pct"]["all"]["max"] == 97.0
        assert by_metric["gpu_temp_c"]["all"]["min"] == 44.0
        assert snap["all"]["samples"] == 2

        # a row after the samples must not disturb the sample buckets either
        mm.observe_row(row(reused=128))
        after = rows_of(mm.snapshot()["session"])
        assert after["vram_used_mib"]["cold"]["n"] == 0
        assert after["vram_used_mib"]["hot"]["n"] == 0
        assert after["vram_used_mib"]["all"]["n"] == 2
        return "samples feed 'all' only, cold/hot stay 0"
    finally:
        mm.shutdown()
        cleanup(path)


# ---------------------------------------------------------------------------
# 4. Rounding
# ---------------------------------------------------------------------------


def test_rounding():
    path = tmp_path()
    mm = open_at(path)
    try:
        mm.observe_row(
            row(
                reused=0,
                decode_tok_s=210.14,
                prefill_tok_s=54.249,
                ttft_s=0.55349,
                queued_s=0.0004,
                duration_s=1.23456,
                tokens_per_round=3.649,
            )
        )
        mm.observe_sample(
            {
                "vram_used_mib": 21234.7,
                "gpu_util_pct": 96.549,
                "gpu_temp_c": 61.44,
                "gpu_power_w": 331.24,
                "sm_clock_mhz": 1935.04,
            }
        )
        by_metric = rows_of(mm.snapshot()["session"])
        # tok/s, clock, power -> 1 decimal
        assert by_metric["decode_tok_s"]["all"]["min"] == 210.1
        assert by_metric["prefill_tok_s"]["all"]["max"] == 54.2
        assert by_metric["sm_clock_mhz"]["all"]["min"] == 1935.0
        assert by_metric["gpu_power_w"]["all"]["max"] == 331.2
        # seconds -> 3 decimals
        assert by_metric["ttft_s"]["all"]["min"] == 0.553
        assert by_metric["duration_s"]["all"]["max"] == 1.235
        assert by_metric["queued_s"]["all"]["min"] == 0.0
        # % and temp -> 1 decimal
        assert by_metric["gpu_util_pct"]["all"]["max"] == 96.5
        assert by_metric["gpu_temp_c"]["all"]["max"] == 61.4
        # MiB -> integer (and really an int)
        vram = by_metric["vram_used_mib"]["all"]["max"]
        assert vram == 21235 and isinstance(vram, int), (vram, type(vram))
        return "1/3/1/1 dec + MiB int"
    finally:
        mm.shutdown()
        cleanup(path)


def test_rounding_half_even_note():
    """Document the exact rounding actually applied (round(), half-even)."""
    path = tmp_path()
    mm = open_at(path)
    try:
        mm.observe_sample({"gpu_util_pct": 96.55, "gpu_temp_c": 61.25, "gpu_power_w": 2.25})
        by_metric = rows_of(mm.snapshot()["session"])
        assert by_metric["gpu_util_pct"]["all"]["max"] == round(96.55, 1)
        assert by_metric["gpu_temp_c"]["all"]["max"] == round(61.25, 1)
        assert by_metric["gpu_power_w"]["all"]["max"] == round(2.25, 1)
        return f"round() half-even: {round(96.55, 1)} / {round(61.25, 1)}"
    finally:
        mm.shutdown()
        cleanup(path)


# ---------------------------------------------------------------------------
# 5. Defensive values
# ---------------------------------------------------------------------------


def test_garbage_values_never_raise():
    path = tmp_path()
    mm = open_at(path)
    try:
        mm.observe_row(row(reused=0, decode_tok_s=None, ttft_s="n/a", prefill_tok_s=""))
        mm.observe_row(row(reused=None, decode_tok_s=float("nan"), duration_s=float("inf")))
        mm.observe_row(row(reused=0, decode_tok_s="210.1", ttft_s=" 0.500 ", queued_s="1,200"))
        mm.observe_row({"reused": 4, "decode_tok_s": object(), "ttft_s": [1, 2]})
        mm.observe_row({})
        mm.observe_row(None)        # not a dict at all
        mm.observe_row("junk")      # not a dict at all
        mm.observe_sample(None)
        mm.observe_sample({"vram_used_mib": "21234.0", "gpu_temp_c": float("-inf")})
        mm.observe_sample({"gpu_util_pct": "97 %", "sm_clock_mhz": True})

        snap = mm.snapshot()
        json.dumps(snap)
        block = snap["session"]
        # 5 dicts were observations; the two non-dicts were ignored outright
        assert block["requests"] == 5, block["requests"]
        by_metric = rows_of(block)
        assert by_metric["decode_tok_s"]["all"]["n"] == 1, by_metric["decode_tok_s"]["all"]
        assert by_metric["decode_tok_s"]["all"]["min"] == 210.1
        # row 2 carried the default 0.553, row 3 the " 0.500 " string
        assert by_metric["ttft_s"]["all"]["n"] == 2
        assert by_metric["ttft_s"]["all"]["min"] == 0.5
        # bool is not a number for us
        assert by_metric["sm_clock_mhz"]["all"]["n"] == 0
        assert by_metric["gpu_util_pct"]["all"]["max"] == 97.0
        assert block["samples"] == 2
        return "None/nan/inf/str/bool/objects survived"
    finally:
        mm.shutdown()
        cleanup(path)


def test_observe_never_raises_on_broken_input():
    path = tmp_path()
    mm = open_at(path)
    try:
        for bad in (None, 0, [], "x", {"reused": {}}, {"reused": [1]}, object()):
            mm.observe_row(bad)
            mm.observe_sample(bad)
        mm.snapshot()
        return "7 hostile inputs, no exception"
    finally:
        mm.shutdown()
        cleanup(path)


# ---------------------------------------------------------------------------
# 6. Persistence: extremes survive a reload
# ---------------------------------------------------------------------------


def test_reload_keeps_extremes_and_sessions_increments():
    path = tmp_path()

    first = open_at(path)
    try:
        first.observe_row(row(reused=0, decode_tok_s=100.0, ts="2026-12-14T10:00:00"))
        first.observe_row(row(reused=400, decode_tok_s=300.0, ts="2026-12-14T10:00:05"))
        first.observe_sample({"vram_used_mib": 18000.0, "sm_clock_mhz": 1935})
        assert path.exists(), "flush_s=0 writes on every observe"
        snap_a = first.snapshot()
        assert snap_a["persist"]["durable"] is True
        assert snap_a["persist"]["writes"] >= 1
        assert snap_a["all"]["requests"] == 2
        started_first = snap_a["all"]["started_at"]
        at_max_first = rows_of(snap_a["all"])["decode_tok_s"]["all"]["at_max"]
        assert snap_a["all"]["sessions"] == 1
    finally:
        first.shutdown()

    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["version"] == 1, doc.get("version")
    assert doc["sessions"] == 1, doc["sessions"]           # first run of a fresh file
    assert doc["requests"] == 2
    assert doc["started_at"] == started_first
    assert doc["metrics"]["decode_tok_s"]["all"]["max"] == 300.0

    # a second "process start" on the same path: ceiling must stay, sessions +1
    second = open_at(path)
    try:
        snap_b = second.snapshot()
        assert snap_b["all"]["requests"] == 2, snap_b["all"]["requests"]
        dec_all = rows_of(snap_b["all"])["decode_tok_s"]["all"]
        assert dec_all["max"] == 300.0, dec_all      # ceiling survived the reload
        assert dec_all["min"] == 100.0, dec_all
        assert dec_all["at_max"] == at_max_first, dec_all
        assert snap_b["all"]["started_at"] == started_first
        assert snap_b["all"]["sessions"] == 2, snap_b["all"]["sessions"]
        vram = rows_of(snap_b["all"])["vram_used_mib"]["all"]
        assert vram["n"] == 1 and vram["max"] == 18000, vram
        # a brand new session starts empty
        assert snap_b["session"]["requests"] == 0
        assert snap_b["session"]["samples"] == 0
        assert rows_of(snap_b["session"])["decode_tok_s"]["all"]["n"] == 0

        second.observe_row(row(reused=0, decode_tok_s=50.0, ts="2026-12-14T12:00:00"))
        second.observe_row(row(reused=64, decode_tok_s=120.0, ts="2026-12-14T12:00:01"))
        second.flush(force=True)
        snap_c = second.snapshot()
        dec_all_c = rows_of(snap_c["all"])["decode_tok_s"]["all"]
        assert dec_all_c["n"] == 4, dec_all_c
        assert dec_all_c["min"] == 50.0, dec_all_c           # new floor
        assert dec_all_c["max"] == 300.0, dec_all_c          # ceiling still 300
        assert rows_of(snap_c["session"])["decode_tok_s"]["all"]["max"] == 120.0
        assert snap_c["all"]["requests"] == 4
        assert snap_c["all"]["sessions"] == 2
        assert snap_c["all"]["counts"] == {"all": 4, "cold": 2, "hot": 2}, snap_c["all"]["counts"]
    finally:
        second.shutdown()

    doc2 = json.loads(path.read_text(encoding="utf-8"))
    assert doc2["sessions"] == 2, doc2["sessions"]
    assert doc2["requests"] == 4
    assert doc2["metrics"]["decode_tok_s"]["all"]["max"] == 300.0
    assert doc2["metrics"]["decode_tok_s"]["all"]["min"] == 50.0
    assert doc2["metrics"]["decode_tok_s"]["cold"]["min"] == 50.0
    assert doc2["counts"] == {"all": 4, "cold": 2, "hot": 2}, doc2["counts"]
    assert doc2["metrics"]["decode_tok_s"]["hot"]["max"] == 300.0
    assert doc2["metrics"]["decode_tok_s"]["all"]["last"] == 120.0

    # third start: still one bump per process, never per observe
    third = open_at(path)
    try:
        assert third.snapshot()["all"]["requests"] == 4
    finally:
        third.shutdown()
    doc3 = json.loads(path.read_text(encoding="utf-8"))
    assert doc3["sessions"] == 3, doc3["sessions"]

    cleanup(path)
    return "ceiling kept across 3 starts, sessions 1->2->3"


def test_sessions_only_bumped_in_init():
    path = tmp_path()
    mm = open_at(path)
    try:
        for i in range(12):
            mm.observe_row(row(reused=0, decode_tok_s=200.0 + i))
        mm.flush(force=True)
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc["sessions"] == 1, doc["sessions"]
        assert doc["requests"] == 12, doc["requests"]
        mm.flush(force=True)
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc["sessions"] == 1, doc["sessions"]
        return "12 observes + 2 flushes -> sessions == 1"
    finally:
        mm.shutdown()
        cleanup(path)


# ---------------------------------------------------------------------------
# 7. Corrupt history file
# ---------------------------------------------------------------------------


def test_corrupt_json_recovers():
    path = tmp_path()
    path.write_text("this is not json {{{\n", encoding="utf-8")
    mm = open_at(path)
    try:
        snap = mm.snapshot()
        assert snap["persist"]["corrupt_recovered"] is True, snap["persist"]
        assert snap["all"]["requests"] == 0
        assert snap["all"]["started_at"]            # fresh, but a real ISO string
        # the unreadable file was renamed aside, not silently destroyed
        corrupt = sorted(path.parent.glob(path.name + ".corrupt.*"))
        assert len(corrupt) == 1, [p.name for p in corrupt]
        assert "not json" in corrupt[0].read_text(encoding="utf-8")

        mm.observe_row(row(reused=0, decode_tok_s=210.0))
        assert path.exists(), "flush_s=0 rewrote the history"
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc["version"] == 1
        assert doc["metrics"]["decode_tok_s"]["all"]["max"] == 210.0
        assert doc["sessions"] == 1
        assert leftovers(path) == [], leftovers(path)
        return "corrupt file renamed aside, fresh state, valid rewrite"
    finally:
        mm.shutdown()
        cleanup(path)


def test_empty_and_binary_history_recovers():
    for payload in (b"", b"\xff\xfe\x00\x00garbage", b"[]", b'{"version": 1}'):
        path = tmp_path()
        path.write_bytes(payload)
        mm = open_at(path)
        try:
            snap = mm.snapshot()
            # b'{"version": 1}' is valid JSON but has no metrics: still no crash
            assert isinstance(snap["all"]["rows"], list)
            assert snap["all"]["requests"] == 0
            if payload in (b"", b"\xff\xfe\x00\x00garbage", b"[]"):
                assert snap["persist"]["corrupt_recovered"] is True, payload
            else:
                assert snap["persist"]["corrupt_recovered"] is False, payload
            mm.observe_sample({"gpu_temp_c": 55})
            mm.flush(force=True)
            json.loads(path.read_text(encoding="utf-8"))
        finally:
            mm.shutdown()
            cleanup(path)
    return "empty / binary / non-object / minimal JSON all recover"


def test_damaged_history_sections_are_ignored():
    path = tmp_path()
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "started_at": "2026-01-01T00:00:00",
                "sessions": "7",
                "requests": "3",
                "samples": None,
                "counts": {"all": 3, "cold": "2", "hot": 1},
                "metrics": {
                    "decode_tok_s": {
                        "all": {"n": 3, "min": "200.5", "max": None, "last": 210,
                                "at_min": None, "at_max": "2026-01-01T00:00:02"},
                        "cold": "junk",
                        "hot": {"n": 0},
                    },
                    "not_a_metric": {"all": {"n": 99}},
                },
            }
        ),
        encoding="utf-8",
    )
    mm = open_at(path)
    try:
        snap = mm.snapshot()
        assert snap["persist"]["corrupt_recovered"] is False
        assert snap["all"]["requests"] == 3, snap["all"]["requests"]
        assert snap["all"]["started_at"] == "2026-01-01T00:00:00"
        dec = rows_of(snap["all"])["decode_tok_s"]["all"]
        # n kept, numeric strings coerced, None stays None
        assert dec["n"] == 3 and dec["min"] == 200.5 and dec["max"] is None, dec
        assert rows_of(snap["all"])["decode_tok_s"]["cold"]["n"] == 0
        # an unknown metric in the file is simply not reported
        assert "not_a_metric" not in rows_of(snap["all"])
        assert len(snap["all"]["rows"]) == len(METRICS)
        mm.flush(force=True)
        assert json.loads(path.read_text(encoding="utf-8"))["sessions"] == 8
    finally:
        mm.shutdown()
        cleanup(path)
    return "partial/odd history loaded, not thrown away"


# ---------------------------------------------------------------------------
# 8. Atomic writes
# ---------------------------------------------------------------------------


def test_atomic_write_no_tmp_leftovers_and_no_bom():
    path = tmp_path()
    mm = open_at(path)
    try:
        for i in range(5):
            mm.observe_row(row(reused=0, decode_tok_s=200.0 + i))
            mm.flush(force=True)
        assert leftovers(path) == [], leftovers(path)
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), "file must be UTF-8 without BOM"
        text = raw.decode("utf-8")          # strict: valid UTF-8
        assert "·" in text, "rule text must survive as real UTF-8"
        assert text.endswith("\n")
        json.loads(text)
        # exactly one file in the directory: history (+ nothing else)
        names = sorted(p.name for p in path.parent.glob("*"))
        assert names == [HISTORY_NAME], names
        return "5 forced flushes, no .tmp, UTF-8 no BOM"
    finally:
        mm.shutdown()
        cleanup(path)


def test_debounce_and_force():
    path = tmp_path()
    mm = MinMax(path, flush_s=60.0)     # long window: nothing writes by itself
    try:
        mm.observe_row(row(reused=0, decode_tok_s=210.0))
        assert path.exists() is False, "debounced write must not have happened yet"
        assert mm.flush() is False, "flush() must respect the debounce window"
        assert mm.flush(force=True) is True, "flush(force=True) must always write"
        assert path.exists()
        assert mm.flush(force=True) is False, "nothing dirty -> nothing written"
        assert leftovers(path) == []
        return "flush_s=60 debounces, force ignores it"
    finally:
        mm.shutdown()
        cleanup(path)


def test_write_failure_is_survivable():
    path = tmp_path()
    # 1) the temp file must not survive a failed os.replace (target is a directory)
    path.mkdir()
    try:
        minmax._atomic_write_json(path, {"a": 1})
    except Exception as exc:
        assert not isinstance(exc, AssertionError)
    else:
        raise AssertionError("writing over a directory must fail")
    assert leftovers(path) == [], leftovers(path)      # the module unlinked its tmp
    path.rmdir()

    # 2) a failing writer must not claim durability, and must recover afterwards
    mm = open_at(path)
    original = minmax._atomic_write_json

    def boom(_path, _obj):
        raise OSError("disk full")

    minmax._atomic_write_json = boom
    try:
        mm.observe_row(row(reused=0, decode_tok_s=210.0))
        assert mm.snapshot()["persist"]["durable"] is False
        assert mm.flush(force=True) is False
    finally:
        minmax._atomic_write_json = original
    try:
        mm.observe_row(row(reused=0, decode_tok_s=211.0))
        assert mm.snapshot()["persist"]["durable"] is True
        assert mm.snapshot()["persist"]["writes"] >= 1
        assert json.loads(path.read_text(encoding="utf-8"))["metrics"]["decode_tok_s"]["all"]["max"] == 211.0
    finally:
        mm.shutdown()
        cleanup(path)
    return "replace failure leaves no .tmp; write failure -> durable false, then recovers"


# ---------------------------------------------------------------------------
# 9. Sessions / reset
# ---------------------------------------------------------------------------


def test_reset_session_keeps_alltime():
    path = tmp_path()
    mm = open_at(path)
    try:
        mm.observe_row(row(reused=0, decode_tok_s=210.0))
        mm.observe_row(row(reused=300, decode_tok_s=290.0))
        before_all = rows_of(mm.snapshot()["all"])["decode_tok_s"]["all"]
        snap = mm.reset_session()
        # returns the session block itself (server.py wraps it as {"ok":true,"session":...})
        assert isinstance(snap, dict) and set(snap) == SCOPE_KEYS, set(snap)
        assert snap["requests"] == 0
        assert snap["counts"] == {"all": 0, "cold": 0, "hot": 0}
        assert rows_of(snap)["decode_tok_s"]["all"]["n"] == 0
        state = mm.snapshot()
        after_all = rows_of(state["all"])["decode_tok_s"]["all"]
        assert after_all == before_all, (before_all, after_all)
        assert state["session"]["requests"] == 0
        # explicit timestamp is honoured
        snap2 = mm.reset_session("2026-12-14T13:00:00")
        assert snap2["started_at"] == "2026-12-14T13:00:00"
        # ... and observing again continues normally
        mm.observe_row(row(reused=8, decode_tok_s=250.0))
        sess = rows_of(mm.snapshot()["session"])["decode_tok_s"]["all"]
        assert sess["n"] == 1 and sess["min"] == 250.0
        return "reset_session clears session, keeps all-time"
    finally:
        mm.shutdown()
        cleanup(path)


def test_session_and_all_are_separate_scopes():
    path = tmp_path()
    mm = open_at(path)
    try:
        mm.observe_row(row(reused=0, decode_tok_s=200.0))
        mm.observe_row(row(reused=100, decode_tok_s=280.0))
        mm.observe_sample({"gpu_util_pct": 90.0})
        snap = mm.snapshot()
        assert snap["session"]["requests"] == snap["all"]["requests"] == 2
        assert snap["session"]["samples"] == snap["all"]["samples"] == 1
        # same numbers in both scopes for a single process run
        assert rows_of(snap["session"])["decode_tok_s"] == rows_of(snap["all"])["decode_tok_s"]
        assert snap["session"]["started_at"] == snap["all"]["started_at"]
        return "session == all within one process run"
    finally:
        mm.shutdown()
        cleanup(path)


def test_class_rule_override():
    path = tmp_path()
    mm = open_at(path, class_rule="custom rule · text")
    try:
        assert mm.snapshot()["rule"] == "custom rule · text"
    finally:
        mm.shutdown()
        cleanup(path)
    mm2 = open_at(path)
    try:
        assert mm2.snapshot()["rule"] == RULE
    finally:
        mm2.shutdown()
        cleanup(path)
    return "class_rule override is cosmetic only"


# ---------------------------------------------------------------------------
# 10. Real process restarts + thread safety
# ---------------------------------------------------------------------------


_CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
from minmax import MinMax

mm = MinMax(sys.argv[2], flush_s=0.0)
mm.observe_row({"reused": 0, "decode_tok_s": float(sys.argv[3]), "ts": "2026-12-14T10:00:00"})
mm.observe_row({"reused": 512, "decode_tok_s": float(sys.argv[4]), "ttft_s": 0.5})
mm.observe_sample({"gpu_util_pct": float(sys.argv[5])})
mm.shutdown()
snap = mm.snapshot()
dec = [r for r in snap["all"]["rows"] if r["metric"] == "decode_tok_s"][0]
print(json.dumps({
    "sessions": snap["all"]["sessions"],
    "requests": snap["all"]["requests"],
    "counts": snap["all"]["counts"],
    "min": dec["all"]["min"],
    "max": dec["all"]["max"],
    "last": dec["all"]["last"],
    "cold_n": dec["cold"]["n"],
    "hot_n": dec["hot"]["n"],
    "durable": snap["persist"]["durable"],
}))
"""


def test_separate_processes_keep_the_ceiling():
    import subprocess

    path = tmp_path()
    root = str(Path(__file__).resolve().parents[1])

    def run(cold, hot, util):
        out = subprocess.run(
            [sys.executable, "-c", _CHILD, root, str(path), str(cold), str(hot), str(util)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert out.returncode == 0, (out.stdout, out.stderr)
        return json.loads(out.stdout.strip().splitlines()[-1])

    first = run(210.0, 290.0, 97.0)
    assert first["sessions"] == 1 and first["requests"] == 2, first
    assert first["min"] == 210.0 and first["max"] == 290.0, first
    assert first["durable"] is True, first

    second = run(180.0, 240.0, 40.0)
    assert second["sessions"] == 2, second                       # one bump per process
    assert second["requests"] == 4, second                       # merge, not overwrite
    assert second["max"] == 290.0, second                        # ceiling survived the restart
    assert second["min"] == 180.0, second                        # new floor from this run
    assert second["cold_n"] == 2 and second["hot_n"] == 2, second
    assert second["counts"] == {"all": 4, "cold": 2, "hot": 2}, second

    third = run(200.0, 260.0, 55.0)
    assert third["sessions"] == 3, third
    assert third["max"] == 290.0 and third["min"] == 180.0, third

    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["sessions"] == 3 and doc["requests"] == 6, doc
    assert doc["metrics"]["decode_tok_s"]["all"]["max"] == 290.0
    assert doc["metrics"]["decode_tok_s"]["cold"]["min"] == 180.0
    assert doc["metrics"]["decode_tok_s"]["hot"]["max"] == 290.0
    assert doc["metrics"]["gpu_util_pct"]["all"]["max"] == 97.0
    assert doc["metrics"]["gpu_util_pct"]["cold"]["n"] == 0
    assert leftovers(path) == []
    cleanup(path)
    return "3 real processes: sessions 1/2/3, ceiling 290 kept, cold floor 180"


def test_concurrent_observers():
    import threading as _threading

    path = tmp_path()
    mm = MinMax(path, flush_s=0.0)
    errors = []

    def worker(idx):
        try:
            for i in range(50):
                mm.observe_row(row(reused=idx, decode_tok_s=200.0 + i, ttft_s=0.5 + i / 1000.0))
                mm.observe_sample({"gpu_util_pct": 50.0 + idx, "gpu_temp_c": 40 + i % 10})
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [_threading.Thread(target=worker, args=(n,)) for n in range(8)]
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not errors, errors[0]
        snap = mm.snapshot()
        assert snap["session"]["requests"] == 400, snap["session"]["requests"]
        assert snap["session"]["samples"] == 400
        assert snap["session"]["counts"] == {"all": 400, "cold": 50, "hot": 350}
        dec = rows_of(snap["session"])["decode_tok_s"]["all"]
        assert dec["n"] == 400 and dec["min"] == 200.0 and dec["max"] == 249.0, dec
        assert leftovers(path) == []
    finally:
        mm.shutdown()
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["requests"] == 400, doc["requests"]
    cleanup(path)
    return "8 threads x 50 rows + 50 samples: 400/400, no lost update"


# ---------------------------------------------------------------------------
# Runner (works without pytest)
# ---------------------------------------------------------------------------


def _main() -> int:
    tests = [
        (name, obj)
        for name, obj in sorted(globals().items())
        if name.startswith("test_") and callable(obj)
    ]
    failures = 0
    for name, fn in tests:
        try:
            note = fn()
        except Exception:
            failures += 1
            print(f"FAIL {name}")
            traceback.print_exc()
        else:
            extra = f"  ({note})" if isinstance(note, str) else ""
            print(f"ok   {name}{extra}")
    total = len(tests)
    print(
        f"\n{total - failures}/{total} passed"
        + ("" if not failures else f"  --  {failures} FAILED")
    )
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(_main())
