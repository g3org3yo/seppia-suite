#!/usr/bin/env python3
"""Tests for logparse.py -- plain-python runnable AND pytest compatible.

    python tests/test_logparse.py
    python -m pytest tests/test_logparse.py -q      # if pytest happens to exist

Every assertion is made against verbatim lines captured from
``logs/engine-20261214-*.log`` (see SAMPLES below), plus a fuzz pass that
asserts the parser never raises on truncated / mutated / random-garbage input.
"""

from __future__ import annotations

import random
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import logparse  # noqa: E402
from logparse import (  # noqa: E402
    FLAG_KEYS,
    parse_line,
    parse_lines,
    parse_requests,
    parse_startup,
    perf_flags,
)

HERE = Path(__file__).resolve().parent
LOGDIR = HERE.parent / "logs"

# ---------------------------------------------------------------------------
# Verbatim captured samples
# ---------------------------------------------------------------------------

DRAFTER_LINE = (
    "[10:53:58.275] [info] dflash2: loaded 5 layers, block=8, ring=2048, "
    "format=int8, draft_ws=0.73 MiB, commit_ws=46.00 MiB, scratch=46.00 MiB, "
    "heap=446.6 MiB"
)
KVGROW_LINE = "[10:53:16.634] [info] qwen4: kv-grow VMM 16384/262144 tokens mapped (120/850 MiB)"

BANNER_READY = "  . : = +###   sfumato - seppia v0.6.4  ready in 11.3 s"
BANNER_MODEL = "   : = +####   model      qwen4-35b-a3b | dense=int8 expert=iq4_xs/q4_k | kv seal2"
BANNER_GPU = "  . : = +###   gpu        RTX 3090 (sm_86, 24.0 GB) | 8,192 tok"
BANNER_DRAFTER = "   : = +####   drafter    DFlash2 drafter | parking 7.2 GB"
BANNER_LISTEN = "  . : = +###   listen     http://127.0.0.1:8013"

REQ_ID = "chatcmpl-8eec1da6e6a5168404b04c0ed52c4af1"
START_LINE = f"start id={REQ_ID} prompt=30"
DONE_LINE = (
    f"chat id={REQ_ID} prompt=30 completion=46 finish=stop "
    "queued_s=0.000 ttft_s=0.553 tok_s=187.1"
)
PERF_LINE = (
    "[seppia:perf] decode_graph=ON spec_graph=ON l2_hints=ON "
    "prefill_gemm_pin=OFF(heuristic cuBLASLt) sliding_l2_split=N/A "
    "moe_mma=OFF(bf16 dequant MMA) kv_format=seal2 reuse=none reused=0 "
    "prefilled=30 generated=46 accept=3.60/rnd prefill=0.552s decode=0.241s "
    "ttft=0.552s total=0.793s"
)
SUMMARY_LINE = (
    f"request id={REQ_ID} reuse=none reused=0 prefilled=30 generated=46 "
    "prefill_s=0.552 decode_s=0.241"
)

SAMPLES = [
    DRAFTER_LINE,
    KVGROW_LINE,
    BANNER_READY,
    BANNER_MODEL,
    BANNER_GPU,
    BANNER_DRAFTER,
    BANNER_LISTEN,
    START_LINE,
    DONE_LINE,
    PERF_LINE,
    SUMMARY_LINE,
]

MAIN_LOG = [
    "# seppia suite engine log  2026-12-14T10:53:47",
    "# profile   default / Default",
    "# exe       F:\\Projects\\seppia\\win\\bin\\seppia.exe",
    DRAFTER_LINE,
    BANNER_READY,
    BANNER_MODEL,
    BANNER_GPU,
    BANNER_DRAFTER,
    BANNER_LISTEN,
    START_LINE,
    DONE_LINE,
    PERF_LINE,
    SUMMARY_LINE,
]

