// Tiny dependency-free SVG chart kit for the dashboard (works offline).
//
// Conventions (see the dataviz spec this follows):
//  - 2px lines, >=8px end-dots with a 2px surface ring, ~10% area wash
//  - hairline solid gridlines, recessive axes, text in ink tokens (never series colour)
//  - one crosshair tooltip listing every series at the nearest X; values lead, names follow
//  - bars: <=24px, 4px rounded data end, 2px surface gap between stacked segments
//  - every chart has a table view and keyboard-reachable tooltips
(function (global) {
  const NS = 'http://www.w3.org/2000/svg';

  const svg = (tag, attrs = {}, ...kids) => {
    const n = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) if (v != null) n.setAttribute(k, v);
    kids.flat().forEach((c) => c != null && n.append(c));
    return n;
  };
  const html = (tag, cls, text) => {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  };

  // ─── scales & ticks ───────────────────────────────────────────
  function niceScale(max, target = 4) {
    if (!isFinite(max) || max <= 0) return { max: 1, ticks: [0, 0.5, 1] };
    const raw = max / target;
    const mag = 10 ** Math.floor(Math.log10(raw));
    const norm = raw / mag;
    const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10) * mag;
    const top = Math.ceil(max / step - 1e-9) * step;
    const ticks = [];
    for (let v = 0; v <= top + step * 1e-6; v += step) ticks.push(+v.toFixed(10));
    return { max: top, ticks };
  }

  function timeTicks(t0, t1, target = 6) {
    const span = t1 - t0;
    const steps = [1, 2, 5, 10, 15, 30, 60, 120, 180, 360].map((m) => m * 60000);
    const step = steps.find((s) => span / s <= target) || steps[steps.length - 1];
    const off = new Date(t0).getTimezoneOffset() * 60000; // align to local clock
    const out = [];
    for (let t = Math.ceil((t0 - off) / step) * step + off; t <= t1; t += step) out.push(t);
    return out;
  }

  const fmtClock = (t) =>
    new Date(t).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });

  const compact = (v) => {
    const a = Math.abs(v);
    if (a >= 1e6) return (v / 1e6).toFixed(1).replace(/\.0$/, '') + 'M';
    if (a >= 1e4) return Math.round(v / 1e3) + 'K';
    return Number.isInteger(v) ? v.toLocaleString() : String(+v.toFixed(2));
  };

  // ─── shared frame: axes, grid, hit layer, tooltip ─────────────
  function frame(host, cfg, geom, yScale, xDomain, xTicks) {
    const { W, H, m } = geom;
    const root = svg('svg', {
      viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: 'chart-svg', role: 'img',
      'aria-label': cfg.label || cfg.title || 'chart',
    });
    const x = (t) => m.l + ((t - xDomain[0]) / (xDomain[1] - xDomain[0])) * (W - m.l - m.r);
    const y = (v) => H - m.b - (v / yScale.max) * (H - m.t - m.b);

    yScale.ticks.forEach((v) => {
      root.append(svg('line', { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v), class: v === 0 ? 'c-axis' : 'c-grid' }));
      root.append(svg('text', { x: m.l - 8, y: y(v) + 4, class: 'c-tick', 'text-anchor': 'end' },
        (cfg.yTick || compact)(v)));
    });
    xTicks.forEach((t) => {
      root.append(svg('text', { x: x(t), y: H - 6, class: 'c-tick', 'text-anchor': 'middle' }, fmtClock(t)));
    });
    (cfg.thresholds || []).forEach((th) => {
      if (th.v > yScale.max) return;
      root.append(svg('line', { x1: m.l, x2: W - m.r, y1: y(th.v), y2: y(th.v), class: 'c-threshold' }));
      root.append(svg('text', { x: W - m.r - 4, y: y(th.v) - 5, class: 'c-thlabel', 'text-anchor': 'end' }, th.label));
    });
    return { root, x, y };
  }

  function attachHover(host, root, geom, xs, rowsAt, xOf, label) {
    // xs: sorted x positions (px); rowsAt(i) -> {title, rows:[{color,name,value}]}
    const { W, H, m } = geom;
    const cross = svg('line', { y1: m.t, y2: H - m.b, class: 'c-cross', visibility: 'hidden' });
    const dotsG = svg('g');
    root.append(cross, dotsG);
    const tip = html('div', 'chart-tip');
    tip.hidden = true;
    host.append(tip);
    const hit = svg('rect', {
      x: m.l, y: m.t, width: W - m.l - m.r, height: H - m.t - m.b, fill: 'transparent',
      tabindex: '0', class: 'c-hit', 'aria-label': `${label || 'chart'}: use arrow keys to read values`,
    });
    root.append(hit);

    let cur = -1;
    function show(i, clientX) {
      if (i < 0 || i >= xs.length) return;
      cur = i;
      const px = xs[i];
      cross.setAttribute('x1', px); cross.setAttribute('x2', px); cross.setAttribute('visibility', 'visible');
      const info = rowsAt(i);
      dotsG.replaceChildren();
      info.rows.forEach((r) => {
        if (r.y == null) return;
        dotsG.append(svg('circle', { cx: px, cy: r.y, r: 4, class: 'c-dot', style: `fill:${r.color}` }));
      });
      tip.replaceChildren();
      tip.append(html('div', 'tip-title', info.title));
      info.rows.forEach((r) => {
        const row = html('div', 'tip-row');
        const key = html('span', 'tip-key'); key.style.background = r.color;
        row.append(key, html('strong', 'tip-val', r.value), html('span', 'tip-name', r.name));
        tip.append(row);
      });
      tip.hidden = false;
      const hb = host.getBoundingClientRect();
      const scale = hb.width / W;
      let left = px * scale + 14;
      if (left + tip.offsetWidth > hb.width - 4) left = px * scale - tip.offsetWidth - 14;
      tip.style.left = Math.max(4, left) + 'px';
      tip.style.top = Math.max(4, m.t * scale) + 'px';
    }
    function hide() {
      cross.setAttribute('visibility', 'hidden'); dotsG.replaceChildren(); tip.hidden = true; cur = -1;
    }
    const nearest = (clientX) => {
      const r = root.getBoundingClientRect();
      const px = ((clientX - r.left) / r.width) * W;
      let lo = 0, hi = xs.length - 1;
      while (hi - lo > 1) { const mid = (lo + hi) >> 1; xs[mid] < px ? (lo = mid) : (hi = mid); }
      return Math.abs(xs[lo] - px) <= Math.abs(xs[hi] - px) ? lo : hi;
    };
    hit.addEventListener('pointermove', (e) => show(nearest(e.clientX), e.clientX));
    hit.addEventListener('pointerleave', hide);
    hit.addEventListener('blur', hide);
    hit.addEventListener('focus', () => show(cur < 0 ? xs.length - 1 : cur));
    hit.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowLeft') { e.preventDefault(); show(Math.max(0, (cur < 0 ? xs.length - 1 : cur) - 1)); }
      if (e.key === 'ArrowRight') { e.preventDefault(); show(Math.min(xs.length - 1, (cur < 0 ? xs.length - 1 : cur) + 1)); }
      if (e.key === 'Escape') hide();
    });
  }

  const pathFrom = (pts, gapMs) => {
    let d = '', prev = null;
    pts.forEach((p) => {
      d += (prev == null || p.t - prev > gapMs ? 'M' : 'L') + p.px.toFixed(1) + ' ' + p.py.toFixed(1);
      prev = p.t;
    });
    return d;
  };

  // ─── line chart (1..n series, optional forecast & thresholds) ─
  // cfg: { series:[{name,color,data:[{t,v}]}], yFmt, yMax, thresholds, forecast:{t,v,lo,hi,color,label}, height }
  function lineChart(host, cfg) {
    host.replaceChildren();
    const W = Math.max(280, host.clientWidth || 600);
    const H = cfg.height || 200;
    const geom = { W, H, m: { l: 46, r: 14, t: 10, b: 24 } };
    const all = cfg.series.flatMap((s) => s.data);
    if (!all.length) { host.append(html('div', 'chart-empty', cfg.empty || 'Waiting for data…')); return; }
    const t0 = Math.min(...all.map((p) => p.t));
    let t1 = Math.max(...all.map((p) => p.t));
    if (cfg.forecast) t1 = Math.max(t1, cfg.forecast.t);
    const fcHi = cfg.forecast ? cfg.forecast.hi ?? cfg.forecast.v : 0;
    const thMax = Math.max(0, ...(cfg.thresholds || []).filter((t) => t.include).map((t) => t.v));
    const dataMax = Math.max(thMax, fcHi, ...all.map((p) => p.v));
    const yScale = cfg.yFixed && dataMax <= cfg.yMax ? niceScale(cfg.yMax) : niceScale(Math.max(cfg.yMax || 0, dataMax) * 1.05);
    const { root, x, y } = frame(host, cfg, geom, yScale, [t0, t1], timeTicks(t0, t1));
    const yFmt = cfg.yFmt || compact;
    const gap = (cfg.gapMinutes || 3) * 60000;

    cfg.series.forEach((s, si) => {
      const pts = s.data.map((p) => ({ t: p.t, v: p.v, px: x(p.t), py: y(p.v) }));
      if (!pts.length) return;
      if (cfg.series.length === 1 || s.area) {
        const base = H - geom.m.b;
        const dArea = pathFrom(pts, gap).split('M').filter(Boolean).map((seg) => {
          const pairs = seg.split('L').map((q) => q.trim().split(' ').map(Number));
          return `M${pairs[0][0]} ${base}L${pairs.map((q) => q.join(' ')).join('L')}L${pairs[pairs.length - 1][0]} ${base}Z`;
        }).join('');
        root.append(svg('path', { d: dArea, class: 'c-area', style: `fill:${s.color}` }));
      }
      root.append(svg('path', { d: pathFrom(pts, gap), class: 'c-line', style: `stroke:${s.color}` }));
      const last = pts[pts.length - 1];
      root.append(svg('circle', { cx: last.px, cy: last.py, r: 4, class: 'c-enddot', style: `fill:${s.color}` }));
      s._pts = pts;
    });

    if (cfg.forecast) {
      const f = cfg.forecast, col = f.color || cfg.series[0].color;
      const lastPt = cfg.series[0]._pts?.[cfg.series[0]._pts.length - 1];
      if (lastPt) {
        root.append(svg('line', { x1: lastPt.px, y1: lastPt.py, x2: x(f.t), y2: y(f.v), class: 'c-forecast', style: `stroke:${col}` }));
      }
      if (f.lo != null && f.hi != null) {
        root.append(svg('line', { x1: x(f.t), x2: x(f.t), y1: y(f.lo), y2: y(f.hi), class: 'c-interval', style: `stroke:${col}` }));
        [f.lo, f.hi].forEach((v) => root.append(svg('line', { x1: x(f.t) - 5, x2: x(f.t) + 5, y1: y(v), y2: y(v), class: 'c-interval', style: `stroke:${col}` })));
      }
      root.append(svg('circle', { cx: x(f.t), cy: y(f.v), r: 4, class: 'c-fcdot', style: `stroke:${col}` }));
      root.append(svg('text', { x: Math.min(x(f.t), geom.W - geom.m.r - 2), y: geom.m.t + 8, class: 'c-thlabel', 'text-anchor': 'end' }, f.label || 'Forecast'));
    }

    host.append(root);
    const base = cfg.series.reduce((a, b) => ((a._pts?.length || 0) >= (b._pts?.length || 0) ? a : b));
    const xs = (base._pts || []).map((p) => p.px);
    attachHover(host, root, geom, xs, (i) => {
      const t = base._pts[i].t;
      return {
        title: fmtClock(t),
        rows: cfg.series.map((s) => {
          const p = (s._pts || []).reduce((best, q) => (!best || Math.abs(q.t - t) < Math.abs(best.t - t) ? q : best), null);
          const ok = p && Math.abs(p.t - t) < 90000;
          return { color: s.color, name: s.name, value: ok ? yFmt(p.v) : '—', y: ok ? p.py : null };
        }),
      };
    }, x, cfg.label);
  }

  // ─── stacked columns (part-to-whole over time) ────────────────
  // cfg: { series:[{name,color,data:[{t,v}]}], bucketMinutes, yFmt, height, forecastTotal }
  function stackedColumns(host, cfg) {
    host.replaceChildren();
    const W = Math.max(280, host.clientWidth || 600);
    const H = cfg.height || 220;
    const geom = { W, H, m: { l: 46, r: 14, t: 10, b: 24 } };
    const bucket = (cfg.bucketMinutes || 1) * 60000;
    const bytime = new Map();
    cfg.series.forEach((s, si) => {
      const sums = new Map();
      s.data.forEach((p) => {
        const k = Math.floor(p.t / bucket) * bucket;
        const e = sums.get(k) || { s: 0, n: 0 }; e.s += p.v; e.n += 1; sums.set(k, e);
      });
      sums.forEach((e, k) => {
        const row = bytime.get(k) || new Array(cfg.series.length).fill(0);
        row[si] = e.s / e.n; bytime.set(k, row);
      });
    });
    const times = [...bytime.keys()].sort((a, b) => a - b);
    if (!times.length) { host.append(html('div', 'chart-empty', cfg.empty || 'Waiting for data…')); return; }
    const totals = times.map((k) => bytime.get(k).reduce((a, b) => a + b, 0));
    const yScale = niceScale(Math.max(...totals) * 1.08);
    const t0 = times[0], t1 = times[times.length - 1] + bucket;
    const { root, x, y } = frame(host, cfg, geom, yScale, [t0, t1], timeTicks(t0, t1));
    const colW = Math.min(24, Math.max(2, ((W - geom.m.l - geom.m.r) / times.length) - 2));
    const yFmt = cfg.yFmt || compact;
    const xs = [];
    times.forEach((k) => {
      const cx = x(k + bucket / 2);
      xs.push(cx);
      let acc = 0;
      const row = bytime.get(k);
      const topIdx = row.reduce((a, v, i) => (v > 0 ? i : a), -1);
      row.forEach((v, i) => {
        if (v <= 0) return;
        const y0 = y(acc), y1 = y(acc + v);
        acc += v;
        const h = Math.max(0, y0 - y1 - 2); // 2px surface gap between segments
        if (h < 0.5) return;
        const rx = i === topIdx ? Math.min(4, colW / 2) : 0;
        const top = y1;
        const d = rx
          ? `M${cx - colW / 2} ${top + h}V${top + rx}Q${cx - colW / 2} ${top} ${cx - colW / 2 + rx} ${top}H${cx + colW / 2 - rx}Q${cx + colW / 2} ${top} ${cx + colW / 2} ${top + rx}V${top + h}Z`
          : `M${cx - colW / 2} ${top}H${cx + colW / 2}V${top + h}H${cx - colW / 2}Z`;
        root.append(svg('path', { d, class: 'c-bar', style: `fill:${cfg.series[i].color}` }));
      });
    });
    host.append(root);
    attachHover(host, root, geom, xs, (i) => {
      const row = bytime.get(times[i]);
      const rows = cfg.series.map((s, si) => ({ color: s.color, name: s.name, value: yFmt(row[si]), y: null }))
        .filter((r, si) => row[si] > 0).reverse();
      rows.push({ color: 'transparent', name: 'total', value: yFmt(totals[i]), y: null });
      return { title: fmtClock(times[i]) + (cfg.bucketMinutes > 1 ? ` · ${cfg.bucketMinutes}-min avg` : ''), rows };
    }, x, cfg.label);
  }

  // ─── small figures ────────────────────────────────────────────
  function sparkline(host, data, color, opts = {}) {
    host.replaceChildren();
    const W = opts.width || host.clientWidth || 120, H = opts.height || 34;
    if (!data || data.length < 2) { host.append(html('span', 'spark-empty', '—')); return; }
    const vs = data.map((d) => d.v);
    const lo = opts.zero ? 0 : Math.min(...vs), hi = Math.max(...vs);
    const span = hi - lo || 1;
    const pad = 5;
    const px = (i) => pad + (i / (data.length - 1)) * (W - 2 * pad);
    const py = (v) => H - pad - ((v - lo) / span) * (H - 2 * pad);
    const pts = data.map((d, i) => ({ t: i, px: px(i), py: py(d.v) }));
    const d = pathFrom(pts, 1e9);
    const root = svg('svg', { viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: 'spark', 'aria-hidden': 'true' },
      svg('path', { d: `${d}L${px(data.length - 1)} ${H}L${px(0)} ${H}Z`, class: 'c-area', style: `fill:${color}` }),
      svg('path', { d, class: 'c-line', style: `stroke:${color}` }),
      svg('circle', { cx: pts[pts.length - 1].px, cy: pts[pts.length - 1].py, r: 4, class: 'c-enddot', style: `fill:${color}` }));
    host.append(root);
  }

  function ring(score, color, size = 64, stroke = 6) {
    const r = (size - stroke) / 2, c = 2 * Math.PI * r;
    const v = score == null ? 0 : Math.max(0, Math.min(100, score));
    return svg('svg', { viewBox: `0 0 ${size} ${size}`, width: size, height: size, class: 'ring', 'aria-hidden': 'true' },
      svg('circle', { cx: size / 2, cy: size / 2, r, class: 'ring-track', 'stroke-width': stroke }),
      svg('circle', {
        cx: size / 2, cy: size / 2, r, class: 'ring-fill', 'stroke-width': stroke,
        'stroke-dasharray': c, 'stroke-dashoffset': c - (v / 100) * c, style: `stroke:${color}`,
        transform: `rotate(-90 ${size / 2} ${size / 2})`,
      }));
  }

  // Table view for a chart's series (accessibility + exact values).
  function seriesTable(cfg, valueFmt) {
    const t = html('table', 'modern-table chart-table');
    const head = html('tr'); head.append(html('th', null, 'Time'));
    cfg.series.forEach((s) => head.append(html('th', null, s.name)));
    t.append(html('thead')).firstChild.append(head);
    const times = [...new Set(cfg.series.flatMap((s) => s.data.map((p) => p.t)))].sort((a, b) => b - a).slice(0, 30);
    const tb = html('tbody');
    times.forEach((ts) => {
      const tr = html('tr'); tr.append(html('td', null, fmtClock(ts)));
      cfg.series.forEach((s) => {
        const p = s.data.find((q) => q.t === ts);
        tr.append(html('td', 'num', p ? (valueFmt || compact)(p.v) : '—'));
      });
      tb.append(tr);
    });
    t.append(tb);
    return t;
  }

  global.Charts = { lineChart, stackedColumns, sparkline, ring, seriesTable, compact, fmtClock, niceScale };
})(window);
