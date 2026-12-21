// Apex Observability — views. Every API-derived string goes through textContent / text nodes.
'use strict';

let redraws = [];
let deferred = [];
const later = (fn) => deferred.push(fn);
const flush = () => { const fns = deferred; deferred = []; fns.forEach((f) => f()); };
function redrawCharts() { redraws.forEach((f) => f()); }
function spark(host, data, color, opts) {
  const f = () => Charts.sparkline(host, data, color, opts);
  redraws.push(f); later(f);
}

const scoreStatus = (s) => (s == null ? 'unknown' : s >= 90 ? 'healthy' : s >= 70 ? 'warning' : s >= 50 ? 'degraded' : 'critical');

function statusChip(status, label) {
  const st = STATUS[status] || STATUS.unknown;
  return el('span', { class: `chip st-${status}` }, icon(st.icon, 13), label || st.label);
}
function sevChip(sev, label) {
  const k = (sev || 'low').toLowerCase();
  return el('span', { class: `chip sev-${k}` }, icon((SEVERITY[k] || SEVERITY.low).icon, 13), label || cap(k));
}
function riskChip(level) {
  const k = level || 'low';
  return el('span', { class: `chip sev-${k}` }, icon(k === 'low' ? 'check' : 'alert', 13), `${cap(k)} risk`);
}
const breachingNow = (s) => !!(s.breaching && s.failure && s.failure.failure_probability < 0.99);
const breachChip = () => el('span', { class: 'chip sev-critical' }, icon('alert', 13), 'Breaching now');
const avatar = (meta) => el('span', { class: 'mono-avatar', style: { '--sc': meta.color }, 'aria-hidden': 'true' }, meta.initials);
const legend = (items, bars) => el('div', { class: `legend${bars ? ' bars' : ''}` },
  items.map((i) => el('span', { class: 'legend-item' }, el('i', { style: { background: i.color } }), i.name)));

function head(title, sub, ...right) {
  return el('div', { class: 'card-head' }, el('div', {}, el('h3', {}, title), sub && el('div', { class: 'sub' }, sub)), el('div', { class: 'spacer' }, right));
}

// A chart card with a legend, a chart/table toggle, and resize-aware redraw.
function chartCard({ key, title, sub, items, bars, render, table }) {
  const host = el('div', { class: 'chart-host' });
  const toggle = el('button', { class: 'view-toggle', type: 'button', 'aria-label': `Switch ${title} between chart and table` });
  const draw = () => {
    host.replaceChildren();
    if (state.chartMode[key] === 'table') host.append(el('div', { class: 'table-scroll' }, table()));
    else render(host);
    toggle.textContent = state.chartMode[key] === 'table' ? 'Chart' : 'Table';
  };
  toggle.addEventListener('click', () => { state.chartMode[key] = state.chartMode[key] === 'table' ? 'chart' : 'table'; draw(); });
  redraws.push(draw); later(draw);
  return el('div', { class: 'card' }, head(title, sub, toggle), items && items.length > 1 && legend(items, bars), host);
}

const windowed = (rows, m) => rows.filter((r) => r.t >= m.fetchedAt - state.rangeMin * 60000);

// ─────────────────────────────────────────────────────────────
// Banner
// ─────────────────────────────────────────────────────────────
function updateBanner() {
  const b = $('#incident-banner'); const m = state.model;
  const crit = m.alerts.filter((a) => (a.severity || '').toLowerCase() === 'critical');
  const high = m.alerts.filter((a) => (a.severity || '').toLowerCase() === 'high');
  const hit = crit.length ? crit : high;
  if (!hit.length) { b.classList.add('hidden'); return; }
  b.className = `incident-banner${crit.length ? '' : ' warn'}`;
  const names = [...new Set(hit.map((a) => svcMeta(a.service_id).pretty))].join(', ');
  b.replaceChildren(icon(crit.length ? 'x' : 'alert', 18), el('strong', {}, `${hit.length} ${crit.length ? 'critical' : 'high-severity'} incident${hit.length > 1 ? 's' : ''} open`),
    el('span', { class: 'muted' }, `— ${names}`), el('button', { class: 'link-btn', onclick: () => setView('overview') }, 'View incidents'));
}

function renderAll() {
  if (!state.model) return;
  redraws = []; deferred = [];
  updateBanner();
  ({ overview: renderOverview, services: renderServices, pipeline: renderPipeline, demo: renderDemo })[state.view]();
  flush();
}

// ─────────────────────────────────────────────────────────────
// Overview
// ─────────────────────────────────────────────────────────────
function tile(label, valueNodes, deltaNode, sparkSpec) {
  const t = el('div', { class: 'card tile' }, el('div', { class: 'label' }, label), el('div', { class: 'value' }, valueNodes), el('div', { class: 'delta' }, deltaNode));
  if (sparkSpec) { const w = el('div', { class: 'spark-wrap' }); t.append(w); spark(w, sparkSpec.data, sparkSpec.color, sparkSpec.opts); }
  return t;
}

function heroTile(m) {
  const f = m.fleet; const status = scoreStatus(f.avgScore); const st = STATUS[status];
  const counts = Object.entries(f.byStatus).filter(([k]) => STATUS[k]).map(([k, n]) => `${n} ${STATUS[k].label.toLowerCase()}`).join(' · ');
  return el('div', { class: 'card tile hero' },
    el('div', { class: 'ring-wrap' }, Charts.ring(f.avgScore, st.color, 92, 8)),
    el('div', {}, el('div', { class: 'label' }, 'Fleet health'),
      el('div', { class: 'hero-figure' }, f.avgScore == null ? '—' : Math.round(f.avgScore), el('small', {}, ' /100'))),
    el('div', {}, statusChip(status), el('div', { class: 'hero-meta' }, `${f.reporting} of ${m.biz.length} services scored`), el('div', { class: 'hero-meta' }, counts || 'Waiting for traffic')));
}

