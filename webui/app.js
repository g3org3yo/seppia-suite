/* Seppia Suite — dashboard front end.
   Plain JS, no build step. Talks only to the suite API described in CONTRACT.md.
   ?mock=1 (dev only) installs a fetch interceptor with sample payloads so every tab
   can be rendered without a backend. It is never enabled automatically. */
(() => {
  'use strict';

  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const LS = { theme: 'seppia.theme' };
  const VIEWS = ['dash', 'tele', 'launch', 'chat', 'logs'];
  const MOCK_ON = new URLSearchParams(location.search).get('mock') === '1';

  const HIST = { tps: [], pre: [], vram: [], kv: [], temp: [], power: [], util: [] };
  const HIST_MAX = 60;

  let STATE = null;
  let CONFIG = {};
  let MODELS = [];
  let PROFILES = [];
  let LAUNCH_PHASE = null;
  let FORM_READY = false;
  let saveTimer = 0;

  /* ------------------------------------------------------------------ helpers */

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const nr = (v) => (typeof v === 'number' && isFinite(v) ? v : (v == null || v === '' ? NaN : Number(v)));
  const nf = (v, d = 1) => { const n = nr(v); return isFinite(n) ? n.toFixed(d) : '—'; };
  /* CONTRACT-4: '' -> null so a blank sampling box means "do not pass the flag" */
  const optNum = (v) => { const s = String(v == null ? '' : v).trim(); if (!s) return null; const n = Number(s); return Number.isFinite(n) ? n : null; };
  const ni = (v) => { const n = nr(v); return isFinite(n) ? Math.round(n).toLocaleString('en-US') : '—'; };
  const gib = (v) => { const n = nr(v); return isFinite(n) ? n / 1073741824 : NaN; };
  const clampPct = (v) => { const n = nr(v); return isFinite(n) ? Math.max(0, Math.min(100, n)) : 0; };
  const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  function uptime(s) {
    const n = nr(s);
    if (!isFinite(n) || n < 0) return '—';
    if (n < 60) return Math.round(n) + ' s';
    if (n < 3600) return Math.floor(n / 60) + 'm ' + Math.round(n % 60) + 's';
    return Math.floor(n / 3600) + 'h ' + Math.floor((n % 3600) / 60) + 'm';
  }

  function toast(msg, kind) {
    const el = document.createElement('div');
    el.className = 'toast' + (kind ? ' ' + kind : '');
    el.textContent = msg;
    $('#toasts').appendChild(el);
    setTimeout(() => el.remove(), kind === 'err' ? 7000 : 3800);
  }

  async function api(path, opts) {
    const res = await fetch(path, opts);
    const text = await res.text();
    let data;
    try { data = text ? JSON.parse(text) : {}; } catch (e) { data = { raw: text }; }
    if (!res.ok) {
      const m = (data && data.error && (data.error.message || data.error.raw)) || data.error || data.detail || res.status;
      throw new Error(typeof m === 'string' ? m : JSON.stringify(m));
    }
    return data;
  }

  function textOf(el, v) { if (el && el.textContent !== v) el.textContent = v; }
  function setMeter(el, pct) {
    if (!el) return;
    el.style.width = clampPct(pct) + '%';
    el.className = pct > 92 ? 'bad' : pct > 80 ? 'warn' : '';
  }
  function gauge(el, pct, warnAt, badAt) {
    if (!el) return;
    el.style.width = clampPct(pct) + '%';
    el.className = pct > badAt ? 'bad' : pct > warnAt ? 'warn' : '';
  }

  /* ------------------------------------------------ CONTRACT-2 extra helpers */

  const obj = (v) => (v && typeof v === 'object' && !Array.isArray(v) ? v : {});
  const mib = (b) => { const n = nr(b); return isFinite(n) ? n / 1048576 : NaN; };
  const pctOf = (a, b) => { const x = nr(a), y = nr(b); return isFinite(x) && isFinite(y) && y ? (x / y) * 100 : NaN; };
  const dash = (v) => (v == null || v === '' ? '—' : String(v));
  /* scalar for a generic key/value cell: booleans, numbers (grouped when large), strings */
  const sc = (v, d = 2) => {
    if (v === true) return 'yes';
    if (v === false) return 'no';
    const n = nr(v);
    if (isFinite(n)) {
      if (Number.isInteger(n)) return ni(n);
      return Math.abs(n) >= 1000 ? ni(n) : nf(n, d);
    }
    return v == null || v === '' ? '—' : String(v);
  };
  /* timestamps arrive as epoch seconds, epoch millis or an ISO-ish string */
  function clockOf(ts) {
    if (ts == null || ts === '') return '—';
    let d;
    if (typeof ts === 'number') d = new Date(ts < 100000000000 ? ts * 1000 : ts);
    else d = new Date(String(ts).includes('T') ? ts : String(ts).replace(' ', 'T'));
    if (isNaN(d.getTime())) return String(ts).slice(0, 12);
    return d.toTimeString().slice(0, 8);
  }
  function stampOf(ts) {
    if (ts == null || ts === '') return '—';
    const s = String(ts).replace('T', ' ');
    return s.length > 19 ? s.slice(0, 19) : s;
  }
  /* parking moved from flat fields (v1) to parking.host{slots_used,used_bytes,budget_bytes} (v2) */
  function parkingOf(st) {
    const p = obj(st.parking), host = obj(p.host);
    return {
      slots: nr(host.slots_used != null ? host.slots_used : p.host_slots),
      used: nr(host.used_bytes != null ? host.used_bytes : p.host_bytes),
      budget: nr(host.budget_bytes != null ? host.budget_bytes : p.host_budget_bytes),
      disk: p.disk && typeof p.disk === 'object' ? p.disk : null
    };
  }
  function drafterOf(st) {
    if (st.drafter && typeof st.drafter === 'object' && !Array.isArray(st.drafter)) return st.drafter;
    const e = obj(st.engine);
    if (e.drafter && typeof e.drafter === 'object' && !Array.isArray(e.drafter)) return e.drafter;
    return {};
  }
  function historyOf(st) {
    const h = Array.isArray(st.history) ? st.history : (st.history && Array.isArray(st.history.rows) ? st.history.rows : []);
    return h;
  }
  /* extend an array of {v,el} into 0..100 widths that sum to exactly 100 */
  function stackWidths(parts, total) {
    let acc = 0;
    parts.forEach((p, i) => {
      const el = $(p.el);
      if (!el) return;
      const share = total > 0 && isFinite(nr(p.v)) ? (nr(p.v) / total) * 100 : 0;
      const w = i === parts.length - 1 ? Math.max(0, 100 - acc) : +share.toFixed(3);
      acc += w;
      el.style.width = (total > 0 ? w : 0) + '%';
    });
  }

  /* ------------------------------------------------- CONTRACT-3: min/max card */

  const MM = { scope: 'session', cls: 'all', doc: null, sig: '' };
  const MM_COLS = ['cold', 'hot', 'all'];
  const MM_RULE_FALLBACK = 'cold = reused==0 (no prefix-cache hit) · hot = reused>0 (prefix cache reused)';

  function mmDecimals(unit) {
    const u = String(unit == null ? '' : unit).trim().toLowerCase();
    if (!u) return 1;
    if (u === 's' || u === 'sec' || u === 'secs' || u === 'second' || u === 'seconds') return 3;
    if (u === 'mib' || u === 'mb' || u === 'gb' || u === 'gib' || u === 'bytes') return 0;
    return 1;
  }

  /* numbers arrive already rounded by minmax.py; re-format by unit so columns line up */
  function mmFmt(v, unit) {
    const n = nr(v);
    if (!isFinite(n)) return '—';
    const d = mmDecimals(unit);
    try {
      return n.toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d });
    } catch (e) { return n.toFixed(d); }
  }

  function mmCell(stat, unit, dir, dimmed) {
    const s = obj(stat);
    const n = nr(s.n);
    if (!isFinite(n) || n <= 0) {
      return '<td class="num mm-cell' + (dimmed ? ' dim' : '') + '"><span class="mm-dash">—</span></td>';
    }
    const minCls = dir === 'low' ? ' is-extreme' : '';
    const maxCls = dir === 'high' ? ' is-extreme' : '';
    return '<td class="num mm-cell' + (dimmed ? ' dim' : '') + '">' +
      '<span class="mm-v' + minCls + '">' + mmFmt(s.min, unit) + '</span>' +
      '<span class="mm-arrow" aria-hidden="true">→</span>' +
      '<span class="mm-v' + maxCls + '">' + mmFmt(s.max, unit) + '</span>' +
      '<span class="mm-n">(' + ni(n) + ')</span></td>';
  }

  function mmRow(row) {
    const r = obj(row);
    const metric = String(r.metric || r.label || '');
    const label = String(r.label || metric || '—');
    const unit = r.unit == null ? '' : String(r.unit);
    const dir = String(r.direction || 'high').toLowerCase() === 'low' ? 'low' : 'high';
    const dimmed = (c) => MM.cls !== 'all' && c !== MM.cls;
    return '<tr>' +
      '<td class="mm-metric" title="' + esc(metric || label) + ' · direction ' + dir +
        ' — the ' + (dir === 'high' ? 'max' : 'min') + ' end is the good extreme">' +
        esc(label) + (unit ? '<span class="unit">' + esc(unit) + '</span>' : '') +
        '<span class="mm-dir" aria-hidden="true">' + (dir === 'high' ? '↑' : '↓') + '</span>' +
      '</td>' +
      mmCell(r.cold, unit, dir, dimmed('cold')) +
      mmCell(r.hot, unit, dir, dimmed('hot')) +
      mmCell(r.all, unit, dir, dimmed('all')) +
      '</tr>';
  }

  /* doc === undefined -> repaint the cached document (scope / class change) */
  function renderMinmax(doc) {
    if (doc !== undefined) MM.doc = (doc && typeof doc === 'object' && !Array.isArray(doc)) ? doc : null;
    const d = obj(MM.doc);
    const scope = MM.scope === 'all' ? 'all' : 'session';
    const s = obj(d[scope]);
    const rows = Array.isArray(s.rows) ? s.rows.filter((x) => x && typeof x === 'object') : [];
    const persist = obj(d.persist);

    /* body */
    const body = $('#mmBody');
    if (body) {
      const html = rows.length
        ? rows.map(mmRow).join('')
        : '<tr class="empty-row"><td colspan="4">' +
            (MM.doc ? 'no samples recorded for ' + (scope === 'all' ? 'all-time' : 'this session') + ' yet'
                    : '/api/minmax is not served by this launcher — nothing to compare') +
          '</td></tr>';
      if (html !== MM.sig) { body.innerHTML = html; MM.sig = html; }
    }

    /* column headers: dim the class the filter hides */
    [['cold', '#mmHeadCold'], ['hot', '#mmHeadHot'], ['all', '#mmHeadAll']].forEach(([c, sel]) => {
      const th = $(sel);
      if (!th) return;
      th.classList.toggle('dim', MM.cls !== 'all' && c !== MM.cls);
      th.title = (MM.cls !== 'all' && c !== MM.cls)
        ? 'dimmed — the ' + MM_LABEL_OF(MM.cls) + ' chip is selected'
        : '';
    });

    /* header tag: is the feed alive? */
    const tag = $('#mmTag');
    if (tag) {
      if (!MM.doc) { tag.className = 'tag'; textOf(tag, 'no /api/minmax'); }
      else {
        const reqs = nr(s.requests);
        tag.className = 'tag' + (isFinite(reqs) && reqs > 0 ? ' good' : '');
        textOf(tag, (scope === 'all' ? 'all-time' : 'session') + ' · ' +
          (isFinite(reqs) ? ni(reqs) : '0') + ' req');
      }
      tag.title = MM.doc ? 'GET /api/minmax — refreshed with every 2 s poll' : 'the launcher does not expose /api/minmax';
    }

    /* footer: rule verbatim, since, request count, and the all-time persistence line */
    const foot = $('#mmFoot');
    if (foot) {
      const rule = d.rule ? String(d.rule) : MM_RULE_FALLBACK;
      const since = stampOf(s.started_at);
      const reqs = isFinite(nr(s.requests)) ? ni(s.requests) : '0';
      let html = '<span class="mm-rule" title="class rule from minmax.py, shown verbatim">' + esc(rule) + '</span>' +
        '<span class="mm-sep" aria-hidden="true">·</span>' +
        '<span>since <span class="mono">' + esc(since) + '</span></span>' +
        '<span class="mm-sep" aria-hidden="true">·</span>' +
        '<span><b>' + reqs + '</b> requests</span>';
      if (scope === 'all') {
        const sessions = isFinite(nr(s.sessions)) ? ni(s.sessions) : '0';
        html += '<span class="mm-sep" aria-hidden="true">·</span>' +
          '<span><b>' + sessions + '</b> sessions</span>';
        html += '<span class="mm-sep" aria-hidden="true">·</span>' +
          '<span>persisted <span class="mono">' + esc(stampOf(persist.updated)) + '</span></span>';
        if (persist.durable === true) {
          html += '<span class="tag good mm-durable" title="written atomically to ' +
            esc(persist.path || 'telemetry_minmax_history.json') + '">✓ durable</span>';
        }
      }
      if (foot.innerHTML !== html) foot.innerHTML = html;
    }
  }

  function MM_LABEL_OF(c) { return c === 'cold' ? 'Cold' : c === 'hot' ? 'Hot' : 'All'; }

  async function loadMinmax() {
    if (POLL_STOPPED) return;
    try {
      renderMinmax(await api('/api/minmax'));
    } catch (e) {
      /* the launcher may embed the same document in /api/state; otherwise show em dashes */
      const st = STATE;
      if (st && st.minmax && typeof st.minmax === 'object') renderMinmax(st.minmax);
      else renderMinmax(null);
    }
  }

  function wireMinmax() {
    const scope = $('#mmScope'), cls = $('#mmClass');
    if (scope) {
      $$('button', scope).forEach((b) => b.addEventListener('click', () => {
        MM.scope = b.dataset.scope === 'all' ? 'all' : 'session';
        $$('button', scope).forEach((x) => {
          const on = x === b;
          x.classList.toggle('is-on', on);
          x.setAttribute('aria-pressed', String(on));
        });
        renderMinmax();
      }));
    }
    if (cls) {
      $$('button', cls).forEach((b) => b.addEventListener('click', () => {
        MM.cls = MM_COLS.includes(b.dataset.class) ? b.dataset.class : 'all';
        $$('button', cls).forEach((x) => {
          const on = x === b;
          x.classList.toggle('is-on', on);
          x.setAttribute('aria-pressed', String(on));
        });
        renderMinmax();
      }));
    }
  }

  /* ------------------------------------- CONTRACT-3: heartbeat, quit, close opts */

  let POLL_STOPPED = false;
  const HB = {
    id: 'ui-' + Math.random().toString(36).slice(2, 10) + Date.now().toString(36),
    sent: 0, fails: 0, lastOk: 0
  };

  async function heartbeat() {
    if (POLL_STOPPED) return;
    try {
      const res = await fetch('/api/ui/heartbeat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ client: HB.id }),
        cache: 'no-store'
      });
      HB.sent++;
      if (res && res.ok) HB.lastOk = Date.now(); else HB.fails++;
    } catch (e) {
      HB.fails++;   /* a stopped launcher must stay silent, not toast every 2 s */
    }
  }

  function showQuitOverlay() {
    POLL_STOPPED = true;
    const ov = $('#quitOverlay');
    if (ov) ov.hidden = false;
    const pill = $('#statusPill');
    if (pill) pill.dataset.state = 'off';
    textOf($('#statusPillText'), 'launcher stopped');
    const banner = $('#connBanner');
    if (banner) banner.hidden = true;
    const qb = $('#quitBtn');
    if (qb) { qb.disabled = true; textOf($('#quitBtnText'), 'stopped'); }
    document.title = 'Seppia Suite — stopped';
  }

  async function quitLauncher() {
    if (POLL_STOPPED) return;
    const ok = confirm('Quit the launcher?\n\n' +
      'This stops the dashboard server now. The close settings on the Launch tab decide whether the ' +
      'engine is stopped too — with “Stop engine on Launcher close” on, its VRAM goes back straight away.');
    if (!ok) return;
    const btn = $('#quitBtn');
    if (btn) { btn.disabled = true; textOf($('#quitBtnText'), 'stopping…'); }
    let quitStatus = 0;
    try {
      const res = await fetch('/api/quit', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      quitStatus = res ? res.status : 0;
    } catch (e) {
      /* the server may drop the socket as it exits; the probe below decides */
    }
    await sleep(700);
    let probe = 0;            /* 0 = nothing answered (socket refused / aborted) */
    try {
      const ctl = new AbortController();
      const t = setTimeout(() => ctl.abort(), 1500);
      const res = await fetch('/api/state', { signal: ctl.signal, cache: 'no-store' });
      clearTimeout(t);
      probe = res ? res.status : 0;
    } catch (e) { probe = 0; }

    if (probe >= 200 && probe < 300) {
      toast('Quit was accepted but the launcher still answers — /api/state returned ' + probe + '.', 'err');
      if (btn) { btn.disabled = false; textOf($('#quitBtnText'), 'Quit launcher'); }
      return;
    }
    if (probe === 404 || probe === 405) {
      /* a launcher without the CONTRACT-3 route: never claim it stopped */
      toast('This launcher does not serve POST /api/quit (HTTP ' + (quitStatus || probe) + ') — nothing was stopped.', 'err');
      if (btn) { btn.disabled = false; textOf($('#quitBtnText'), 'Quit launcher'); }
      return;
    }
    showQuitOverlay();
  }

  function renderCloseHints() {
    const masterEl = $('#optStopEngine'), forceEl = $('#optStopForce');
    const on = masterEl ? masterEl.checked : true;
    const force = forceEl ? forceEl.checked : false;
    const tag = $('#closeTag');
    if (tag) {
      tag.className = 'tag' + (on ? ' good' : '');
      textOf(tag, !on ? 'engine survives close' : (force ? 'force · stop mid-stream' : 'stop after stream'));
      tag.title = on
        ? 'closing the dashboard or quitting the launcher stops the engine ' +
          (force ? 'immediately, even mid-stream' : 'once the running stream ends')
        : 'the engine keeps running after the dashboard closes';
    }
    const row = $('#rowStopForce');
    if (row) row.classList.toggle('is-muted', !on);
  }

  function wireOnClose() {
    ['#optStopEngine', '#optStopForce'].forEach((sel) => {
      const el = $(sel);
      if (!el) return;
      el.addEventListener('change', renderCloseHints);
    });
    const qb = $('#quitBtn');
    if (qb) qb.addEventListener('click', quitLauncher);
    const rl = $('#quitReload');
    if (rl) rl.addEventListener('click', () => location.reload());
    renderCloseHints();
  }

  /* ------------------------------------------------------------------- theme */

  (function theme() {
    const saved = localStorage.getItem(LS.theme);
    document.documentElement.dataset.theme = saved === 'light' ? 'light' : 'dark';
    $('#themeBtn').addEventListener('click', () => {
      const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
      document.documentElement.dataset.theme = next;
      localStorage.setItem(LS.theme, next);
    });
  })();

  /* ---------------------------------------------------------------- sparklines */

  function push(key, value) {
    const arr = HIST[key];
    if (!arr) return;
    const n = nr(value);
    if (!isFinite(n)) return;
    arr.push(n);
    if (arr.length > HIST_MAX) arr.shift();
  }

  function sparkPath(values, w = 100, h = 28) {
    if (!values.length) return '';
    if (values.length === 1) return `M0 ${h / 2} L${w} ${h / 2}`;
    const min = Math.min(...values), max = Math.max(...values);
    const span = max - min || Math.max(1, Math.abs(max) * 0.1);
    const step = w / (values.length - 1);
    let d = '';
    for (let i = 0; i < values.length; i++) {
      const x = (i * step).toFixed(2);
      const y = (h - ((values[i] - min) / span) * (h - 2) - 1).toFixed(2);
      d += (i ? 'L' : 'M') + x + ' ' + y + ' ';
    }
    return d.trim();
  }

  function paintSparks() {
    for (const key of Object.keys(HIST)) {
      const d = sparkPath(HIST[key]);
      $$(`[data-spark="${key}"]`).forEach((p) => p.setAttribute('d', d));
    }
  }

  /* ------------------------------------------------------------- mock backend */

  function installMock() {
    const realFetch = window.fetch.bind(window);
    const enc = new TextEncoder();
    const NOW0 = Date.now();

    const M = {
      running: true, ready: true, readyAt: 0, busy: false,
      startedAt: Date.now() - 42300, readyS: 11.3, phase: 0,
      model: 'qwen4-35b-a3b',
      seq: 0, logs: [], cleared: 0, chatN: 0,
      decode: 187.1, prefill: 60.9, prompt: 30, generated: 25, ttft: 0.49,
      rounds: 7, accepted: 17, tpr: 3.43, finish: 'stop', reuse: 'none',
      vramUsed: 22206537728, temp: 36, power: 25.1, util: 14,
      ctxUsed: 54,
      models: [
        { id: 'qwen4-35b-a3b', name: 'Qwen4-35B-A3B · UD-IQ4_XS',
          path: 'C:/models/your-model/your-model-00001-of-00002.gguf',
          gguf_bytes: 34359738368, shards: 2, heretic: false,
          drafters: [{ kind: 'dflash2', path: 'C:/models/your-drafter' }] },
        { id: 'qwen4-35b-a3b', name: 'Qwen4-35B-A3B · UD-IQ4_XS',
          path: 'C:/models/your-model/your-model-00001-of-00002.gguf',
          gguf_bytes: 34359738368, shards: 2, heretic: false,
          drafters: [{ kind: 'dflash2', path: 'C:/models/your-drafter' }] }
      ],
      profiles: [
        { id: 'p-qwen4-262k', name: 'Qwen4 262K DFlash2', updated: '2026-12-14T09:12:00', config: null },
        { id: 'p-compact-32k', name: 'Compact 32K', updated: '2026-12-13T21:40:00', config: null }
      ],
      config: {
        id: 'default', name: 'Qwen4 262K DFlash2',
        model_path: 'C:/models/your-model/your-model-00001-of-00002.gguf',
        drafter: 'dflash2', drafter_path: 'C:/models/your-drafter',
        quant: { kv: 'seal2', dense: 'int8' }, ctx: 262144,
        host: '127.0.0.1', port: 8014, embed_host: true, kv_grow: true,
        vram_budget: '22gb', vision: 'auto', device: 0, log_level: 'INFO',
        api_key: null, extra_args: ['--prefill-chunk 2048', '--min-confidence 0.8'],
        auto_open_dashboard: true, minimize_launcher: true
      }
    };

    const MAX_ROWS = 50;
    /* mirrors the shape LOGWATCH.snapshot() returns from server.py */
    const FLAGS = {
      decode_graph: true, spec_graph: true, l2_hints: true,
      prefill_gemm_pin: false, sliding_l2_split: true, moe_mma: true, kv_format: 'seal2'
    };
    const LOGSTATS = {
      last: {
        id: 'chatcmpl-057f9237e1662be701cd33da58638353',
        prompt_tokens: 30, generated_tokens: 25, finish: 'stop',
        queued_s: 0.001, ttft_s: 0.493, tok_s: 187.1, prefill_s: 0.4926, decode_s: 0.1077,
        total_s: 0.601, accept: 3.6, tokens_per_round: 3.6, rounds: 7,
        reuse: 'none', reused: 0, kv_format: 'seal2', ts: '2026-12-14T11:00:12'
      },
      flags: FLAGS,
      count: 12, errors: 0, warns: 2,
      lines: 1240, log_file: 'logs/engine-20261214-105422.log',
      parsed_by_logparse: 96,
      banner: { model: 'qwen4-35b-a3b', ready_s: 11.3, block: 8, ring: 2048 }
    };
    const DENSE_MAP = 'wproj0-2:q5_k,wproj3:q8_0,wproj4-6:q5_k,wproj7:q8_0,wproj8-10:q5_k,' +
      'wproj11:q8_0,wproj12-14:q5_k,wproj15:q8_0,wproj16-18:q5_k,wproj19:q8_0,' +
      'wproj20-22:q5_k,wproj23:q8_0,wproj24-26:q5_k,wproj27:q8_0,wproj28-30:q5_k,' +
      'wproj31:q8_0,wproj32-34:q5_k,wproj35:q8_0,wproj36-38:q5_k,wproj39:q8_0,' +
      'wo0-39:q8_0,head:q6_k,embed:q5_k';

    function seedHistory() {
      const rows = [];
      /* keep the seeded rows inside the mock engine's own uptime window */
      const t0 = M.startedAt + 1200;
      for (let i = 0; i < MAX_ROWS; i++) {
        /* decode is centred on the captured 187.1 tok/s so the session mean lands there */
        const decode = 187.1 + (((i * 71) % 90) - 45) * 0.8;
        const ttft = 0.28 + ((i * 13) % 40) / 100;
        const prompt = 18 + ((i * 37) % 260);
        const gen = 40 + ((i * 53) % 420);
        rows.push({
          seq: i + 1,
          ts: Math.round((t0 + i * 800) / 1000),
          prompt_tokens: prompt,
          generated_tokens: gen,
          ttft_s: +ttft.toFixed(3),
          prefill_tok_s: +(prompt / ttft).toFixed(1),
          decode_tok_s: +decode.toFixed(1),
          duration_s: +(ttft + gen / decode).toFixed(2),
          tokens_per_round: +(3.2 + ((i * 17) % 10) / 12).toFixed(2),
          finish: i % 11 === 0 ? 'length' : 'stop'
        });
      }
      return rows.reverse();
    }

    function sessionOf(rows) {
      const dec = rows.map((r) => r.decode_tok_s).sort((a, b) => a - b);
      const tt = rows.map((r) => r.ttft_s).sort((a, b) => a - b);
      const avg = (a) => a.reduce((x, y) => x + y, 0) / (a.length || 1);
      const q = (a, p) => (a.length ? a[Math.min(a.length - 1, Math.max(0, Math.round((a.length - 1) * p)))] : NaN);
      return {
        requests: rows.length,
        prompt_tokens: rows.reduce((a, r) => a + r.prompt_tokens, 0),
        generated_tokens: rows.reduce((a, r) => a + r.generated_tokens, 0),
        total_s: +rows.reduce((a, r) => a + r.duration_s, 0).toFixed(1),
        decode_avg: +avg(dec).toFixed(1),
        decode_p50: +q(dec, 0.5).toFixed(1),
        decode_p95: +q(dec, 0.95).toFixed(1),
        ttft_avg: +avg(tt).toFixed(3),
        ttft_p50: +q(tt, 0.5).toFixed(3),
        ttft_p95: +q(tt, 0.95).toFixed(3),
        tokens_per_round_avg: 3.6
      };
    }

    M.history = seedHistory();
    M.session = sessionOf(M.history);

    const LOG_POOL = [
      ['info', 'sfumato - seppia v0.6.4  ready in 11.3 s'],
      ['info', 'model      qwen4-35b-a3b | dense=int8 expert=iq4_xs/q4_k | kv seal2'],
      ['info', 'gpu        RTX 3090 (sm_86, 24.0 GB) | 262,144 tok'],
      ['info', 'drafter    DFlash2 drafter | parking 7.2 GB'],
      ['info', 'dflash2: loaded 5 layers, block=8, ring=2048, format=int8, draft_ws=0.73 MiB, commit_ws=46.00 MiB, scratch=46.00 MiB, heap=446.6 MiB'],
      ['info', 'listen     http://127.0.0.1:8014'],
      ['info', 'start id=chatcmpl-447e7efdfcc63ce333d6d93c778d82de prompt=28'],
      ['info', 'chat id=chatcmpl-447e7efdfcc63ce333d6d93c778d82de prompt=28 completion=21 finish=stop queued_s=0.000 ttft_s=0.619 tok_s=280.7'],
      ['warn', 'kv-grow: reserved 0 MiB, growing on demand (seal2, 3.08 KB/token)'],
      ['info', 'start id=chatcmpl-057f9237e1662be701cd33da58638353 prompt=30'],
      ['info', 'chat id=chatcmpl-057f9237e1662be701cd33da58638353 prompt=30 completion=25 finish=cancelled queued_s=0.001 ttft_s=0.493 tok_s=187.1'],
      ['info', 'draft id=dflash2 rounds=7 accepted=17 tokens_per_round=3.43 min_confidence=0.8'],
      ['error', 'vision: mmproj sidecar not found for this checkpoint — text only'],
      ['info', 'embed-host: 1.42 GiB BF16 embedding table pinned in host RAM']
    ];

    function mockLog(n) {
      M.seq += 1;
      const [level, msg] = LOG_POOL[(M.seq + n) % LOG_POOL.length];
      const d = new Date();
      const time = d.toTimeString().slice(0, 8) + '.' + String(d.getMilliseconds()).padStart(3, '0');
      const rid = () => Math.random().toString(16).slice(2, 12) + Math.random().toString(16).slice(2, 12);
      const line = { seq: M.seq, time, level, msg: msg.replace(/chatcmpl-[0-9a-f]+/g, () => 'chatcmpl-' + rid()) };
      M.logs.push(line);
      if (M.logs.length > 400) M.logs.shift();
      return line;
    }
    for (let i = 0; i < 26; i++) mockLog(i);

    function jitter(base, amp) { return base + (Math.random() - 0.5) * 2 * amp; }

    function state() {
      const now = Date.now();
      if (M.readyAt && now >= M.readyAt) { M.readyAt = 0; M.ready = true; }
      const running = M.running;
      M.phase++;
      if (running) {
        M.vramUsed = Math.max(18000000000, Math.min(25200000000, jitter(M.vramUsed, 40000000)));
        M.temp = Math.max(30, Math.min(78, jitter(M.temp, 0.7)));
        M.power = Math.max(18, Math.min(345, jitter(M.power, 3)));
        M.util = Math.max(0, Math.min(100, Math.round(M.busy ? jitter(96, 4) : jitter(14, 6))));
        M.decode = Math.max(40, jitter(M.busy ? 246 : 187.1, 9));
        M.prefill = Math.max(20, jitter(60.9, 2.2));
      }
      if (!M.busy && running && M.phase % 6 === 0) mockLog(M.phase);
      return {
        engine: {
          running, pid: running ? 24680 : 0, port: M.config.port, ready: running && M.ready,
          busy: M.busy, model: M.model, model_path: M.config.model_path,
          quant: 'dense=int8 expert=iq4_xs/q4_k kv=' + M.config.quant.kv,
          ctx: M.config.ctx, drafter: M.config.drafter,
          started_at: new Date(M.startedAt).toISOString().slice(0, 19),
          uptime_s: running ? (now - M.startedAt) / 1000 : 0,
          ready_s: running ? M.readyS : null,
          last_error: null,
          /* CONTRACT-2 additions */
          precision: 'dense=int8 expert=iq4_xs/q4_k kv=' + M.config.quant.kv,
          dense_map: DENSE_MAP,
          cc: 86, sms: 82,
          prefill_chunk: 2048, min_confidence: 0.8,
          has_vision: true, edit: 'none', profile: '3090',
          max_model_len: M.config.ctx,
          modalities: ['text', 'image']
        },
        drafter: {
          kind: 'dflash2', layers: 5, block: 8, ring: 2048, format: 'int8',
          draft_ws_mib: 0.73, commit_ws_mib: 46.0, scratch_mib: 46.0, heap_mib: 446.6,
          min_confidence: 0.8
        },
        session: Object.assign({}, M.session, {
          started_at: new Date(M.startedAt).toISOString().slice(0, 19)
        }),
        history: M.history,
        logstats: LOGSTATS,
        gpu: {
          name: 'NVIDIA GeForce RTX 3090', vram_used_bytes: running ? Math.round(M.vramUsed) : 842006528,
          vram_total_bytes: 25769279488, util_pct: running ? M.util : 0,
          temp_c: running ? Math.round(M.temp) : 31, power_w: running ? +M.power.toFixed(1) : 18.4,
          power_limit_w: 350.0,
          /* nvidia-smi extended block */
          cc: 86, sms: 82,
          clocks_sm_mhz: running ? (M.busy ? 1470 : 210) : 210,
          clocks_mem_mhz: 9751, fan_pct: running ? (M.busy ? 58 : 32) : 30,
          throttle: M.busy ? 'sw_power_cap' : 'gpu_idle',
          throttle_reasons: M.busy ? ['sw_power_cap'] : ['gpu_idle'],
          pcie_gen: 4, pcie_width: 16, pcie_gen_max: 4, pcie_width_max: 16,
          procs: running
            ? [{ pid: 24680, name: 'C:/seppia/win/bin/seppia.exe', vram_mib: 21178 },
               { pid: 21432, name: 'C:/Windows/SystemApps/explorer.exe', vram_mib: 214 }]
            : []
        },
        system: {
          cpu_name: 'AMD Ryzen 9 7900X 12-Core Processor', cpu_pct: M.busy ? 41.6 : 12.8,
          ram_used_bytes: 20869021696, ram_total_bytes: 34263076864,
          swap_used_bytes: 0, swap_total_bytes: 0
        },
        kv: {
          format: M.config.quant.kv, bytes: running ? 25231360 : 0,
          used_tokens: running ? M.ctxUsed : 0, max_tokens: M.config.ctx,
          grow_mapped_tokens: 16384, grow_mapped_total_tokens: M.config.ctx,
          grow_mapped_bytes: 125829120, grow_budget_bytes: 891289600
        },
        last_request: {
          prompt_tokens: M.prompt, generated_tokens: running ? M.generated : 0,
          ttft_s: M.ttft, prefill_tok_s: running ? +M.prefill.toFixed(1) : 0,
          decode_tok_s: running ? +M.decode.toFixed(1) : 0, decode_s: 0.108,
          spec_rounds: M.rounds, spec_accepted_tokens: M.accepted,
          spec_tokens_per_round: M.tpr, reuse: M.reuse, finish: M.finish,
          reused_tokens: 0
        },
        parking: {
          host: {
            slots_used: running ? 3 : 0,
            used_bytes: running ? 5583457484 : 0,
            budget_bytes: 7738500096
          },
          disk: null
        },
        queue: { running: M.busy, waiting: 0, max_queue: 4 },
        live: { phase: !running ? 'unloaded' : (M.busy ? 'generating' : 'idle'), running: running, ready: running, busy: M.busy, queued: 0 },
        activity: [
          { seq: 3, ts: new Date(Date.now() - 4000).toISOString(), turn: 'a1b2c3', kind: 'done', finish: 'stop', prompt_tokens: 128, generated_tokens: 96, ttft_s: 0.42, decode_tok_s: 58.3, prefill_tok_s: 412.7, tokens_per_round: 2.4, reused: 64 },
          { seq: 2, ts: new Date(Date.now() - 5000).toISOString(), turn: 'a1b2c3', kind: 'reply' },
          { seq: 1, ts: new Date(Date.now() - 6000).toISOString(), turn: 'a1b2c3', kind: 'thought' }
        ],
        config: M.config,
        profiles_count: M.profiles.length
      };
    }

    function json(obj, status) {
      return new Response(JSON.stringify(obj), { status: status || 200, headers: { 'Content-Type': 'application/json' } });
    }

    function chatStream(body) {
      const reply = ('Seppia is the local inference engine behind this suite. It serves one GGUF ' +
        'checkpoint at a time and exposes an OpenAI-compatible surface at /v1.\n\n' +
        'On this machine the engine is loaded at ' + (body.max_tokens || 512) + ' max tokens with a ' +
        'seal2 KV cache, so a 262k context costs roughly 0.8 GB. Speeds you see on the dashboard ' +
        'come from /api/state → last_request, not from the stream itself.');
      const thinking = ('The user asked a plain question about the suite. Keep the answer short, ' +
        'mention the engine surface and the KV cache, and do not invent telemetry.');
      const chunks = [];
      const push = (o) => chunks.push('data: ' + JSON.stringify(o) + '\n\n');
      const id = 'chatcmpl-mock' + (++M.chatN);
      const model = M.model;
      push({ id, object: 'chat.completion.chunk', created: Math.floor(Date.now() / 1000), model, system_fingerprint: null,
        choices: [{ index: 0, delta: { role: 'assistant', content: '' }, logprobs: null, finish_reason: null }], usage: null });
      const words = thinking.split(' ');
      const tStep = Math.max(2, Math.ceil(words.length / 5));
      for (let i = 0; i < words.length; i += tStep) {
        push({ id, object: 'chat.completion.chunk', created: Math.floor(Date.now() / 1000), model, system_fingerprint: null,
          choices: [{ index: 0, delta: { reasoning_content: words.slice(i, i + tStep).join(' ') + ' ' }, logprobs: null, finish_reason: null }],
          usage: null, x_completion_tokens: i + 1 });
      }
      const parts = reply.split(' ');
      const cStep = Math.max(2, Math.ceil(parts.length / 10));
      let n = 0;
      for (let i = 0; i < parts.length; i += cStep) {
        const slice = parts.slice(i, i + cStep);
        n += slice.length;
        push({ id, object: 'chat.completion.chunk', created: Math.floor(Date.now() / 1000), model, system_fingerprint: null,
          choices: [{ index: 0, delta: { content: slice.join(' ') + (i + cStep < parts.length ? ' ' : '') }, logprobs: null, finish_reason: null }],
          usage: null, x_completion_tokens: n + 24 });
      }
      push({ id, object: 'chat.completion.chunk', created: Math.floor(Date.now() / 1000), model, system_fingerprint: null,
        choices: [{ index: 0, delta: {}, logprobs: null, finish_reason: 'stop' }], usage: null });
      push({ id, object: 'chat.completion.chunk', created: Math.floor(Date.now() / 1000), model, system_fingerprint: null,
        choices: [], usage: { prompt_tokens: 31, completion_tokens: 61, total_tokens: 92,
          prompt_tokens_details: { cached_tokens: 0 }, completion_tokens_details: { reasoning_tokens: 27 } } });
      chunks.push('data: [DONE]\n\n');

      let aborted = false;
      const stream = new ReadableStream({
        async start(controller) {
          const onAbort = () => { aborted = true; M.busy = false; try { controller.close(); } catch (e) {} };
          if (body && body.signal) body.signal.addEventListener('abort', onAbort);
          for (const c of chunks) {
            if (aborted) return;
            controller.enqueue(enc.encode(c));
            await sleep(55);
          }
          if (aborted) return;
          controller.close();
          M.busy = false;
          M.decode = 187.1; M.prefill = 60.9; M.prompt = 31; M.generated = 61;
          M.ttft = 0.493; M.rounds = 11; M.accepted = 38; M.tpr = 3.45;
          M.finish = 'stop'; M.ctxUsed = 92;
        }
      });
      return new Response(stream, { status: 200, headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' } });
    }

    window.fetch = async function (input, init) {
      const opts = init || {};
      const url = typeof input === 'string' ? input : (input && input.url) || '';
      const method = String(opts.method || (input && input.method) || 'GET').toUpperCase();
      const p = new URL(url, location.href).pathname;

      if (p === '/api/state' && method === 'GET') return json(state());
      if (p === '/api/models' && method === 'GET') return json({ models: M.models });
      if (p === '/api/config' && method === 'GET') return json(M.config);
      if (p === '/api/config' && method === 'PUT') {
        try { M.config = Object.assign({}, M.config, JSON.parse(opts.body || '{}')); } catch (e) {}
        return json(M.config);
      }
      if (p === '/api/profiles' && method === 'GET') {
        return json({ profiles: M.profiles.map((x) => Object.assign({}, x, { config: x.config || Object.assign({}, M.config, { name: x.name }) })) });
      }
      if (p === '/api/profiles' && method === 'POST') {
        let body = {}; try { body = JSON.parse(opts.body || '{}'); } catch (e) {}
        const id = 'p-' + Date.now().toString(36);
        M.profiles.push({ id, name: body.name || 'Profile', updated: new Date().toISOString().slice(0, 19), config: body.config || M.config });
        return json({ id });
      }
      if (p.startsWith('/api/profiles/') && method === 'DELETE') {
        const id = p.slice('/api/profiles/'.length);
        M.profiles = M.profiles.filter((x) => x.id !== id);
        return json({ ok: true });
      }
      if (p === '/api/logs' && method === 'GET') {
        if (M.running && M.phase % 2 === 0) mockLog(M.phase);
        return json({ lines: M.logs });
      }
      if (p === '/api/gpu' && method === 'GET') {
        const s = state();
        return json({ name: s.gpu.name, vram_used_mib: Math.round(gib(s.gpu.vram_used_bytes) * 1024),
          vram_total_mib: Math.round(gib(s.gpu.vram_total_bytes) * 1024), util_pct: s.gpu.util_pct,
          temp_c: s.gpu.temp_c, power_w: s.gpu.power_w });
      }
      if (p === '/api/metrics' && method === 'GET') {
        return json({ tps_decode: +M.decode.toFixed(1), tps_prefill: +M.prefill.toFixed(1),
          accept: null, drafted: M.rounds * 7, accepted: M.accepted });
      }
      if (p === '/api/engine/start' && method === 'POST') {
        M.running = true; M.ready = false; M.readyAt = Date.now() + 3200; M.startedAt = Date.now();
        M.seq = 0; M.logs = [];
        mockLog(0); mockLog(1); mockLog(2);
        return json({ ok: true, pid: 24680, port: M.config.port });
      }
      if (p === '/api/engine/stop' && method === 'POST') {
        M.running = false; M.ready = false; M.busy = false; M.readyAt = 0;
        M.logs = [];
        return json({ ok: true });
      }
      if (p === '/api/engine/restart' && method === 'POST') {
        M.running = true; M.ready = false; M.readyAt = Date.now() + 3200; M.startedAt = Date.now();
        M.seq = 0; M.logs = []; mockLog(0);
        return json({ ok: true, pid: 24681, port: M.config.port });
      }
      if (p === '/api/chat' && method === 'POST') {
        let body = {}; try { body = JSON.parse(opts.body || '{}'); } catch (e) {}
        body.signal = opts.signal;
        M.busy = true;
        return chatStream(body);
      }
      return realFetch(input, init);
    };
    console.info('[seppia] mock mode active (?mock=1) — all /api/* calls are served from memory. started ' +
      new Date(NOW0).toISOString());
  }

  if (MOCK_ON) installMock();

  /* -------------------------------------------------------------- render: state */

  function renderState(st) {
    STATE = st;
    const e = st.engine || {}, gpu = st.gpu || {}, kv = st.kv || {}, lr = st.last_request || {};
    const park = st.parking || {}, q = st.queue || {};

    /* status pill */
    const pill = $('#statusPill'), pillText = $('#statusPillText');
    if (!e.running) { pill.dataset.state = 'off'; textOf(pillText, 'offline'); }
    else if (!e.ready) { pill.dataset.state = 'busy'; textOf(pillText, 'starting…'); }
    else if (e.busy || q.running) { pill.dataset.state = 'busy'; textOf(pillText, 'busy'); }
    else { pill.dataset.state = 'ok'; textOf(pillText, 'ready'); }

    /* engine UI quick link */
    const link = $('#engineLink');
    if (e.port) link.href = 'http://127.0.0.1:' + e.port + '/';

    /* KPI tiles */
    textOf($('#kDecode'), lr.decode_tok_s ? nf(lr.decode_tok_s, 1) : '—');
    textOf($('#kDecodeFoot'), lr.generated_tokens
      ? ni(lr.generated_tokens) + ' tok in ' + nf(lr.decode_s, 3) + ' s'
      : 'waiting for a sample');

    textOf($('#kPrefill'), lr.prefill_tok_s ? nf(lr.prefill_tok_s, 1) : '—');
    textOf($('#kPrefillFoot'), lr.prompt_tokens
      ? ni(lr.prompt_tokens) + ' prompt tok · ttft ' + nf(lr.ttft_s, 2) + ' s'
      : 'waiting for a sample');

    const vramUsed = gib(gpu.vram_used_bytes), vramTotal = gib(gpu.vram_total_bytes);
    const vramPct = isFinite(vramUsed) && isFinite(vramTotal) && vramTotal ? (vramUsed / vramTotal) * 100 : NaN;
    textOf($('#kVram'), isFinite(vramUsed) ? nf(vramUsed, 1) : '—');
    textOf($('#kVramTotal'), isFinite(vramTotal) ? '/ ' + nf(vramTotal, 1) + ' GiB' : 'GiB');
    setMeter($('#kVramBar'), vramPct);
    textOf($('#kVramFoot'), isFinite(vramPct) ? nf(vramPct, 0) + '% of ' + nf(vramTotal, 1) + ' GiB' : 'no GPU sample');

    const ctxUsed = nr(kv.used_tokens), ctxMax = nr(kv.max_tokens);
    const ctxPct = isFinite(ctxUsed) && isFinite(ctxMax) && ctxMax ? (ctxUsed / ctxMax) * 100 : NaN;
    textOf($('#kCtx'), isFinite(ctxUsed) ? ni(ctxUsed) : '—');
    textOf($('#kCtxMax'), isFinite(ctxMax) ? '/ ' + ni(ctxMax) : 'tok');
    setMeter($('#kCtxBar'), ctxPct);
    textOf($('#kCtxFoot'), isFinite(ctxPct)
      ? (kv.format ? kv.format + ' · ' : '') + nf(ctxPct, 1) + '% used · ' + (isFinite(gib(kv.bytes)) ? nf(gib(kv.bytes), 2) : '—') + ' GiB'
      : 'no request yet');

    /* model & engine facts */
    const tag = $('#engineTag');
    if (!e.running) { tag.className = 'tag'; textOf(tag, 'stopped'); }
    else if (!e.ready) { tag.className = 'tag warn'; textOf(tag, 'loading'); }
    else { tag.className = 'tag good'; textOf(tag, 'ready'); }

    textOf($('#fModel'), e.model || '—');
    textOf($('#fQuant'), e.quant || '—');
    textOf($('#fDrafter'), drafterOf(st).kind || e.drafter || '—');
    textOf($('#fKv'), kv.format ? kv.format + ' · ' + (isFinite(gib(kv.bytes)) ? nf(gib(kv.bytes), 2) + ' GiB' : 'n/a') : '—');
    textOf($('#fReady'), isFinite(nr(e.ready_s)) ? nf(e.ready_s, 1) + ' s' : '—');
    textOf($('#fUptime'), e.running ? uptime(e.uptime_s) : '—');
    textOf($('#fQueue'), (q.waiting != null ? q.waiting : 0) + ' / ' + (q.max_queue != null ? q.max_queue : '—') + (q.running ? ' · busy' : ' · idle'));
    textOf($('#fListen'), e.port ? '127.0.0.1:' + e.port : '—');

    /* speculative decoding */
    textOf($('#sTpr'), isFinite(nr(lr.spec_tokens_per_round)) && nr(lr.spec_rounds) ? nf(lr.spec_tokens_per_round, 2) : '—');
    textOf($('#sRounds'), isFinite(nr(lr.spec_rounds)) ? ni(lr.spec_rounds) : '—');
    textOf($('#sAccepted'), isFinite(nr(lr.spec_accepted_tokens)) ? ni(lr.spec_accepted_tokens) : '—');
    textOf($('#sDrafter'), drafterOf(st).kind || e.drafter || '—');
    renderSpecChips(st);
    renderKernel(st);

    /* last request */
    textOf($('#rId'), e.pid ? 'pid ' + e.pid : '—');
    textOf($('#rPrompt'), isFinite(nr(lr.prompt_tokens)) ? ni(lr.prompt_tokens) : '—');
    textOf($('#rGenerated'), isFinite(nr(lr.generated_tokens)) ? ni(lr.generated_tokens) : '—');
    textOf($('#rTtft'), isFinite(nr(lr.ttft_s)) ? nf(lr.ttft_s, 2) + ' s' : '—');
    textOf($('#rReuse'), lr.reuse || '—');
    textOf($('#rDecode'), isFinite(nr(lr.decode_tok_s)) ? nf(lr.decode_tok_s, 1) + ' tok/s' : '—');
    textOf($('#rPrefill'), isFinite(nr(lr.prefill_tok_s)) ? nf(lr.prefill_tok_s, 1) + ' tok/s' : '—');
    /* seppia reports finish:"cancelled" on COMPLETED requests — never show it as a status */
    var finEl = $('#rFinish');
    textOf(finEl, (lr.finish && lr.finish !== 'cancelled') ? lr.finish : '—');
    if (finEl) finEl.title = 'seppia reports "cancelled" on successful requests; use the chat usage block for the real finish_reason';
    textOf($('#rReused'), isFinite(nr(lr.reused_tokens)) ? ni(lr.reused_tokens) : '—');

    /* capacity meters */
    textOf($('#mVramText'), isFinite(vramPct) ? nf(vramUsed, 1) + ' / ' + nf(vramTotal, 1) + ' GiB · ' + nf(vramPct, 0) + '%' : '—');
    setMeter($('#mVramBar'), vramPct);
    textOf($('#mCtxText'), isFinite(ctxPct) ? ni(ctxUsed) + ' / ' + ni(ctxMax) + ' · ' + nf(ctxPct, 1) + '%' : '—');
    gauge($('#mCtxBar'), ctxPct, 90, 98);
    const pk = parkingOf(st);
    const hostBytes = gib(pk.used), budget = gib(pk.budget);
    const parkPct = isFinite(hostBytes) && isFinite(budget) && budget ? (hostBytes / budget) * 100 : 0;
    textOf($('#mParkText'), isFinite(budget) ? nf(hostBytes, 2) + ' / ' + nf(budget, 2) + ' GiB · ' + (isFinite(pk.slots) ? pk.slots : 0) + ' slots' : '—');
    gauge($('#mParkBar'), parkPct, 80, 95);

    /* GPU card */
    textOf($('#gName'), gpu.name || '—');
    textOf($('#gUtil'), isFinite(nr(gpu.util_pct)) ? nr(gpu.util_pct) + ' %' : '—');
    textOf($('#gTemp'), isFinite(nr(gpu.temp_c)) ? nr(gpu.temp_c) + ' °C' : '—');
    textOf($('#gPower'), isFinite(nr(gpu.power_w)) ? nf(gpu.power_w, 1) + ' / ' + nf(gpu.power_limit_w, 0) + ' W' : '—');
    const gv = $('#gVram');
    if (gv) {
      gv.textContent = isFinite(nr(gpu.vram_used_bytes)) ? nf(gib(gpu.vram_used_bytes), 1) + ' GiB' : '—';
      gv.title = isFinite(nr(gpu.vram_used_bytes))
        ? Math.round(gpu.vram_used_bytes).toLocaleString('en-US') + ' / ' + Math.round(gpu.vram_total_bytes).toLocaleString('en-US') + ' bytes'
        : '';
    }
    const utilPct = nr(gpu.util_pct);
    textOf($('#gUtilText'), isFinite(utilPct) ? utilPct + ' %' : '—');
    gauge($('#gUtilBar'), utilPct, 90, 99);
    const pw = nr(gpu.power_w), pl = nr(gpu.power_limit_w);
    textOf($('#gPowerText'), isFinite(pw) && isFinite(pl) ? nf(pw, 0) + ' / ' + nf(pl, 0) + ' W' : '—');
    gauge($('#gPowerBar'), isFinite(pw) && isFinite(pl) && pl ? (pw / pl) * 100 : 0, 85, 97);

    /* chat rail engine facts */
    textOf($('#cModel'), e.model || '—');
    textOf($('#cCtx'), isFinite(ctxMax) ? ni(ctxUsed) + ' / ' + ni(ctxMax) : '—');
    textOf($('#cQueue'), (q.waiting != null ? q.waiting : 0) + ' / ' + (q.max_queue != null ? q.max_queue : '—'));
    const ctag = $('#chatEngineTag');
    if (!e.running) { ctag.className = 'tag'; textOf(ctag, 'offline'); }
    else if (!e.ready) { ctag.className = 'tag warn'; textOf(ctag, 'loading'); }
    else { ctag.className = 'tag good'; textOf(ctag, 'ready'); }

    /* last reply facts */
    textOf($('#cDecode'), isFinite(nr(lr.decode_tok_s)) && nr(lr.decode_tok_s) ? nf(lr.decode_tok_s, 1) + ' tok/s' : '—');
    textOf($('#cTokens'), isFinite(nr(lr.generated_tokens)) ? ni(lr.generated_tokens) : '—');
    textOf($('#cTtft'), isFinite(nr(lr.ttft_s)) ? nf(lr.ttft_s, 2) + ' s' : '—');
    textOf($('#cTpr'), isFinite(nr(lr.spec_tokens_per_round)) && nr(lr.spec_rounds) ? nf(lr.spec_tokens_per_round, 2) : '—');
    textOf($('#cFinish'), lr.finish || '—');

    /* history + charts: freeze when the engine is gone instead of collapsing to zero */
    if (e.running) {
      push('tps', lr.decode_tok_s);
      push('pre', lr.prefill_tok_s);
      push('vram', vramUsed);
      push('kv', ctxUsed);
      push('temp', gpu.temp_c);
      push('power', gpu.power_w);
      push('util', gpu.util_pct);
    }
    paintSparks();

    renderTelemetry(st);
    renderLaunch(st);
  }

  /* ------------------------------------------------------ dashboard: spec chips */

  function renderSpecChips(st) {
    const lr = obj(st.last_request), lgs = obj(st.logstats);
    const lg = obj(lgs.last), dr = drafterOf(st);
    const lgv = (k) => (lg[k] != null ? lg[k] : lgs[k]);
    const acceptR = isFinite(nr(lgv('accept'))) ? nr(lgv('accept'))
      : (nr(lr.spec_rounds) ? nr(lr.spec_tokens_per_round) : NaN);
    let acceptRate = nr(lgv('accept_rate'));
    let derived = false;
    if (!isFinite(acceptRate)) {
      /* the engine logs tokens/round, not a rate: derive it from the drafter's block size */
      const block = nr(dr.block);
      if (isFinite(block) && block > 0 && isFinite(acceptR)) {
        acceptRate = (acceptR / block) * 100;
        derived = true;
      }
    }
    const queued = isFinite(nr(lgv('queued_s'))) ? nr(lgv('queued_s')) : nr(lr.queued_s);
    const reuse = lgv('reuse') != null ? lgv('reuse') : lr.reuse;
    const reused = isFinite(nr(lgv('reused'))) ? nr(lgv('reused')) : nr(lr.reused_tokens);

    textOf($('#sAcceptR'), isFinite(acceptR) ? nf(acceptR, 2) : '—');
    textOf($('#sAccept'), isFinite(acceptRate)
      ? nf(acceptRate <= 1 ? acceptRate * 100 : acceptRate, 1) + ' %' : '—');
    textOf($('#sQueued'), isFinite(queued) ? nf(queued, 3) + ' s' : '—');
    textOf($('#sReuse'), dash(reuse));
    textOf($('#sReused'), isFinite(reused) ? ni(reused) + ' tok' : '—');

    const ca = $('#chipAccept'); if (ca) ca.className = 'chip' + (isFinite(acceptR) ? ' good' : '');
    const car = $('#chipAcceptRate');
    if (car) {
      car.className = 'chip' + (isFinite(acceptRate) ? ' good' : '');
      car.title = derived
        ? 'accept ÷ draft block (' + ni(nr(dr.block)) + ') — the log carries tokens/round, not a rate'
        : (isFinite(acceptRate) ? 'acceptance rate reported by the engine log' : 'not exposed by this engine build');
    }
    const cu = $('#chipReuse');
    if (cu) cu.className = 'chip' + (reuse && reuse !== 'none' && reuse !== '—' ? ' good' : '');
    const cq = $('#chipQueued');
    if (cq) cq.className = 'chip' + (isFinite(queued) ? '' : ' partial');
    const cr = $('#chipReused');
    if (cr) cr.className = 'chip' + (isFinite(reused) && reused > 0 ? ' good' : '');
  }

  const KFLAGS = ['decode_graph', 'spec_graph', 'l2_hints', 'prefill_gemm_pin', 'sliding_l2_split', 'moe_mma'];

  function flagOn(v) {
    if (v === true || v === 1) return true;
    if (v === false || v === 0) return false;
    if (typeof v === 'string') {
      const s = v.trim().toLowerCase();
      if (s === 'on' || s === 'yes' || s === 'true' || s === '1' || s === 'enabled' || s === 'active') return true;
      if (s === 'off' || s === 'no' || s === 'false' || s === '0' || s === 'disabled' || s === 'inactive') return false;
    }
    return null;
  }

  function renderKernel(st) {
    const lgs = obj(st.logstats);
    const flags = lgs.flags || lgs.kernels || null;
    const strip = $('#kernelStrip');
    if (!strip) return;
    const cells = strip.children;
    let on = 0, off = 0, unk = 0;
    KFLAGS.forEach((key, i) => {
      const el = cells[i];
      if (!el) return;
      let state = 'unknown', txt = '—';
      if (flags && Object.prototype.hasOwnProperty.call(flags, key)) {
        const b = flagOn(flags[key]);
        if (b === null) { state = 'unknown'; txt = sc(flags[key]); }
        else { state = b ? 'on' : 'off'; txt = b ? 'on' : 'off'; }
      }
      if (state === 'on') on++; else if (state === 'off') off++; else unk++;
      if (el.dataset.state !== state) el.dataset.state = state;
      textOf(el.querySelector('b'), txt);
    });
    const tag = $('#kernelTag');
    if (tag) {
      if (!flags) {
        tag.className = 'tag';
        textOf(tag, 'unknown');
        tag.title = 'no kernel-flag line parsed yet (needs log_level DEBUG)';
      } else {
        tag.className = 'tag' + (off ? '' : ' good');
        textOf(tag, on + ' on · ' + off + ' off' + (unk ? ' · ' + unk + ' ?' : ''));
        tag.title = '';
      }
    }
    textOf($('#kernelSrc'), flags ? Object.keys(flags).length + ' flags' : 'logstats.flags');
  }

  /* --------------------------------------------------------------- telemetry */

  let HIST_SIG = null, HIST_JSON = [];
  let PROC_SIG = null, THR_SIG = null, LG_SIG = null;

  function finishBadge(f) {
    const k = String(f == null ? '' : f).toLowerCase();
    if (k === 'length') return '<span class="req-badge max">length</span>';
    if (k === 'error' || k === 'failed') return '<span class="req-badge error">error</span>';
    if (k === 'cancelled' || k === 'canceled') return '<span class="req-badge stopped">cancelled</span>';
    if (k === 'stop') return '<span class="req-badge done">stop</span>';
    return '<span class="req-badge">' + esc(k || '—') + '</span>';
  }

  function renderHistory(rows, st) {
    const tbody = $('#histBody');
    if (!tbody) return;
    const count = $('#histCount');
    if (count) {
      count.className = 'tag' + (rows.length ? ' good' : '');
      textOf(count, rows.length + ' row' + (rows.length === 1 ? '' : 's'));
    }
    const sig = JSON.stringify(rows);
    if (sig === HIST_SIG) return;
    HIST_SIG = sig;
    HIST_JSON = rows;
    if (!rows.length) {
      tbody.innerHTML = '<tr class="empty-row"><td colspan="9">no completed requests in this session</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map((r, i) => {
      const tpr = nr(r.tokens_per_round);
      /* prefill throughput: prefer the server-computed value, else derive from prompt tokens /
         prefill seconds; show — when neither is available (never invent a number). */
      let pf = nr(r.prefill_tok_s);
      if (!isFinite(pf) && isFinite(nr(r.prompt_tokens)) && isFinite(nr(r.prefill_s)) && nr(r.prefill_s) > 0) {
        pf = nr(r.prompt_tokens) / nr(r.prefill_s);
      }
      /* SEQ: server-assigned log sequence number when present, else position in the
         newest-first list (1 = oldest visible request). */
      const seq = isFinite(nr(r.seq)) ? nr(r.seq) : rows.length - i;
      /* TIME: real timestamp when present; otherwise an honest elapsed estimate
         (duration_s, else ttft + gen/decode) as a tooltip — never a fabricated clock time. */
      let tmTitle = '';
      if (r.ts == null || r.ts === '') {
        let est = nr(r.duration_s);
        if (!isFinite(est)) {
          const tt = nr(r.ttft_s), gn = nr(r.generated_tokens), dc = nr(r.decode_tok_s);
          if (isFinite(tt) && isFinite(gn) && isFinite(dc) && dc > 0) est = tt + gn / dc;
        }
        if (isFinite(est)) tmTitle = ' title="~' + nf(est, 1) + ' s elapsed (estimated)"';
      }
      return '<tr>' +
        '<td class="c-seq">' + esc(ni(seq)) + '</td>' +
        '<td class="c-tm"' + tmTitle + '>' + esc(clockOf(r.ts)) + '</td>' +
        '<td class="num">' + (isFinite(nr(r.prompt_tokens)) ? ni(r.prompt_tokens) : '—') + '</td>' +
        '<td class="num">' + (isFinite(nr(r.generated_tokens)) ? ni(r.generated_tokens) : '—') + '</td>' +
        '<td class="num">' + (isFinite(nr(r.decode_tok_s)) ? nf(r.decode_tok_s, 1) : '—') + '</td>' +
        '<td class="num">' + (isFinite(pf) ? nf(pf, 1) : '—') + '</td>' +
        '<td class="num">' + (isFinite(nr(r.ttft_s)) ? nf(r.ttft_s, 2) + ' s' : '—') + '</td>' +
        '<td class="num">' + (isFinite(tpr) && tpr ? nf(tpr, 2) : '—') + '</td>' +
        '<td>' + finishBadge(r.finish) + '</td>' +
        '</tr>';
    }).join('');
  }

  const IDLE_REASONS = { gpu_idle: 1, none: 1, not_active: 1, '0x0': 1, '': 1 };
  const notIdle = (r) => !IDLE_REASONS[String(r).trim().toLowerCase().replace(/\s+/g, '_')];

  function renderThrottle(th, reasons) {
    const box = $('#gxThrottle');
    if (!box) return;
    let list = [], known = false;
    if (Array.isArray(reasons) && reasons.length) { known = true; list = reasons.filter(notIdle); }
    else if (Array.isArray(th)) { known = true; list = th.filter(notIdle); }
    else if (typeof th === 'string' && th.trim()) {
      known = !/^(unknown|n\/a|null)$/i.test(th.trim());
      list = th.split(/[|,]/).map((x) => x.trim()).filter(Boolean).filter(notIdle);
    } else if (th && typeof th === 'object') { known = true; list = Object.keys(th).filter((k) => th[k]); }

    const sig = JSON.stringify([list, known]);
    if (sig === THR_SIG) return;
    THR_SIG = sig;
    if (!known) {
      box.innerHTML = '<span class="chip" title="nvidia-smi did not report throttle reasons on this driver">' +
        '<span class="k">state</span><b>—</b></span>';
      return;
    }
    if (!list.length) {
      box.innerHTML = '<span class="chip good"><span class="k">state</span><b>none</b></span>';
      return;
    }
    box.innerHTML = list.map((r) =>
      '<span class="chip bad"><span class="k">throttle</span><b>' +
      esc(String(r).replace(/_/g, ' ')) + '</b></span>').join('');
  }

  function renderProcs(list) {
    const tbody = $('#gxProcs');
    if (!tbody) return;
    const all = Array.isArray(list) ? list : [];
    /* WDDM reports every desktop process with a null VRAM figure instead of true per-process
       numbers, so listing them all is pure noise. Keep the engine plus anything that really
       holds VRAM; when the driver hides VRAM entirely, say so instead of pretending. */
    const withVram = all.filter((r) => isFinite(nr(r.vram_mib)));
    const rows = (withVram.length ? all.filter((r) => isFinite(nr(r.vram_mib)) || r.engine)
                                  : all.filter((r) => r.engine))
      .sort((a, b) => (b.engine ? 1 : 0) - (a.engine ? 1 : 0) || nr(b.vram_mib) - nr(a.vram_mib));
    const total = rows.reduce((a, r) => a + (isFinite(nr(r.vram_mib)) ? nr(r.vram_mib) : 0), 0);
    const tag = $('#gxProcTag');
    if (tag) {
      tag.className = 'tag' + (rows.length ? ' good' : '');
      textOf(tag, rows.length ? (total ? rows.length + ' · ' + ni(total) + ' MiB' : 'driver reports no VRAM')
                             : 'none');
      tag.title = withVram.length ? '' : 'this driver (WDDM) does not expose per-process VRAM';
    }
    const sig = JSON.stringify(rows);
    if (sig === PROC_SIG) return;
    PROC_SIG = sig;
    if (!rows.length) {
      tbody.innerHTML = '<tr class="empty-row"><td colspan="3">no compute processes reported</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map((r) => {
      const name = String(r.name == null ? '—' : r.name).split(/[\\/]/).pop();
      const no = rows.every((x) => !isFinite(nr(x.vram_mib)));
      return '<tr' + (r.engine ? ' class="is-engine"' : '') + '>' +
        '<td class="c-pid">' + esc(isFinite(nr(r.pid)) ? sc(r.pid, 0) : '—') + '</td>' +
        '<td class="c-name" title="' + esc(r.name == null ? '' : r.name) + '">' + esc(name) +
        (r.engine ? ' <span class="req-badge">engine</span>' : '') + '</td>' +
        '<td class="num">' + (no ? '—' : (isFinite(nr(r.vram_mib)) ? ni(r.vram_mib) + ' MiB' : '—')) + '</td>' +
        '</tr>';
    }).join('') +
      (rows.some((r) => isFinite(nr(r.vram_mib)))
        ? '<tr class="total-row"><td></td><td class="c-name">total</td><td class="num">' + ni(total) + ' MiB</td></tr>'
        : '');
  }

  function renderLogTelemetry(lgs) {
    /* the parser keeps the newest per-request row in logstats.last; older backends spread
       the same keys at the top level, so accept both */
    const last = obj(lgs.last);
    const v = (k) => (last[k] != null ? last[k] : lgs[k]);
    const chips = {
      accept: ['#lgAccept', v('accept')],
      accept_rate: ['#lgAcceptRate', v('accept_rate')],
      reuse: ['#lgReuse', v('reuse')],
      reused: ['#lgPark', v('reused')],
      rounds: ['#lgRounds', v('rounds')],
      queued_s: ['#lgQueued', v('queued_s')]
    };
    Object.keys(chips).forEach((k) => {
      const [sel, val] = chips[k];
      const el = $(sel);
      if (!el) return;
      const has = val != null && val !== '';
      el.textContent = has ? sc(val) : '—';
      const chip = el.parentElement;
      if (chip) chip.className = 'chip' + (has ? (val === 'none' || val === false ? '' : ' good') : '');
    });
    const elRate = $('#lgAcceptRate');
    if (elRate && elRate.parentElement) {
      elRate.parentElement.title = v('accept_rate') == null
        ? 'the engine log does not carry an acceptance rate' : '';
    }

    const n = nr(lgs.count);
    const tag = $('#lgTag');
    if (tag) {
      tag.className = 'tag' + (isFinite(n) && n > 0 ? ' good' : '');
      textOf(tag, isFinite(n) && n > 0 ? ni(n) + ' parsed' : (last.ts || lgs.last ? 'no row' : 'empty'));
      tag.title = isFinite(nr(lgs.errors)) && nr(lgs.errors) > 0 ? ni(lgs.errors) + ' error lines' : '';
    }

    /* Show the per-request numbers, not the parser's plumbing: banner/log_file/id/ts are
       metadata, and nested objects wreck a fact list. New scalar keys the parser adds still
       show up (verbatim), so the card grows with the parser instead of hiding data. */
    const plumbing = { banner: 1, log_file: 1, parsed_by_logparse: 1, lines: 1, count: 1, errors: 1,
      warns: 1, last: 1, flags: 1, kernels: 1, id: 1, ts: 1, engine: 1 };
    const shown = {};
    Object.keys(chips).forEach((k) => { shown[k] = 1; });
    const rest = {};
    const take = (k, val) => {
      if (plumbing[k] || shown[k]) return;
      if (val == null || typeof val === 'object' || typeof val === 'function') return;
      rest[k] = val;
    };
    Object.keys(last).forEach((k) => take(k, last[k]));
    Object.keys(lgs).forEach((k) => take(k, lgs[k]));
    const src = lgs.log_file ? String(lgs.log_file).split(/[\\/]/).pop() : null;
    if (src) rest.source = src;
    if (lgs.lines != null) rest.log_lines = lgs.lines;

    const sig = JSON.stringify(rest);
    if (sig === LG_SIG) return;
    LG_SIG = sig;
    const dl = $('#lgFacts');
    if (!dl) return;
    const keys = Object.keys(rest).sort();
    if (!keys.length) {
      dl.innerHTML = '<div class="fact"><dt>logstats</dt><dd class="na" title="no per-request log line parsed yet">not parsed</dd></div>';
      return;
    }
    dl.innerHTML = keys.map((k) => {
      const raw = rest[k];
      let val;
      if (raw && typeof raw === 'object') {
        const js = JSON.stringify(raw);
        val = js.length > 46 ? js.slice(0, 44) + '…' : js;
      } else {
        val = sc(raw);
      }
      const title = raw && typeof raw === 'object' ? esc(JSON.stringify(raw)) : '';
      return '<div class="fact"><dt>' + esc(k) + '</dt><dd class="mono"' +
        (title ? ' title="' + title + '"' : '') + '>' + esc(val) + '</dd></div>';
    }).join('');
  }

  /* ------------------------------------------- Strata-style model state */

  /* rated link is the headline; the live link only differs when NVML downclocks at idle */
  function pcieLinkText(nv) {
    const gMax = nr(nv.pcie_gen_max), wMax = nr(nv.pcie_width_max);
    const gCur = nr(nv.pcie_gen), wCur = nr(nv.pcie_width);
    if (isFinite(gMax) && isFinite(wMax)) {
      let txt = 'Gen' + gMax + ' ×' + wMax;
      if (isFinite(gCur) && (gCur < gMax || wCur < wMax)) txt += ' (cur Gen' + gCur + ' ×' + wCur + ')';
      return txt;
    }
    if (isFinite(gCur) && isFinite(wCur)) return 'Gen' + gCur + ' ×' + wCur;
    return '—';
  }

  function renderModelState(st) {
    const e = obj(st.engine), gpu = obj(st.gpu);
    const nv = st.nvidia && Object.keys(obj(st.nvidia)).length ? obj(st.nvidia) : gpu;
    const sys = obj(st.system), kv = obj(st.kv), lr = obj(st.last_request);
    const live = obj(st.live);

    let phase = live.phase;                       // server-derived when present
    if (!phase) {
      if (e.last_error) phase = 'error';
      else if (!e.running) phase = 'unloaded';
      else if (!e.ready) phase = 'loading';
      else if (e.busy) phase = 'generating';
      else phase = 'idle';
    }
    const LABELS = { idle: 'Idle', unloaded: 'Unloaded', loading: 'Reading / loading', queued: 'Queued', generating: 'Generating', error: 'Error' };
    textOf($('#msPhase'), LABELS[phase] || phase);
    const chip = $('#msPhaseChip');
    if (chip) chip.className = 'chip' + (phase === 'error' ? ' bad' : (phase === 'generating' || phase === 'loading') ? ' good' : phase === 'queued' ? ' partial' : '');
    const q = nr(live.queued);
    textOf($('#msSub'), phase === 'unloaded' ? 'engine not running'
      : phase === 'loading' ? 'loading model…'
      : isFinite(q) && q > 0 ? q + ' queued'
      : (e.model || ''));

    /* context fill: cached prefix + reading (fresh prompt) + answer, out of the window */
    const kvUsed = nr(kv.used_tokens), kvMax = nr(kv.max_tokens);
    const reused = isFinite(nr(lr.reused_tokens)) ? nr(lr.reused_tokens) : (isFinite(nr(lr.reused)) ? nr(lr.reused) : 0);
    const prompt = nr(lr.prompt_tokens), gen = nr(lr.generated_tokens);
    const used = isFinite(kvUsed) ? Math.min(kvUsed, isFinite(kvMax) ? kvMax : kvUsed) : 0;
    const cached = Math.max(0, Math.min(reused, used));
    const reading = Math.max(0, Math.min((isFinite(prompt) ? prompt : 0) - reused, used - cached));
    const answer = Math.max(0, Math.min(isFinite(gen) ? gen : 0, used - cached - reading));
    const free = isFinite(kvMax) ? Math.max(0, kvMax - used) : 0;
    stackWidths([
      { el: '#msSegCached', v: cached }, { el: '#msSegRead', v: reading },
      { el: '#msSegAns', v: answer }, { el: '#msSegFree', v: free }
    ], used + free);
    textOf($('#msLegCached'), ni(cached));
    textOf($('#msLegRead'), ni(reading));
    textOf($('#msLegAns'), ni(answer));
    textOf($('#msLegFree'), ni(free));
    textOf($('#msCtxTag'), isFinite(kvMax) && kvMax > 0
      ? ni(used) + ' / ' + ni(kvMax) + ' tok · ' + nf(pctOf(used, kvMax), 1) + ' %' : '—');

    const vu = gib(gpu.vram_used_bytes), vt = gib(gpu.vram_total_bytes);
    textOf($('#msVram'), isFinite(vu) ? nf(vu, 1) + ' GiB' : '—');
    textOf($('#msVramFoot'), isFinite(vt) && vt > 0 ? nf(pctOf(gpu.vram_used_bytes, gpu.vram_total_bytes), 0) + ' % of ' + nf(vt, 1) + ' GiB' : 'no sample');
    const ru = gib(sys.ram_used_bytes), rt = gib(sys.ram_total_bytes);
    textOf($('#msRam'), isFinite(ru) ? nf(ru, 1) + ' GiB' : '—');
    textOf($('#msRamFoot'), isFinite(rt) && rt > 0 ? nf(pctOf(sys.ram_used_bytes, sys.ram_total_bytes), 0) + ' % of ' + nf(rt, 1) + ' GiB' : '—');
    textOf($('#msTemp'), isFinite(nr(nv.temp_c)) ? nr(nv.temp_c) + ' °C' : '—');
    textOf($('#msTempFoot'), isFinite(nr(nv.util_pct)) ? nr(nv.util_pct) + ' % util' : '—');

    const rows = historyOf(st); let rp = 0, rr = 0;
    rows.forEach((r) => { rp += nr(r.prompt_tokens) || 0; rr += nr(r.reused) || 0; });
    textOf($('#msReuse'), ni(rr));
    textOf($('#msReuseFoot'), rp > 0 ? nf((rr / rp) * 100, 0) + ' % hit · last ' + ni(isFinite(nr(lr.reused_tokens)) ? nr(lr.reused_tokens) : 0) : 'no requests yet');

    textOf($('#msPcie'), pcieLinkText(nv));
    const gMax = nr(nv.pcie_gen_max), gCur = nr(nv.pcie_gen);
    textOf($('#msPcieFoot'), isFinite(gMax) && isFinite(gCur) && gCur < gMax
      ? 'idle downclock — rated Gen' + gMax : 'link active');
  }

  function renderHistSummary(st) {
    const el = $('#histSummary');
    if (!el) return;
    const rows = historyOf(st);
    if (!rows.length) { textOf(el, ''); return; }
    let dec = 0, dc = 0, tt = 0, tc = 0, tok = 0, prompt = 0, reused = 0;
    rows.forEach((r) => {
      if (isFinite(nr(r.decode_tok_s))) { dec += nr(r.decode_tok_s); dc++; }
      if (isFinite(nr(r.ttft_s))) { tt += nr(r.ttft_s); tc++; }
      tok += nr(r.generated_tokens) || 0; prompt += nr(r.prompt_tokens) || 0; reused += nr(r.reused) || 0;
    });
    const parts = [ni(rows.length) + ' requests'];
    if (dc) parts.push('avg decode ' + nf(dec / dc, 1) + ' tok/s');
    if (tc) parts.push('avg TTFT ' + nf(tt / tc, 2) + ' s');
    parts.push(ni(tok) + ' tokens generated');
    if (prompt > 0) parts.push('KV hit ' + nf((reused / prompt) * 100, 0) + ' %');
    textOf(el, parts.join('  ·  '));
  }

  function renderTelemetry(st) {
    const e = obj(st.engine), gpu = obj(st.gpu);
    const nv = st.nvidia && Object.keys(obj(st.nvidia)).length ? obj(st.nvidia) : gpu;
    const sys = obj(st.system), kv = obj(st.kv), lgs = obj(st.logstats);
    const ss = obj(st.session);
    const dr = drafterOf(st), park = parkingOf(st);

    const stamp = $('#teleStamp');
    if (stamp) {
      textOf(stamp, (e.running ? (e.ready ? 'live' : 'loading') : 'offline') + ' · ' +
        new Date().toTimeString().slice(0, 8));
    }

    /* ---- 1. session ---- */
    const reqs = nr(ss.requests), pTok = nr(ss.prompt_tokens), gTok = nr(ss.generated_tokens);
    const totalS = nr(ss.total_s);
    textOf($('#ssRequests'), isFinite(reqs) ? ni(reqs) : '—');
    textOf($('#ssPromptTok'), isFinite(pTok) ? ni(pTok) : '—');
    textOf($('#ssGenTok'), isFinite(gTok) ? ni(gTok) : '—');
    textOf($('#ssUptime'), e.running ? uptime(e.uptime_s) : '—');
    textOf($('#ssReqFoot'), isFinite(totalS) ? 'in ' + uptime(totalS) + ' wall' : 'no request yet');
    textOf($('#ssPromptFoot'), isFinite(pTok) && isFinite(gTok) && (pTok + gTok) > 0
      ? nf((pTok / (pTok + gTok)) * 100, 0) + ' % of traffic' : 'input');
    textOf($('#ssGenFoot'), isFinite(pTok) && isFinite(gTok) ? ni(pTok + gTok) + ' tok total' : 'output');
    textOf($('#ssUptimeFoot'), isFinite(nr(e.ready_s)) ? 'ready in ' + nf(e.ready_s, 1) + ' s'
      : (e.started_at ? 'since ' + stampOf(e.started_at) : 'engine not started'));

    textOf($('#ssDecodeAvg'), isFinite(nr(ss.decode_avg)) ? nf(ss.decode_avg, 1) + ' tok/s' : '—');
    textOf($('#ssDecodeP50'), isFinite(nr(ss.decode_p50)) ? nf(ss.decode_p50, 1) + ' tok/s' : '—');
    textOf($('#ssDecodeP95'), isFinite(nr(ss.decode_p95)) ? nf(ss.decode_p95, 1) + ' tok/s' : '—');
    textOf($('#ssTtftAvg'), isFinite(nr(ss.ttft_avg)) ? nf(ss.ttft_avg, 2) + ' s' : '—');
    textOf($('#ssTtftP50'), isFinite(nr(ss.ttft_p50)) ? nf(ss.ttft_p50, 2) + ' s' : '—');
    textOf($('#ssTtftP95'), isFinite(nr(ss.ttft_p95)) ? nf(ss.ttft_p95, 2) + ' s' : '—');
    textOf($('#ssTpr'), isFinite(nr(ss.tokens_per_round_avg)) ? nf(ss.tokens_per_round_avg, 2) + ' tok/rnd' : '—');
    textOf($('#ssStarted'), dash(stampOf(ss.started_at || e.started_at)));

    const ssTag = $('#ssTag');
    if (ssTag) {
      ssTag.className = 'tag' + (isFinite(reqs) && reqs > 0 ? ' good' : '');
      textOf(ssTag, isFinite(reqs) ? ni(reqs) + ' req' : 'no session');
    }

    /* ---- 2. request history ---- */
    renderHistory(historyOf(st), st);

    /* ---- 3. engine spec ---- */
    const cc = isFinite(nr(e.cc)) ? nr(e.cc) : nr(gpu.cc);
    const sms = isFinite(nr(e.sms)) ? nr(e.sms) : nr(gpu.sms);
    textOf($('#esCompute'), isFinite(cc) && isFinite(sms)
      ? 'sm_' + Math.round(cc) + ' · ' + ni(sms) + ' SMs' : '—');
    textOf($('#esPrecision'), dash(e.precision || e.quant));
    textOf($('#esPrefillChunk'), isFinite(nr(e.prefill_chunk)) ? ni(e.prefill_chunk) + ' tok' : '—');
    textOf($('#esMinConf'), isFinite(nr(e.min_confidence)) ? nf(e.min_confidence, 2) : '—');
    const maxLen = isFinite(nr(e.max_model_len)) ? nr(e.max_model_len) : nr(kv.max_tokens);
    textOf($('#esMaxLen'), isFinite(maxLen) ? ni(maxLen) + ' tok' : '—');
    const mods = Array.isArray(e.modalities) ? e.modalities
      : (Array.isArray(obj(st.model).modalities) ? obj(st.model).modalities : null);
    textOf($('#esModalities'), mods && mods.length ? mods.join(' + ') : '—');
    textOf($('#esVision'), e.has_vision === true ? 'yes' : e.has_vision === false ? 'no' : '—');
    textOf($('#esEdit'), dash(e.edit));
    textOf($('#esProfile'), dash(e.profile));

    const dense = e.dense_map || e.dense || '';
    const denseEl = $('#esDense');
    if (denseEl) textOf(denseEl, dense || '—');
    textOf($('#esDenseLen'), dense ? '· ' + dense.split(',').length + ' entries' : '');

    const esTag = $('#esTag');
    if (esTag) {
      esTag.className = 'tag' + (isFinite(cc) ? ' good' : '');
      textOf(esTag, isFinite(cc) ? 'sm_' + Math.round(cc) : 'unknown');
    }

    /* ---- 4. drafter ---- */
    textOf($('#drKind'), dash(dr.kind || (typeof e.drafter === 'string' ? e.drafter : null)));
    textOf($('#drLayers'), isFinite(nr(dr.layers)) ? ni(dr.layers) + ' layers' : '—');
    textOf($('#drBlock'), isFinite(nr(dr.block)) ? ni(dr.block) + ' tok' : '—');
    textOf($('#drRing'), isFinite(nr(dr.ring)) ? ni(dr.ring) : '—');
    textOf($('#drFormat'), dash(dr.format));

    const dparts = [
      { el: '#drSegDraft', v: dr.draft_ws_mib, out: '#drDraftV' },
      { el: '#drSegCommit', v: dr.commit_ws_mib, out: '#drCommitV' },
      { el: '#drSegScratch', v: dr.scratch_mib, out: '#drScratchV' },
      { el: '#drSegHeap', v: dr.heap_mib, out: '#drHeapV' }
    ];
    const dTotal = dparts.reduce((a, p) => a + (isFinite(nr(p.v)) ? nr(p.v) : 0), 0);
    stackWidths(dparts, dTotal);
    dparts.forEach((p) => {
      const t = $(p.out);
      if (t) t.textContent = isFinite(nr(p.v)) ? nf(p.v, 2) + ' MiB' : '—';
    });
    textOf($('#drTotal'), dTotal > 0 ? nf(dTotal, 1) + ' MiB' : '—');
    const drTag = $('#drTag');
    if (drTag) {
      drTag.className = 'tag' + (dTotal > 0 ? ' good' : '');
      textOf(drTag, dTotal > 0 ? 'parsed' : 'unknown');
      drTag.title = isFinite(nr(dr.min_confidence)) ? 'min_confidence ' + nf(dr.min_confidence, 2) : '';
    }

    /* ---- 5. kv cache ---- */
    const kvUsed = nr(kv.used_tokens), kvMax = nr(kv.max_tokens);
    const kvPct = pctOf(kvUsed, kvMax);
    textOf($('#kvUsedText'), isFinite(kvUsed) && isFinite(kvMax)
      ? ni(kvUsed) + ' / ' + ni(kvMax) + ' tok · ' + nf(kvPct, 1) + ' %' : '—');
    gauge($('#kvUsedBar'), kvPct, 90, 98);

    const gtok = nr(kv.grow_mapped_tokens), gbytes = nr(kv.grow_mapped_bytes);
    /* the engine logs only the mapped window; the backend forwards the engine's ceiling in
       grow_mapped_total_tokens / grow_budget_bytes, otherwise scale the mapped size */
    const gtokMax = isFinite(nr(kv.grow_mapped_total_tokens)) ? nr(kv.grow_mapped_total_tokens) : kvMax;
    let gTotalBytes = nr(kv.grow_budget_bytes);
    if (!isFinite(gTotalBytes) && isFinite(gbytes) && isFinite(gtok) && gtok > 0 && isFinite(gtokMax)) {
      gTotalBytes = (gbytes / gtok) * gtokMax;
    }
    textOf($('#kvGrowText'), isFinite(gtok)
      ? ni(gtok) + ' / ' + ni(gtokMax) + ' tok · ' + nf(mib(gbytes), 0) + ' / ' + nf(mib(gTotalBytes), 0) + ' MiB'
      : '—');
    gauge($('#kvGrowBar'), pctOf(gtok, gtokMax), 70, 90);

    textOf($('#kvFormat'), dash(kv.format));
    textOf($('#kvBytes'), isFinite(mib(kv.bytes)) ? nf(mib(kv.bytes), 1) + ' MiB' : '—');
    textOf($('#kvMappedTok'), isFinite(gtok) ? ni(gtok) + ' tok' : '—');
    textOf($('#kvMappedMiB'), isFinite(mib(gbytes)) ? nf(mib(gbytes), 0) + ' MiB' : '—');
    const disk = park.disk;
    textOf($('#kvDisk'), disk
      ? nf(mib(disk.used_bytes), 0) + ' / ' + nf(mib(disk.budget_bytes), 0) + ' MiB'
      : 'off');
    textOf($('#kvHostPark'), isFinite(park.used)
      ? nf(mib(park.used), 0) + ' / ' + nf(mib(park.budget), 0) + ' MiB' : '—');

    const kvTag = $('#kvTag');
    if (kvTag) {
      kvTag.className = 'tag' + (isFinite(gtok) ? ' good' : '');
      textOf(kvTag, isFinite(gtok) ? 'growing' : 'not growing');
    }

    /* ---- 6. gpu extended ---- */
    textOf($('#gxName'), dash(nv.name));
    const gu = nr(nv.util_pct);
    textOf($('#gxUtilText'), isFinite(gu) ? gu + ' %' : '—');
    gauge($('#gxUtilBar'), gu, 90, 99);
    const gpw = nr(nv.power_w), gpl = nr(nv.power_limit_w);
    textOf($('#gxPowerText'), isFinite(gpw)
      ? nf(gpw, 1) + (isFinite(gpl) ? ' / ' + nf(gpl, 0) : '') + ' W' : '—');
    gauge($('#gxPowerBar'), pctOf(gpw, gpl), 85, 97);
    textOf($('#gxTemp'), isFinite(nr(nv.temp_c)) ? nr(nv.temp_c) + ' °C' : '—');
    textOf($('#gxSm'), isFinite(nr(nv.clocks_sm_mhz)) ? ni(nv.clocks_sm_mhz) + ' MHz' : '—');
    textOf($('#gxMem'), isFinite(nr(nv.clocks_mem_mhz)) ? ni(nv.clocks_mem_mhz) + ' MHz' : '—');
    textOf($('#gxFan'), isFinite(nr(nv.fan_pct)) ? nr(nv.fan_pct) + ' %' : '—');
    textOf($('#gxPcie'), pcieLinkText(nv));
    textOf($('#gxVram'), isFinite(gib(nv.vram_used_bytes)) && isFinite(gib(nv.vram_total_bytes))
      ? nf(gib(nv.vram_used_bytes), 1) + ' / ' + nf(gib(nv.vram_total_bytes), 1) + ' GiB' : '—');
    renderThrottle(nv.throttle, nv.throttle_reasons);
    renderProcs(nv.procs || nv.processes || gpu.procs);

    /* ---- 7. host ---- */
    textOf($('#hsCpuName'), dash(sys.cpu_name));
    const cpuPct = nr(sys.cpu_pct);
    textOf($('#hsCpuText'), isFinite(cpuPct) ? nf(cpuPct, 1) + ' %' : '—');
    gauge($('#hsCpuBar'), cpuPct, 85, 95);
    const ramUsed = nr(sys.ram_used_bytes), ramTot = nr(sys.ram_total_bytes);
    textOf($('#hsRamText'), isFinite(ramUsed) && isFinite(ramTot)
      ? nf(gib(ramUsed), 1) + ' / ' + nf(gib(ramTot), 1) + ' GiB' : '—');
    gauge($('#hsRamBar'), pctOf(ramUsed, ramTot), 85, 95);
    const swUsed = nr(sys.swap_used_bytes), swTot = nr(sys.swap_total_bytes);
    textOf($('#hsSwapText'), isFinite(swUsed) && isFinite(swTot)
      ? nf(gib(swUsed), 2) + ' / ' + nf(gib(swTot), 2) + ' GiB' : '—');
    gauge($('#hsSwapBar'), pctOf(swUsed, swTot), 60, 85);
    textOf($('#hsParkText'), isFinite(park.used) && isFinite(park.budget)
      ? nf(mib(park.used), 0) + ' / ' + nf(mib(park.budget), 0) + ' MiB' : '—');
    gauge($('#hsParkBar'), pctOf(park.used, park.budget), 80, 95);

    textOf($('#hsRamFree'), isFinite(ramUsed) && isFinite(ramTot)
      ? nf(gib(ramTot - ramUsed), 1) + ' GiB' : '—');
    textOf($('#hsParkSlots'), isFinite(park.slots) ? ni(park.slots) : '—');

    /* ---- 8. log telemetry ---- */
    renderLogTelemetry(lgs);

    /* ---- 9. Strata-style model state bar ---- */
    renderModelState(st);
    renderHistSummary(st);
  }

  function renderOffline(err) {
    $('#statusPill').dataset.state = 'off';
    textOf($('#statusPillText'), 'offline');
    $('#connBanner').hidden = false;
    textOf($('#connBannerText'), 'Suite backend unreachable' + (err && err.message ? ' (' + err.message + ')' : '') + ' — retrying every 2 s.');
    const pill = $('#launchStatus');
    pill.dataset.state = 'error';
    textOf($('#launchStatusText'), 'suite server not responding');
    $('#logFollowInd').dataset.state = 'off';
    $('#btnLaunch').disabled = true;
    $('#btnStop').disabled = true;
    $('#btnRestart').disabled = true;
  }

  async function poll(silent) {
    if (POLL_STOPPED) return;
    try {
      const st = await api('/api/state');
      $('#connBanner').hidden = true;
      renderState(st);
    } catch (e) {
      renderOffline(e);
      if (!silent) toast('State poll failed: ' + e.message, 'err');
    }
  }

  /* ------------------------------------------------------------------- launch */

  function selectedModel() {
    const path = $('#lModel').value;
    return MODELS.find((m) => (m.path || m.id) === path) || null;
  }

  function renderModelSelect() {
    const sel = $('#lModel');
    if (!MODELS.length) {
      sel.innerHTML = '<option value="">no models found on disk</option>';
      $('#lModelBadge').hidden = true;
      return;
    }
    sel.innerHTML = MODELS.map((m) => {
      const size = isFinite(nr(m.gguf_bytes)) ? ' · ' + nf(gib(m.gguf_bytes), 1) + ' GB' : '';
      return '<option value="' + esc(m.path || m.id) + '">' + esc(m.name || m.id) + size +
        (m.heretic ? ' · heretic' : '') + '</option>';
    }).join('');
    const cur = CONFIG.model_path;
    if (cur && MODELS.some((m) => (m.path || m.id) === cur)) sel.value = cur;
    updateModelBadge();
  }

  function updateModelBadge() {
    const m = selectedModel();
    const badge = $('#lModelBadge');
    badge.hidden = !(m && m.heretic);
    if (m && m.heretic) textOf(badge, 'heretic');
    const dp = $('#lDrafterPath');
    if (m && m.drafters && m.drafters.length && !dp.value.trim()) dp.value = m.drafters[0].path || '';
  }

  function fillConfig(cfg) {
    CONFIG = Object.assign({}, cfg || {});
    const c = CONFIG;
    if (c.model_path) {
      const sel = $('#lModel');
      if ([...sel.options].some((o) => o.value === c.model_path)) sel.value = c.model_path;
    }
    $('#lDrafter').value = c.drafter || 'auto';
    $('#lDrafterPath').value = c.drafter_path || '';
    const kv = (c.quant && c.quant.kv) || c.kv_format || 'seal2';
    $('#lKv').value = [...$('#lKv').options].some((o) => o.value === kv) ? kv : 'seal2';
    const dense = (c.quant && c.quant.dense) || 'default';
    $('#lDense').value = [...$('#lDense').options].some((o) => o.value === dense) ? dense : 'default';
    const ctx = nr(c.ctx) || 262144;
    const preset = ['8192', '32768', '131072', '262144'];
    if (preset.includes(String(ctx))) { $('#lCtx').value = String(ctx); $('#lCtxCustom').hidden = true; }
    else { $('#lCtx').value = 'custom'; $('#lCtxCustom').hidden = false; $('#lCtxCustom').value = ctx; }
    $('#lHost').value = c.host || '127.0.0.1';
    $('#lPort').value = c.port || 8014;
    $('#lDevice').value = c.device != null ? c.device : 0;
    $('#lVram').value = c.vram_budget == null ? '' : String(c.vram_budget);
    $('#lLogLevel').value = c.log_level || 'INFO';
    $('#lApiKey').value = c.api_key || '';
    $('#lEmbed').checked = c.embed_host !== false;
    $('#lKvGrow').checked = c.kv_grow !== false;
    /* CONTRACT-4 sampling + language guard */
    const setNum = (sel, v) => { const el = $(sel); if (el) el.value = (v == null || v === '') ? '' : String(v); };
    setNum('#lTemp', c.temperature); setNum('#lTopP', c.top_p); setNum('#lTopK', c.top_k);
    setNum('#lMinP', c.min_p); setNum('#lPresPen', c.presence_penalty);
    setNum('#lFreqPen', c.frequency_penalty); setNum('#lRepPen', c.repeat_penalty);
    setNum('#lRepN', c.repeat_last_n);
    if ($('#lThink')) $('#lThink').value = c.enable_thinking === true ? 'on' : c.enable_thinking === false ? 'off' : '';
    if ($('#lLangGuard')) $('#lLangGuard').value = c.language_guard_filter === true ? 'on' : '';
    if ($('#lSysPrompt')) $('#lSysPrompt').value = c.system_prompt || '';
    /* CONTRACT-3 close behaviour lives in config.ui (defaults: stop = true, force = false) */
    const ui = obj(c.ui);
    if ($('#optStopEngine')) $('#optStopEngine').checked = ui.stop_engine_on_exit !== false;
    if ($('#optStopForce')) $('#optStopForce').checked = ui.stop_on_close_force === true;
    renderCloseHints();
    $('#lExtra').value = Array.isArray(c.extra_args) ? c.extra_args.join('\n') : (c.extra_args || '');
    updateModelBadge();
  }

  function readConfig() {
    const ctxSel = $('#lCtx').value;
    const ctx = ctxSel === 'custom' ? (nr($('#lCtxCustom').value) || 262144) : nr(ctxSel);
    const dense = $('#lDense').value;
    return {
      id: CONFIG.id || 'default',
      name: CONFIG.name || 'Custom',
      model_path: $('#lModel').value || CONFIG.model_path || '',
      drafter: $('#lDrafter').value,
      drafter_path: $('#lDrafterPath').value.trim(),
      quant: { kv: $('#lKv').value, dense: dense === 'default' ? null : dense },
      ctx: ctx,
      host: $('#lHost').value.trim() || '127.0.0.1',
      port: nr($('#lPort').value) || 8014,
      embed_host: $('#lEmbed').checked,
      kv_grow: $('#lKvGrow').checked,
      vram_budget: $('#lVram').value.trim() || null,
      vision: CONFIG.vision || 'auto',
      device: nr($('#lDevice').value) || 0,
      log_level: $('#lLogLevel').value,
      api_key: $('#lApiKey').value || null,
      extra_args: $('#lExtra').value.split('\n').map((s) => s.trim()).filter(Boolean),
      /* CONTRACT-4 sampling + language guard (null = do not pass the flag) */
      temperature: optNum($('#lTemp').value),
      top_p: optNum($('#lTopP').value),
      top_k: optNum($('#lTopK').value),
      min_p: optNum($('#lMinP').value),
      presence_penalty: optNum($('#lPresPen').value),
      frequency_penalty: optNum($('#lFreqPen').value),
      repeat_penalty: optNum($('#lRepPen').value),
      repeat_last_n: optNum($('#lRepN').value),
      enable_thinking: $('#lThink').value === 'on' ? true : $('#lThink').value === 'off' ? false : null,
      language_guard_filter: $('#lLangGuard').value === 'on' ? true : null,
      system_prompt: ($('#lSysPrompt').value || '').trim() || null,
      auto_open_dashboard: CONFIG.auto_open_dashboard !== false,
      minimize_launcher: CONFIG.minimize_launcher !== false,
      /* whole ui object, merged over whatever GET /api/config returned */
      ui: Object.assign({}, obj(CONFIG.ui), {
        stop_engine_on_exit: $('#optStopEngine') ? $('#optStopEngine').checked !== false : true,
        stop_on_close_force: $('#optStopForce') ? $('#optStopForce').checked === true : false
      })
    };
  }

  function saveConfig() {
    if (!FORM_READY) return;
    clearTimeout(saveTimer);
    saveTimer = setTimeout(async () => {
      try {
        const cfg = readConfig();
        CONFIG = Object.assign({}, CONFIG, cfg);
        await api('/api/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(cfg) });
      } catch (e) {
        toast('Could not save config: ' + e.message, 'err');
      }
    }, 600);
  }

  function renderLaunch(st) {
    const e = (st && st.engine) || {};
    const line = $('#launchStatus'), lineText = $('#launchStatusText');
    const badge = $('#launchBadge'), badgeText = $('#launchBadgeText');

    let state = 'off', text = 'stopped';
    if (e.last_error) { state = 'error'; text = 'error · ' + e.last_error; }
    else if (!e.running) { state = 'off'; text = LAUNCH_PHASE === 'stopping' ? 'stopping…' : 'stopped'; }
    else if (!e.ready) { state = 'busy'; text = LAUNCH_PHASE === 'starting' ? 'starting…' : 'loading weights…'; }
    else { state = 'ok'; text = 'ready in ' + nf(e.ready_s, 1) + ' s'; }

    line.dataset.state = state;
    textOf(lineText, text);

    if (!e.running) { badge.dataset.state = 'offline'; textOf(badgeText, 'offline'); }
    else if (!e.ready) { badge.dataset.state = 'prefill'; textOf(badgeText, 'loading weights'); }
    else if (e.busy) { badge.dataset.state = 'generating'; textOf(badgeText, 'generating'); }
    else { badge.dataset.state = 'idle'; textOf(badgeText, 'ready'); }

    $('#btnLaunch').disabled = !!e.running;
    $('#btnStop').disabled = !e.running;
    $('#btnRestart').disabled = !e.running;
  }

  async function loadModels() {
    try {
      const d = await api('/api/models');
      MODELS = Array.isArray(d.models) ? d.models : [];
      renderModelSelect();
    } catch (e) {
      toast('Could not list models: ' + e.message, 'err');
    }
  }

  async function loadProfiles() {
    try {
      const d = await api('/api/profiles');
      PROFILES = Array.isArray(d.profiles) ? d.profiles : [];
      const sel = $('#profileSelect');
      const cur = sel.value;
      sel.innerHTML = '<option value="">— none —</option>' + PROFILES.map((p) =>
        '<option value="' + esc(p.id) + '">' + esc(p.name || p.id) + '</option>').join('');
      if (cur && PROFILES.some((p) => p.id === cur)) sel.value = cur;
    } catch (e) {
      toast('Could not list profiles: ' + e.message, 'err');
    }
  }

  async function loadConfig() {
    try {
      const cfg = await api('/api/config');
      fillConfig(cfg);
      /* preselect the profile the form was filled from */
      if (cfg && cfg.active_profile_id) {
        const sel = $('#profileSelect');
        if ([...sel.options].some((o) => o.value === cfg.active_profile_id)) sel.value = cfg.active_profile_id;
      }
    } catch (e) {
      toast('Could not read launcher config: ' + e.message, 'err');
    } finally {
      FORM_READY = true;
    }
  }

  async function waitForReady(maxS) {
    const t0 = Date.now();
    while (Date.now() - t0 < (maxS || 180) * 1000) {
      await sleep(1000);
      try {
        const st = await api('/api/state');
        renderState(st);
        const e = st.engine || {};
        if (e.ready) { LAUNCH_PHASE = null; return st; }
        if (!e.running) { LAUNCH_PHASE = null; return st; }
        LAUNCH_PHASE = 'loading';
      } catch (err) { /* keep trying */ }
    }
    LAUNCH_PHASE = null;
    return null;
  }

  async function engineAction(kind) {
    const btns = ['#btnLaunch', '#btnStop', '#btnRestart'].map((s) => $(s));
    btns.forEach((b) => { b.disabled = true; });
    try {
      if (kind === 'stop') {
        LAUNCH_PHASE = 'stopping';
        await api('/api/engine/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        toast('Engine stop requested', 'ok');
        await sleep(600);
        await poll(true);
      } else {
        const cfg = readConfig();
        LAUNCH_PHASE = 'starting';
        const body = JSON.stringify(cfg);
        const ep = kind === 'restart' ? '/api/engine/restart' : '/api/engine/start';
        const r = await api(ep, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body });
        toast(kind === 'restart' ? 'Restarting engine…' : 'Launching engine' + (r.port ? ' on :' + r.port : '') + '…', 'ok');
        await poll(true);
        const st = await waitForReady(180);
        if (st && st.engine && st.engine.ready) toast('Engine ready in ' + nf(st.engine.ready_s, 1) + ' s', 'ok');
        else if (st && st.engine && st.engine.last_error) toast('Engine failed: ' + st.engine.last_error, 'err');
      }
    } catch (e) {
      LAUNCH_PHASE = null;
      toast(e.message, 'err');
    } finally {
      LAUNCH_PHASE = LAUNCH_PHASE === 'starting' ? 'loading' : LAUNCH_PHASE === 'stopping' ? null : LAUNCH_PHASE;
      await poll(true);
    }
  }

  function wireLaunch() {
    $('#lModel').addEventListener('change', () => {
      const m = selectedModel();
      if (m && m.drafters && m.drafters.length) $('#lDrafterPath').value = m.drafters[0].path || '';
      updateModelBadge();
      saveConfig();
    });
    $('#lCtx').addEventListener('change', () => {
      const custom = $('#lCtx').value === 'custom';
      $('#lCtxCustom').hidden = !custom;
      if (custom && !$('#lCtxCustom').value) $('#lCtxCustom').value = 262144;
      saveConfig();
    });
    $$('#view-launch input, #view-launch select, #view-launch textarea').forEach((el) => {
      el.addEventListener('change', saveConfig);
      el.addEventListener('input', saveConfig);
    });
    $('#btnLaunch').addEventListener('click', () => engineAction('start'));
    $('#btnStop').addEventListener('click', () => engineAction('stop'));
    $('#btnRestart').addEventListener('click', () => engineAction('restart'));

    $('#btnLoadProfile').addEventListener('click', async () => {
      const id = $('#profileSelect').value;
      if (!id) return toast('Pick a saved profile first', 'err');
      const p = PROFILES.find((x) => x.id === id);
      if (!p) return toast('Profile not found', 'err');
      if (p.config) fillConfig(p.config);
      await api('/api/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(readConfig()) });
      toast('Loaded profile “' + (p.name || p.id) + '”', 'ok');
      await poll(true);
    });

    $('#btnSaveProfile').addEventListener('click', async () => {
      const name = (prompt('Profile name') || '').trim();
      if (!name) return;
      try {
        const cfg = readConfig();
        cfg.name = name;
        const r = await api('/api/profiles', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name, config: cfg }) });
        await loadProfiles();
        if (r && r.id) $('#profileSelect').value = r.id;
        toast('Saved profile “' + name + '”', 'ok');
      } catch (e) { toast(e.message, 'err'); }
    });

    $('#btnDelProfile').addEventListener('click', async () => {
      const id = $('#profileSelect').value;
      if (!id) return toast('Pick a saved profile first', 'err');
      if (!confirm('Delete this profile?')) return;
      try {
        await api('/api/profiles/' + encodeURIComponent(id), { method: 'DELETE' });
        await loadProfiles();
        toast('Profile deleted', 'ok');
      } catch (e) { toast(e.message, 'err'); }
    });
  }

  /* --------------------------------------------------------------------- chat */

  let CHAT_TOKENS = 0;
  let STREAMING = false;
  let ABORT = null;

  function chatScroll() {
    const log = $('#chatLog');
    log.scrollTop = log.scrollHeight;
  }

  function chatPhase(text) { textOf($('#chatPhase'), text); }

  function appendMsg(role, text) {
    const empty = $('#chatEmpty');
    if (empty) empty.hidden = true;
    const el = document.createElement('div');
    el.className = 'msg ' + role;
    const av = document.createElement('span');
    av.className = 'avatar';
    av.textContent = role === 'user' ? 'U' : 'AI';
    const body = document.createElement('div');
    body.className = 'body';
    const who = document.createElement('div');
    who.className = 'who';
    who.textContent = role === 'user' ? 'you' : 'seppia';
    body.appendChild(who);

    let think = null, thinkBody = null;
    if (role === 'assistant') {
      think = document.createElement('details');
      think.className = 'thinking';
      think.hidden = true;
      const sum = document.createElement('summary');
      sum.textContent = 'thinking';
      thinkBody = document.createElement('div');
      thinkBody.className = 'think-body';
      think.appendChild(sum);
      think.appendChild(thinkBody);
      body.appendChild(think);
    }

    const bubble = document.createElement('div');
    bubble.className = 'bubble' + (role === 'assistant' ? ' streaming' : '');
    if (text) bubble.textContent = text;
    body.appendChild(bubble);

    const stats = document.createElement('div');
    stats.className = 'stats';
    body.appendChild(stats);

    const err = document.createElement('div');
    err.className = 'msg-error';
    err.hidden = true;
    body.appendChild(err);

    el.appendChild(av);
    el.appendChild(body);
    $('#chatLog').appendChild(el);
    chatScroll();
    return { el, body, bubble, think, thinkBody, stats, err, who };
  }

  function autosize(el) {
    el.style.height = 'auto';
    el.style.height = Math.min(180, el.scrollHeight) + 'px';
  }

  function setStreaming(on) {
    STREAMING = on;
    $('#chatSend').hidden = on;
    $('#chatStop').hidden = !on;
    $('#chatInput').disabled = on;
    chatPhase(on ? 'thinking' : 'idle');
  }

  async function sendChat() {
    if (STREAMING) return;
    const input = $('#chatInput');
    const text = input.value.trim();
    if (!text) return;
    if (!STATE || !STATE.engine || !STATE.engine.running) {
      return toast('Engine is not running — launch it from the Launch tab', 'err');
    }

    appendMsg('user', text);
    input.value = '';
    autosize(input);

    const m = appendMsg('assistant');
    const t0 = performance.now();
    let content = '', reasoning = '', tokens = 0, usage = null, guardNote = null;
    const history = $$('#chatLog .msg').map((x) => ({
      role: x.classList.contains('user') ? 'user' : 'assistant',
      content: (x.querySelector('.bubble') || {}).textContent || ''
    })).filter((x) => x.content.trim());

    ABORT = new AbortController();
    const ctrl = ABORT;
    setStreaming(true);

    try {
      const res = await fetch('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          messages: history,
          stream: true,
          stream_options: { include_usage: true },
          max_tokens: nr($('#chatMaxTokens').value) || 512
        }),
        signal: ctrl.signal
      });
      if (!res.ok) throw new Error((await res.text()).slice(0, 300) || res.status);

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const lines = buf.split('\n');
        buf = lines.pop();
        for (const raw of lines) {
          const line = raw.trim();
          if (!line || line.startsWith(':') || line.startsWith('event:')) continue;
          if (!line.startsWith('data:')) continue;
          const data = line.slice(5).trim();
          if (data === '[DONE]') continue;
          let j;
          try { j = JSON.parse(data); } catch (e) { continue; }

          if (j.usage) usage = j.usage;
          if (typeof j.x_completion_tokens === 'number') tokens = j.x_completion_tokens;
          if (j.x_language_guard && j.x_language_guard.removed) guardNote = j.x_language_guard;

          const ch = j.choices && j.choices[0];
          const delta = (ch && ch.delta) || {};
          if (delta.reasoning_content) {
            reasoning += delta.reasoning_content;
            m.think.hidden = false;
            m.thinkBody.textContent = reasoning;
            chatPhase('thinking');
          }
          if (delta.content) {
            content += delta.content;
            m.bubble.textContent = content;
            chatPhase('streaming');
          }
          if (ch && ch.finish_reason) m.finish = ch.finish_reason;
          textOf($('#chatTokens'), String(tokens));
          chatScroll();
        }
      }
      /* a cancelled fetch can surface as a cleanly closed body instead of an AbortError */
      if (ctrl.signal.aborted) {
        const stopErr = new Error('aborted');
        stopErr.name = 'AbortError';
        throw stopErr;
      }
      m.bubble.classList.remove('streaming');
      if (guardNote) {
        m.err.hidden = false;
        m.err.textContent = 'language guard: removed ' + guardNote.removed +
          ' stray character' + (guardNote.removed === 1 ? '' : 's') +
          (guardNote.chars ? ' (' + guardNote.chars + ')' : '') + ' from the Greek reply';
      }
    } catch (e) {
      m.bubble.classList.remove('streaming');
      if (e.name === 'AbortError') {
        m.err.hidden = false;
        m.err.textContent = 'stopped by user';
        m.finish = 'cancelled';
        if (!content) {
          m.bubble.classList.add('muted');
          m.bubble.textContent = '(no output)';
        }
        toast('Generation stopped', 'ok');
      } else {
        m.err.hidden = false;
        m.err.textContent = e.message;
        toast(e.message, 'err');
      }
    } finally {
      const elapsed = (performance.now() - t0) / 1000;
      const counts = usage && usage.completion_tokens ? usage.completion_tokens : tokens;
      if (counts) CHAT_TOKENS += counts;
      textOf($('#chatTokens'), String(CHAT_TOKENS));
      setStreaming(false);
      ABORT = null;

      /* chips under the answer: local numbers first, engine numbers once /api/state catches up */
      const localRate = counts && elapsed > 0 ? counts / elapsed : NaN;
      m.stats.innerHTML =
        '<span class="chip"><span class="k">tokens</span><b>' + (counts || '—') + '</b></span>' +
        '<span class="chip"><span class="k">wall</span><b>' + nf(elapsed, 2) + ' s</b></span>' +
        '<span class="chip' + (aborted(m) ? ' partial' : '') + '"><span class="k">decode</span><b>' +
        (isFinite(localRate) ? nf(localRate, 1) + ' tok/s' : '—') + '</b></span>' +
        (usage ? '<span class="chip"><span class="k">in</span><b>' + (usage.prompt_tokens || '—') + '</b></span>' : '');
      textOf($('#replyWhen'), new Date().toTimeString().slice(0, 8));

      await poll(true);
      const lr = (STATE && STATE.last_request) || {};
      if (!aborted(m) && lr.decode_tok_s) {
        m.stats.innerHTML =
          '<span class="chip"><span class="k">tokens</span><b>' + (lr.generated_tokens || counts || '—') + '</b></span>' +
          '<span class="chip good"><span class="k">decode</span><b>' + nf(lr.decode_tok_s, 1) + ' tok/s</b></span>' +
          '<span class="chip"><span class="k">ttft</span><b>' + nf(lr.ttft_s, 2) + ' s</b></span>' +
          '<span class="chip"><span class="k">tok/round</span><b>' + nf(lr.spec_tokens_per_round, 2) + '</b></span>' +
          '<span class="chip' + (lr.finish === 'cancelled' ? ' partial' : '') + '"><span class="k">finish</span><b>' + (lr.finish || '—') + '</b></span>';
      }
      chatScroll();
    }
  }

  function aborted(m) { return !!(m.err && !m.err.hidden && /stopped/.test(m.err.textContent)); }

  function wireChat() {
    const input = $('#chatInput');
    $('#chatForm').addEventListener('submit', (ev) => { ev.preventDefault(); sendChat(); });
    input.addEventListener('input', () => autosize(input));
    input.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); sendChat(); }
    });
    $('#chatStop').addEventListener('click', () => { if (ABORT) ABORT.abort(); });
    $('#chatReset').addEventListener('click', () => {
      if (STREAMING) return toast('Stop the current reply first', 'err');
      $$('#chatLog .msg').forEach((m) => m.remove());
      const empty = $('#chatEmpty');
      if (empty) empty.hidden = false;
      CHAT_TOKENS = 0;
      textOf($('#chatTokens'), '0');
      chatPhase('idle');
      textOf($('#replyWhen'), '—');
    });
  }

  /* --------------------------------------------------------------------- logs */

  let LOG = [];
  const LOG_SEEN = new Set();
  let LOG_CLEARED = 0;

  function levelClass(level) {
    const l = String(level || 'info').toLowerCase();
    if (l.startsWith('err') || l === 'critical') return 'error';
    if (l.startsWith('warn')) return 'warn';
    if (l.startsWith('deb')) return 'debug';
    if (l.startsWith('tra')) return 'trace';
    return 'info';
  }

  function renderLogs() {
    const box = $('#logBox');
    if (!LOG.length) {
      box.innerHTML = '<div class="log-line log-empty">waiting for log lines…</div>';
      textOf($('#logCount'), '0 lines');
      return;
    }
    const frag = document.createDocumentFragment();
    for (const l of LOG) {
      const lv = levelClass(l.level);
      const row = document.createElement('div');
      row.className = 'log-line lv-' + lv;
      row.innerHTML = '<span class="lt">' + esc(l.time || '') + '</span>' +
        '<span class="lv lv-' + lv + '">' + esc((l.level || 'info').toLowerCase()) + '</span>' +
        '<span class="lm">' + esc(l.msg || '') + '</span>';
      frag.appendChild(row);
    }
    box.innerHTML = '';
    box.appendChild(frag);
    textOf($('#logCount'), LOG.length + ' line' + (LOG.length === 1 ? '' : 's'));
    if ($('#logFollow').checked) box.scrollTop = box.scrollHeight;
  }

  async function loadLogs() {
    if (POLL_STOPPED) return;
    try {
      const d = await api('/api/logs?tail=300');
      const lines = Array.isArray(d.lines) ? d.lines : (Array.isArray(d.logs) ? d.logs : []);
      let added = 0;
      for (const l of lines) {
        const seq = nr(l.seq);
        const key = isFinite(seq) ? 's' + seq : 'm' + (l.time || '') + (l.msg || '');
        if (LOG_SEEN.has(key)) continue;
        LOG_SEEN.add(key);
        if (isFinite(seq) && seq <= LOG_CLEARED) continue;
        LOG.push(l);
        added++;
      }
      if (LOG.length > 800) LOG = LOG.slice(-800);
      if (added) renderLogs();
      $('#logFollowInd').dataset.state = 'ok';
    } catch (e) {
      $('#logFollowInd').dataset.state = 'off';
    }
  }

  function wireLogs() {
    $('#logClear').addEventListener('click', () => {
      LOG_CLEARED = LOG.reduce((m, l) => Math.max(m, nr(l.seq) || 0), 0);
      LOG = [];
      renderLogs();
      toast('Console cleared', 'ok');
    });
    $('#logCopy').addEventListener('click', async () => {
      const text = LOG.map((l) => (l.time ? l.time + ' ' : '') + (l.level || 'info') + '  ' + (l.msg || '')).join('\n');
      try {
        await navigator.clipboard.writeText(text);
        toast('Copied ' + LOG.length + ' lines', 'ok');
      } catch (e) {
        toast('Copy failed: ' + e.message, 'err');
      }
    });
  }

  /* ------------------------------------------------------------------ routing */

  function showView(name) {
    if (!VIEWS.includes(name)) name = 'dash';
    $$('.view').forEach((v) => { v.hidden = v.id !== 'view-' + name; });
    $$('.tabs button').forEach((b) => b.setAttribute('aria-selected', String(b.dataset.view === name)));
    history.replaceState(null, '', '#' + name);
    if (name === 'logs') { loadLogs(); }
    if (name === 'chat') { chatScroll(); }
  }

  function wireRouting() {
    $$('.tabs button').forEach((b) => b.addEventListener('click', () => showView(b.dataset.view)));
    window.addEventListener('hashchange', () => showView(location.hash.slice(1)));
  }

  function fallbackCopy(text) {
    try {
      const ta = document.createElement('textarea');
      ta.value = text; ta.setAttribute('readonly', '');
      ta.style.position = 'fixed'; ta.style.top = '-1000px'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select(); ta.setSelectionRange(0, text.length);
      const ok = document.execCommand('copy'); ta.remove(); return ok;
    } catch (err) { return false; }
  }
  function copyTextToClipboard(text) {
    return new Promise((resolve) => {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(() => resolve(true)).catch(() => resolve(fallbackCopy(text)));
      } else { resolve(fallbackCopy(text)); }
    });
  }

  function wireTele() {
    const histBtn = $('#histCopy');
    if (histBtn) {
      const label = histBtn.querySelector('span');
      histBtn.addEventListener('click', async () => {
        const rows = HIST_JSON || [];
        const ok = await copyTextToClipboard(JSON.stringify(rows, null, 2));
        if (!ok) { toast('Copy failed — the browser blocked clipboard access', 'err'); return; }
        toast('Copied ' + rows.length + ' rows as JSON', 'ok');
        if (label) { textOf(label, 'Copied'); setTimeout(() => textOf(label, 'Copy JSON'), 1400); }
      });
    }
    const histExport = $('#histExport');
    if (histExport) {
      histExport.addEventListener('click', () => {
        const rows = HIST_JSON || [];
        const blob = new Blob([JSON.stringify(rows, null, 2)], { type: 'application/json' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url; a.download = 'seppia-request-history.json';
        document.body.appendChild(a); a.click(); a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
        toast('Exported seppia-request-history.json (' + rows.length + ' rows)', 'ok');
      });
    }
  }

  /* --------------------------------------------------------------------- boot */

  wireRouting();
  wireTele();
  wireLaunch();
  wireChat();
  wireLogs();
  wireMinmax();
  wireOnClose();

  $('#dashRefresh').addEventListener('click', async () => {
    await poll(false);
    await loadLogs();
    await loadMinmax();
    toast('Refreshed', 'ok');
  });
  $('#connRetry').addEventListener('click', () => poll(false));

  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(true); });

  /* closing the tab / window: tell the launcher immediately (pagehide survives bfcache) */
  window.addEventListener('pagehide', () => {
    if (POLL_STOPPED) return;
    try { navigator.sendBeacon('/api/ui/bye'); } catch (e) {}
  });

  /* normal reload / bfcache restore: heartbeat right away so the previous page's
     CONTRACT-3 bye does not leave the engine waiting to be torn down */
  window.addEventListener('pageshow', () => { heartbeat(); });

  showView(location.hash.slice(1) || 'dash');
  loadConfig();
  loadModels();
  loadProfiles();

  poll(true);
  loadLogs();
  loadMinmax();
  heartbeat();
  setInterval(() => { poll(true); loadLogs(); loadMinmax(); }, 2000);
  setInterval(heartbeat, 2000);
})();
