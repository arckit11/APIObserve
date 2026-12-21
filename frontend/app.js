// Apex Observability — core: state, API client, auth, data model, refresh loop.
// Rendering lives in views.js; charts in charts.js. No build step, no network deps.
'use strict';

const params = new URLSearchParams(location.search);
const defaultGateway = `${location.protocol === 'https:' ? 'https' : 'http'}://${location.hostname || 'localhost'}:8080`;

const state = {
  token: sessionStorage.getItem('iapi_token'),
  refreshToken: sessionStorage.getItem('iapi_refresh'),
  gatewayUrl: sessionStorage.getItem('iapi_gw') || defaultGateway,
  simUrl: sessionStorage.getItem('iapi_sim') || `http://${location.hostname || 'localhost'}:8092`,
  username: sessionStorage.getItem('iapi_user') || 'admin',
  view: 'overview',
  selectedSvc: null,
  rangeMin: 60,
  syncSec: 10,
  syncTimer: null,
  loading: false,
  lastOk: 0,
  lastErr: null,
  raw: null,
  model: null,
  prevModel: null,
  registry: new Map(),
  activity: [],
  seenAlerts: null,
  chartMode: {},
  sim: { ok: null, data: null },
  firstLoad: true,
};

// ─── tiny DOM helpers ────────────────────────────────────────
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') n.className = v;
    else if (k === 'style' && typeof v === 'object') Object.entries(v).forEach(([sk, sv]) => n.style.setProperty(sk.startsWith('--') ? sk : sk.replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`), sv));
    else if (k.startsWith('on') && typeof v === 'function') n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v === true ? '' : v);
  }
  kids.flat(Infinity).forEach((c) => { if (c != null && c !== false) n.append(c instanceof Node ? c : document.createTextNode(String(c))); });
  return n;
}

// Static, trusted SVG icon markup only (never interpolate API data into these).
const ICONS = {
  check: '<path d="M20 6 9 17l-5-5"/>',
  alert: '<path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/>',
  x: '<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6M9 9l6 6"/>',
  info: '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/>',
  bolt: '<path d="M13 2 3 14h9l-1 8 10-12h-9z"/>',
  pause: '<circle cx="12" cy="12" r="10"/><path d="M10 9v6M14 9v6"/>',
  up: '<path d="m6 15 6-6 6 6"/>',
  down: '<path d="m6 9 6 6 6-6"/>',
  open: '<path d="M7 17 17 7M8 7h9v9"/>',
  play: '<polygon points="6 4 20 12 6 20"/>',
  server: '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01"/>',
  db: '<ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/>',
  kafka: '<circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="m8.2 10.8 7.6-3.6M8.2 13.2l7.6 3.6"/>',
  brain: '<path d="M9 4a3 3 0 0 0-3 3 3 3 0 0 0-2 5 3 3 0 0 0 2 5 3 3 0 0 0 6 1V4a3 3 0 0 0-3 0zM15 4a3 3 0 0 1 3 3 3 3 0 0 1 2 5 3 3 0 0 1-2 5 3 3 0 0 1-3 1"/>',
  monitor: '<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/>',
  gate: '<path d="M4 21V8l8-5 8 5v13M9 21v-6h6v6"/>',
  chart: '<path d="M3 3v18h18M7 15l4-4 3 3 5-6"/>',
};
function icon(name, size = 14) {
  const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  s.setAttribute('viewBox', '0 0 24 24'); s.setAttribute('width', size); s.setAttribute('height', size);
  s.setAttribute('fill', 'none'); s.setAttribute('stroke', 'currentColor'); s.setAttribute('stroke-width', '2.2');
  s.setAttribute('stroke-linecap', 'round'); s.setAttribute('stroke-linejoin', 'round'); s.setAttribute('aria-hidden', 'true');
  s.innerHTML = ICONS[name] || ''; // eslint-disable-line no-unsanitized/property -- static literals above
  return s;
}

// ─── formatting ──────────────────────────────────────────────
const nf = (n, d = 0) => (n == null || isNaN(n) ? '—' : Number(n).toLocaleString(undefined, { maximumFractionDigits: d, minimumFractionDigits: 0 }));
const fmtMs = (v) => (v == null || isNaN(v) ? '—' : v >= 1000 ? `${(v / 1000).toFixed(v >= 10000 ? 0 : 1)} s` : `${Math.round(v)} ms`);
const fmtPct = (frac, d = 1) => (frac == null || isNaN(frac) ? '—' : `${(frac * 100).toFixed(d)}%`);
const cap = (s) => (s ? s[0].toUpperCase() + s.slice(1) : s);
function ago(ts) {
  if (!ts) return '—';
  const s = Math.max(0, Math.round((Date.now() - new Date(ts).getTime()) / 1000));
  if (s < 5) return 'just now';
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}
const clock = (t = Date.now()) => new Date(t).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });

const FEATURE_LABELS = {
  response_time_p99: 'P99 latency', response_time_p95: 'P95 latency', response_time_mean: 'Mean latency',
  error_rate: 'Error rate', cpu_usage_pct: 'CPU usage', memory_usage_pct: 'Memory usage', request_count: 'Request volume',
  rpm: 'Request rate', rpm_lag_1h: 'Traffic 1 h ago', rpm_lag_6h: 'Traffic 6 h ago', rpm_lag_24h: 'Traffic 24 h ago',
  rpm_rolling_15m: 'Recent traffic (15 m)', hour_sin: 'Time of day', hour_cos: 'Time of day', dow_sin: 'Day of week',
  dow_cos: 'Day of week', ongoing_failure: 'Failure in progress',
};
// Trend inputs of the failure model: level over 5 / 15 min, and rise above the last hour.
for (const base of ['error_rate', 'response_time_p99', 'response_time_mean', 'cpu_usage_pct', 'memory_usage_pct']) {
  const name = FEATURE_LABELS[base];
  Object.assign(FEATURE_LABELS, { [`${base}_mean5`]: `${name}, 5 m avg`, [`${base}_mean15`]: `${name}, 15 m avg`, [`${base}_rise`]: `${name} rising` });
}
const featureLabel = (f) => FEATURE_LABELS[f] || cap(String(f).replace(/_/g, ' '));

// ─── service metadata (names come from the registry; colour follows the entity) ───
const SLOT = { 'payments-api': 1, 'inventory-api': 2, 'orders-api': 3, 'user-api': 4, 'notification-api': 5 };
let extraSlot = 6;
const slotFor = new Map();
function prettyName(name) {
  if (name === 'gateway-unresolved') return 'Platform Gateway';
  return String(name).split('-').map((w) => (w === 'api' ? 'API' : cap(w))).join(' ');
}
function svcMeta(id) {
  const reg = state.registry.get(id);
  const name = reg?.name || `service-${String(id).slice(0, 8)}`;
  if (!slotFor.has(name)) slotFor.set(name, SLOT[name] || Math.min(extraSlot++, 6));
  const pretty = prettyName(name);
  const initials = pretty.split(' ').map((w) => w[0]).join('').slice(0, 2).toUpperCase();
  return { id, name, pretty, initials, color: `var(--s${slotFor.get(name)})` };
}

const STATUS = {
  healthy: { label: 'Healthy', icon: 'check', color: 'var(--good)' },
  warning: { label: 'Warning', icon: 'alert', color: 'var(--warn)' },
  degraded: { label: 'Degraded', icon: 'alert', color: 'var(--serious)' },
  critical: { label: 'Critical', icon: 'x', color: 'var(--crit)' },
  idle: { label: 'No traffic', icon: 'pause', color: 'var(--ink-3)' },
  unknown: { label: 'Unknown', icon: 'info', color: 'var(--ink-3)' },
};
const SEVERITY = {
  low: { icon: 'info' }, medium: { icon: 'alert' }, high: { icon: 'alert' }, critical: { icon: 'x' },
};
const RISK_COLOR = { low: 'var(--good)', medium: 'var(--warn)', high: 'var(--serious)', critical: 'var(--crit)' };

// ─── status line, toasts ─────────────────────────────────────
function setStatus(text, kind = '') {
  const s = $('#status');
  if (s) { s.textContent = text; s.className = `pill ${kind}`; }
}
function toast(message, type = 'info') {
  const box = $('#toast-container');
  const t = el('div', { class: `toast ${type}` }, icon(type === 'err' ? 'x' : type === 'ok' ? 'check' : type === 'warn' ? 'alert' : 'info', 16), el('span', {}, message));
  box.append(t);
  setTimeout(() => { t.style.opacity = '0'; setTimeout(() => t.remove(), 400); }, type === 'warn' || type === 'err' ? 6000 : 3800);
}
function logActivity(kind, text, color) {
  state.activity.unshift({ t: Date.now(), kind, text, color: color || 'var(--ink-2)' });
  if (state.activity.length > 60) state.activity.length = 60;
}

// ─── API client (JWT with refresh-token rotation) ────────────
async function request(method, path, body, retried = false) {
  const headers = { Accept: 'application/json' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (state.token) headers.Authorization = `Bearer ${state.token}`;
  let res;
  try {
    res = await fetch(`${state.gatewayUrl}${path}`, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  } catch (e) {
    throw new Error(`Gateway unreachable at ${state.gatewayUrl}`);
  }
  if (res.status === 401 && !retried && (await refreshSession())) return request(method, path, body, true);
  if (!res.ok) {
    let detail = '';
    try { detail = (await res.json()).detail || ''; } catch (_) { /* no body */ }
    const err = new Error(`${res.status} ${path}${detail ? ` — ${detail}` : ''}`);
    err.status = res.status;
    throw err;
  }
  return res.status === 204 ? null : res.json();
}
const api = (path) => request('GET', path);

function storeTokens(d, username) {
  state.token = d.access_token; state.refreshToken = d.refresh_token;
  sessionStorage.setItem('iapi_token', state.token);
  sessionStorage.setItem('iapi_refresh', state.refreshToken);
  if (username) { state.username = username; sessionStorage.setItem('iapi_user', username); }
}
function clearSession() {
  state.token = state.refreshToken = null;
  ['iapi_token', 'iapi_refresh'].forEach((k) => sessionStorage.removeItem(k));
}
async function refreshSession() {
  if (!state.refreshToken) return false;
  try {
    const res = await fetch(`${state.gatewayUrl}/auth/refresh`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ refresh_token: state.refreshToken }),
    });
    if (!res.ok) throw new Error(String(res.status));
    storeTokens(await res.json());
    return true;
  } catch (_) {
    clearSession(); showLogin('Session expired — please sign in again.');
    return false;
  }
}

function showLogin(message = '') {
  stopSync();
  $('#app').classList.add('hidden'); $('#login-screen').classList.remove('hidden');
  $('#login-error').textContent = message; $('#login-gw').textContent = state.gatewayUrl;
}
function showApp() {
  $('#login-screen').classList.add('hidden'); $('#app').classList.remove('hidden');
  $('#user-name').textContent = state.username;
  $('#user-avatar').textContent = state.username.slice(0, 2).toUpperCase();
}
async function login(username, password) {
  const err = $('#login-error'); err.textContent = '';
  const btn = $('#login'); btn.disabled = true; btn.textContent = 'Signing in…';
  try {
    let res;
    try {
      res = await fetch(`${state.gatewayUrl}/auth/login`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username, password }) });
    } catch (e) { throw new Error(`Cannot reach the gateway at ${state.gatewayUrl}. Is the stack up?`); }
    if (res.status === 401) throw new Error('Wrong username or password.');
    if (!res.ok) throw new Error(`Login failed (HTTP ${res.status}).`);
    storeTokens(await res.json(), username);
    showApp(); await start();
  } catch (e) { err.textContent = e.message; } finally { btn.disabled = false; btn.textContent = 'Sign in'; }
}
function logout() {
  if (state.refreshToken) {
    fetch(`${state.gatewayUrl}/auth/logout`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ refresh_token: state.refreshToken }) }).catch(() => {});
  }
  clearSession(); state.model = state.prevModel = state.raw = null; state.seenAlerts = null; state.firstLoad = true; state.activity = [];
  showLogin('');
}

// ─── data: fetch → model ─────────────────────────────────────
const iso = (ms) => new Date(ms).toISOString();

async function fetchAll() {
  const safe = (p) => api(p).catch((e) => { if (e.status === 401 || e.status === 403) throw e; return null; });
  const [health, traffic, predictions, alerts] = await Promise.all([
    safe('/dashboard/health'), safe('/dashboard/traffic'), safe('/dashboard/predictions'), safe('/dashboard/alerts'),
  ]);
  if (!health && !traffic && !predictions) throw new Error(`Gateway reachable but dashboard data is unavailable (${state.gatewayUrl})`);
  const active = (health || []).filter((h) => (h.metrics?.request_count || 0) > 0 || (h.metrics?.rpm || 0) > 0);
  const now = Date.now();
  const minutes = Math.max(60, state.rangeMin);
  const hist = {};
  await Promise.all(active.map(async (h) => {
    const q = `service_id=${h.service_id}&from=${encodeURIComponent(iso(now - minutes * 60000))}&to=${encodeURIComponent(iso(now + 60000))}&window=1m`;
    try { hist[h.service_id] = await api(`/analytics/metrics/history?${q}`); } catch (_) { hist[h.service_id] = []; }
  }));
  return { health: health || [], traffic: traffic || [], predictions: predictions || [], alerts: alerts || [], hist, fetchedAt: now };
}

function buildModel(raw) {
  const by = (rows) => new Map((rows || []).map((r) => [r.service_id, r]));
  const trafficBy = by(raw.traffic), predBy = by(raw.predictions);
  const ids = new Set([...raw.health.map((h) => h.service_id), ...raw.traffic.map((t) => t.service_id)]);
  const svcs = [...ids].map((id) => {
    const h = raw.health.find((x) => x.service_id === id) || {};
    const t = trafficBy.get(id) || {};
    const p = predBy.get(id) || {};
    const latest = h.metrics || t.latest || {};
    const idle = !(latest.request_count > 0 || latest.rpm > 0);
    const rows = (raw.hist[id] || []).map((r) => ({
      t: Date.parse(r.window_start), n: r.request_count || 0,
      p99: r.request_count > 0 ? +r.response_time_p99 : null, p95: r.request_count > 0 ? +r.response_time_p95 : null,
      mean: r.request_count > 0 ? +r.response_time_mean : null, err: r.request_count > 0 ? +r.error_rate : null,
      cpu: r.cpu_usage_pct != null ? +r.cpu_usage_pct : null, mem: r.memory_usage_pct != null ? +r.memory_usage_pct : null,
    })).sort((a, b) => a.t - b.t);
    const meta = svcMeta(id);
    const hs = h.health || {};
    const status = idle ? 'idle' : (STATUS[hs.status] ? hs.status : 'unknown');
    return {
      id, meta, idle, status, platform: meta.name === 'gateway-unresolved',
      // Over an alert threshold in the latest window: the 30-minute forecast no longer applies.
      breaching: !idle && (+latest.response_time_p99 > 2000 || +latest.error_rate > 0.10), latest, hist: rows, score: hs.score ?? null, components: hs.components || {},
      forecast: t.forecast && !t.forecast.stale && t.forecast.predicted_rpm != null ? t.forecast : null,
      forecastStale: !!(t.forecast && t.forecast.stale),
      anomaly: p.anomaly || null, failure: p.failure || null,
      alerts: (raw.alerts || []).filter((a) => a.service_id === id),
    };
  }).sort((a, b) => (a.idle - b.idle) || (a.platform - b.platform) || a.meta.name.localeCompare(b.meta.name));

  const active = svcs.filter((s) => !s.idle);
  // The gateway's own telemetry is the dashboard polling itself: shown, but not part of business-traffic aggregates.
  const biz = active.filter((s) => !s.platform);
  const scores = biz.map((s) => s.score).filter((v) => v != null);
  const totalRpm = biz.reduce((a, s) => a + (+s.latest.rpm || 0), 0);
  const fcRows = biz.filter((s) => s.forecast);
  const fcTotal = fcRows.reduce((a, s) => a + s.forecast.predicted_rpm, 0);
  const curForFc = fcRows.reduce((a, s) => a + (+s.latest.rpm || 0), 0);
  const reqTotal = biz.reduce((a, s) => a + (+s.latest.request_count || 0), 0);
  const errTotal = biz.reduce((a, s) => a + (+s.latest.request_count || 0) * (+s.latest.error_rate || 0), 0);
  const worst = biz.reduce((w, s) => ((+s.latest.response_time_p99 || 0) > (w?.v || 0) ? { v: +s.latest.response_time_p99, svc: s } : w), null);
  // fleet series by minute
  const byT = new Map();
  biz.forEach((s) => s.hist.forEach((r) => {
    const e = byT.get(r.t) || { t: r.t, n: 0, errN: 0, p99: 0 };
    e.n += r.n; e.errN += r.n * (r.err || 0); e.p99 = Math.max(e.p99, r.p99 || 0); byT.set(r.t, e);
  }));
  const fleetSeries = [...byT.values()].sort((a, b) => a.t - b.t);
  const sev = { critical: 0, high: 0, medium: 0, low: 0 };
  (raw.alerts || []).forEach((a) => { const k = (a.severity || 'low').toLowerCase(); if (k in sev) sev[k]++; });
  return {
    svcs, active, biz, alerts: raw.alerts || [], fetchedAt: raw.fetchedAt, sev,
    fleet: {
      avgScore: scores.length ? scores.reduce((a, b) => a + b, 0) / scores.length : null, reporting: scores.length,
      totalRpm, fcTotal, fcDelta: fcRows.length ? fcTotal - curForFc : null, fcCur: curForFc,
      errRate: reqTotal ? errTotal / reqTotal : null, worst, series: fleetSeries,
      byStatus: biz.reduce((m, s) => ({ ...m, [s.status]: (m[s.status] || 0) + 1 }), {}),
      stale: raw.traffic.some((t) => t.forecast?.stale) || raw.predictions.some((p) => p.failure?.stale || p.anomaly?.stale),
    },
  };
}

// Narrate what changed since the last poll (feeds the activity log + toasts).
function detectChanges() {
  const cur = state.model, prev = state.prevModel;
  const ids = new Set(cur.alerts.map((a) => a.id));
  if (state.seenAlerts) {
    cur.alerts.filter((a) => !state.seenAlerts.has(a.id)).forEach((a) => {
      const m = svcMeta(a.service_id);
      const sev = (a.severity || 'low').toLowerCase();
      const pr = a.ml_priority?.priority ? ` · ML priority ${a.ml_priority.priority}` : '';
      logActivity('alert', `New ${sev} alert on ${m.pretty} (${a.triggering_metric})${pr}`, sev === 'critical' ? 'var(--crit)' : 'var(--warn)');
      toast(`${cap(sev)} alert: ${m.pretty} — ${a.triggering_metric}${pr}`, sev === 'critical' || sev === 'high' ? 'err' : 'warn');
    });
    [...state.seenAlerts].filter((id) => !ids.has(id)).forEach((id) => {
      const a = (state.prevModel?.alerts || []).find((x) => x.id === id);
      logActivity('resolved', `Alert resolved${a ? ` on ${svcMeta(a.service_id).pretty} (${a.triggering_metric})` : ''}`, 'var(--good)');
    });
  }
  state.seenAlerts = ids;
  if (!prev) { logActivity('info', 'Dashboard connected — streaming live telemetry', 'var(--accent)'); return; }
  cur.svcs.forEach((s) => {
    const p = prev.svcs.find((x) => x.id === s.id);
    if (!p) return;
    s.changed = null;
    if (p.status !== s.status && !s.idle && !p.idle) {
      const worse = ['healthy', 'warning', 'degraded', 'critical'].indexOf(s.status) > ['healthy', 'warning', 'degraded', 'critical'].indexOf(p.status);
      logActivity('status', `${s.meta.pretty} health ${STATUS[p.status].label} → ${STATUS[s.status].label}${s.score != null ? ` (${Math.round(s.score)})` : ''}`, STATUS[s.status].color);
      s.changed = worse ? 'var(--crit)' : 'var(--good)';
    }
    const pr = p.failure?.risk_level, cr = s.failure?.risk_level;
    if (pr && cr && pr !== cr && ['high', 'critical'].includes(cr)) {
      logActivity('risk', `${s.meta.pretty} failure risk rose to ${cap(cr)} (${fmtPct(s.failure.failure_probability, 0)})`, RISK_COLOR[cr]);
      s.changed = s.changed || RISK_COLOR[cr];
    }
    if (!p.anomaly?.is_anomaly && s.anomaly?.is_anomaly) {
      logActivity('anomaly', `Anomaly detected on ${s.meta.pretty} (score ${(+s.anomaly.anomaly_score).toFixed(2)})`, 'var(--s5)');
      s.changed = s.changed || 'var(--s5)';
    }
  });
}

// ─── refresh loop ────────────────────────────────────────────
async function refreshAll() {
  if (state.loading || !state.token) return;
  state.loading = true; setStatus('Syncing…');
  $$('.card').forEach((c) => c.classList.add('loading'));
  try {
    const raw = await fetchAll();
    state.raw = raw; state.prevModel = state.model; state.model = buildModel(raw);
    if (params.get('svc') && !state.svcParamApplied) {
      state.svcParamApplied = true;
      state.selectedSvc = state.model.svcs.find((s) => s.meta.name === params.get('svc'))?.id || state.selectedSvc;
    }
    if (!state.selectedSvc || !state.model.svcs.some((s) => s.id === state.selectedSvc)) {
      state.selectedSvc = (state.model.active[0] || state.model.svcs[0])?.id || null;
    }
    detectChanges();
    state.lastOk = Date.now(); state.lastErr = null; state.firstLoad = false;
    if (state.view === 'demo') await pollSim();
    renderAll(); setStatus(`Synced ${clock()}`, 'ok');
  } catch (e) {
    if (e.status === 401 || e.status === 403) { showLogin('Please sign in again.'); }
    state.lastErr = e; setStatus(e.message, 'err');
    if (state.firstLoad) toast(e.message, 'err');
  } finally {
    state.loading = false; $$('.card').forEach((c) => c.classList.remove('loading')); updateLive();
  }
}
function startSync() {
  stopSync();
  if (state.syncSec > 0) state.syncTimer = setInterval(refreshAll, state.syncSec * 1000);
}
function stopSync() { clearInterval(state.syncTimer); state.syncTimer = null; }

function updateLive() {
  const pill = $('#live-pill'), txt = $('#live-text');
  if (!pill) return;
  let cls = '', text = 'Connecting…';
  if (state.lastErr && !state.lastOk) { cls = 'err'; text = 'Gateway unreachable'; }
  else if (state.lastOk) {
    const age = Math.round((Date.now() - state.lastOk) / 1000);
    const limit = Math.max(30, state.syncSec * 3);
    if (state.lastErr) { cls = 'err'; text = `Disconnected · last data ${age}s ago`; }
    else if (state.syncSec === 0) { cls = 'stale'; text = `Paused · data ${age}s old`; }
    else if (age > limit) { cls = 'stale'; text = `Stale · ${age}s ago`; }
    else { cls = 'ok'; text = `Live · updated ${age < 2 ? 'just now' : `${age}s ago`}`; }
  }
  pill.className = `live-pill ${cls}`; txt.textContent = text;
}

// ─── presenter simulator control ─────────────────────────────
async function simFetch(path, opts = {}) {
  const ctl = new AbortController(); const to = setTimeout(() => ctl.abort(), 2500);
  try { return await fetch(`${state.simUrl}${path}`, { ...opts, signal: ctl.signal }); } finally { clearTimeout(to); }
}
async function pollSim() {
  try {
    const r = await simFetch('/status');
    if (!r.ok) throw new Error(String(r.status));
    state.sim = { ok: true, data: await r.json() };
  } catch (_) { state.sim = { ok: false, data: null }; }
}
async function injectFault(service, scenario) {
  try {
    const r = await simFetch('/inject', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ service, scenario }) });
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.error || `HTTP ${r.status}`);
    const pretty = scenario === 'clear' ? 'Faults cleared' : `Injected "${scenario.replace('_', ' ')}"`;
    const m = SLOT[service] ? prettyName(service) : service;
    logActivity('presenter', `Presenter: ${pretty}${scenario === 'clear' && service === 'all' ? '' : ` on ${m}`}`, 'var(--s6)');
    toast(`${pretty} — ${m}. Watch the dashboard react.`, 'ok');
    if (scenario !== 'clear' && state.syncSec !== 5) { setSync(5); toast('Refresh interval set to 5 s for the demo', 'info'); }
    await pollSim(); renderAll(); setTimeout(refreshAll, 4000);
  } catch (e) { toast(`Could not reach the simulator: ${e.message}`, 'err'); }
}

// ─── view switching & boot ───────────────────────────────────
function setView(v) {
  state.view = v;
  $$('.nav-btn').forEach((b) => b.classList.toggle('active', b.dataset.view === v));
  $$('.view').forEach((s) => s.classList.toggle('hidden', s.id !== `view-${v}`));
  history.replaceState(null, '', `?view=${v}${state.selectedSvc && v === 'services' ? `&svc=${svcMeta(state.selectedSvc).name}` : ''}`);
  if (v === 'demo') pollSim().then(renderAll); else renderAll();
  window.scrollTo({ top: 0 });
}
function setSync(sec) {
  state.syncSec = sec; $('#sync-select').value = String(sec); startSync(); updateLive();
}
function selectService(id, goto = true) {
  state.selectedSvc = id;
  if (goto) setView('services'); else renderAll();
}

async function start() {
  showApp();
  try { (await api('/registry/services')).forEach((s) => state.registry.set(s.id, s)); } catch (_) { /* names fall back to ids */ }
  await refreshAll();
  startSync();
}

function init() {
  $('#gateway-url').value = state.gatewayUrl;
  $('#gateway-url').addEventListener('change', (e) => {
    state.gatewayUrl = e.target.value.trim().replace(/\/$/, ''); sessionStorage.setItem('iapi_gw', state.gatewayUrl); toast(`Gateway set to ${state.gatewayUrl}`, 'info');
  });
  $('#login-form').addEventListener('submit', (e) => { e.preventDefault(); login($('#username').value.trim(), $('#password').value); });
  $('#logout').addEventListener('click', logout);
  $('#refresh-btn').addEventListener('click', refreshAll);
  $$('.nav-btn').forEach((b) => b.addEventListener('click', () => setView(b.dataset.view)));
  $('#range-select').addEventListener('change', (e) => { state.rangeMin = +e.target.value; refreshAll(); });
  $('#sync-select').addEventListener('change', (e) => setSync(+e.target.value));
  $('#present-btn').addEventListener('click', togglePresent);
  window.addEventListener('keydown', (e) => {
    if (e.target.matches('input, select, textarea') || e.ctrlKey || e.metaKey || e.altKey || !state.token) return;
    const views = { 1: 'overview', 2: 'services', 3: 'pipeline', 4: 'demo' };
    if (views[e.key]) setView(views[e.key]);
    else if (e.key.toLowerCase() === 'r') refreshAll();
    else if (e.key.toLowerCase() === 'p') togglePresent();
  });
  let rz; new ResizeObserver(() => { clearTimeout(rz); rz = setTimeout(() => state.model && redrawCharts(), 120); }).observe($('#main'));
  setInterval(() => { updateLive(); tickCountdowns(); }, 1000);

  if (params.get('range')) { state.rangeMin = +params.get('range'); $('#range-select').value = String(state.rangeMin); }
  if (params.get('present') === '1') togglePresent(true);
  const wanted = params.get('view');
  if (wanted && ['overview', 'services', 'pipeline', 'demo'].includes(wanted)) {
    state.view = wanted;
    $$('.nav-btn').forEach((b) => b.classList.toggle('active', b.dataset.view === wanted));
    $$('.view').forEach((s) => s.classList.toggle('hidden', s.id !== `view-${wanted}`));
  }
  if (state.token) start();
  else if (params.get('autologin') === '1') login($('#username').value, $('#password').value);
  else showLogin('');
}
function togglePresent(force) {
  const on = typeof force === 'boolean' ? force : !document.documentElement.classList.contains('present');
  document.documentElement.classList.toggle('present', on);
  $('#present-btn').setAttribute('aria-pressed', String(on));
  $('#present-btn').textContent = on ? 'Exit present' : 'Present';
  if (state.model) setTimeout(redrawCharts, 50);
}
document.addEventListener('DOMContentLoaded', init);