function incidentsTile(m) {
  const total = m.alerts.length;
  const order = [['critical', 'var(--crit)'], ['high', 'var(--serious)'], ['medium', 'var(--warn)'], ['low', 'var(--good)']];
  const bar = el('div', { class: 'seg-bar', role: 'img', 'aria-label': order.map(([k]) => `${m.sev[k]} ${k}`).join(', ') },
    total ? order.filter(([k]) => m.sev[k]).map(([k, c]) => el('span', { style: { width: `${(m.sev[k] / total) * 100}%`, background: c } })) : null);
  const leg = el('div', { class: 'seg-legend' }, order.filter(([k]) => m.sev[k]).map(([k, c]) => el('span', {}, el('i', { class: 'legend-dot', style: { background: c, display: 'inline-block', width: '8px', height: '8px', borderRadius: '2px', marginRight: '5px' } }), `${m.sev[k]} ${k}`)));
  return el('div', { class: 'card tile' }, el('div', { class: 'label' }, 'Open incidents'),
    el('div', { class: 'value' }, total ? nf(total) : el('span', { style: { color: 'var(--ink)' } }, 'None')),
    el('div', { class: 'delta' }, total ? 'AI-prioritised, newest first' : el('span', {}, icon('check', 13), ' All clear')),
    total ? [bar, leg] : bar);
}

function narrate(s) {
  const bits = []; let score = 0; let color = 'var(--ink-3)';
  const f = s.failure;
  if (f?.contributing_features?.[0]?.feature === 'ongoing_failure') { bits.push('Failure in progress'); score += 100; color = 'var(--crit)'; }
  else if (breachingNow(s)) { bits.push('Over an alert threshold now'); score += 80; color = 'var(--crit)'; }
  else if (f && f.risk_level !== 'low') {
    const top = (f.contributing_features || []).filter((c) => c.contribution > 0)[0];
    bits.push(`${fmtPct(f.failure_probability, 0)} chance of failure within ${f.horizon_minutes || 30} min${top ? `, driven by ${featureLabel(top.feature).toLowerCase()}` : ''}`);
    score += f.failure_probability * 60; color = RISK_COLOR[f.risk_level];
  }
  if (s.anomaly?.is_anomaly) { bits.push('anomalous traffic/latency pattern'); score += 25; if (color === 'var(--ink-3)') color = 'var(--s5)'; }
  if (['warning', 'degraded', 'critical'].includes(s.status)) { bits.push(`health ${STATUS[s.status].label.toLowerCase()} (${Math.round(s.score ?? 0)})`); score += (100 - (s.score ?? 100)) * 0.5; if (color === 'var(--ink-3)') color = STATUS[s.status].color; }
  if (s.alerts.length) { bits.push(`${s.alerts.length} open alert${s.alerts.length > 1 ? 's' : ''}`); score += 10 * s.alerts.length; if (color === 'var(--ink-3)') color = 'var(--warn)'; }
  return { score, color, text: bits.join(' · ') };
}

function attentionCard(m) {
  const items = m.active.map((s) => ({ s, n: narrate(s) })).filter((x) => x.n.text && (!x.s.platform || x.s.status === 'critical' || x.s.alerts.length)).sort((a, b) => b.n.score - a.n.score).slice(0, 4);
  const body = items.length
    ? el('ul', { class: 'attn-list' }, items.map(({ s, n }) => el('li', { class: 'attn-item', style: { '--c': n.color }, tabindex: 0, role: 'button', onclick: () => selectService(s.id), onkeydown: (e) => { if (e.key === 'Enter') selectService(s.id); } },
      el('div', { class: 't' }, avatar(s.meta), s.meta.pretty), el('div', { class: 'd' }, n.text))))
    : el('div', { class: 'empty' }, el('strong', {}, 'Nothing needs attention'), 'Models see no elevated failure risk or anomalies across the fleet.');
  return el('div', { class: 'card' }, head('Needs attention', 'Ranked by the ML models — risk, anomalies, health, alerts'), body);
}

function svcCard(s) {
  const st = STATUS[s.status]; const color = s.meta.color;
  // The gateway only carries this console's own polling: bursty by nature, so its health is shown muted unless it is critical.
  const quiet = s.platform && s.status !== 'critical' && !s.alerts.length;
  const card = el('div', { class: `card svc-card${s.changed ? ' flash' : ''}`, tabindex: 0, role: 'button', style: { '--sc': color, '--flash': s.changed || 'var(--warn)' },
    'aria-label': `${s.meta.pretty}, ${st.label}. Open details`, onclick: () => selectService(s.id),
    onkeydown: (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); selectService(s.id); } } });
  const ringWrap = el('div', { class: 'score' }, Charts.ring(s.score, quiet ? 'var(--ink-3)' : st.color, 54, 6), el('span', { class: 'score-num' }, s.idle || s.score == null ? '—' : Math.round(s.score)));
  card.append(el('div', { class: 'svc-top' }, avatar(s.meta), el('div', {}, el('div', { class: 'svc-name' }, s.meta.pretty), el('div', { class: 'svc-id' }, s.meta.name)), ringWrap));
  const L = s.latest || {};
  card.append(el('div', { class: 'svc-stats' },
    el('div', {}, el('div', { class: 'k' }, 'Req / min'), el('div', { class: 'v' }, nf(L.rpm))),
    el('div', {}, el('div', { class: 'k' }, 'P99'), el('div', { class: 'v' }, fmtMs(+L.response_time_p99))),
    el('div', {}, el('div', { class: 'k' }, 'Errors'), el('div', { class: 'v' }, fmtPct(+L.error_rate)))));
  const w = el('div', { class: 'spark-wrap' }); card.append(w);
  spark(w, windowed(s.hist, state.model).slice(-60).map((r) => ({ v: r.n })), color, { zero: true });
  const f = s.failure;
  if (f) {
    const now = breachingNow(s);
    const c = now ? 'var(--crit)' : RISK_COLOR[f.risk_level] || 'var(--accent)';
    card.append(el('div', { class: 'risk-row', title: 'Probability of failure in the next 30 minutes' }, el('span', {}, 'Failure risk'), el('div', { class: 'meter', style: { '--m': c } }, el('i', { style: { width: `${now ? 100 : Math.max(2, f.failure_probability * 100)}%` } })), el('strong', { style: { color: 'var(--ink)' } }, now ? 'Now' : fmtPct(f.failure_probability, 0))));
  }
  const flags = el('div', { class: 'svc-flags' }, quiet ? el('span', { class: 'chip', style: { '--c': 'var(--ink-3)' }, title: 'Telemetry of the console polling the gateway; not business traffic' }, icon('monitor', 13), 'Platform · self-traffic') : statusChip(s.status));
  if (breachingNow(s)) flags.append(breachChip());
  else if (f && f.risk_level !== 'low') flags.append(riskChip(f.risk_level));
  if (s.anomaly?.is_anomaly) flags.append(el('span', { class: 'chip st-warning', style: { '--c': 'var(--s5)' } }, icon('bolt', 13), 'Anomaly'));
  if (s.alerts.length) flags.append(el('span', { class: 'chip sev-high' }, icon('alert', 13), `${s.alerts.length} alert${s.alerts.length > 1 ? 's' : ''}`));
  card.append(flags);
  return card;
}