# second request of engine-20261214-104333.log: prefix-cache hit
ID2 = "chatcmpl-b8aa76305fb3983b4c5ac518ea01a16a"
START2 = f"start id={ID2} prompt=28"
DONE2 = (
    f"chat id={ID2} prompt=28 completion=19 finish=stop "
    "queued_s=0.000 ttft_s=0.004 tok_s=48.2"
)
PERF2 = (
    "[seppia:perf] decode_graph=ON spec_graph=ON l2_hints=ON "
    "prefill_gemm_pin=OFF(heuristic cuBLASLt) sliding_l2_split=N/A "
    "moe_mma=OFF(bf16 dequant MMA) kv_format=seal2 reuse=checkpoint reused=28 "
    "prefilled=0 generated=19 accept=2.33/rnd prefill=0.004s decode=0.373s "
    "ttft=0.004s total=0.378s"
)
SUMMARY2 = (
    f"request id={ID2} reuse=checkpoint reused=28 prefilled=0 generated=19 "
    "prefill_s=0.004 decode_s=0.373"
)

RECORD_KEYS = {
    "ts",          # engine log clock "HH:MM:SS.mmm"; None when the line carried no timestamp
    "id",
    "prompt",
    "completion",
    "finish",
    "queued_s",
    "ttft_s",
    "tok_s",
    "accept_per_round",
    "prefill_s",
    "decode_s",
    "total_s",
    "reuse",
    "reused",
    "prefilled",
    "generated",
}


# ---------------------------------------------------------------------------
# parse_line: per-request lines
# ---------------------------------------------------------------------------


def test_request_start():
    ev = parse_line(START_LINE)
    assert ev is not None
    assert ev["kind"] == "request_start"
    assert ev["id"] == REQ_ID
    assert ev["prompt"] == 30


def test_request_done():
    ev = parse_line(DONE_LINE)
    assert ev is not None
    assert ev["kind"] == "request_done"
    assert ev["id"] == REQ_ID
    assert ev["prompt"] == 30
    assert ev["completion"] == 46
    assert ev["finish"] == "stop"
    assert ev["queued_s"] == 0.0
    assert ev["ttft_s"] == 0.553
    assert ev["tok_s"] == 187.1


def test_perf():
    ev = parse_line(PERF_LINE)
    assert ev is not None
    assert ev["kind"] == "perf"
    assert ev["kv_format"] == "seal2"
    assert ev["reuse"] == "none"
    assert ev["reused"] == 0
    assert ev["prefilled"] == 30
    assert ev["generated"] == 46
    assert ev["accept_per_round"] == 3.6
    assert ev["prefill_s"] == 0.552
    assert ev["decode_s"] == 0.241
    assert ev["ttft_s"] == 0.552
    assert ev["total_s"] == 0.793
    # parenthetical notes must be preserved verbatim
    assert ev["flags"]["decode_graph"] == "ON"
    assert ev["flags"]["spec_graph"] == "ON"
    assert ev["flags"]["l2_hints"] == "ON"
    assert ev["flags"]["prefill_gemm_pin"] == "OFF(heuristic cuBLASLt)"
    assert ev["flags"]["sliding_l2_split"] == "N/A"
    assert ev["flags"]["moe_mma"] == "OFF(bf16 dequant MMA)"
    # perf lines carry no request id in the engine output
    assert ev["id"] is None


def test_summary():
    ev = parse_line(SUMMARY_LINE)
    assert ev is not None
    assert ev["kind"] == "summary"
    assert ev["id"] == REQ_ID
    assert ev["reuse"] == "none"
    assert ev["reused"] == 0
    assert ev["prefilled"] == 30
    assert ev["generated"] == 46
    assert ev["prefill_s"] == 0.552
    assert ev["decode_s"] == 0.241


# ---------------------------------------------------------------------------
# parse_line: startup lines
# ---------------------------------------------------------------------------


def test_startup_drafter_loaded():
    ev = parse_line(DRAFTER_LINE)
    assert ev is not None
    assert ev["kind"] == "startup"
    assert ev["what"] == "drafter_loaded"
    assert ev["name"] == "dflash2"
    assert ev["layers"] == 5
    assert ev["block"] == 8
    assert ev["ring"] == 2048
    assert ev["format"] == "int8"  # trailing comma must be stripped
    assert ev["draft_ws_mib"] == 0.73
    assert ev["commit_ws_mib"] == 46.0
    assert ev["scratch_mib"] == 46.0
    assert ev["heap_mib"] == 446.6


