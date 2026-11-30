/* Pricing Lab controller (request lifecycle, param cache, Greeks, payoff, and sensitivity plots). */
(function () {
  'use strict';

  if (!pricingModels || !document.getElementById('pricing-tabs')) {
    return; // not the pricing SPA shell — bail silently
  }

  // helpers
  // fmt() and debounce() come from common.js, which index.html loads before this
  // file. Local copies of both used to shadow them with a slightly different
  // formatter, so a load-order change would have silently changed displayed
  // numbers instead of failing.
  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));
  const hasPlan = (key) => {
    const lim = currentPlanLimits || {};
    const v = lim[key];
    return Array.isArray(v) ? v.length > 0 : !!v;
  };
  const modelAllowed = (model) =>
    allowedPricingModels && allowedPricingModels.size > 0
      ? allowedPricingModels.has(model)
      : true;

  function fnv1a64(str) {
    // 64-bit FNV-1a — synchronous, collision-negligible for a UI cache key
    let h1 = 0x811c9dc5, h2 = 0x01000193;
    for (let i = 0; i < str.length; i++) {
      const c = str.charCodeAt(i);
      h1 ^= c; h1 = Math.imul(h1, 0x01000193) >>> 0;
      h2 ^= h1; h2 = Math.imul(h2, 0x01000193) >>> 0;
    }
    return h1.toString(16) + h2.toString(16);
  }

  // state
  const state = {
    mode: 'retail',
    modeExplicit: false,     // user picked a mode (or a stored pref exists) — plan changes must not override it
    // NOTE: no auto-recalc policy — Run pricing is the ONLY trigger (user-mandated).
    cache: new Map(),        // LRU: hash -> {t, data}
    strategyInitFired: false, // one-shot payoff render for the default straddle on entering Advanced mode
    controller: null,        // AbortController
    requestSeq: 0,
    satSeq: 0,               // satellite request guard (gauges/analytics/payoff)
    payoffSeq: 0,            // strategy-payoff supersession guard (own lane)
    lastData: null,          // last successful /api/pricing payload
    lastKpi: {},             // change detection for KPI flash
    activePreset: 'straddle', // default strategy preset
    legs: [],                // strategy builder legs
    activeAnalytics: 'convergence',
  };
  const CACHE_TTL_MS = 10 * 60 * 1000;

  // mode toggle
  function defaultMode() {
    // Plan unknown (async /api/pricing fetch not resolved yet) -> Retail, never Pro.
    // Elite/Unlimited plans can access heston -> default to Pro once known.
    if (!allowedPricingModels || allowedPricingModels.size === 0) return 'retail';
    return modelAllowed('heston') ? 'pro' : 'retail';
  }
  function modeKey() {
    return (window.getUserStorageKey ? window.getUserStorageKey('pricing_mode') : 'pricing_mode');
  }
  function setLabMode(mode, { persist = true } = {}) {
    state.mode = mode === 'pro' ? 'pro' : 'retail';
    const root = $('#pricing');
    root.classList.toggle('pl-lab--pro', state.mode === 'pro');
    root.dataset.tier = state.mode;
    $$('#pricing [data-tier]').forEach((el) => { el.hidden = el.dataset.tier !== state.mode; });
    $$('#pricing .pl-mode-btn').forEach((btn) => {
      const active = btn.dataset.tierTarget === state.mode;
      btn.classList.toggle('active', active);
      btn.setAttribute('aria-checked', String(active));
      btn.setAttribute('tabindex', active ? '0' : '-1');
    });
    if (persist) {
      state.modeExplicit = true;
      try { localStorage.setItem(modeKey(), state.mode); } catch (e) { /* ignore */ }
    }
    setStateChip(state.lastData ? 'ready' : 'idle');
    renderAnalyticsVisibility();
    renderGauges(null);
    if (state.mode === 'pro') renderStrategyBuilder();
  }

  // state chip
  function setStateChip(kind) {
    const chip = $('#pl-state-chip');
    if (!chip) return;
    const labels = {
      idle: 'Ready', running: 'Computing…', cached: 'Cached',
      stale: 'Stale', error: 'Error', preview: 'Preview',
    };
    chip.dataset.state = kind;
    chip.textContent = labels[kind] || '';
    // NOTE: no elapsed-time display — compute latency is intentionally hidden
    // from the public UI (user-mandated; the chip only signals state).
  }

  // request lifecycle
  function buildParams() {
    const fields = window.collectPricingFields ? window.collectPricingFields() : {};
    if (window.collectPricingAutoSources) window.collectPricingAutoSources();
    return { model: currentPricingModel ? currentPricingModel.key : 'black-scholes', fields };
  }

  function cacheKey(params) {
    const sorted = Object.keys(params.fields).sort().map((k) => `${k}:${params.fields[k]}`);
    return fnv1a64(JSON.stringify([params.model, sorted]));
  }

  function cacheGet(hash) {
    const hit = state.cache.get(hash);
    if (hit && Date.now() - hit.t < CACHE_TTL_MS) {
      return { data: hit.data, ageSec: Math.max(1, Math.round((Date.now() - hit.t) / 1000)) };
    }
    if (hit) state.cache.delete(hash);
    return null;
  }

  function cachePut(hash, data) {
    state.cache.set(hash, { t: Date.now(), data });
    if (state.cache.size > 50) {
      const oldest = state.cache.keys().next().value;
      state.cache.delete(oldest);
    }
  }

  async function fetchPricing(params) {
    const seq = ++state.requestSeq;
    state.satSeq++; // invalidate in-flight satellite requests (gauges/analytics/payoff)
    state.payoffSeq++; // invalidate in-flight strategy payoff renders
    if (state.controller) state.controller.abort();
    state.controller = new AbortController();
    setStateChip('running');
    const workbench = $('#pricing-workbench');
    if (workbench) workbench.setAttribute('aria-busy', 'true');
    const btn = $('#run-pricing');
    if (btn && !btn.disabled) btn.classList.add('loading');
    try {
      const res = await fetch('/api/pricing', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(params),
        signal: state.controller.signal,
      });
      const text = await res.text();
      let payload = {};
      try { payload = text ? JSON.parse(text) : {}; } catch (e) { /* fallthrough */ }
      if (seq < state.requestSeq) return null; // superseded
      if (res.status === 402) {
        if (typeof window.showToast === 'function') {
          window.showToast(payload.message || 'This request could not be completed.', 'error');
        }
        showError(payload.message || 'Request blocked.');
        setStateChip('error');
        return null;
      }
      if (res.status === 429) {
        const capMsg = payload.message || payload.error || 'Daily fair-use limit reached for pricing calculations. Resets at 00:00 UTC.';
        if (typeof window.showToast === 'function') {
          window.showToast(capMsg, 'info');
        }
        showError(capMsg);
        setStateChip('error');
        return null;
      }
      if (!res.ok) {
        showError(payload.error || 'Request failed: ' + res.status, payload.errors || null);
        setStateChip('error');
        return null;
      }
      hideError();
      cachePut(cacheKey(params), payload);
      renderResult(payload, params);
      setStateChip('ready');
      maybeRenderGauges(params, payload);
      maybeRenderAnalytics(params, payload);
      // After every successful run, refresh the strategy payoff with the
      // current model + fields + legs (no-op outside Advanced mode / <2 legs).
      runStrategy();
      return payload;
    } catch (err) {
      if (err && err.name === 'AbortError') return null; // superseded — silent
      if (seq < state.requestSeq) return null;
      showError(err && err.message ? err.message : 'Network error');
      setStateChip('error');
      return null;
    } finally {
      if (btn && !btn.disabled) btn.classList.remove('loading');
      if (workbench) workbench.removeAttribute('aria-busy');
    }
  }

  // rendering
  function num(v, digits = 4) { return (v === null || v === undefined || !isFinite(v)) ? '—' : fmt(v, digits); }

  function setKpi(id, value, digits, signed) {
    const el = document.getElementById(id);
    if (!el) return;
    el.textContent = num(value, digits);
    el.classList.remove('pos', 'neg', 'is-updated', 'is-stale');
    const prev = state.lastKpi[id];
    const changed = prev === undefined || prev !== value;
    state.lastKpi[id] = value;
    if (typeof value === 'number') {
      if (signed !== false && value > 0) el.classList.add('pos');
      if (signed !== false && value < 0) el.classList.add('neg');
    }
    if (changed) {
      void el.offsetWidth; // restart flash animation
      el.classList.add('is-updated'); // flash only genuinely changed values
    }
  }

  function markStaleTiles() {
    // Params changed but not yet recalculated — dim tiles instead of showing stale numbers
    ['pricing-kpi-price', 'pricing-kpi-iv', 'pricing-kpi-delta', 'pricing-kpi-vega',
     'pricing-kpi-gamma', 'pricing-kpi-theta', 'pricing-kpi-rho'].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.classList.add('is-stale');
    });
    // The strategy payoff still shows the PREVIOUS model's legs — dim it too
    // (self-heals on the next successful Run via runStrategy).
    const payoffCard = $('#pl-chart-payoff')?.closest('.pl-chart-card');
    if (payoffCard) payoffCard.classList.add('is-stale');
    setStateChip('stale');
  }

  // chart plumbing
  function clearChartEmpty(el) {
    // Plotly.newPlot APPENDS the plot div; without this, the initial
    // "run the model" empty-state text stays in the DOM behind the chart
    // and shows through as a watermark. Always remove it before plotting.
    if (!el) return;
    el.querySelectorAll('.pl-chart-empty').forEach((n) => n.remove());
  }

  function renderResult(data, params) {
    state.lastData = data;
    const model = data.meta ? data.meta.model : params.model;
    const isRates = model === 'rates';

    setKpi('pricing-kpi-price', data.price, 4, false);
    setKpi('pricing-kpi-iv', data.iv, 4, false);   // magnitude metric — never sign-colored
    setKpi('pricing-kpi-delta', data.delta, 4);
    setKpi('pricing-kpi-vega', data.vega, 4);
    setKpi('pricing-kpi-gamma', data.gamma, 4);
    setKpi('pricing-kpi-theta', data.theta, 4);
    setKpi('pricing-kpi-rho', data.rho, 4);

    // Price / curve chart (legacy id preserved)
    const chartEl = $('#pricing-chart');
    if (chartEl && Array.isArray(data.spot_series) && Array.isArray(data.price_series) && window.Plotly) {
      clearChartEmpty(chartEl);
      const traces = [{
        x: data.spot_series, y: data.price_series, mode: 'lines', type: 'scatter',
        line: { color: '#2563eb', width: 3 }, name: 'Model price',
      }];
      // Exercise boundary overlay (American trees)
      if (Array.isArray(data.exercise_boundary) && data.exercise_boundary.length) {
        traces.push({
          x: data.exercise_boundary.map((p) => p[0]),
          y: data.exercise_boundary.map((p) => p[1]),
          mode: 'lines', type: 'scatter', name: 'Exercise boundary',
          line: { color: '#f59e0b', width: 2, dash: 'dash' },
        });
      }
      Plotly.newPlot(chartEl, traces, {
        ...(layoutBase || {}),
        xaxis: { ...((layoutBase || {}).xaxis || {}), title: isRates ? 'Tenor (years)' : 'Underlying / state' },
        yaxis: { ...((layoutBase || {}).yaxis || {}), title: isRates ? 'Discount factor' : 'Model price' },
      }, { responsive: true, displayModeBar: false });
      chartEl.setAttribute('role', 'figure');
      chartEl.setAttribute('tabindex', '0');
      chartEl.setAttribute('aria-label', 'Price versus underlying chart');
    }

    // Warnings (Feller etc.)
    const oldWarn = $('#pl-warning-bar');
    if (oldWarn) oldWarn.remove();
    if (Array.isArray(data.warnings) && data.warnings.length) {
      const bar = document.createElement('div');
      bar.className = 'pl-warning-bar';
      bar.id = 'pl-warning-bar';
      const feller = data.warnings.find((w) => w.code === 'feller_violation');
      bar.textContent = feller
        ? 'Feller condition violated (2κθ ≤ ξ²) — variance can reach zero. Suggested θ ≥ ' +
          (feller.meta && feller.meta.suggested_theta ? num(feller.meta.suggested_theta, 4) : '—') + '.'
        : data.warnings.map((w) => w.message_key || w.code).join('; ');
      const workbench = $('#pricing-workbench');
      if (workbench) workbench.prepend(bar);
    }

    renderGreeksMatrix(data, model);
    renderAnalyticsVisibility();
  }

  function renderGreeksMatrix(data, model) {
    const panel = $('#pl-greeks-panel');
    if (!panel) return;
    const m = data.greeks_matrix;
    if (!m || !Array.isArray(m.spot) || m.spot.length === 0 || model === 'rates') {
      panel.innerHTML = '<p style="color:var(--faint);font-size:12px;">—</p>';
      return;
    }
    const rows = [
      ['Δ', 'delta', 4], ['Γ', 'gamma', 5], ['ν', 'vega', 4],
      ['Θ', 'theta', 4], ['ρ', 'rho', 4], ['IV', 'iv', 4],
    ];
    let html = '<table class="pl-greeks-table" role="table"><caption class="visually-hidden">Greeks across spot levels</caption><thead><tr><th scope="col">Spot</th>';
    rows.forEach(([sym]) => { html += `<th scope="col" aria-sort="none" title="Sort by ${sym}">${sym}</th>`; });
    html += '</tr></thead><tbody>';
    m.spot.forEach((spot, i) => {
      html += `<tr><th scope="row">${num(spot, 2)}</th>`;
      rows.forEach(([, key, digits]) => {
        const v = m[key] ? m[key][i] : null;
        if (v === null || v === undefined) { html += '<td class="na">—</td>'; return; }
        const cls = key === 'iv' ? '' : (v > 0 ? 'pos' : (v < 0 ? 'neg' : ''));
        html += `<td class="${cls}">${num(v, digits)}</td>`;
      });
      html += '</tr>';
    });
    html += '</tbody></table>';
    panel.innerHTML = html;
    panel.querySelectorAll('th[aria-sort]').forEach((th, colIdx) => {
      // Keyboard-operable sort (WCAG 2.1.1): tabindex + Enter/Space, not mouse-only
      th.setAttribute('tabindex', '0');
      th.setAttribute('role', 'button');
      const sort = () => {
        const ascending = th.getAttribute('aria-sort') !== 'ascending';
        panel.querySelectorAll('th[aria-sort]').forEach((h) => h.setAttribute('aria-sort', 'none'));
        th.setAttribute('aria-sort', ascending ? 'ascending' : 'descending');
        const tbody = panel.querySelector('tbody');
        const trs = Array.from(tbody.querySelectorAll('tr'));
        trs.sort((a, b) => {
          const va = parseFloat(a.children[colIdx].textContent) || 0;
          const vb = parseFloat(b.children[colIdx].textContent) || 0;
          return ascending ? va - vb : vb - va;
        });
        trs.forEach((tr) => tbody.appendChild(tr));
      };
      th.addEventListener('click', sort);
      th.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); sort(); }
      });
    });
  }

  // probability gauges (retail)
  function maybeRenderGauges(params, data) {
    if (state.mode !== 'retail') return;
    const model = params.model;
    if (model === 'rates') { renderGauges(null); return; }
    const sat = ++state.satSeq; // ignore stale responses after newer requests
    const fields = { ...params.fields, _price: data.price };
    if (fields.Spot === undefined && fields.Forward !== undefined) fields.Spot = fields.Forward;
    fetch('/api/pricing/distribution', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model, fields, paths: 8000 }),
    }).then((r) => r.json()).then((d) => {
      if (sat !== state.satSeq) return; // superseded
      if (d && typeof d.prob_itm === 'number') renderGauges(d, data);
    }).catch(() => renderGauges(null));
  }

  function gaugeSvg(pct, color) {
    const p = Math.max(0, Math.min(100, Math.round(pct * 100)));
    const r = 30, cx = 40, cy = 40;
    const circ = 2 * Math.PI * r;
    // Ticks at 25/50/75 for at-a-glance reading
    const ticks = [25, 50, 75].map((tk) => {
      const a = Math.PI * (1 - tk / 100);
      const x1 = cx + (r - 10) * Math.cos(a), y1 = cy - (r - 10) * Math.sin(a);
      const x2 = cx + (r - 5) * Math.cos(a), y2 = cy - (r - 5) * Math.sin(a);
      return `<line x1="${x1.toFixed(1)}" y1="${y1.toFixed(1)}" x2="${x2.toFixed(1)}" y2="${y2.toFixed(1)}" stroke="var(--line-strong)" stroke-width="1.5"/>`;
    }).join('');
    return `<svg width="64" height="45" viewBox="0 0 80 56" role="meter" aria-valuenow="${p}" aria-valuemin="0" aria-valuemax="100" aria-label="${p}%">
      <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="var(--line)" stroke-width="9" stroke-linecap="round" transform="rotate(180 ${cx} ${cy})" stroke-dasharray="${circ}"/>
      <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${color}" stroke-width="9" stroke-linecap="round" transform="rotate(180 ${cx} ${cy})" stroke-dasharray="${circ * p / 100} ${circ}"/>
      ${ticks}
      <text x="${cx}" y="${cy + 7}" text-anchor="middle" class="pl-gauge-svg-value" fill="currentColor" font-size="15" font-weight="600" font-family="JetBrains Mono, monospace">${p}%</text>
    </svg>`;
  }

  function renderGauges(dist) {
    const holder = $('#pl-prob-gauges');
    if (!holder) return;
    if (state.mode !== 'retail' || !dist) { holder.hidden = true; holder.innerHTML = ''; return; }
    holder.hidden = false;
    const items = [
      { label: 'P(profit)', value: dist.prob_profit, color: 'var(--green)', caption: 'Model estimate from your volatility input — not a guarantee.' },
      { label: 'P(ITM)', value: dist.prob_itm, color: 'var(--cyan)', caption: 'Chance the stock finishes past this strike at expiry.' },
      { label: 'P(OTM)', value: dist.prob_itm != null ? 1 - dist.prob_itm : null, color: 'var(--iv-high)', caption: 'Chance it expires on the other side.' },
    ];
    holder.innerHTML = items.map((g) => {
      const pct = g.value === null || g.value === undefined ? null : g.value;
      const pctText = pct === null ? '—' : Math.round(pct * 100) + '%';
      return `<div class="pl-gauge">
        ${pct === null ? '<div class="pl-gauge-value">—</div>' : gaugeSvg(pct, g.color)}
        <div class="pl-gauge-value">${pctText}</div>
        <div class="pl-gauge-label">${g.label}</div>
        <div class="pl-gauge-caption">${g.caption}</div>
      </div>`;
    }).join('');
  }

  // analytics charts (pro)
  function renderAnalyticsVisibility() {
    const wrap = $('#pricing .pl-analytics-tabs');
    if (!wrap || state.mode !== 'pro') return;
    const model = currentPricingModel ? currentPricingModel.key : 'black-scholes';
    const canShow = (chart) => chart === 'convergence' ? (model === 'binomial' || model === 'trinomial')
      : chart === 'distribution' ? hasPlan('monte_carlo_distributions')
      : chart === 'surface' ? ['black-scholes', 'black', 'merton', 'heston'].includes(model) : false;
    wrap.querySelectorAll('.pl-analytics-tab').forEach((btn) => { btn.hidden = !canShow(btn.dataset.chart); });
    const active = wrap.querySelector('.pl-analytics-tab.active');
    if (active && active.hidden) {
      const first = Array.from(wrap.querySelectorAll('.pl-analytics-tab')).find((b) => !b.hidden);
      if (first) first.click();
    }
    // Hide the whole analytics card when no chart applies (e.g. rates model)
    const card = wrap.closest('.pl-chart-card');
    if (card) card.hidden = Array.from(wrap.querySelectorAll('.pl-analytics-tab')).every((b) => b.hidden);
  }

  async function maybeRenderAnalytics(params, data) {
    if (state.mode !== 'pro') return;
    const model = params.model;
    if (model === 'rates') return;
    const sat = ++state.satSeq;
    const fields = { ...params.fields, Spot: params.fields.Spot ?? params.fields.Forward ?? 100 };
    const chart = state.activeAnalytics;

    if (chart === 'convergence' && (model === 'binomial' || model === 'trinomial')) {
      try {
        const r = await fetch('/api/pricing/convergence', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model, fields }),
        });
        const d = await r.json();
        if (!r.ok || sat !== state.satSeq) return;
        const el = $('#pl-chart-convergence');
        clearChartEmpty(el);
        el.hidden = false; $('#pl-chart-dist').hidden = true; $('#pl-chart-surface').hidden = true;
        Plotly.newPlot(el, [
          { x: d.ns, y: d.prices, mode: 'lines+markers', type: 'scatter', name: model,
            line: { color: '#38bdf8', width: 2 } },
          { x: d.ns, y: d.ns.map(() => d.bs), mode: 'lines', type: 'scatter', name: 'Black-Scholes',
            line: { color: '#39b976', width: 2, dash: 'dash' } },
        ], {
          ...(layoutBase || {}),
          xaxis: { ...((layoutBase || {}).xaxis || {}), title: 'Steps (N)', type: 'log' },
          yaxis: { ...((layoutBase || {}).yaxis || {}), title: 'Price' },
        }, { responsive: true, displayModeBar: false });
      } catch (e) { /* silent */ }
    }

    if (chart === 'distribution' && hasPlan('monte_carlo_distributions')) {
      try {
        const paths = Math.min(100000, Math.max(5000, parseInt($('#pl-mc-paths')?.value || '30000', 10) || 30000));
        const level = Math.min(0.25, Math.max(0.01, parseFloat($('#pl-var-level')?.value || '0.05') || 0.05));
        const r = await fetch('/api/pricing/distribution', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model, fields, paths, level }),
        });
        const d = await r.json();
        if (!r.ok || sat !== state.satSeq) return;
        const el = $('#pl-chart-dist');
        clearChartEmpty(el);
        el.hidden = false; $('#pl-chart-convergence').hidden = true; $('#pl-chart-surface').hidden = true;
        const maxCount = Math.max(...d.counts);
        const traces = [
          { x: d.bins, y: d.counts, type: 'bar', name: 'Terminal prices',
            marker: { color: 'rgba(56, 189, 248, 0.45)' } },
          { x: [d.var, d.var], y: [0, maxCount], mode: 'lines', name: `VaR ${Math.round((1 - level) * 100)}%`,
            line: { color: '#f59e0b', width: 2, dash: 'dot' } },
          { x: [d.cvar, d.cvar], y: [0, maxCount], mode: 'lines', name: 'CVaR',
            line: { color: '#e06c7e', width: 2, dash: 'dot' } },
          { x: [d.mean, d.mean], y: [0, maxCount], mode: 'lines', name: 'Mean',
            line: { color: '#39b976', width: 2 } },
        ];
        Plotly.newPlot(el, traces, {
          ...(layoutBase || {}),
          barmode: 'overlay', bargap: 0,
          xaxis: { ...((layoutBase || {}).xaxis || {}), title: 'Terminal price' },
          yaxis: { ...((layoutBase || {}).yaxis || {}), title: 'Paths' },
        }, { responsive: true, displayModeBar: false });
      } catch (e) { /* silent */ }
    }

    if (chart === 'surface' && ['black-scholes', 'black', 'merton', 'heston'].includes(model)) {
      try {
        const r = await fetch('/api/pricing/volsurface', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ model, fields }),
        });
        const d = await r.json();
        if (!r.ok || !Array.isArray(d.iv) || sat !== state.satSeq) return;
        const el = $('#pl-chart-surface');
        clearChartEmpty(el);
        el.hidden = false; $('#pl-chart-convergence').hidden = true; $('#pl-chart-dist').hidden = true;
        Plotly.newPlot(el, [{
          x: d.strikes, y: d.tenors, z: d.iv, type: 'heatmap',
          colorscale: [['0', '#440154'], ['0.25', '#365c8d'], ['0.5', '#1fa187'], ['0.75', '#a0da39'], ['1', '#fde725']],
          colorbar: { title: 'IV' },
        }], {
          ...(layoutBase || {}),
          xaxis: { ...((layoutBase || {}).xaxis || {}), title: 'Strike' },
          yaxis: { ...((layoutBase || {}).yaxis || {}), title: 'Tenor (years)' },
        }, { responsive: true, displayModeBar: false });
      } catch (e) { /* silent */ }
    }
  }

  // strategy builder (pro)
  const PRESETS = {
    straddle: { legs: [
      { side: 'buy', type: 'call', strike: 1.0, expiry: 1.0, qty: 1 },
      { side: 'buy', type: 'put', strike: 1.0, expiry: 1.0, qty: 1 }] },
    strangle: { legs: [
      { side: 'buy', type: 'put', strike: 0.9, expiry: 1.0, qty: 1 },
      { side: 'buy', type: 'call', strike: 1.1, expiry: 1.0, qty: 1 }] },
    ironCondor: { legs: [
      { side: 'buy', type: 'put', strike: 0.88, expiry: 1.0, qty: 1 },
      { side: 'sell', type: 'put', strike: 0.90, expiry: 1.0, qty: 1 },
      { side: 'sell', type: 'call', strike: 1.10, expiry: 1.0, qty: 1 },
      { side: 'buy', type: 'call', strike: 1.12, expiry: 1.0, qty: 1 }] },
    butterfly: { legs: [
      { side: 'buy', type: 'call', strike: 0.92, expiry: 1.0, qty: 1 },
      { side: 'sell', type: 'call', strike: 1.0, expiry: 1.0, qty: 2 },
      { side: 'buy', type: 'call', strike: 1.08, expiry: 1.0, qty: 1 }] },
    coveredCall: { legs: [
      { side: 'buy', type: 'stock', strike: 1.0, expiry: 1.0, qty: 100 },
      { side: 'sell', type: 'call', strike: 1.05, expiry: 1.0, qty: 1 }] },
  };

  function spotFromFields() {
    const f = window.collectPricingFields ? window.collectPricingFields() : {};
    return parseFloat(f.Spot ?? f.Forward ?? 100) || 100;
  }

  function applyPreset(key) {
    state.activePreset = key;
    const spot = spotFromFields();
    state.legs = PRESETS[key].legs.map((l) => ({ ...l, strike: +(l.strike * spot).toFixed(4) }));
    renderPresetChips();
    renderLegList();
    debouncedStrategy();
  }

  function renderPresetChips() {
    const holder = $('#pl-strategy-presets');
    if (!holder) return;
    const active = state.activePreset || 'straddle';
    holder.querySelectorAll('.pl-preset-chip').forEach((btn) => {
      const isAct = btn.dataset.preset === active;
      btn.classList.toggle('active', isAct);
      btn.setAttribute('aria-pressed', isAct ? 'true' : 'false');
    });
  }

  function renderStrategyBuilder() {
    const holder = $('#pl-strategy-presets');
    if (!holder || state.mode !== 'pro') return;
    const labelFor = (k) => ({ straddle: 'Straddle', strangle: 'Strangle', ironCondor: 'Iron Condor', butterfly: 'Butterfly', coveredCall: 'Covered Call' }[k] || k);
    const active = state.activePreset || 'straddle';
    holder.innerHTML = Object.keys(PRESETS).map((key) =>
      `<button type="button" class="pl-preset-chip${key === active ? ' active' : ''}" data-preset="${key}" aria-pressed="${key === active}">${labelFor(key)}</button>`
    ).join('');
    holder.querySelectorAll('.pl-preset-chip').forEach((btn) => {
      btn.addEventListener('click', () => applyPreset(btn.dataset.preset));
    });
    if (state.legs.length === 0) {
      const spot = spotFromFields();
      state.activePreset = 'straddle';
      state.legs = PRESETS.straddle.legs.map((l) => ({ ...l, strike: +(l.strike * spot).toFixed(4) }));
      // Render the default straddle payoff immediately (no debounce) so the
      // chart is never empty on entering Advanced mode. If the fields aren't
      // rendered yet (initial page load), the renderPricingDetail wrapper
      // fires the one-shot below as soon as they exist.
      state.strategyInitFired = false;
      if ($('#pricing-fields .pricing-input')) {
        state.strategyInitFired = true;
        runStrategy();
      }
    }
    renderLegList();
  }

  function renderLegList() {
    const holder = $('#pl-leg-list');
    if (!holder || state.mode !== 'pro') return;
    if (state.legs.length < 2) {
      holder.innerHTML = `<div style="color:var(--faint);font-size:12px;">${'Add at least two legs'}</div>`;
      return;
    }
    holder.innerHTML = state.legs.map((leg, i) => `
      <div class="pl-leg-card" data-leg="${i}">
        <select data-leg-field="side" aria-label="Side">
          <option value="buy" ${leg.side === 'buy' ? 'selected' : ''}>Buy</option>
          <option value="sell" ${leg.side === 'sell' ? 'selected' : ''}>Sell</option>
        </select>
        <select data-leg-field="type" aria-label="Type">
          <option value="call" ${leg.type === 'call' ? 'selected' : ''}>Call</option>
          <option value="put" ${leg.type === 'put' ? 'selected' : ''}>Put</option>
          <option value="stock" ${leg.type === 'stock' ? 'selected' : ''}>Stock</option>
        </select>
        <input type="number" step="0.01" value="${leg.strike}" data-leg-field="strike" aria-label="Strike" ${leg.type === 'stock' ? 'disabled' : ''}>
        <input type="number" step="0.01" min="0.01" value="${leg.expiry}" data-leg-field="expiry" aria-label="Expiry (years)" ${leg.type === 'stock' ? 'disabled' : ''}>
        <input type="number" step="1" min="1" max="100" value="${leg.qty}" data-leg-field="qty" aria-label="Quantity">
        <button type="button" class="pl-leg-remove" data-leg-remove="${i}" aria-label="Remove leg ${i + 1}">✕</button>
      </div>`).join('');
    holder.querySelectorAll('[data-leg-field]').forEach((el) => {
      // Live preview while typing numbers; change is enough for selects
      const evt = el.tagName === 'SELECT' ? 'change' : 'input';
      el.addEventListener(evt, () => {
        state.activePreset = null;
        renderPresetChips();
        const card = el.closest('.pl-leg-card');
        const leg = state.legs[parseInt(card.dataset.leg, 10)];
        const field = el.dataset.legField;
        if (field === 'side' || field === 'type') leg[field] = el.value;
        else leg[field] = parseFloat(el.value) || 0;
        if (field === 'type') {
          const strikeInput = card.querySelector('[data-leg-field="strike"]');
          const expiryInput = card.querySelector('[data-leg-field="expiry"]');
          strikeInput.disabled = el.value === 'stock';
          expiryInput.disabled = el.value === 'stock';
        }
        debouncedStrategy();
      });
    });
    holder.querySelectorAll('[data-leg-remove]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.activePreset = null;
        renderPresetChips();
        state.legs.splice(parseInt(btn.dataset.legRemove, 10), 1);
        renderLegList();
        debouncedStrategy();
      });
    });
  }

  const debouncedStrategy = debounce(runStrategy, 500);

  async function runStrategy() {
    if (state.mode !== 'pro' || state.legs.length < 2) return;
    const sat = ++state.payoffSeq; // supersession guard (own lane — must NOT bump satSeq,
    // which would invalidate the gauges/analytics fetches kicked off by the Run flow)
    const fields = window.collectPricingFields ? window.collectPricingFields() : {};
    const legs = state.legs.map((l) => ({
      side: l.side, type: l.type, strike: parseFloat(l.strike) || 0,
      expiry: parseFloat(l.expiry) || 1, qty: parseInt(l.qty, 10) || 1,
    }));
    try {
      const r = await fetch('/api/pricing/payoff', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model: currentPricingModel.key, fields, legs, points: 241 }),
      });
      const d = await r.json();
      if (!r.ok || sat !== state.payoffSeq) return;
      const el = $('#pl-chart-payoff');
      const payoffCard = el ? el.closest('.pl-chart-card') : null;
      if (payoffCard) payoffCard.classList.remove('is-stale'); // fresh payoff — undim
      clearChartEmpty(el);
      const colors = ['#39b976', '#38bdf8', '#f59e0b', '#8b80ff', '#f472b6', '#a1a1aa'];
      const traces = [{
        x: d.spots, y: d.payoff, mode: 'lines', type: 'scatter', name: 'Total',
        line: { color: '#ffffff', width: 2 },
        fill: 'tozeroy', fillcolor: 'rgba(57, 185, 118, 0.12)',
      }];
      d.legs.forEach((leg, i) => {
        traces.push({ x: leg.x, y: leg.y, mode: 'lines', type: 'scatter', name: leg.label,
          line: { color: colors[i % colors.length], width: 1.5, dash: i === 0 ? 'solid' : (i === 1 ? 'dash' : 'dot') } });
      });
      d.summary.breakevens.forEach((b, i) => {
        traces.push({ x: [b, b], y: [d.summary.max_loss, d.summary.max_profit], mode: 'lines', type: 'scatter',
          name: 'Breakeven ' + (i + 1), line: { color: '#f59e0b', width: 1, dash: 'dot' } });
      });
      Plotly.newPlot(el, traces, {
        ...(layoutBase || {}),
        xaxis: { ...((layoutBase || {}).xaxis || {}), title: 'Underlying at expiry', zeroline: true },
        yaxis: { ...((layoutBase || {}).yaxis || {}), title: 'P&L ($)', zeroline: true },
        showlegend: true, legend: { orientation: 'h', y: -0.25 },
      }, { responsive: true, displayModeBar: false });
      renderStrategySummary(d.summary);
    } catch (e) { /* silent */ }
  }

  function renderStrategySummary(s) {
    const holder = $('#pl-strategy-summary');
    if (!holder) return;
    const mono = (v, digits = 2) => (v === null || v === undefined || !isFinite(v)) ? '—' : fmt(v, digits);
    const cls = (v) => (typeof v === 'number' && v > 0 ? 'pos' : (typeof v === 'number' && v < 0 ? 'neg' : ''));
    holder.innerHTML = `
      <div class="pl-summary-item">${'Net cost'}: <b class="${cls(s.net_cost)}">${mono(s.net_cost)}</b></div>
      <div class="pl-summary-item">${'Max profit'}: <b class="pos">${mono(s.max_profit)}</b></div>
      <div class="pl-summary-item">${'Max loss'}: <b class="neg">${mono(s.max_loss)}</b></div>
      <div class="pl-summary-item">${'Breakevens'}: <b>${s.breakevens.length ? s.breakevens.map((b) => mono(b)).join(', ') : '—'}</b></div>
      ${s.prob_profit !== null && s.prob_profit !== undefined
        ? `<div class="pl-summary-item">${'P(profit)'}: <b>${Math.round(s.prob_profit * 100)}%</b></div>` : ''}`;
  }

  // exports (pro, plan-gated)
  function download(filename, content, mime) {
    const blob = new Blob([content], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
    URL.revokeObjectURL(url);
  }

  function exportCsv() {
    if (!state.lastData) return;
    const d = state.lastData;
    const m = d.greeks_matrix;
    const rows = [];
    if (m && Array.isArray(m.spot) && m.spot.length) {
      rows.push(['spot', 'delta', 'gamma', 'vega', 'theta', 'rho', 'iv']);
      m.spot.forEach((spot, i) => {
        rows.push([spot, m.delta?.[i], m.gamma?.[i], m.vega?.[i], m.theta?.[i], m.rho?.[i], m.iv?.[i]]
          .map((v) => (v === null || v === undefined ? '' : v)));
      });
    } else {
      rows.push(['price', 'delta', 'gamma', 'vega', 'theta', 'rho', 'iv', 'intrinsic', 'time_value']);
      rows.push([d.price, d.delta, d.gamma, d.vega, d.theta, d.rho, d.iv, d.intrinsic, d.time_value]
        .map((v) => (v === null || v === undefined ? '' : v)));
    }
    const csv = '\uFEFF' + rows.map((r) => r.join(',')).join('\n');
    download('quantneeti_greeks.csv', csv, 'text/csv;charset=utf-8');
    flashExportOk('pl-export-csv');
  }

  function exportJson() {
    if (!state.lastData) return;
    download('quant_pricing.json', JSON.stringify(state.lastData, null, 2), 'application/json');
    flashExportOk('pl-export-json');
  }

  function flashExportOk(id) {
    const btn = document.getElementById(id);
    if (!btn) return;
    const original = btn.textContent;
    btn.textContent = '✓ ' + original;
    setTimeout(() => { btn.textContent = original; }, 1600);
  }

  // validation surfacing
  function showError(message, issues) {
    const box = $('#pricing-error');
    if (!box) return;
    box.hidden = false;
    // SECURITY: server/error text is rendered as TEXT, never innerHTML —
    // error messages can carry client-supplied strings (reflected-XSS sink).
    // The only markup is the upgrade link, built as a real element.
    box.textContent = '';
    const msg = document.createElement('span');
    msg.textContent = message;
    box.appendChild(msg);
    box.focus({ preventScroll: true }); // announce to SR + move focus to the alert
    if (issues && Array.isArray(issues)) {
      $$('#pricing-fields .pricing-input').forEach((el) => el.classList.remove('invalid'));
      issues.filter((i) => i.level === 'error').forEach((i) => {
        const el = document.querySelector(`#pricing-fields .pricing-input[data-label="${i.field}"]`);
        if (el) el.classList.add('invalid');
      });
    }
  }
  function hideError() {
    const box = $('#pricing-error');
    if (box) box.hidden = true;
    $$('#pricing-fields .pricing-input').forEach((el) => el.classList.remove('invalid'));
  }

  // recalc policy
  // User-mandated: NO auto-recalculation. Typing in fields or switching models
  // must never trigger a pricing request — clicking "Run pricing" is the only
  // trigger. The old field-input listeners + 450ms debounced recalc were
  // deliberately removed. (app.js still persists settings on input via its own
  // debouncedSaveSettings — that is unrelated to pricing and stays.)

  // chart empty states
  function ensureChartEmpty(el, msg) {
    if (!el) return;
    const hasPlot = el.querySelector('.js-plotly-plot') || (window.Plotly && el.data && el.data.length);
    if (!hasPlot && !el.querySelector('.pl-chart-empty')) {
      const empty = document.createElement('div');
      empty.className = 'pl-chart-empty';
      empty.textContent = msg;
      el.appendChild(empty);
    }
  }

  // init
  function init() {
    // Replace the run button node to drop app.js's legacy listener, then bind ours
    const oldBtn = $('#run-pricing');
    if (oldBtn) {
      const newBtn = oldBtn.cloneNode(true);
      oldBtn.parentNode.replaceChild(newBtn, oldBtn);
      newBtn.addEventListener('click', () => {
        if (pricingCooldown) return;
        pricingCooldown = true;               // keep the legacy 3s anti-spam cooldown
        setTimeout(() => { pricingCooldown = false; }, 3000);
        const params = buildParams();
        const hit = cacheGet(cacheKey(params));
        if (hit) { renderResult(hit.data, params); setStateChip('cached'); }
        fetchPricing(params);
      });
    }

    // Mode toggle: roving-tabindex radiogroup (arrow keys), explicit-user flag
    $$('#pricing .pl-mode-btn').forEach((btn) => {
      btn.addEventListener('click', () => setLabMode(btn.dataset.tierTarget));
      btn.addEventListener('keydown', (e) => {
        if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
        e.preventDefault();
        const btns = $$('#pricing .pl-mode-btn');
        const idx = btns.indexOf(btn);
        const next = btns[(idx + (e.key === 'ArrowRight' ? 1 : btns.length - 1)) % btns.length];
        next.focus();
        setLabMode(next.dataset.tierTarget);
      });
    });
    let stored = null;
    try { stored = localStorage.getItem(modeKey()); } catch (e) { /* ignore */ }
    if (stored) state.modeExplicit = true;   // stored preference wins over plan defaults
    setLabMode(stored || defaultMode(), { persist: false });

    // Category dropdown replaces the tab pills (user-requested header layout)
    const catSelect = $('#pl-cat-select');
    if (catSelect) {
      catSelect.value = currentPricingCat || 'vanilla';
      catSelect.addEventListener('change', () => {
        currentPricingCat = catSelect.value;
        const catModels = pricingModels[currentPricingCat] || [];
        if (!catModels.some(m => m.key === currentPricingModel.key)) {
          currentPricingModel = catModels[0] || currentPricingModel;
        }
        if (typeof renderPricingTabs === 'function') renderPricingTabs();
        if (typeof renderPricingList === 'function') renderPricingList();
        if (typeof renderPricingDetail === 'function') renderPricingDetail();
        if (typeof debouncedSaveSettings === 'function') debouncedSaveSettings();
      });
    }

    // Analytics tabs + title sync
    $$('#pricing .pl-analytics-tab').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.activeAnalytics = btn.dataset.chart;
        $$('#pricing .pl-analytics-tab').forEach((b) => b.classList.toggle('active', b === btn));
        const title = $('#pl-analytics-title');
        if (title) title.textContent = btn.dataset.chart === 'convergence' ? 'Convergence'
          : btn.dataset.chart === 'distribution' ? 'Distribution & VaR' : 'Vol surface';
        if (state.lastData) maybeRenderAnalytics(buildParams(), state.lastData);
      });
    });

    // Strategy builder
    const addLegBtn = $('#pl-leg-add');
    if (addLegBtn) {
      addLegBtn.addEventListener('click', () => {
        if (state.legs.length >= 8) return;
        state.activePreset = null;
        renderPresetChips();
        const spot = spotFromFields();
        state.legs.push({ side: 'buy', type: 'call', strike: spot, expiry: 1.0, qty: 1 });
        renderLegList();
        debouncedStrategy();
      });
    }

    // Exports
    const csvBtn = $('#pl-export-csv');
    const jsonBtn = $('#pl-export-json');
    if (csvBtn) csvBtn.addEventListener('click', exportCsv);
    if (jsonBtn) jsonBtn.addEventListener('click', exportJson);

    // Hook model switches: dim stale tiles + refresh analytics visibility.
    // No auto-recalc here — switching models must never trigger pricing
    // (user-mandated); Run pricing is the only trigger.
    // Explicit post-render hook registration (replaces the legacy silent
    // window.renderPricingDetail monkey-patch). Runs after EVERY detail
    // render triggered from anywhere in the app.
    if (window.QN && typeof renderPricingDetail === 'function') {
      QN.onPricingDetailRendered = function () {
        if (state.lastData) markStaleTiles(); // new params shown — old numbers are stale
        renderAnalyticsVisibility();
        // One-shot: initial-load path — if Advanced mode was entered before the
        // fields existed, render the default straddle payoff now that they do.
        if (state.mode === 'pro' && state.legs.length >= 2 && !state.strategyInitFired) {
          state.strategyInitFired = true;
          runStrategy();
        }
      };
    }

    // Empty states for the two always-visible charts
    ensureChartEmpty($('#pricing-chart'), 'Run the model to see the price curve.');
    ensureChartEmpty($('#pl-chart-payoff'), 'Run the model to see the payoff diagram.');

    // Plan-gated features + default-mode resolution once plan data arrives
    const planTimer = setInterval(() => {
      if (currentPlanLimits) {
        clearInterval(planTimer);
        const fmts = Array.isArray(currentPlanLimits.export_formats) ? currentPlanLimits.export_formats : [];
        if (csvBtn) csvBtn.disabled = !fmts.includes('csv');
        if (jsonBtn) jsonBtn.disabled = !fmts.includes('json');
        if (!hasPlan('export_formats') && csvBtn && jsonBtn) {
          csvBtn.disabled = true; jsonBtn.disabled = true;
          csvBtn.title = 'Export is a Pro feature';
          jsonBtn.title = 'Export is a Pro feature';
        }
        // Plan known now: free users stay in Retail (defaultMode was conservative
        // while the plan was unknown); elite users get promoted once.
        if (!state.modeExplicit && defaultMode() !== state.mode) {
          setLabMode(defaultMode(), { persist: true });
        }
        renderAnalyticsVisibility();
      }
    }, 500);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