function patchAlert(id, body, msg) {
  return request('PATCH', `/analytics/alerts/${id}`, body)
    .then(() => { toast(msg, 'ok'); return refreshAll(); })
    .catch((e) => toast(e.status === 403 ? 'Your role is read-only for alerts' : e.message, 'err'));
}
function incidentEl(a) {
  const sev = (a.severity || 'low').toLowerCase(); const m = svcMeta(a.service_id); const ml = a.ml_priority;
  const prSel = el('select', { class: 'sel-sm', 'aria-label': `Priority for alert on ${m.pretty}`, onchange: (e) => patchAlert(a.id, { priority: e.target.value }, `Priority set to ${e.target.value}`) },
    ['low', 'medium', 'high', 'critical'].map((p) => el('option', { value: p, selected: (a.priority || ml?.priority) === p }, `Priority: ${p}`)));
  return el('div', { class: 'incident', style: { '--c': sev === 'critical' ? 'var(--crit)' : sev === 'high' ? 'var(--serious)' : sev === 'medium' ? 'var(--warn)' : 'var(--good)' } },
    avatar(m),
    el('div', {}, el('div', { class: 'ttl' }, m.pretty, sevChip(sev), ml && el('span', { class: 'chip neutral', title: ml.rationale || '' }, icon('brain', 13), `ML: ${cap(ml.priority)} · ${Math.round((ml.confidence || 0) * 100)}%`)),
      el('div', { class: 'meta' }, `${a.triggering_metric} · opened ${ago(a.opened_at)}${a.alert_frequency_24h > 1 ? ` · ${a.alert_frequency_24h} alerts in 24 h` : ''}${a.message ? ` — ${a.message}` : ''}`)),
    el('div', { class: 'acts' }, prSel, el('button', { class: 'btn btn-sm', onclick: () => patchAlert(a.id, { closed: true }, 'Alert resolved') }, 'Resolve')));
}

function activityCard() {
  const rows = state.activity.slice(0, 40);
  return el('div', { class: 'card' }, head('Live activity', 'What just changed, as it happens'),
    rows.length ? el('ul', { class: 'feed' }, rows.map((a) => el('li', { style: { '--c': a.color } }, el('time', {}, clock(a.t)), el('span', { class: 'ic' }, icon(a.kind === 'alert' ? 'alert' : a.kind === 'resolved' ? 'check' : a.kind === 'presenter' ? 'play' : a.kind === 'anomaly' ? 'bolt' : a.kind === 'info' ? 'info' : 'chart', 14)), el('span', {}, a.text))))
      : el('div', { class: 'empty' }, 'Waiting for changes…'));
}

function renderOverview() {
  const m = state.model; const f = m.fleet; const root = $('#view-overview');
  const recent = f.series.filter((r) => r.t >= m.fetchedAt - 60 * 60000);
  const fcPct = f.fcDelta != null && f.fcCur ? (f.fcDelta / f.fcCur) * 100 : null;
  const tiles = el('div', { class: 'row cols-5' },
    heroTile(m),
    tile('Throughput', [nf(f.totalRpm), el('small', {}, 'req/min')],
      f.fcDelta != null ? el('span', {}, icon(f.fcDelta >= 0 ? 'up' : 'down', 13), ` Forecast +60 min: ${nf(f.fcTotal)} (${f.fcDelta >= 0 ? '+' : ''}${fcPct.toFixed(0)}%)`) : (f.stale ? 'Forecast unavailable (ML offline — showing last known)' : 'Forecast warming up…'),
      { data: recent.map((r) => ({ v: r.n })), color: 'var(--s1)', opts: { zero: true } }),
    tile('Worst P99 latency', fmtMs(f.worst?.v), f.worst ? `${f.worst.svc.meta.pretty} · alerts at 2 s` : 'No traffic yet',
      { data: recent.filter((r) => r.p99).map((r) => ({ v: r.p99 })), color: 'var(--s6)', opts: { zero: true } }),
    tile('Error rate', fmtPct(f.errRate), 'Fleet-wide · alerts at 10%',
      { data: recent.filter((r) => r.n).map((r) => ({ v: r.errN / r.n })), color: 'var(--s5)', opts: { zero: true } }),
    incidentsTile(m));

  const range = state.rangeMin;
  const items = m.biz.map((s) => ({ name: s.meta.pretty, color: s.meta.color }));
  const cfg = () => ({
    label: 'Requests per minute by service', bucketMinutes: range >= 180 ? 3 : 1, height: 250,
    series: m.biz.map((s) => ({ name: s.meta.pretty, color: s.meta.color, data: windowed(s.hist, m).map((r) => ({ t: r.t, v: r.n })) })),
    yFmt: (v) => `${nf(v)} req/min`,
  });
  const throughput = chartCard({
    key: 'ov-throughput', title: 'Fleet throughput by service', sub: `Requests per minute · last ${range >= 60 ? `${range / 60} h` : `${range} min`}`, items, bars: true,
    render: (host) => Charts.stackedColumns(host, cfg()), table: () => Charts.seriesTable(cfg(), (v) => nf(v)),
  });

  const fleetGrid = el('div', {}, el('div', { class: 'view-title', style: { margin: '6px 0 12px' } }, el('h1', { style: { fontSize: '1.1rem' } }, 'Service fleet'), el('p', { class: 'small' }, `${m.active.length} receiving traffic${m.svcs.length > m.active.length ? ` · ${m.svcs.length - m.active.length} idle` : ''} · click a service for details`)),
    el('div', { class: 'fleet-grid' }, m.svcs.filter((s) => !s.idle).map(svcCard)));

  const incidents = el('div', { class: 'card' }, head('Open incidents', 'Opened by the alerting job when P99 > 2 s or errors > 10%; priority assigned by the ML classifier'),
    m.alerts.length ? el('div', { class: 'incident-list' }, m.alerts.slice(0, 8).map(incidentEl)) : el('div', { class: 'empty' }, el('strong', {}, 'No open incidents'), 'Inject a fault from the Demo control view to see one open.'));

  root.replaceChildren(tiles, el('div', { class: 'row cols-2-1' }, throughput, attentionCard(m)), fleetGrid, el('div', { class: 'row cols-2-1' }, incidents, activityCard()));
  const idle = m.svcs.filter((s) => s.idle);
  if (idle.length) root.append(el('p', { class: 'small muted' }, `Idle services (no traffic in the last window): ${idle.map((s) => s.meta.pretty).join(', ')}`));
}