def test_startup_kv_grow():
    ev = parse_line(KVGROW_LINE)
    assert ev is not None
    assert ev["kind"] == "startup"
    assert ev["what"] == "kv_grow"
    assert ev["context"] == "qwen4"
    assert ev["mapped_tokens"] == 16384
    assert ev["max_tokens"] == 262144
    assert ev["mapped_mib"] == 120
    assert ev["total_mib"] == 850


def test_banner_lines_are_prefix_tolerant():
    ready = parse_line(BANNER_READY)
    assert ready["what"] == "ready"
    assert ready["ready_s"] == 11.3
    assert ready["version"] == "0.6.4"

    model = parse_line(BANNER_MODEL)
    assert model["what"] == "banner_model"
    assert model["model"] == "qwen4-35b-a3b"
    assert model["dense"] == "int8"
    assert model["expert"] == "iq4_xs/q4_k"
    assert model["kv"] == "seal2"

    gpu = parse_line(BANNER_GPU)
    assert gpu["what"] == "banner_gpu"
    assert gpu["gpu"] == "RTX 3090"
    assert gpu["sm"] == 86
    assert gpu["vram_gb"] == 24.0
    assert gpu["ctx"] == 8192

    drafter = parse_line(BANNER_DRAFTER)
    assert drafter["what"] == "banner_drafter"
    assert drafter["drafter"] == "DFlash2 drafter"
    assert drafter["parking_gb"] == 7.2

    listen = parse_line(BANNER_LISTEN)
    assert listen["what"] == "banner_listen"
    assert listen["listen"] == "http://127.0.0.1:8013"


def test_banner_leading_space_variants():
    """Same content, different leading decoration (and none at all)."""
    bare = "model      qwen4-35b-a3b | dense=int8 expert=iq4_xs/q4_k | kv seal2"
    assert parse_line(bare)["model"] == "qwen4-35b-a3b"
    exotic = "░▒▓ |#= model      qwen4-35b-a3b | dense=int8 expert=iq4_xs/q4_k | kv seal2"
    assert parse_line(exotic)["model"] == "qwen4-35b-a3b"
    tabbed = "   .:. \t gpu        RTX 3090 (sm_86, 24.0 GB) | 8,192 tok"
    assert parse_line(tabbed)["sm"] == 86
    # kv spelled with '=' instead of a space
    alt = "   : = +####   model      qwen4-35b-a3b | dense=int8 kv=seal2"
    assert parse_line(alt)["kv"] == "seal2"


# ---------------------------------------------------------------------------
# parse_line: noise, levels, tags
# ---------------------------------------------------------------------------


def test_noise_returns_none():
    for junk in (
        "",
        "   ",
        "\t\r\n",
        "\x00\x00",
        "----------",
        "# --- engine output ---",
        "# seppia suite engine log  2026-12-14T10:53:47",
        "# profile   default / Default",
        "# argv      seppia.exe serve model.gguf --ctx 8192 --drafter dflash2",
        "2026-12-14 10:43:42 INFO    engine ready in 8.6 s (pid 31208)",
        "2026-12-14 10:43:33 INFO    engine argv: seppia.exe serve ... --drafter dflash2",
        "POST /v1/chat/completions 200",
        "this is just some text",
        "model",  # label with no value
        "start",  # no id
        "chat",  # no id
        "request",  # no id
        "id=abc prompt=3",  # not a known verb
    ):
        assert parse_line(junk) is None, f"expected None for {junk!r}"


def test_level_lines():
    ev = parse_line("[10:59:01.002] [warn] gpu: vram low (2.1 GB free)")
    assert ev["kind"] == "level"
    assert ev["level"] == "warn"
    assert ev["msg"] == "gpu: vram low (2.1 GB free)"
    assert ev["ts"] == "10:59:01.002"

    ev = parse_line("[10:59:02.003] [error] kv: seal2 grow failed")
    assert ev["kind"] == "level" and ev["level"] == "error"

    # spelling variants are normalised
    assert parse_line("[00:00:00.000] [WARNING] x")["level"] == "warn"
    assert parse_line("[00:00:00.000] [FATAL] x")["level"] == "error"
    # info/debug payloads keep being parsed as content
    assert parse_line("[00:00:00.000] [debug] " + START_LINE)["kind"] == "request_start"


