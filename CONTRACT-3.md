# CONTRACT-3 — lifecycle cleanup + MIN/MAX telemetry

Standalone extension of the seppia install. **Never** edit `..\win`, `..\dist`, `..\linux`,
`START-*.bat` or anything else outside `seppia_custom_suite\`.

Two features:

1. **Safe engine cleanup on launcher close** — closing the UI ("X"), or the supervisor process
   dying for any reason, must leave **zero** `seppia.exe` processes and free VRAM.
2. **MIN/MAX telemetry** for every metric we collect, split **COLD vs HOT** and **Session vs
   All-Time**, all-time persisted on disk.

Everything below is the frozen API. The parent wires `server.py`; do not edit `server.py` yourself.

---

## A. `lifecycle.py` (new module, stdlib only, Windows-first, no-op safe elsewhere)

```python
class EngineJob:
    """Windows Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE.

    Guarantees the OS kills the engine tree even if this Python process is terminated with
    TerminateProcess / console close, where no atexit hook and no signal handler can run.
    """
    available: bool                      # class attr / property: ctypes path resolved OK
    def __init__(self, name: str = "seppia-suite-engine") -> None
    def assign(self, pid: int) -> bool    # True when the process is now in the job
    def close(self) -> None               # closing the last handle kills job members
    def status(self) -> dict              # {"available":bool,"assigned":bool,"pid":int|None,"error":str|None}

class ShutdownGuard:
    """Runs one cleanup callable exactly once, from every exit path we can hook."""
    def __init__(self, cleanup: Callable[[str], Any], name: str = "suite") -> None
    def install(self) -> dict             # {"hooks": ["atexit","SIGINT","SIGTERM","sigbreak/console"], ...}
    def run_once(self, reason: str) -> dict   # idempotent; returns cleanup()'s dict + {"reason":..., "ran":bool}
    def status(self) -> dict              # {"installed":bool,"ran":bool,"reason":str|None}

class UiHeartbeat:
    """Detects that the browser window went away (tab/window close = the launcher's X)."""
    def __init__(self, grace_s: float = 20.0, on_dead: Optional[Callable[[], Any]] = None,
                 check_s: float = 2.0) -> None
    def beat(self, client: str | None = None, bye: bool = False) -> dict
        # {"ok":True,"age_s":float,"armed":bool,"fired":bool,"grace_s":float}
        # bye=True  -> immediate soft arm: deadline = now + min(grace_s, 5.0)
        # a normal beat always disarms a pending bye (page reload must not kill the engine)
    def start(self) -> None
    def stop(self) -> None
    def status(self) -> dict
        # {"last_beat":iso|None,"age_s":float|None,"grace_s":float,"armed":bool,"fired":bool,
        #  "beats":int,"byes":int,"clients":int}
```

Rules:

* `ShutdownGuard` must chain to the previous signal handler, never swallow `SIGINT`, and must be
  safe when `signal.signal` is unavailable (non-main thread).
* Windows console-close: use `SetConsoleCtrlHandler` via `ctypes` for `CTRL_CLOSE_EVENT`,
  `CTRL_LOGOFF_EVENT`, `CTRL_SHUTDOWN_EVENT`; return `True` only after cleanup ran.
* Nothing may import `server.py`. No import-time side effects. No prints; use `logging`.
* `UiHeartbeat` thread must be a daemon and must not keep firing: `on_dead` at most once until a
  new beat arrives (`fired` resets on the next `beat()`).

Tests `tests/test_lifecycle.py` (plain `python tests/test_lifecycle.py`, no pytest required):
job-object assign on a real `subprocess` (`ping -n 30 127.0.0.1`) proves the call path (skip if
`available` is False), guard idempotency + ordering, heartbeat grace/bye/disarm/one-shot.

---

## B. `minmax.py` (new module, stdlib only)

```python
METRICS: dict[str, dict]   # metric -> {"label","unit","direction"} ; direction: "high"|"low"

class MinMax:
    def __init__(self, path: str | Path, class_rule: str | None = None,
                 flush_s: float = 2.0, log=None) -> None
        # loads existing history from `path` (missing/corrupt -> fresh, never raises)
    @property
    def session_started_at(self) -> str
    def reset_session(self, started_at: str | None = None) -> dict
    def observe_row(self, row: dict) -> None
        # a chat history row (see shapes below); decides cold/hot and feeds min/max
    def observe_sample(self, sample: dict) -> None
        # GPU/system sample, e.g. {"vram_used_mib":12345,"gpu_util_pct":97.0,
        # "gpu_temp_c":61,"gpu_power_w":331.2,"sm_clock_mhz":1935}
        # engine-wide: feeds "all" only, never cold/hot
    def snapshot(self) -> dict          # exact shape below
    def flush(self, force: bool = False) -> bool
    def shutdown(self) -> None          # flush(force=True) + stop timer