// ─────────────────────────────────────────────────────────────
// Services (drill-down)
// ─────────────────────────────────────────────────────────────
function shapList(f) {
  const feats = (f.contributing_features || []).slice(0, 5);
  if (!feats.length) return el('div', { class: 'empty' }, 'No explanation available');
  if (feats[0].feature === 'ongoing_failure') return el('div', { class: 'small muted' }, 'A failure is already under way on the latest windows (P99 or error rate past the failure thresholds), so the probability is pinned to 100% instead of asking the model.');
  const max = Math.max(...feats.map((c) => Math.abs(c.contribution)), 0.001);
  return el('div', {}, el('div', { class: 'shap', role: 'list' }, feats.map((c) => el('div', { class: 'shap-row', role: 'listitem', title: `${featureLabel(c.feature)}: ${c.contribution >= 0 ? '+' : ''}${c.contribution.toFixed(2)} (log-odds)` },
    el('span', { class: 'n' }, featureLabel(c.feature)),
    el('div', { class: 'shap-track' }, el('span', { class: `shap-bar ${c.contribution >= 0 ? 'pos' : 'neg'}`, style: { width: `${(Math.abs(c.contribution) / max) * 50}%` } })),
    el('span', { class: 'v' }, `${c.contribution >= 0 ? '+' : ''}${c.contribution.toFixed(2)}`)))),
  el('div', { class: 'axis-note' }, el('span', {}, '← lowers risk'), el('span', {}, 'raises risk →')));
}