def test_unknown_tag_line():
    ev = parse_line("[seppia:gpu] vram=23471 MiB temp=63C")
    assert ev["kind"] == "tag"
    assert ev["tag"] == "seppia:gpu"
    assert "vram=23471" in ev["msg"]


def test_bytes_and_bad_types():
    assert parse_line(START_LINE.encode())["id"] == REQ_ID
    for bad in (None, 123, 1.5, [], {}, object(), b"\xff\xfe"):
        assert parse_line(bad) is None


# ---------------------------------------------------------------------------
# parse_startup
# ---------------------------------------------------------------------------


def test_parse_startup_full():
    s = parse_startup(MAIN_LOG)
    assert s["ready_s"] == 11.3
    b = s["banner"]
    assert b["model"] == "qwen4-35b-a3b"
    assert b["dense"] == "int8"
    assert b["expert"] == "iq4_xs/q4_k"
    assert b["kv"] == "seal2"
    assert b["gpu"] == "RTX 3090"
    assert b["sm"] == 86
    assert b["vram_gb"] == 24.0
    assert b["ctx"] == 8192
    assert b["drafter"] == "DFlash2 drafter"
    assert b["parking_gb"] == 7.2
    assert b["listen"] == "http://127.0.0.1:8013"
    d = s["drafter"]
    assert d["kind"] == "dflash2"
    assert d["layers"] == 5 and d["block"] == 8 and d["ring"] == 2048
    assert d["format"] == "int8"
    assert d["draft_ws_mib"] == 0.73
    assert d["commit_ws_mib"] == 46.0
    assert d["scratch_mib"] == 46.0
    assert d["heap_mib"] == 446.6
    # no kv-grow line in this log -> all None, but the shape is stable
    assert s["kv_grow"] == {
        "mapped_tokens": None,
        "max_tokens": None,
        "mapped_mib": None,
        "total_mib": None,
    }


def test_parse_startup_with_kv_grow_262k():
    lines = [
        DRAFTER_LINE,
        KVGROW_LINE,
        "  . : = +###   sfumato - seppia v0.6.4  ready in 11.2 s",
        "   : = +####   model      qwen4-35b-a3b | dense=int8 expert=iq4_xs/q4_k | kv seal2",
        "  . : = +###   gpu        RTX 3090 (sm_86, 24.0 GB) | 262,144 tok",
        "   : = +####   drafter    DFlash2 drafter | parking 7.2 GB",
        "  . : = +###   listen     http://127.0.0.1:8014",
    ]
    s = parse_startup(lines)
    assert s["ready_s"] == 11.2
    assert s["banner"]["ctx"] == 262144
    assert s["banner"]["listen"] == "http://127.0.0.1:8014"
    assert s["kv_grow"] == {
        "mapped_tokens": 16384,
        "max_tokens": 262144,
        "mapped_mib": 120,
        "total_mib": 850,
    }


def test_parse_startup_no_banner_profile():
    """--no-banner: only the drafter line is present."""
    s = parse_startup([DRAFTER_LINE])
    assert s["ready_s"] is None
    assert s["drafter"]["kind"] == "dflash2"
    assert s["drafter"]["layers"] == 5
    assert s["banner"]["model"] is None
    assert s["banner"]["listen"] is None
    assert s["kv_grow"]["mapped_tokens"] is None


def test_parse_startup_empty():
    s = parse_startup([])
    assert s["ready_s"] is None
    assert s["banner"]["model"] is None
    assert s["drafter"]["kind"] is None
    assert s["kv_grow"]["max_tokens"] is None
    # same keys regardless of input
    assert set(s) == {"ready_s", "banner", "drafter", "kv_grow"}


# ---------------------------------------------------------------------------
# parse_requests
# ---------------------------------------------------------------------------