```

Metric set (exact keys): `decode_tok_s`, `prefill_tok_s`, `ttft_s`, `tokens_per_round`,
`queued_s`, `duration_s`, `vram_used_mib`, `gpu_util_pct`, `gpu_temp_c`, `gpu_power_w`,
`sm_clock_mhz`.

**Class rule (deterministic, shown in the UI verbatim):**

> `cold` = the request had no prefix-cache hit (`reused` is 0 or unknown) — first pass after a
> launch/reload. `hot` = `reused > 0` — the engine reused cached prefix tokens.

Rows carry `reused` (int, from the engine log) — `observe_row` uses `row["reused"]`, and when the
key is missing/None treats it as cold and marks the row `"class_known": false`.

**Snapshot shape (frozen):**

```json
{
  "rule": "cold = reused==0 (no prefix-cache hit) · hot = reused>0 (prefix cache reused)",
  "session": {"started_at": "ISO", "requests": 6, "samples": 41,
              "counts": {"all": 6, "cold": 4, "hot": 2},
              "rows": [{"metric":"decode_tok_s","label":"decode","unit":"tok/s","direction":"high",
                        "all": {"n":6,"min":210.1,"max":290.4,"last":252.0,"at_min":"ISO","at_max":"ISO"},
                        "cold":{"n":4,"min":210.1,"max":230.0,"last":211.0,"at_min":"ISO","at_max":"ISO"},
                        "hot": {"n":2,"min":280.0,"max":290.4,"last":290.0,"at_min":"ISO","at_max":"ISO"}}]},
  "all": {"started_at": "ISO (first ever run)", "sessions": 7, "requests": 128, "samples": 900,
          "counts": {...}, "rows": [ ...same row shape... ]},
  "persist": {"path":"<suite>\\telemetry_minmax_history.json","version":1,
              "updated":"ISO","writes":12,"durable":true,"corrupt_recovered":false}
}
```

`n == 0` -> all four numbers `null`. Numbers rounded: `tok/s`/`clock`/power -> 1 decimal, seconds
-> 3 decimals, `%`/temp -> 1 decimal, MiB -> integer.

Persistence: `telemetry_minmax_history.json` in the suite folder — atomic (`tmp` + `os.replace`),
UTF-8 no BOM, debounced (`flush_s`), never loses the ceiling when a run ends. Writing is
append-merge: restarting the launcher keeps `since`/`sessions`/all-time min/max and increments
`sessions` once per process start (do it in `__init__`, not per observe).

Tests `tests/test_minmax.py`: cold/hot split, missing `reused`, `observe_sample` never touching
cold/hot, rounding, reload-from-disk keeps extremes, corrupt JSON recovers, atomic write leaves no
`.tmp` files, `sessions` increments once.

---

## C. UI (`webui/`) — same look as the reference local-LLM web UI

The suite's UI already copies that design (Outfit, accent `#0e9f6e` / `#31d0a0`, `.card`,
`.facts`, `.pill`, `.tag`, `.req-badge`, `.seg`-style toggles). Reuse those classes; do not invent
a second visual language and do not touch `tokens.css`, fonts or the theme mechanism.

**1. Telemetry tab — new "Min / Max" card** (below the existing request/telemetry cards):

* Header row: title `Min / Max` + badge `MIN` / `MAX` + a segmented toggle
  `Session` | `Full (all-time)` + a second chip row `All` | `Cold` | `Hot`.
* Body: table `METRIC | COLD | HOT | ALL`, each cell `min → max` with the sample count as a small
  muted `(n)`; `n==0` renders `—`. Column headers carry a `COLD` / `HOT` badge.
* Footer line: `rule` text verbatim, `since <started_at>`, `N requests`, and for the all-time
  scope `NS sessions · persisted <updated>`, plus a `durable` tick when
  `persist.durable` is true.
* Data source: `GET /api/minmax` (same shape as `snapshot()`, with `?scope=session|all` optional
  filter; the UI may simply fetch the whole document every 2 s alongside `/api/state`).
* When the toggle is on `Cold`, the HOT column is dimmed (`.dim`), and vice versa; `All` shows
  every column.

**2. Launch tab — "On close" block**: a real toggle
`Stop engine on Launcher close` bound to `config.ui.stop_engine_on_exit` (default `true`), with
sub-line "Closing the dashboard window or quitting the launcher stops the engine and frees VRAM."
plus a second toggle `…even if a request is streaming` bound to `config.ui.stop_on_close_force`
(default `false`, meaning: wait for the stream to finish, then stop).
Persist through the existing `PUT /api/config` path (send the whole `ui` object).

**3. Heartbeat + quit**: `POST /api/ui/heartbeat` every 2 s (JSON `{"client":"<random id>"}`),
`navigator.sendBeacon('/api/ui/bye')` on `pagehide`, and a header button `Quit launcher`
(`POST /api/quit`) that shows a small confirm dialog and then exits. Bump `app.js?v=` / `app.css?v=`
cache busters.

Everything must keep working with `node --check webui/app.js`, must survive a missing/failed
`/api/minmax` (render `—`, no console errors) and must be verified in the real browser at
1520×1000 in **both** themes.

---

## D. Parent wiring (do not do this yourself)

`server.py` will: import both modules defensively, attach the job object on engine spawn, install
the shutdown guard + heartbeat monitor, add `ui.stop_engine_on_exit` / `ui.stop_on_close_force` to
the config schema, expose `GET /api/minmax`, `GET /api/lifecycle`, `POST /api/ui/heartbeat`,
`POST /api/ui/bye`, `POST /api/quit`, embed `lifecycle` + `minmax` in `/api/state`, and feed rows
from `record_chat_tap` plus GPU samples into `MinMax.observe_*`.