function renderServices() {
  const m = state.model; const root = $('#view-services');
  const s = m.svcs.find((x) => x.id === state.selectedSvc) || m.svcs[0];
  if (!s) { root.replaceChildren(el('div', { class: 'empty' }, 'No services registered yet.')); return; }
  const picker = el('div', { class: 'svc-picker', role: 'tablist', 'aria-label': 'Services' }, m.svcs.map((x) => el('button', { class: `pick${x.id === s.id ? ' active' : ''}`, role: 'tab', 'aria-selected': String(x.id === s.id), style: { '--sc': x.meta.color, '--c': x.platform && x.status !== 'critical' && !x.alerts.length ? 'var(--ink-3)' : STATUS[x.status].color }, onclick: () => selectService(x.id, false) },
    avatar(x.meta), el('span', { class: 'pn' }, x.meta.pretty), el('span', { class: 'ps', title: STATUS[x.status].label }))));

  const L = s.latest || {}; const hist = windowed(s.hist, m);
  const lastT = hist.length ? hist[hist.length - 1].t : m.fetchedAt;
  const color = s.meta.color;
  const pts = (key) => hist.filter((r) => r[key] != null).map((r) => ({ t: r.t, v: r[key] }));
  const maxOf = (key) => Math.max(0, ...hist.map((r) => r[key] || 0));

  const header = el('div', { class: 'card' },
    el('div', { class: 'detail-head' }, avatar(s.meta), el('div', {}, el('h2', {}, s.meta.pretty), el('div', { class: 'muted small' }, `${s.meta.name} · last window ${L.window_start ? ago(L.window_end || L.window_start) : '—'}`)), el('div', { style: { marginLeft: 'auto', display: 'flex', gap: '8px', alignItems: 'center' } }, statusChip(s.status), s.score != null && el('strong', { style: { fontSize: '1.6rem' } }, Math.round(s.score)))),
    el('div', { class: 'kv-grid', style: { marginTop: '14px' } },
      el('div', { class: 'kv' }, el('div', { class: 'k' }, 'Requests / min'), el('div', { class: 'v' }, nf(L.rpm))),
      el('div', { class: 'kv' }, el('div', { class: 'k' }, 'P99 latency'), el('div', { class: 'v' }, fmtMs(+L.response_time_p99))),
      el('div', { class: 'kv' }, el('div', { class: 'k' }, 'Error rate'), el('div', { class: 'v' }, fmtPct(+L.error_rate))),
      el('div', { class: 'kv' }, el('div', { class: 'k' }, 'CPU · Memory'), el('div', { class: 'v' }, L.cpu_usage_pct != null ? `${Math.round(L.cpu_usage_pct)}% · ${Math.round(L.memory_usage_pct)}%` : '—'))));

  const horizon = s.forecast?.horizon_minutes || 60; const ci = s.forecast?.confidence_interval;
  const tput = () => ({ label: `${s.meta.pretty} requests per minute`, height: 210, yFmt: (v) => `${nf(v)} req/min`,
    series: [{ name: 'Requests / min', color, data: pts('n') }],
    forecast: s.forecast ? { t: lastT + horizon * 60000, v: s.forecast.predicted_rpm, lo: ci?.lower, hi: ci?.upper, color, label: `Forecast +${horizon} min${ci ? ' (90% interval)' : ''}` } : null });
  const lat = () => ({ label: `${s.meta.pretty} latency`, height: 210, yFmt: fmtMs, yTick: (v) => (v >= 1000 ? `${v / 1000}s` : String(v)),
    series: [{ name: 'Mean', color: 'var(--ink-2)', data: pts('mean') }, { name: 'P95', color: 'var(--s6)', data: pts('p95') }, { name: 'P99', color, data: pts('p99') }],
    thresholds: [{ v: 2000, label: 'Alert threshold 2 s', include: maxOf('p99') > 700 }] });
  const err = () => ({ label: `${s.meta.pretty} error rate`, height: 210, yFmt: (v) => `${v.toFixed(1)}%`, yTick: (v) => `${v}%`,
    series: [{ name: 'Error rate', color: 'var(--s5)', data: pts('err').map((p) => ({ t: p.t, v: p.v * 100 })) }],
    thresholds: [{ v: 10, label: 'Alert threshold 10%', include: maxOf('err') * 100 > 3.5 }] });
  const res = () => ({ label: `${s.meta.pretty} resource usage`, height: 210, yMax: 100, yFixed: true, yFmt: (v) => `${v.toFixed(0)}%`, yTick: (v) => `${v}%`,
    series: [{ name: 'CPU', color: 'var(--s1)', data: pts('cpu') }, { name: 'Memory', color: 'var(--s5)', data: pts('mem') }], empty: 'No CPU/memory telemetry reported for this service' });

  const charts = el('div', { class: 'charts-2' },
    chartCard({ key: 'sv-tput', title: 'Traffic & forecast', sub: s.forecast ? `Model: ${s.forecast.model_mode || 'n/a'} ${s.forecast.model_version || ''}` : 'Forecast unavailable', render: (h) => Charts.lineChart(h, tput()), table: () => Charts.seriesTable(tput(), nf) }),
    chartCard({ key: 'sv-lat', title: 'Latency', sub: 'Mean / P95 / P99 per minute', items: [{ name: 'Mean', color: 'var(--ink-2)' }, { name: 'P95', color: 'var(--s6)' }, { name: 'P99', color }], render: (h) => Charts.lineChart(h, lat()), table: () => Charts.seriesTable(lat(), fmtMs) }),
    chartCard({ key: 'sv-err', title: 'Error rate', sub: '4xx + 5xx share of requests', render: (h) => Charts.lineChart(h, err()), table: () => Charts.seriesTable(err(), (v) => `${v.toFixed(2)}%`) }),
    chartCard({ key: 'sv-res', title: 'CPU & memory', sub: 'Host resource telemetry', items: [{ name: 'CPU', color: 'var(--s1)' }, { name: 'Memory', color: 'var(--s5)' }], render: (h) => Charts.lineChart(h, res()), table: () => Charts.seriesTable(res(), (v) => `${v.toFixed(0)}%`) }));

  // Right column: ML insight
  const f = s.failure;
  const risk = el('div', { class: 'card' }, head('Failure risk', 'Chance of a failure in the next 30 minutes'),
    breachingNow(s) ? [el('div', { class: 'big-risk' }, el('div', { class: 'figure' }, 'Now'), breachChip()),
      el('div', { class: 'small muted', style: { marginTop: '10px' } }, 'The latest window is over an alert threshold (P99 above 2 s or errors above 10%), so a forecast of the next 30 minutes does not apply.')]
    : f ? [el('div', { class: 'big-risk' }, el('div', { class: 'figure' }, fmtPct(f.failure_probability, 0)), riskChip(f.risk_level), el('div', { class: 'meter', style: { '--m': RISK_COLOR[f.risk_level] || 'var(--accent)', flex: 1 } }, el('i', { style: { width: `${Math.max(2, f.failure_probability * 100)}%` } }))),
      el('div', { class: 'eyebrow', style: { margin: '14px 0 8px' } }, 'Why — top contributing signals (SHAP)'), shapList(f),
      el('div', { class: 'small muted', style: { marginTop: '10px' } }, `XGBoost · ${f.model_mode || ''} ${f.model_version || ''}`)]
      : el('div', { class: 'empty' }, 'Prediction unavailable'));
  const a = s.anomaly;
  const anomaly = el('div', { class: 'card' }, head('Anomaly detection', 'Isolation Forest on current metrics'),
    a ? [el('div', { class: 'big-risk' }, el('div', { class: 'figure' }, (+a.anomaly_score).toFixed(2)), a.is_anomaly ? el('span', { class: 'chip', style: { '--c': 'var(--s5)' } }, icon('bolt', 13), 'Anomalous') : statusChip('healthy', 'Normal'),
      el('div', { class: 'meter', style: { '--m': a.is_anomaly ? 'var(--s5)' : 'var(--good)', flex: 1 }, title: 'Score 0.5 marks the model threshold' }, el('i', { style: { width: `${a.anomaly_score * 100}%` } }))),
      el('div', { class: 'small muted', style: { marginTop: '8px' } }, `0 = typical · 0.5 = model threshold · 1 = most unusual · ${a.model_mode || ''} ${a.model_version || ''}`)]
      : el('div', { class: 'empty' }, 'Prediction unavailable'));
  const comps = s.components; const compDefs = [['error', 'Errors'], ['latency', 'Latency'], ['traffic', 'Traffic stability'], ['resource', 'Resources']];
  const health = el('div', { class: 'card' }, head('Health breakdown', 'Weighted: errors 30% · latency 30% · traffic 20% · resources 20%'),
    compDefs.map(([k, n]) => { const v = comps[k]; const c = v == null ? 'var(--ink-3)' : STATUS[scoreStatus(v * 100)].color;
      return el('div', { class: 'comp' }, el('span', { class: 'n' }, n), el('div', { class: 'meter', style: { '--m': c } }, el('i', { style: { width: `${v == null ? 0 : v * 100}%` } })), el('span', { class: 'p' }, v == null ? 'n/a' : Math.round(v * 100))); }),
    el('div', { class: 'small muted' }, 'Signals without data are excluded and the weights renormalised.'));
  const inc = el('div', { class: 'card' }, head('Open incidents', null), s.alerts.length ? el('div', { class: 'incident-list' }, s.alerts.map(incidentEl)) : el('div', { class: 'empty' }, 'No open incidents for this service'));

  root.replaceChildren(el('div', { class: 'svc-layout' }, picker, el('div', { style: { display: 'grid', gap: '18px', minWidth: 0 } }, header,
    el('div', { class: 'row cols-2-1' }, charts, el('div', { style: { display: 'grid', gap: '18px', alignContent: 'start' } }, risk, anomaly)), el('div', { class: 'row cols-2-1' }, inc, health))));
}