def test_parse_requests_single():
    reqs = parse_requests(MAIN_LOG)
    assert len(reqs) == 1
    r = reqs[0]
    assert set(r) == RECORD_KEYS
    assert r["id"] == REQ_ID
    assert r["prompt"] == 30
    assert r["completion"] == 46
    assert r["finish"] == "stop"
    assert r["queued_s"] == 0.0
    assert r["ttft_s"] == 0.553  # chat line wins over perf's 0.552
    assert r["tok_s"] == 187.1
    assert r["accept_per_round"] == 3.6
    assert r["prefill_s"] == 0.552
    assert r["decode_s"] == 0.241
    assert r["total_s"] == 0.793
    assert r["reuse"] == "none"
    assert r["reused"] == 0
    assert r["prefilled"] == 30
    assert r["generated"] == 46


def test_parse_requests_two_sequential_with_checkpoint_reuse():
    reqs = parse_requests([START_LINE, DONE_LINE, PERF_LINE, SUMMARY_LINE,
                           START2, DONE2, PERF2, SUMMARY2])
    assert [r["id"] for r in reqs] == [REQ_ID, ID2]
    second = reqs[1]
    assert second["reuse"] == "checkpoint"
    assert second["reused"] == 28
    assert second["prefilled"] == 0
    assert second["generated"] == 19
    assert second["accept_per_round"] == 2.33
    assert second["decode_s"] == 0.373
    assert second["ttft_s"] == 0.004
    assert second["tok_s"] == 48.2


def test_parse_requests_interleaved():
    """Two requests in flight at once; perf lines attach to the right one."""
    lines = [
        "start id=A prompt=10",
        "start id=B prompt=20",
        "chat id=B prompt=20 completion=5 finish=stop queued_s=0.010 ttft_s=0.111 tok_s=50.0",
        "[seppia:perf] kv_format=seal2 reuse=none reused=0 prefilled=20 generated=5 "
        "accept=1.00/rnd prefill=0.100s decode=0.200s ttft=0.110s total=0.300s",
        "request id=B reuse=none reused=0 prefilled=20 generated=5 prefill_s=0.100 decode_s=0.200",
        "chat id=A prompt=10 completion=7 finish=stop queued_s=0.020 ttft_s=0.222 tok_s=60.0",
        "[seppia:perf] kv_format=seal2 reuse=none reused=0 prefilled=10 generated=7 "
        "accept=2.00/rnd prefill=0.200s decode=0.300s ttft=0.220s total=0.500s",
        "request id=A reuse=none reused=0 prefilled=10 generated=7 prefill_s=0.200 decode_s=0.300",
    ]
    reqs = parse_requests(lines)
    # records come back in first-seen order (A's start line came first), even
    # though B finished first.
    assert [r["id"] for r in reqs] == ["A", "B"]
    by = {r["id"]: r for r in reqs}
    assert by["A"]["accept_per_round"] == 2.0
    assert by["A"]["generated"] == 7
    assert by["A"]["queued_s"] == 0.02
    assert by["B"]["accept_per_round"] == 1.0
    assert by["B"]["completion"] == 5


def test_parse_requests_missing_start():
    reqs = parse_requests([DONE_LINE, PERF_LINE, SUMMARY_LINE])
    assert len(reqs) == 1
    assert reqs[0]["id"] == REQ_ID
    assert reqs[0]["prompt"] == 30  # recovered from the chat line
    assert reqs[0]["accept_per_round"] == 3.6


def test_parse_requests_no_done_line():
    """[DONE]/chat line never arrived: summary alone still yields a record."""
    reqs = parse_requests([START_LINE, PERF_LINE, SUMMARY_LINE])
    assert len(reqs) == 1
    r = reqs[0]
    assert r["completion"] is None
    assert r["finish"] is None
    assert r["generated"] == 46
    assert r["accept_per_round"] == 3.6


def test_parse_requests_inflight_start_is_not_reported():
    reqs = parse_requests([START_LINE])
    assert reqs == []
    assert parse_requests([]) == []


def test_parse_requests_perf_without_any_request():
    reqs = parse_requests([PERF_LINE, PERF2])
    assert reqs == []


def test_parse_requests_perf_with_explicit_id():
    """Forward-compat: if the engine ever adds id= to the perf line, use it."""
    lines = [
        "start id=X prompt=3",
        f"[seppia:perf] id=X kv_format=seal2 generated=9 accept=2.50/rnd",
        "request id=X reuse=none reused=0 prefilled=3 generated=9 prefill_s=0.001 decode_s=0.002",
        "start id=Y prompt=4",
        "[seppia:perf] kv_format=seal2 generated=4 accept=1.25/rnd",
        "request id=Y reuse=none reused=0 prefilled=4 generated=4 prefill_s=0.001 decode_s=0.002",
    ]
    by = {r["id"]: r for r in parse_requests(lines)}
    assert by["X"]["accept_per_round"] == 2.5
    assert by["Y"]["accept_per_round"] == 1.25


# ---------------------------------------------------------------------------
# perf_flags
# ---------------------------------------------------------------------------


def test_perf_flags_last_wins():
    flags = perf_flags(parse_lines(MAIN_LOG))
    assert flags["decode_graph"] == "ON"
    assert flags["spec_graph"] == "ON"
    assert flags["l2_hints"] == "ON"
    assert flags["prefill_gemm_pin"] == "OFF(heuristic cuBLASLt)"
    assert flags["sliding_l2_split"] == "N/A"
    assert flags["moe_mma"] == "OFF(bf16 dequant MMA)"
    assert flags["kv_format"] == "seal2"
    assert flags["decode_graph_on"] is True
    assert flags["spec_graph_on"] is True
    assert flags["l2_hints_on"] is True
    assert flags["prefill_gemm_pin_on"] is False
    assert flags["sliding_l2_split_on"] is False
    assert flags["moe_mma_on"] is False
    # no kv_format_on: it is a format name, not a toggle
    assert "kv_format_on" not in flags

    later = parse_line(
        "[seppia:perf] decode_graph=OFF spec_graph=ON l2_hints=ON "
        "prefill_gemm_pin=ON sliding_l2_split=ON moe_mma=OFF(bf16 dequant MMA) "
        "kv_format=seal2 reuse=none reused=0 prefilled=1 generated=1 "
        "accept=1.00/rnd prefill=0.1s decode=0.1s ttft=0.1s total=0.2s"
    )
    flags = perf_flags(parse_lines(MAIN_LOG) + [later])
    assert flags["decode_graph"] == "OFF"
    assert flags["decode_graph_on"] is False
    assert flags["prefill_gemm_pin_on"] is True
    assert flags["sliding_l2_split_on"] is True


def test_perf_flags_empty_and_tolerant():
    empty = perf_flags([])
    assert set(FLAG_KEYS).issubset(empty)
    assert empty["decode_graph"] is None
    assert all(empty[k + "_on"] is False for k in FLAG_KEYS)
    # strings, junk and half-built events must not raise
    assert perf_flags(["nonsense", None, 42, {"kind": "summary"}])["kv_format"] is None
    assert perf_flags([PERF_LINE])["kv_format"] == "seal2"  # raw line accepted


# ---------------------------------------------------------------------------
# Fuzz: the parser must never raise
# ---------------------------------------------------------------------------


def test_fuzz_truncations():
    for sample in SAMPLES:
        for i in range(len(sample) + 1):
            parse_line(sample[:i])
            parse_line(sample[i:])


def test_fuzz_mutations():
    rnd = random.Random(20261214)
    alphabet = "[]{}()=<>|/\\\"'`.,:;+-*# \t\n\x00abzAZ019_%$@!?~^°€§\ud800"
    for sample in SAMPLES:
        for _ in range(400):
            chars = list(sample)
            for _ in range(rnd.randint(1, 6)):
                op = rnd.randint(0, 2)
                pos = rnd.randrange(len(chars) + 1)
                if op == 0 and chars:
                    del chars[min(pos, len(chars) - 1)]
                elif op == 1:
                    chars.insert(pos, rnd.choice(alphabet))
                elif chars:
                    chars[min(pos, len(chars) - 1)] = rnd.choice(alphabet)
            parse_line("".join(chars))