// ─────────────────────────────────────────────────────────────
// Pipeline & models
// ─────────────────────────────────────────────────────────────
// Offline evaluation of the models shipped in the repo (synthetic data; chronological hold-out).
const MODELS = [
  { key: 'traffic', name: 'Traffic forecast', algo: 'XGBoost regressor per horizon (15/30/60/360 min)', out: 'Predicted req/min + 90% conformal interval', eval: 'MAPE 7.5–8.7% (noise floor 6.5%) · interval coverage 0.90' },
  { key: 'failure', name: 'Failure prediction', algo: 'XGBoost on level and trend features + SHAP', out: 'P(failure within 30 min) + top drivers', eval: 'Precision 0.79 · recall 0.39 · PR-AUC 0.42 vs 0.10 threshold rule (5 seeds)' },
  { key: 'anomaly', name: 'Anomaly detection', algo: 'Isolation Forest (unsupervised)', out: 'Anomaly score, 0.5 = decision threshold', eval: 'Recall 0.90 · precision 0.43 · false-positive 1.3% (5 seeds)' },
  { key: 'health', name: 'Health score', algo: 'Weighted composite (rule-based)', out: '0–100 score + component breakdown', eval: 'Deterministic — no learned model' },
  { key: 'alerts', name: 'Alert prioritisation', algo: 'Random forest on alert outcomes', out: 'Low / Medium / High / Critical + confidence', eval: 'Macro-F1 0.64 vs 0.55 for the rule baseline (5 seeds)' },
];

function node(ic, title, sub, stat, unit, cls) {
  return el('div', { class: `node ${cls || ''}` }, el('h4', {}, icon(ic, 16), title), el('div', { class: 'nm' }, sub), stat != null && el('div', { class: 'stat' }, stat, unit && el('small', {}, unit)));
}