def test_fuzz_pure_garbage():
    rnd = random.Random(7)
    alphabet = "[]=:/\\|.+# \t\n\r\x00\xff0123456789aAiInNpPrRqQsStT_-"
    for _ in range(3000):
        n = rnd.randint(0, 240)
        parse_line("".join(rnd.choice(alphabet) for _ in range(n)))
    for _ in range(300):
        parse_line(bytes(rnd.randrange(256) for _ in range(rnd.randint(0, 120))))


def test_fuzz_aggregate_entry_points():
    rnd = random.Random(99)
    junk = "[]= :: #\n\x00OFF(ON) 0123 accept= \r\n"
    for _ in range(200):
        lines = ["".join(rnd.choice(junk) for _ in range(rnd.randint(0, 80)))
                 for _ in range(rnd.randint(0, 12))]
        parse_startup(lines)
        parse_requests(lines)
        perf_flags(parse_lines(lines))
    # degenerate iterables
    assert parse_startup(iter(()))["ready_s"] is None
    assert parse_requests(iter(())) == []
    assert parse_lines([]) == []
    assert perf_flags(iter(()))["decode_graph"] is None


# ---------------------------------------------------------------------------
# Real captured logs (skipped when the logs folder is not present)
# ---------------------------------------------------------------------------


def _skip(msg: str) -> None:
    """pytest-aware skip that degrades to a printed note without pytest."""
    try:
        import pytest  # noqa: F401
    except Exception:
        print(f"     (skipped: {msg})")
        return None
    pytest.skip(msg)
    return None


def test_real_logs():
    if not LOGDIR.is_dir():
        return _skip("no logs dir")
    files = sorted(LOGDIR.glob("engine-*.log"))
    assert files, "expected engine-*.log files"
    for path in files:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.readlines()
        for line in raw:
            parse_line(line)  # must not raise on any real line
        startup = parse_startup(raw)
        # a launch that was stopped before the weights finished has no loader line at all —
        # that is a legal log, not a parser failure (verified against the aborted runs).
        if startup["drafter"]["kind"] is not None:
            assert startup["drafter"]["kind"] == "dflash2", path
            assert startup["drafter"]["block"] == 8, path
        elif startup["ready_s"] is not None:
            # no dflash2 loader line but the engine reached its banner: the run used another
            # drafter (MTP / suffix) - the banner names it, so this is not a truncated launch.
            b = startup["banner"].get("drafter") or ""
            assert any(k in b for k in ("MTP", "Suffix", "DFlash2", "dspark")), (path, b)
        else:
            assert startup["ready_s"] is None, path
        reqs = parse_requests(raw)
        for rec in reqs:
            assert set(rec) == RECORD_KEYS
            assert rec["id"].startswith("chatcmpl-")
            assert rec["generated"] == rec["completion"] or rec["completion"] is None

    # the DEBUG log from the brief
    main = LOGDIR / "engine-20261214-105347.log"
    if main.is_file():
        raw = main.read_text(encoding="utf-8", errors="replace").splitlines()
        s = parse_startup(raw)
        assert s["ready_s"] == 11.3
        assert s["banner"]["ctx"] == 8192
        reqs = parse_requests(raw)
        assert len(reqs) == 1
        assert reqs[0]["accept_per_round"] == 3.6
        assert reqs[0]["tok_s"] == 187.1
        assert reqs[0]["completion"] == 46
        flags = perf_flags(parse_lines(raw))
        assert flags["prefill_gemm_pin"] == "OFF(heuristic cuBLASLt)"

    kv = LOGDIR / "engine-20261214-105007.log"
    if kv.is_file():
        raw = kv.read_text(encoding="utf-8", errors="replace").splitlines()
        s = parse_startup(raw)
        assert s["kv_grow"]["mapped_tokens"] == 16384
        assert s["kv_grow"]["max_tokens"] == 262144
        assert s["banner"]["ctx"] == 262144
        assert parse_requests(raw)[0]["accept_per_round"] == 1.57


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
    print(f"\n{total - failures}/{total} passed"
          + ("" if not failures else f"  --  {failures} FAILED"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(_main())