function renderPipeline() {
  const m = state.model; const root = $('#view-pipeline'); const f = m.fleet;
  const lagS = Math.max(0, ...m.active.map((s) => (s.latest.window_end ? (Date.now() - Date.parse(s.latest.window_end)) / 1000 : 0)));
  const live = {
    traffic: m.svcs.map((s) => s.forecast).find(Boolean), failure: m.svcs.map((s) => s.failure).find((x) => x && x.model_mode),
    anomaly: m.svcs.map((s) => s.anomaly).find((x) => x && x.model_mode), alerts: m.alerts.map((a) => a.ml_priority).find(Boolean) || state.lastAlertModel, health: { model_mode: 'rule_based', model_version: 'weights v1' },
  };
  if (live.alerts) state.lastAlertModel = live.alerts;
  const arrow = () => el('div', { class: 'arrow', 'aria-hidden': 'true' });
  const circuit = f.stale ? 'open — serving cached' : 'closed';
  const ingest = el('div', { class: 'card' }, head('Ingest path', 'Every request becomes an event; nothing blocks the gateway', el('div', { class: 'links' }, el('a', { class: 'btn btn-sm', href: 'http://localhost:8091', target: '_blank', rel: 'noopener' }, 'Open Kafka UI ', icon('open', 12)))),
    el('div', { class: 'flow' }, node('gate', 'Gateway / traffic', 'JWT + RBAC, captures telemetry', nf(f.totalRpm), 'req/min'), arrow(),
      node('kafka', 'Kafka', 'topic api-logs · 6 partitions', '6', 'topics', 'kafka'), arrow(),
      node('server', 'Metrics collector', 'dedup key · DLQ on bad events', nf(f.totalRpm), 'rows/min'), arrow(),
      node('db', 'PostgreSQL', 'api_logs → partitioned metrics', `${Math.round(lagS)}`, 's data lag')),
    el('div', { class: 'topic-row' }, ['api-logs', 'api-logs-dlq', 'metrics', 'alerts', 'predictions', 'service-health'].map((t) => el('span', { class: 'topic' }, t))));
  const insight = el('div', { class: 'card' }, head('Insight path', 'Windows → alerts → five ML modules → circuit-breaker-protected dashboard', el('div', { class: 'links' }, el('a', { class: 'btn btn-sm', href: 'http://localhost:8000/docs', target: '_blank', rel: 'noopener' }, 'ML API docs ', icon('open', 12)))),
    el('div', { class: 'flow' }, node('chart', 'Analytics', '1m / 5m / 1h windows · alerting', nf(m.alerts.length), 'open alerts'), arrow(),
      node('brain', 'ML service', 'FastAPI · 5 modules', '5', 'models', 'ml'), arrow(),
      node('server', 'Dashboard service', `Resilience4j circuit: ${circuit}`, state.syncSec ? `${state.syncSec}` : 'paused', state.syncSec ? 's polling' : ''), arrow(),
      node('monitor', 'This UI', 'static SPA, no build step', `${m.active.length}`, 'services live')));

  const cards = MODELS.map((d) => { const lv = live[d.key];
    return el('div', { class: 'card model-card' }, el('h4', {}, icon('brain', 16), d.name, el('span', { class: `chip ${lv && lv.model_mode === 'trained' ? 'st-healthy' : 'st-warning'}`, style: { marginLeft: 'auto' } }, lv ? (lv.model_mode === 'rule_based' ? 'rule-based' : lv.model_mode || 'n/a') : (d.key === 'alerts' ? 'standby' : 'no data'))),
      el('div', { class: 'algo' }, d.algo), el('dl', {}, el('dt', {}, 'Output'), el('dd', {}, d.out), el('dt', {}, 'Offline eval'), el('dd', {}, d.eval), el('dt', {}, 'Live version'), el('dd', {}, lv?.model_version || '—'))); });

  const fresh = el('div', { class: 'card' }, head('Data freshness', 'Latest one-minute window per service'),
    el('div', { class: 'table-wrap' }, el('table', { class: 'modern-table' },
      el('thead', {}, el('tr', {}, ['Service', 'Window ended', 'Req/min', 'P99', 'Error rate', 'CPU', 'Health'].map((h, i) => el('th', { class: i > 1 ? 'num' : '' }, h)))),
      el('tbody', {}, m.svcs.map((s) => el('tr', {}, el('td', {}, el('span', { style: { display: 'inline-flex', gap: '8px', alignItems: 'center' } }, avatar(s.meta), s.meta.pretty)), el('td', {}, s.latest.window_end ? ago(s.latest.window_end) : '—'),
        el('td', { class: 'num' }, nf(s.latest.rpm)), el('td', { class: 'num' }, fmtMs(+s.latest.response_time_p99)), el('td', { class: 'num' }, fmtPct(+s.latest.error_rate)),
        el('td', { class: 'num' }, s.latest.cpu_usage_pct != null ? `${Math.round(s.latest.cpu_usage_pct)}%` : '—'), el('td', { class: 'num' }, statusChip(s.status))))))));

  root.replaceChildren(el('div', { class: 'view-title' }, el('h1', {}, 'Pipeline & models'), el('p', {}, 'Event-driven architecture, live — and the five ML modules behind the predictions')),
    ingest, insight, el('div', { class: 'row cols-3' }, cards.slice(0, 3)), el('div', { class: 'row cols-1-1' }, cards.slice(3)), fresh,
    el('p', { class: 'small muted' }, 'Offline evaluation figures come from the latest training run on synthetic data with a chronological hold-out; they are not production accuracy claims.'));
}

// ─────────────────────────────────────────────────────────────
// Demo control
// ─────────────────────────────────────────────────────────────
const SCN = [
  { id: 'latency_spike', title: 'Latency spike', cls: 's-warn', ic: 'bolt', desc: 'P99 jumps ×4.5 for 6 min. The anomaly detector flags it; the alerting job opens a latency alert.' },
  { id: 'error_burst', title: 'Error burst', cls: 's-serious', ic: 'alert', desc: '~25% of requests fail for 5 min. An error-rate alert opens and the health score drops.' },
  { id: 'outage', title: 'Hard outage', cls: 's-crit', ic: 'x', desc: 'Errors and multi-second P99 for 8 min. Critical alert, health → critical. Failure risk reads 100% once it has lasted about 5 minutes.' },
  { id: 'slow_burn', title: 'Slow-burn failure', cls: 's-info', ic: 'chart', desc: 'Degrades for 12 min, then fails. Watch the failure-risk model react to the ramp before the outage lands.' },
];

function tickCountdowns() {
  $$('[data-ends]').forEach((n) => {
    const s = Math.max(0, Math.round((Date.parse(n.dataset.ends) - Date.now()) / 1000));
    n.textContent = `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')} left`;
  });
}

function renderDemo() {
  const m = state.model; const root = $('#view-demo'); const sim = state.sim;
  const targets = m.svcs.filter((s) => !s.idle);
  if (!state.demoTarget || !targets.some((s) => s.meta.name === state.demoTarget)) state.demoTarget = (targets.find((s) => s.meta.name === 'payments-api') || targets[0])?.meta.name;
  const tgt = targets.find((s) => s.meta.name === state.demoTarget);
  const off = sim.ok !== true;
  const sel = el('select', { class: 'select', 'aria-label': 'Target service', onchange: (e) => { state.demoTarget = e.target.value; renderAll(); } },
    targets.map((s) => el('option', { value: s.meta.name, selected: s.meta.name === state.demoTarget }, s.meta.pretty)));

  const callout = off ? el('div', { class: 'incident', style: { '--c': 'var(--warn)', marginBottom: '14px', gridTemplateColumns: 'auto 1fr' } }, icon('alert', 18),
    el('div', {}, el('div', { class: 'ttl' }, sim.ok === false ? 'Simulator control API not reachable' : 'Checking simulator…'),
      el('div', { class: 'meta' }, `Expected at ${state.simUrl}. Start it with `, el('code', {}, 'docker compose up -d traffic-simulator'), '.'))) : null;

  const active = sim.data ? Object.entries(sim.data.services).filter(([, v]) => v.episode) : [];
  const activeList = el('div', {}, active.length ? active.map(([name, v]) => el('div', { class: 'active-ep' }, avatar(svcMeta([...state.registry.values()].find((r) => r.name === name)?.id || name)), el('strong', {}, prettyName(name)),
    el('span', { class: `chip ${v.episode === 'failure' ? 'sev-critical' : 'sev-medium'}` }, icon('alert', 13), v.episode.replace('-', ' ')), el('span', { class: 'cd', 'data-ends': v.ends_at }, '')))
    : el('div', { class: 'small muted' }, off ? '' : 'No faults active — traffic is nominal (the simulator also injects random faults at the training rate).'));

  const control = el('div', { class: 'card' }, head('Inject a fault', 'Drives the live traffic simulator. Everything downstream is real: Kafka → collector → windows → alerts → ML.'),
    callout, el('div', { class: 'ctl-row' }, el('label', { for: 'demo-target', class: 'muted small' }, 'Target service'), (sel.id = 'demo-target', sel),
      el('button', { class: 'btn', disabled: off, onclick: () => injectFault('all', 'clear') }, 'Clear all faults')),
    el('div', { class: 'scn-grid' }, SCN.map((s) => el('button', { class: `scn ${s.cls}`, disabled: off, onclick: () => injectFault(state.demoTarget, s.id) }, el('strong', {}, icon(s.ic, 16), s.title), el('span', {}, s.desc)))),
    el('div', { class: 'eyebrow', style: { margin: '18px 0 8px' } }, 'Active faults'), activeList);

  const steps = el('div', { class: 'card' }, head('Presenter script', 'What the audience will see, in order'),
    el('ol', { class: 'steps' },
      el('li', {}, el('span', {}, el('strong', {}, 'Click a scenario. '), 'The simulator changes latency / errors for that service within a second.')),
      el('li', {}, el('span', {}, el('strong', {}, 'Within ~1 min: '), 'the minute window closes — the charts and the service card show the spike; the activity feed narrates it.')),
      el('li', {}, el('span', {}, el('strong', {}, 'Within ~90 s: '), 'the alerting job opens an alert; the ML classifier assigns it a priority; a toast and the red banner appear.')),
      el('li', {}, el('span', {}, el('strong', {}, 'Meanwhile: '), 'health score falls and the failure-risk model rises — open the Services view for the SHAP drivers.')),
      el('li', {}, el('span', {}, el('strong', {}, 'Recovery: '), 'when the fault ends the alert auto-closes and health recovers. Or press “Clear all faults”.'))),
    el('div', { class: 'links', style: { marginTop: '14px' } }, el('a', { class: 'btn btn-sm', href: 'http://localhost:8091', target: '_blank', rel: 'noopener' }, 'Kafka UI ', icon('open', 12)), el('button', { class: 'btn btn-sm', onclick: () => setView('pipeline') }, 'Pipeline view')));

  const rows = tgt ? windowed(tgt.hist, m).filter((r) => r.t >= m.fetchedAt - 30 * 60000) : [];
  const lc = (key, name, color, scale = 1) => ({ label: `${name} for ${tgt?.meta.pretty}`, height: 170, yFmt: key === 'p99' ? fmtMs : (v) => `${v.toFixed(1)}%`, yTick: key === 'p99' ? undefined : (v) => `${v}%`,
    series: [{ name, color, data: rows.filter((r) => r[key] != null).map((r) => ({ t: r.t, v: r[key] * scale })) }],
    thresholds: key === 'p99' ? [{ v: 2000, label: 'Alert 2 s', include: Math.max(0, ...rows.map((r) => r.p99 || 0)) > 700 }] : [{ v: 10, label: 'Alert 10%', include: Math.max(0, ...rows.map((r) => r.err || 0)) * 100 > 3.5 }] });
  const impact = tgt && el('div', { class: 'card' }, head(`Impact monitor — ${tgt.meta.pretty}`, 'Last 30 minutes, refreshed with the dashboard'),
    el('div', { class: 'kv-grid', style: { marginBottom: '14px' } },
      el('div', { class: 'kv' }, el('div', { class: 'k' }, 'Health'), el('div', { class: 'v' }, tgt.score != null ? Math.round(tgt.score) : '—', ' ', statusChip(tgt.status))),
      el('div', { class: 'kv' }, el('div', { class: 'k' }, 'Failure risk'), el('div', { class: 'v' }, breachingNow(tgt) ? breachChip() : tgt.failure ? fmtPct(tgt.failure.failure_probability, 0) : '—')),
      el('div', { class: 'kv' }, el('div', { class: 'k' }, 'P99'), el('div', { class: 'v' }, fmtMs(+tgt.latest.response_time_p99))),
      el('div', { class: 'kv' }, el('div', { class: 'k' }, 'Open alerts'), el('div', { class: 'v' }, tgt.alerts.length))),
    el('div', { class: 'charts-2' },
      chartCard({ key: 'demo-p99', title: 'P99 latency', render: (h) => Charts.lineChart(h, lc('p99', 'P99', tgt.meta.color)), table: () => Charts.seriesTable(lc('p99', 'P99', tgt.meta.color), fmtMs) }),
      chartCard({ key: 'demo-err', title: 'Error rate', render: (h) => Charts.lineChart(h, lc('err', 'Error rate', 'var(--s5)', 100)), table: () => Charts.seriesTable(lc('err', 'Error rate', 'var(--s5)', 100), (v) => `${v.toFixed(1)}%`) })));

  root.replaceChildren(el('div', { class: 'view-title' }, el('h1', {}, 'Demo control'), el('p', {}, 'Break something on purpose and watch the platform notice')),
    el('div', { class: 'row cols-2-1' }, control, steps), impact || '', el('div', { class: 'card' }, head('Live activity', null), activityFeedOnly()));
  tickCountdowns();
}
function activityFeedOnly() {
  const rows = state.activity.slice(0, 30);
  return rows.length ? el('ul', { class: 'feed' }, rows.map((a) => el('li', { style: { '--c': a.color } }, el('time', {}, clock(a.t)), el('span', { class: 'ic' }, icon('chart', 14)), el('span', {}, a.text)))) : el('div', { class: 'empty' }, 'Waiting for changes…');
}
