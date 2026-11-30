/* QuantLab Portfolio Suite — transaction ledger + analytics UI */

(function () {
  'use strict';

  let lastCompute = null;
  let pollTimer = null;
  let ledgerLoaded = false;

  const $ = (id) => document.getElementById(id);

  function fmtMoney(v) {
    if (v == null || Number.isNaN(Number(v))) return '—';
    return Number(v).toLocaleString(undefined, { maximumFractionDigits: 2 });
  }

  function fmtPct(v, digits = 2) {
    if (v == null || Number.isNaN(Number(v))) return '—';
    return `${(Number(v) * 100).toFixed(digits)}%`;
  }

  function fmtNum(v, digits = 3) {
    if (v == null || Number.isNaN(Number(v))) return '—';
    return Number(v).toFixed(digits);
  }

  function setText(id, value) {
    const el = $(id);
    if (el) el.textContent = value;
  }

  function switchPortfolioTab(tabId) {
    document.querySelectorAll('#portfolio-tabs .workspace-tab').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.pfTab === tabId);
    });
    document.querySelectorAll('#portfolio .tab-pane').forEach((pane) => {
      pane.classList.toggle('active', pane.id === `pf-pane-${tabId}`);
    });
    try {
      const key = window.getUserStorageKey ? window.getUserStorageKey('pf_active_tab') : 'pf_active_tab';
      localStorage.setItem(key, tabId);
    } catch (e) {
      console.warn("Failed to save active tab to localStorage", e);
    }
    if (tabId !== 'ledger' && !lastCompute) {
      // auto-prompt compute when visiting analytics tabs empty
    }
    resizePortfolioCharts();
  }

  function resizePortfolioCharts() {
    ['pf-nav-chart', 'pf-dd-chart', 'pf-corr-chart', 'pf-var-chart', 'pf-allocation-chart', 'pf-paths-chart', 'pf-ai-sim-chart'].forEach((id) => {
      const el = $(id);
      if (el && window.Plotly) {
        try { Plotly.Plots.resize(el); } catch (_) { /* ignore */ }
      }
    });
  }

  async function loadLedger() {
    try {
      const data = await getJson('/api/portfolio/ledger');
      renderLedger(data);
      applyConfigToForm(data.config || {});
      ledgerLoaded = true;
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Failed to load ledger', 'error');
    }
  }

  function toggleRiskModeInputs() {
    const mode = $('pf-risk-mode')?.value || 'portfolio';
    const pvWrap = $('pf-manual-pv-wrap');
    const volWrap = $('pf-manual-vol-wrap');
    const alertBanner = $('pf-risk-sandbox-alert');
    
    if (mode === 'manual') {
      if (pvWrap) pvWrap.style.display = 'flex';
      if (volWrap) volWrap.style.display = 'flex';
      if (alertBanner) alertBanner.style.display = 'block';
    } else {
      if (pvWrap) pvWrap.style.display = 'none';
      if (volWrap) volWrap.style.display = 'none';
      if (alertBanner) alertBanner.style.display = 'none';
    }
  }

  function applyConfigToForm(cfg) {
    if (!cfg) return;
    if ($('pf-starting-capital')) $('pf-starting-capital').value = cfg.starting_capital ?? 100000;
    if ($('pf-confidence')) $('pf-confidence').value = String(cfg.confidence ?? 0.95);
    if ($('pf-horizon')) $('pf-horizon').value = cfg.horizon ?? 10;
    if ($('pf-shock-equity')) $('pf-shock-equity').value = cfg.shock_equity ?? -0.08;
    if ($('pf-shock-rate')) $('pf-shock-rate').value = cfg.shock_rate ?? 0.01;
    if ($('pf-preset')) $('pf-preset').value = cfg.preset || 'MVO';
    if ($('pf-exec-slip')) $('pf-exec-slip').value = cfg.execution_slippage ?? 45;
    if ($('pf-live-slip')) $('pf-live-slip').value = cfg.live_slippage ?? 45;
    if ($('pf-risk-mode')) $('pf-risk-mode').value = cfg.risk_mode || 'portfolio';
    if ($('pf-manual-pv')) $('pf-manual-pv').value = cfg.manual_pv ?? 100000;
    if ($('pf-manual-vol')) $('pf-manual-vol').value = cfg.manual_vol ?? 0.22;
    toggleRiskModeInputs();
  }

  function renderLedger(data) {
    setText('pf-kpi-nav', fmtMoney(data.nav));
    setText('pf-kpi-cash', fmtMoney(data.cash));
    setText('pf-kpi-positions', String((data.positions || []).length));

    // data provenance: every money number carries its price date
    setText('pf-note-nav', data.prices_as_of ? `Cash + mark-to-market · prices ${data.prices_as_of}.` : 'Cash + mark-to-market.');
    const cashEl = $('pf-kpi-cash');
    const negCash = Number(data.cash) < 0;
    if (cashEl) cashEl.style.color = negCash ? '#ff5a5a' : '';
    setText('pf-note-cash', negCash ? '⚠ Negative cash — a BUY overdrawed the ledger.' : 'Ledger cash balance.');

    const posBody = $('pf-positions-body');
    if (posBody) {
      posBody.innerHTML = (data.positions || []).map((p) => {
        const pnlColor = p.unrealized_pnl == null ? '' : (p.unrealized_pnl >= 0 ? '#39b976' : '#ff5a5a');
        return `
        <tr>
          <td class="mono">${p.ticker}</td>
          <td class="mono">${fmtNum(p.quantity, 4)}</td>
          <td class="mono">${fmtMoney(p.price)}</td>
          <td class="mono">${fmtMoney(p.market_value)}</td>
          <td class="mono">${fmtPct(p.weight)}</td>
          <td class="mono">${p.avg_cost > 0 ? fmtMoney(p.avg_cost) : '—'}</td>
          <td class="mono"${pnlColor ? ` style="color:${pnlColor}"` : ''}>${p.unrealized_pnl == null ? '—' : fmtMoney(p.unrealized_pnl)}</td>
          <td class="mono">${p.unrealized_pct == null ? '—' : fmtPct(p.unrealized_pct)}</td>
        </tr>`;
      }).join('') || '<tr><td colspan="8">No open positions</td></tr>';
    }

    const txBody = $('pf-tx-body');
    if (txBody) {
      const rows = [...(data.transactions || [])].reverse();
      txBody.innerHTML = rows.map((t) => {
        const badge = sourceBadge(t.source);
        return `
        <tr>
          <td class="mono">${(t.timestamp || '').slice(0, 10)}</td>
          <td class="mono">${t.ticker}</td>
          <td>${t.action}</td>
          <td class="mono">${fmtNum(t.quantity, 4)}</td>
          <td class="mono">${fmtMoney(t.price)}</td>
          <td><span class="${badge.cls}">${badge.label}</span></td>
          <td><button class="btn small pf-del-tx" data-id="${t.id}">✕</button></td>
        </tr>`;
      }).join('') || '<tr><td colspan="7">No transactions yet</td></tr>';
    }
    renderAllocationChart(data);
    renderOrderHistory(data.transactions || []);
    if (typeof window.__pfSetLedgerPositions === 'function') {
      window.__pfSetLedgerPositions(data.positions || []);
    }
  }

  function renderOrderHistory(transactions) {
    const body = $('pf-orders-body');
    if (!body) return;
    const rows = (transactions || [])
      .filter((t) => (t.source || '') === 'rebalance')
      .slice(-20)
      .reverse();
    renderOrders(rows);
  }

  function renderOrders(orders) {
    const body = $('pf-orders-body');
    if (!body) return;
    body.innerHTML = (orders || []).map((o) => {
      const notional = o.notional != null ? Number(o.notional) : Number(o.quantity || 0) * Number(o.price || 0);
      const cost = notional + Number(o.commission || 0);
      return `
      <tr>
        <td class="mono">${o.ticker}</td>
        <td>${o.action}</td>
        <td class="mono">${fmtNum(o.quantity, 4)}</td>
        <td class="mono">${fmtMoney(o.price)}</td>
        <td class="mono">${fmtMoney(cost)}</td>
      </tr>`;
    }).join('') || '<tr><td colspan="5">No paper orders booked yet</td></tr>';
  }

  function renderAllocationChart(data) {
    const allocDiv = $('pf-allocation-chart');
    if (!allocDiv) return;

    const positions = data.positions || [];
    if (positions.length === 0) {
      allocDiv.innerHTML = '<div style="height: 100%; display: flex; align-items: center; justify-content: center; color: var(--muted); font-size: 11.5px;">No open positions to display allocation.</div>';
      return;
    }

    // One weight definition everywhere: value / NAV including cash. Plotly's
    // percent labels then equal the weights (they sum to 1). A positive cash
    // slice is shown; negative cash cannot render in a pie and is flagged in
    // the cash KPI instead.
    const weights = data.weights || {};
    const labels = positions.map((p) => p.ticker);
    const values = positions.map((p) => (weights[p.ticker] != null ? Number(weights[p.ticker]) : (p.market_value || 0)));
    const cashWeight = Number(weights.CASH || 0);
    if (cashWeight > 0.0001) {
      labels.push('CASH');
      values.push(cashWeight);
    }
    const note = $('pf-allocation-note');
    if (note) {
      note.textContent = cashWeight <= 0
        ? 'Share of NAV · cash slice excluded (non-positive).'
        : 'Share of NAV including cash.';
    }

    const dataPlot = [{
      values: values,
      labels: labels,
      type: 'pie',
      hole: 0.4,
      textinfo: 'label+percent',
      textposition: 'inside',
      automargin: true,
      marker: {
        colors: ['#39b976', '#3aa0ff', '#ffb03a', '#ff5a5a', '#b03aff', '#3affef', '#eaff3a', '#8a8a93']
      }
    }];

    const layout = {
      showlegend: false,
      margin: { l: 10, r: 10, t: 10, b: 10 },
      paper_bgcolor: 'transparent',
      plot_bgcolor: 'transparent',
      font: {
        family: 'Inter, sans-serif',
        color: '#a1a1aa',
        size: 11
      }
    };

    if (window.Plotly) {
      Plotly.newPlot(allocDiv, dataPlot, layout, { displayModeBar: false, responsive: true });
    }
  }

  function collectComputePayload() {
    return {
      starting_capital: Number($('pf-starting-capital')?.value || 100000),
      confidence: Number($('pf-confidence')?.value || 0.95),
      horizon: Number($('pf-horizon')?.value || 10),
      shock_equity: Number($('pf-shock-equity')?.value || -0.08),
      shock_rate: Number($('pf-shock-rate')?.value || 0.01),
      preset: $('pf-preset')?.value || 'MVO',
      execution_slippage: Number($('pf-exec-slip')?.value || 0.45),
      live_slippage: Number($('pf-live-slip')?.value || 0.45),
      mc_dist: $('pf-mc-dist')?.value || 'gbm',
      risk_mode: $('pf-risk-mode')?.value || 'portfolio',
      manual_pv: Number($('pf-manual-pv')?.value || 100000),
      manual_vol: Number($('pf-manual-vol')?.value || 0.22),
      n_paths: 10000,
    };
  }

  async function runCompute() {
    const status = $('pf-compute-status');
    if (status) status.textContent = 'Submitting compute job…';
    try {
      const res = await postJson('/api/portfolio/compute', collectComputePayload());
      if (status) status.textContent = `Job ${res.job_id.slice(0, 8)}… running`;
      pollJob(res.job_id);
    } catch (err) {
      if (status) status.textContent = '';
      if (typeof showToast === 'function') showToast(err.message || 'Compute failed', 'error');
    }
  }

  function pollJob(jobId) {
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(async () => {
      try {
        const job = await getJson(`/api/portfolio/job/${jobId}`);
        const status = $('pf-compute-status');
        if (job.status === 'running' || job.status === 'pending') {
          if (status) status.textContent = `Computing… ${job.progress || 0}%`;
          return;
        }
        clearInterval(pollTimer);
        pollTimer = null;
        if (job.status === 'failed' || job.status === 'orphaned') {
          if (status) status.textContent = `Failed: ${job.error || 'unknown error'}`;
          if (typeof showToast === 'function') showToast(job.error || 'Compute failed', 'error');
          return;
        }
        lastCompute = job.result;
        try {
          const key = window.getUserStorageKey ? window.getUserStorageKey('pf_last_compute') : 'pf_last_compute';
          localStorage.setItem(key, JSON.stringify({ result: lastCompute, saved_at: new Date().toISOString() }));
        } catch (e) {
          console.warn("Failed to save portfolio compute to localStorage", e);
        }
        if (status) status.textContent = 'Compute complete';
        renderCompute(lastCompute);
        // deterministic AI layer refreshes from the new snapshot (never
        // auto-fires a briefing)
        document.dispatchEvent(new CustomEvent('pf-compute-complete'));
        if (typeof showToast === 'function') showToast('Portfolio analytics ready', 'success');
      } catch (err) {
        clearInterval(pollTimer);
        pollTimer = null;
        if (err && err.status === 404) {
          const status = $('pf-compute-status');
          if (status) status.textContent = 'Job lost (server restarted) — please re-run.';
          if (typeof showToast === 'function') showToast('Compute job was lost (server restarted). Please re-run.', 'error');
        } else if (typeof showToast === 'function') {
          showToast(err.message || 'Poll failed', 'error');
        }
      }
    }, 1000);
  }

  function renderCompute(result) {
    if (!result) return;
    const m = result.performance?.metrics || {};
    setText('pf-kpi-sharpe', fmtNum(m.sharpe));
    setText('pf-kpi-sortino', fmtNum(m.sortino));
    setText('pf-kpi-calmar', fmtNum(m.calmar));
    setText('pf-kpi-mdd', fmtPct(m.max_drawdown));
    setText('pf-kpi-annret', fmtPct(m.ann_return));
    setText('pf-kpi-annvol', fmtPct(m.ann_vol));
    setText('pf-perf-asof', result.computed_at
      ? `Analytics as of ${result.computed_at.replace('T', ' ').slice(0, 16)} UTC · prices ${result.prices_as_of || 'n/a'}`
      : '');
    setText('pf-note-annret', m.ann_return_extrapolated
      ? `Extrapolated from ${fmtNum(m.period_years, 2)}y of data.`
      : 'Compounded.');

    const metricsBody = $('pf-metrics-body');
    if (metricsBody) {
      const rows = [
        ['Starting NAV', fmtMoney(m.starting_nav)],
        ['Ending NAV', fmtMoney(m.ending_nav)],
        ['Total return', fmtPct(m.total_return)],
        [m.ann_return_extrapolated ? 'Ann. return (extrapolated)' : 'Ann. return', fmtPct(m.ann_return)],
        ['Ann. volatility', fmtPct(m.ann_vol)],
        ['Sharpe', fmtNum(m.sharpe)],
        ['Sortino', fmtNum(m.sortino)],
        ['Calmar', fmtNum(m.calmar)],
        ['Max drawdown', fmtPct(m.max_drawdown)],
      ];
      if (m.excess_return != null) {
        rows.push([`Excess vs ${m.benchmark_ticker || 'benchmark'}`, fmtPct(m.excess_return)]);
      }
      metricsBody.innerHTML = rows.map(([k, v]) => `<tr><td>${k}</td><td class="mono">${v}</td></tr>`).join('');
    }

    renderNavCharts(result.performance || {});
    renderFactors(result.factors || {});
    renderRisk(result.risk || {});
    renderAttribution(result.attribution || {});
    renderRebalance(result.rebalance || {});
  }

  function plotlyLayout(title) {
    const dark = true;
    return {
      title: { text: title, font: { size: 12 } },
      paper_bgcolor: 'rgba(0,0,0,0)',
      plot_bgcolor: 'rgba(0,0,0,0)',
      font: { color: dark ? '#e4e4e7' : '#1f2937', size: 11 },
      margin: { t: 32, r: 16, b: 40, l: 48 },
      xaxis: { gridcolor: dark ? '#3f3f46' : '#e5e7eb' },
      yaxis: { gridcolor: dark ? '#3f3f46' : '#e5e7eb' },
      showlegend: false,
    };
  }

  function renderNavCharts(perf) {
    if (!window.Plotly) return;
    const nav = perf.nav || [];
    const dd = perf.drawdown || [];
    const bench = perf.benchmark?.points || [];
    if ($('pf-nav-chart')) {
      const traces = [{
        x: nav.map((p) => p.date),
        y: nav.map((p) => p.value),
        type: 'scatter',
        mode: 'lines',
        line: { color: '#3b82f6', width: 2 },
      }];
      if (bench.length) {
        traces.push({
          x: bench.map((p) => p.date),
          y: bench.map((p) => p.value),
          type: 'scatter',
          mode: 'lines',
          name: perf.benchmark?.ticker || 'Benchmark',
          line: { color: '#a1a1aa', width: 1.5, dash: 'dash' },
        });
      }
      Plotly.react('pf-nav-chart', traces, plotlyLayout(''), { responsive: true, displayModeBar: false });
    }
    if ($('pf-dd-chart')) {
      Plotly.react('pf-dd-chart', [{
        x: dd.map((p) => p.date),
        y: dd.map((p) => (p.value || 0) * 100),
        type: 'scatter',
        mode: 'lines',
        fill: 'tozeroy',
        line: { color: '#ef4444', width: 1.5 },
      }], Object.assign(plotlyLayout(''), { yaxis: { title: '%', gridcolor: '#3f3f46' } }), { responsive: true, displayModeBar: false });
    }
  }

  function renderFactors(factors) {
    const r2 = Number(factors.r_squared || 0);
    const lowFit = Number(factors.n_obs || 0) > 0 && r2 < 0.5;
    // an alpha from a model that explains <50% of variance is noise —
    // don't headline it
    setText('pf-kpi-alpha', lowFit ? '—' : fmtPct(factors.alpha_ann));
    setText('pf-note-alpha', Number(factors.n_obs || 0)
      ? (lowFit
        ? `Low model fit (R²=${r2.toFixed(2)}, n=${factors.n_obs}) — alpha not meaningful.`
        : `n=${factors.n_obs} obs · alpha p=${fmtNum(factors.alpha_p, 3)} · * = p<0.05`)
      : '');
    setText('pf-kpi-r2', fmtNum(factors.r_squared, 3));
    setText('pf-kpi-resid', fmtPct(factors.residuals_vol));

    const body = $('pf-factor-body');
    if (body) {
      const loadings = factors.loadings || {};
      const keys = Object.keys(loadings);
      body.innerHTML = keys.length
        ? keys.map((k) => {
            const t = factors.t_stats?.[k];
            const p = factors.p_values?.[k];
            const sig = p != null && Number(p) < 0.05;
            return `<tr><td>${k}${sig ? ' *' : ''}</td><td class="mono">${fmtNum(loadings[k], 3)}</td><td class="mono">${t == null ? '—' : fmtNum(t, 2)}</td><td class="mono">${p == null ? '—' : fmtNum(p, 3)}</td></tr>`;
          }).join('')
        : '<tr><td colspan="4">Run compute to load factors</td></tr>';
    }

    const liq = $('pf-liquidity-body');
    if (liq) {
      liq.innerHTML = (factors.liquidity || []).map((r) => `
        <tr>
          <td class="mono">${r.ticker}</td>
          <td class="mono">${fmtNum(r.quantity, 2)}</td>
          <td class="mono">${fmtMoney(r.notional)}</td>
          <td class="mono">${r.pct_adv == null ? '—' : fmtPct(r.pct_adv)}</td>
          <td>${r.limit_breach ? '⚠' : 'OK'}</td>
        </tr>
      `).join('') || '<tr><td colspan="5">No liquidity data</td></tr>';
    }

    const corr = factors.correlation || {};
    if (window.Plotly && $('pf-corr-chart') && corr.tickers?.length) {
      Plotly.react('pf-corr-chart', [{
        z: corr.matrix,
        x: corr.tickers,
        y: corr.tickers,
        type: 'heatmap',
        colorscale: 'RdBu',
        zmin: -1,
        zmax: 1,
      }], plotlyLayout(''), { responsive: true, displayModeBar: false });
    }
  }

  function renderRisk(risk) {
    const mc = risk.monte_carlo || {};
    setText('pf-kpi-var', fmtMoney(mc.var));
    setText('pf-kpi-cvar', fmtMoney(mc.cvar));
    setText('pf-kpi-meanpnl', fmtMoney(mc.mean_pnl));

    const hist = mc.terminal_hist;
    if (window.Plotly && $('pf-var-chart') && hist?.counts) {
      const edges = hist.edges || [];
      const centers = edges.slice(0, -1).map((e, i) => (e + edges[i + 1]) / 2);
      Plotly.react('pf-var-chart', [{
        x: centers,
        y: hist.counts,
        type: 'bar',
        marker: { color: '#a78bfa' },
      }], plotlyLayout(''), { responsive: true, displayModeBar: false });
    }

    // Render Monte Carlo simulated paths
    if (window.Plotly && $('pf-paths-chart') && mc.paths_sample) {
      const H = mc.horizon || 10;
      const pv = mc.portfolio_value || 100000;
      const futureX = Array.from({ length: H + 1 }, (_, i) => `Day ${i}`);
      const pathColor = 'rgba(57, 185, 118, 0.12)';
      const meanColor = '#39b976';

      const traces = (mc.paths_sample || []).map((path) => {
        const points = [1.0, ...path].map((val) => val * pv);
        return {
          x: futureX,
          y: points,
          mode: 'lines',
          type: 'scatter',
          line: { color: pathColor, width: 1 },
          hoverinfo: 'skip',
          showlegend: false,
        };
      });

      // Calculate mean path
      const meanPath = [pv];
      for (let step = 0; step < H; step++) {
        let sum = 0;
        let count = 0;
        for (const p of mc.paths_sample || []) {
          if (p[step] != null) {
            sum += p[step];
            count++;
          }
        }
        meanPath.push(count > 0 ? (sum / count) * pv : pv);
      }

      traces.push({
        x: futureX,
        y: meanPath,
        mode: 'lines',
        type: 'scatter',
        name: 'Simulated mean',
        line: { color: meanColor, width: 2.5 },
      });

      Plotly.react('pf-paths-chart', traces, {
        ...plotlyLayout(''),
        margin: { t: 10, r: 16, b: 32, l: 56 },
      }, { responsive: true, displayModeBar: false });
    }

    const body = $('pf-stress-body');
    if (body) {
      body.innerHTML = (risk.stress || []).map((s) => `
        <tr>
          <td>${s.scenario}</td>
          <td>${s.assumption}</td>
          <td class="mono">${fmtMoney(s.pnl)}</td>
        </tr>
      `).join('') || '<tr><td colspan="3">Run compute for stress scenarios</td></tr>';
    }
  }

  function renderAttribution(attr) {
    const b = attr.brinson || {};
    setText('pf-kpi-alloc', fmtPct(b.total_allocation));
    setText('pf-kpi-select', fmtPct(b.total_selection));
    setText('pf-kpi-interact', fmtPct(b.total_interaction));
    setText('pf-kpi-active', fmtPct(b.total_active));
    const meta = attr.meta || {};
    setText('pf-attrib-meta', meta.benchmark
      ? `Benchmark: ${meta.benchmark} · Window: ${meta.window_start || '?'} → ${meta.window_end || '?'} · Active = alloc + select + interact`
      : '');

    const body = $('pf-brinson-body');
    if (body) {
      body.innerHTML = (b.rows || []).map((r) => `
        <tr>
          <td class="mono">${r.ticker}</td>
          <td class="mono">${fmtPct(r.weight_portfolio)}</td>
          <td class="mono">${fmtPct(r.weight_benchmark)}</td>
          <td class="mono">${fmtPct(r.allocation)}</td>
          <td class="mono">${fmtPct(r.selection)}</td>
          <td class="mono">${fmtPct(r.interaction)}</td>
          <td class="mono">${fmtPct(r.active)}</td>
        </tr>
      `).join('') || '<tr><td colspan="7">No attribution rows</td></tr>';
    }

    const drift = attr.drift || {};
    const banner = $('pf-drift-banner');
    if (banner) {
      if (drift.warning && (drift.alerts || []).length) {
        banner.hidden = false;
        banner.textContent = `⚠ Parameter drift detected: ${(drift.alerts || []).join(' · ')}`;
      } else {
        banner.hidden = true;
        banner.textContent = '';
      }
    }
    const driftBody = $('pf-drift-body');
    if (driftBody) {
      driftBody.innerHTML = `
        <tr><td>Slippage</td><td class="mono">${fmtNum(drift.slippage_live, 2)}</td><td class="mono">${fmtNum(drift.slippage_model, 2)}</td><td class="mono">${fmtNum(drift.slippage_gap, 2)}</td></tr>
        <tr><td>Weight TV distance</td><td class="mono" colspan="2">${fmtPct(drift.weight_tv_distance)}</td><td class="mono">${drift.warning ? 'ALERT' : 'OK'}</td></tr>
      `;
    }
  }

  function renderRebalance(reb) {
    if ($('pf-preset') && reb.preset) {
      const opt = [...$('pf-preset').options].find((o) => o.value === reb.preset);
      if (opt) $('pf-preset').value = reb.preset;
    }
    const body = $('pf-gaps-body');
    if (body) {
      body.innerHTML = (reb.gaps || []).map((g) => `
        <tr>
          <td class="mono">${g.ticker}</td>
          <td class="mono">${fmtPct(g.current_weight)}</td>
          <td class="mono">${fmtPct(g.target_weight)}</td>
          <td class="mono">${fmtPct(g.gap)}</td>
        </tr>
      `).join('') || '<tr><td colspan="4">Run compute for target gaps</td></tr>';
    }
  }

  function rebalancePayload(execute) {
    return {
      execute: !!execute,
      preset: $('pf-preset')?.value || 'MVO',
      slippage_bps: Number($('pf-exec-slip')?.value || 45),
    };
  }

  async function previewOrders({ showModal = false } = {}) {
    try {
      const res = await postJson('/api/portfolio/rebalance', rebalancePayload(false));
      renderOrders(res.orders || []);
      if (showModal) {
        const list = $('pf-book-list');
        if (list) {
          list.innerHTML = (res.orders || []).map((o) => {
            const notional = o.notional != null ? Number(o.notional) : Number(o.quantity || 0) * Number(o.price || 0);
            return `<li>${o.action} ${fmtNum(o.quantity, 4)} ${o.ticker} @ ${fmtMoney(o.price)} — est. cost ${fmtMoney(notional + Number(o.commission || 0))}</li>`;
          }).join('') || '<li>No orders required — portfolio already at target.</li>';
        }
        const cashEl = $('pf-book-cash');
        if (cashEl) {
          cashEl.textContent = res.projected_cash != null
            ? `Projected cash after booking: ${fmtMoney(res.projected_cash)}`
            : '';
        }
        const warnEl = $('pf-book-warnings');
        if (warnEl) {
          const ws = res.warnings || [];
          warnEl.textContent = ws.length ? `⚠ ${ws.join(' · ')}` : '';
          warnEl.style.color = ws.length ? '#ffb03a' : 'var(--muted)';
        }
        const backdrop = $('pf-book-confirm-backdrop');
        if (backdrop) backdrop.hidden = false;
      } else if (typeof showToast === 'function') {
        showToast(`Preview: ${res.order_count} orders`, 'success');
      }
      return res;
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Rebalance failed', 'error');
      return null;
    }
  }

  async function confirmBookOrders() {
    const backdrop = $('pf-book-confirm-backdrop');
    if (backdrop) backdrop.hidden = true;
    try {
      const res = await postJson('/api/portfolio/rebalance', rebalancePayload(true));
      renderOrders(res.orders || []);
      if (typeof showToast === 'function') {
        showToast(`Booked ${res.order_count} simulated orders to the paper ledger`, 'success');
      }
      const warnEl = $('pf-book-warnings');
      if (warnEl && (res.warnings || []).length) {
        warnEl.textContent = `⚠ ${(res.warnings || []).join(' · ')}`;
        warnEl.style.color = '#ffb03a';
      }
      await loadLedger();
      await runCompute();
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Booking failed', 'error');
    }
  }

  function closeBookModal() {
    const backdrop = $('pf-book-confirm-backdrop');
    if (backdrop) backdrop.hidden = true;
  }

  async function addTransaction() {
    const payload = {
      action_type: 'add',
      ticker: ($('pf-tx-ticker')?.value || '').trim().toUpperCase(),
      action: $('pf-tx-action')?.value || 'BUY',
      quantity: Number($('pf-tx-qty')?.value || 0),
      price: Number($('pf-tx-price')?.value || 0),
      timestamp: $('pf-tx-date')?.value || new Date().toISOString().slice(0, 10),
      commission: Number($('pf-tx-comm')?.value || 0),
    };
    try {
      await postJson('/api/portfolio/transaction', payload);
      if (typeof showToast === 'function') showToast('Trade added', 'success');
      await loadLedger();
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Add failed', 'error');
    }
  }

  async function deleteTransaction(id) {
    try {
      await postJson('/api/portfolio/transaction', { action_type: 'delete', id: Number(id) });
      if (typeof showToast === 'function') showToast('Trade deleted', 'success');
      await loadLedger();
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Delete failed', 'error');
    }
  }

  function openClearModal() {
    const modal = $('pf-clear-confirm-backdrop');
    if (modal) modal.hidden = false;
  }

  function closeClearModal() {
    const modal = $('pf-clear-confirm-backdrop');
    if (modal) modal.hidden = true;
  }

  async function confirmClearLedger() {
    closeClearModal();
    try {
      await postJson('/api/portfolio/transaction', { action_type: 'clear' });
      if (typeof showToast === 'function') showToast('Ledger cleared', 'success');
      lastCompute = null;
      try {
        const key = window.getUserStorageKey ? window.getUserStorageKey('pf_last_compute') : 'pf_last_compute';
        localStorage.removeItem(key);
      } catch (_) {}

      // Reset UI elements to empty state
      setText('pf-kpi-nav', '—');
      setText('pf-kpi-cash', '—');
      setText('pf-kpi-positions', '0');
      setText('pf-kpi-sharpe', '—');
      setText('pf-kpi-sortino', '—');
      setText('pf-kpi-calmar', '—');
      setText('pf-kpi-mdd', '—');
      setText('pf-kpi-annret', '—');
      setText('pf-kpi-annvol', '—');
      setText('pf-kpi-alpha', '—');
      setText('pf-kpi-r2', '—');
      setText('pf-kpi-resid', '—');
      setText('pf-kpi-var', '—');
      setText('pf-kpi-cvar', '—');
      setText('pf-kpi-meanpnl', '—');
      setText('pf-kpi-alloc', '—');
      setText('pf-kpi-select', '—');
      setText('pf-kpi-active', '—');

      const posBody = $('pf-positions-body');
      if (posBody) posBody.innerHTML = '<tr><td colspan="8">No open positions</td></tr>';

      const txBody = $('pf-tx-body');
      if (txBody) txBody.innerHTML = '<tr><td colspan="6">No transactions yet</td></tr>';

      const metricsBody = $('pf-metrics-body');
      if (metricsBody) metricsBody.innerHTML = '';

      const factorBody = $('pf-factor-body');
      if (factorBody) factorBody.innerHTML = '<tr><td colspan="4">Run compute to load factors</td></tr>';

      const liqBody = $('pf-liquidity-body');
      if (liqBody) liqBody.innerHTML = '<tr><td colspan="5">No liquidity data</td></tr>';

      const stressBody = $('pf-stress-body');
      if (stressBody) stressBody.innerHTML = '<tr><td colspan="3">Run compute for stress scenarios</td></tr>';

      const brinsonBody = $('pf-brinson-body');
      if (brinsonBody) brinsonBody.innerHTML = '<tr><td colspan="7">No attribution rows</td></tr>';

      const gapsBody = $('pf-gaps-body');
      if (gapsBody) gapsBody.innerHTML = '<tr><td colspan="4">Run compute for target gaps</td></tr>';

      const ordersBody = $('pf-orders-body');
      if (ordersBody) ordersBody.innerHTML = '<tr><td colspan="5">No paper orders booked yet</td></tr>';

      setText('pf-kpi-interact', '—');
      setText('pf-attrib-meta', '');
      setText('pf-perf-asof', '');
      setText('pf-note-alpha', '');
      setText('pf-note-annret', 'Compounded.');
      setText('pf-note-nav', 'Cash + mark-to-market.');
      setText('pf-note-cash', 'Ledger cash balance.');

      if ($('pf-drift-banner')) $('pf-drift-banner').hidden = true;

      // Clear charts
      ['pf-nav-chart', 'pf-dd-chart', 'pf-corr-chart', 'pf-var-chart'].forEach((id) => {
        const el = $(id);
        if (el && window.Plotly) {
          try { Plotly.purge(el); } catch (_) {}
        }
      });

      await loadLedger();
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Clear failed', 'error');
    }
  }

  async function saveCapital() {
    try {
      await postJson('/api/portfolio/config', {
        starting_capital: Number($('pf-starting-capital')?.value || 100000),
      });
      if (typeof showToast === 'function') showToast('Starting capital saved', 'success');
      await loadLedger();
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Save failed', 'error');
    }
  }

  async function importCsv(file) {
    if (!file) return;
    const label = $('pf-dropzone-label');
    if (label) label.textContent = `Uploading: ${file.name}`;
    const progress = $('pf-import-progress');
    const bar = $('pf-import-bar');
    if (progress) progress.hidden = false;
    if (bar) bar.style.width = '20%';

    const form = new FormData();
    form.append('file', file);
    try {
      if (bar) bar.style.width = '60%';
      const res = await fetch('/api/portfolio/import', { method: 'POST', body: form, credentials: 'same-origin' });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || 'Import failed');
      if (bar) bar.style.width = '100%';
      if (typeof showToast === 'function') {
        showToast(`Imported ${data.imported} trades (${data.format})`, 'success');
      }
      await loadLedger();
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Import failed', 'error');
    } finally {
      setTimeout(() => {
        if (progress) progress.hidden = true;
        if (bar) bar.style.width = '0%';
        if (label) label.textContent = 'Drop CSV here or browse';
      }, 600);
    }
  }

  function exportCsv() {
    window.location.href = '/api/portfolio/export';
  }

  async function simulateSlippage() {
    try {
      // bps in, bps out — the banner only fires on a REAL gap between the
      // live and model assumptions (no artificial injection).
      const res = await postJson('/api/portfolio/slippage', {
        live_slippage: Number($('pf-live-slip')?.value || 45),
        execution_slippage: Number($('pf-exec-slip')?.value || 45),
      });
      if (typeof showToast === 'function') showToast('Slippage assumptions saved (bps) — recompute to refresh drift', 'success');
      if (res.drift) {
        renderAttribution({
          brinson: lastCompute?.attribution?.brinson || {},
          meta: lastCompute?.attribution?.meta || {},
          drift: res.drift,
        });
      }
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Slippage update failed', 'error');
    }
  }

  function applyCooldown(btn, durationMs = 3000) {
    if (!btn) return;
    btn.classList.add('loading');
    btn.disabled = true;
    setTimeout(() => {
      btn.classList.remove('loading');
      btn.disabled = false;
    }, durationMs);
  }

  function bindEvents() {
    document.querySelectorAll('#portfolio-tabs .workspace-tab').forEach((btn) => {
      btn.addEventListener('click', () => switchPortfolioTab(btn.dataset.pfTab));
    });

    $('pf-add-tx')?.addEventListener('click', addTransaction);
    $('pf-save-capital')?.addEventListener('click', saveCapital);
    $('pf-refresh-ledger')?.addEventListener('click', loadLedger);
    $('pf-export-csv')?.addEventListener('click', exportCsv);
    $('pf-clear-ledger')?.addEventListener('click', openClearModal);
    $('pf-clear-close')?.addEventListener('click', closeClearModal);
    $('pf-clear-cancel')?.addEventListener('click', closeClearModal);
    $('pf-clear-confirm')?.addEventListener('click', confirmClearLedger);
    $('pf-run-compute')?.addEventListener('click', (e) => {
      runCompute();
      applyCooldown(e.currentTarget);
    });
    $('pf-run-risk-compute')?.addEventListener('click', (e) => {
      runCompute();
      applyCooldown(e.currentTarget);
    });
    $('pf-deploy-orders')?.addEventListener('click', (e) => {
      previewOrders({ showModal: true });
      applyCooldown(e.currentTarget);
    });
    $('pf-preview-rebalance')?.addEventListener('click', () => previewOrders({ showModal: false }));
    $('pf-book-close')?.addEventListener('click', closeBookModal);
    $('pf-book-cancel')?.addEventListener('click', closeBookModal);
    $('pf-book-confirm')?.addEventListener('click', confirmBookOrders);
    $('pf-simulate-slip')?.addEventListener('click', simulateSlippage);
    $('pf-risk-mode')?.addEventListener('change', toggleRiskModeInputs);

    $('pf-tx-body')?.addEventListener('click', (e) => {
      const btn = e.target.closest('.pf-del-tx');
      if (btn) deleteTransaction(btn.dataset.id);
    });

    const drop = $('pf-dropzone');
    const fileInput = $('pf-csv-file');
    drop?.addEventListener('click', () => fileInput?.click());
    fileInput?.addEventListener('change', () => {
      if (fileInput.files?.[0]) importCsv(fileInput.files[0]);
      fileInput.value = '';
    });
    drop?.addEventListener('dragover', (e) => {
      e.preventDefault();
      drop.classList.add('dragover');
    });
    drop?.addEventListener('dragleave', () => drop.classList.remove('dragover'));
    drop?.addEventListener('drop', (e) => {
      e.preventDefault();
      drop.classList.remove('dragover');
      const f = e.dataTransfer?.files?.[0];
      if (f) importCsv(f);
    });

    // default date = today
    if ($('pf-tx-date') && !$('pf-tx-date').value) {
      $('pf-tx-date').value = new Date().toISOString().slice(0, 10);
    }

    // broker sync: connection rows (tiles live in the connect modal only)
    const brokerBody = $('pf-broker-body');
    brokerBody?.addEventListener('click', (e) => {
      const syncBtn = e.target.closest('.pf-sync-btn');
      if (syncBtn) { syncConnection(syncBtn.dataset.conn); return; }
      const discBtn = e.target.closest('.pf-disconnect-btn');
      if (discBtn) { disconnectConnection(discBtn.dataset.conn); return; }
      const reBtn = e.target.closest('.pf-reconnect-btn');
      if (reBtn) { chooseBroker(reBtn.dataset.broker); }
    });
    $('pf-broker-connect-btn')?.addEventListener('click', openBrokerModal);

    // broker connect modal
    $('pf-broker-modal-close')?.addEventListener('click', closeBrokerModal);
    $('pf-bs-cancel')?.addEventListener('click', closeBrokerModal);
    $('pf-bs-back')?.addEventListener('click', () => brokerModalGoto('picker'));
    $('pf-bs-submit')?.addEventListener('click', submitBrokerConnect);
    $('pf-bs-picker-tiles')?.addEventListener('click', (e) => {
      const tile = e.target.closest('.pf-broker-tile');
      if (tile) chooseBroker(tile.dataset.broker);
    });
    $('pf-tr-send-btn')?.addEventListener('click', sendTradeRepublicChallenge);
    $('pf-broker-modal')?.addEventListener('click', (e) => {
      if (e.target === $('pf-broker-modal')) closeBrokerModal();
    });
  }

  function clearComputeEmptyState() {
    ['pf-kpi-nav', 'pf-kpi-cash', 'pf-kpi-positions', 'pf-kpi-sharpe', 'pf-kpi-sortino', 'pf-kpi-calmar', 'pf-kpi-mdd', 'pf-kpi-annret', 'pf-kpi-annvol'].forEach(id => setText(id, '—'));

    const metricsBody = $('pf-metrics-body');
    if (metricsBody) metricsBody.innerHTML = '';

    const tbody = $('pf-positions-body');
    if (tbody) {
      tbody.innerHTML = '<tr><td colspan="8" style="text-align: center; color: var(--text-muted);">No compute data available. Run calculation.</td></tr>';
    }

    if (window.Plotly) {
      ['pf-nav-chart', 'pf-dd-chart', 'pf-corr-chart', 'pf-var-chart', 'pf-allocation-chart', 'pf-paths-chart'].forEach(id => {
        const el = $(id);
        if (el) {
          try { Plotly.purge(el); } catch (_) {}
        }
      });
    }
  }

  const COMPUTE_FRESH_MS = 6 * 60 * 60 * 1000; // analytics older than 6h are shown as stale

  function computeAge(ms) {
    const age = Date.now() - ms;
    if (!Number.isFinite(age) || age < 0) return null;
    const hours = age / 3600000;
    return hours < 1 ? `${Math.max(1, Math.round(age / 60000))} min old` : `${hours.toFixed(1)} h old`;
  }

  async function recoverLastCompute() {
    try {
      const data = await getJson('/api/portfolio/last-compute');
      const updatedAtMs = data?.updated_at ? new Date(data.updated_at).getTime() : NaN;
      const ageLabel = computeAge(updatedAtMs);
      const stale = Number.isFinite(updatedAtMs) && (Date.now() - updatedAtMs) > COMPUTE_FRESH_MS;
      if (data && data.result && !stale) {
        lastCompute = data.result;
        renderCompute(lastCompute);
        try {
          const key = window.getUserStorageKey ? window.getUserStorageKey('pf_last_compute') : 'pf_last_compute';
          localStorage.setItem(key, JSON.stringify({ result: lastCompute, saved_at: new Date().toISOString() }));
        } catch (_) {}
      } else if (data && data.result && stale) {
        // a stale snapshot must never masquerade as current analytics
        lastCompute = null;
        clearComputeEmptyState();
        const status = $('pf-compute-status');
        if (status) status.textContent = `Last analytics are ${ageLabel} — press "Run asynchronous compute" to refresh.`;
      } else {
        clearComputeEmptyState();
      }
    } catch (err) {
      // No persisted result (or server unreachable) — show the empty state.
      clearComputeEmptyState();
    }
  }

  // Broker sync (read-only import from connected brokerages)
  let brokerData = { brokers: [], connections: [] };
  let brokerStep = 'picker';
  let etradeAuthUrl = '';

  function sourceBadge(src) {
    const s = src || 'manual';
    if (s.startsWith('sync:')) return { cls: 'pf-src-badge sync', label: 'SYNC·' + s.slice(5).toUpperCase() };
    if (s.startsWith('import:')) return { cls: 'pf-src-badge csv', label: 'CSV' };
    if (s === 'rebalance') return { cls: 'pf-src-badge csv', label: 'REBAL' };
    return { cls: 'pf-src-badge', label: 'MANUAL' };
  }

  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, (c) =>
      ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function timeAgo(iso) {
    if (!iso) return 'never';
    const mins = Math.floor((Date.now() - new Date(iso).getTime()) / 60000);
    if (!Number.isFinite(mins)) return 'never';
    if (mins < 1) return 'just now';
    if (mins < 60) return `${mins} min ago`;
    if (mins < 1440) return `${Math.floor(mins / 60)} hr ago`;
    return `${Math.floor(mins / 1440)} d ago`;
  }

  async function loadBrokers() {
    try {
      brokerData = await getJson('/api/portfolio/brokers');
      renderBrokerCard();
    } catch (err) {
      const body = $('pf-broker-body');
      if (body) body.innerHTML = '<div class="helper-copy" style="font-size:12px; color:var(--faint);">Broker sync unavailable.</div>';
    }
  }

  // official broker logos (static/images/ui-icons)
  const BROKER_LOGOS = {
    t212: 'trading212.svg',
    ibkr: 'interactive-brokers.svg',
    traderepublic: 'TradeRepublic.png',
    coinbase: 'coinbase.svg',
    binance: 'binance.svg',
  };

  function brokerLogo(brokerId, height = 16) {
    const file = BROKER_LOGOS[brokerId];
    if (!file) return '';
    return `<img src="/static/images/ui-icons/${file}" alt="" aria-hidden="true" `
      + `style="height:${height}px;width:auto;max-width:80px;object-fit:contain;flex-shrink:0;">`;
  }

  function brokerTile(b) {
    const method = b.method === 'oauth' ? '🔐 SECURE SIGN-IN' : '🔑 API KEY';
    const flag = b.available ? ''
      : '<span class="pf-bt-method" style="color:var(--amber);">NOT AVAILABLE</span>';
    return `
      <button class="pf-broker-tile" data-broker="${esc(b.id)}" ${b.available ? '' : 'disabled title="This broker is not available yet"'}>
        <span style="display:flex; align-items:center; gap:8px;">${brokerLogo(b.id)}<span class="pf-bt-name">${esc(b.name.toUpperCase())}</span></span>
        <span class="pf-bt-method">${method}</span>
        ${flag}
      </button>`;
  }

  function renderBrokerCard() {
    const body = $('pf-broker-body');
    if (!body) return;
    const conns = brokerData.connections || [];
    if (!conns.length) {
      body.innerHTML = '<div class="helper-copy" style="font-size:12.5px;">No brokers connected yet - use <b>＋ Connect broker</b> above to import your trades automatically.</div>';
      return;
    }
    const byId = Object.fromEntries((brokerData.brokers || []).map((b) => [b.id, b]));
    body.innerHTML = conns.map((c) => {
      const name = (byId[c.broker] || {}).name || c.broker;
      let status, dot, banner = '';
      if (c.status === 'needs_reauth') {
        status = 'RE-AUTH REQUIRED'; dot = 'warn';
        banner = `
          <div class="pf-reauth">
            <span class="pf-dot warn"></span>
            <span>Authorization expired - reconnect to keep syncing ${esc(name)}.</span>
            <button class="btn small pf-reconnect-btn" data-broker="${esc(c.broker)}" style="margin-left:auto;">Reconnect</button>
          </div>`;
      } else if (c.status === 'error') {
        status = 'ERROR'; dot = 'warn';
      } else {
        status = `SYNCED ${timeAgo(c.last_sync_at).toUpperCase()}`; dot = 'ok';
      }
      const last = c.last_sync_result || {};
      const meta = last.imported != null
        ? `last sync ${timeAgo(c.last_sync_at)} · ${last.imported} imported, ${last.duplicates || 0} dupes skipped`
        : `connected · never synced`;
      return `
        <div class="pf-conn-row" data-conn="${c.id}">
          ${brokerLogo(c.broker, 22)}
          <div class="pf-conn-id">
            <div class="pf-conn-name">${esc(name)}</div>
            <div class="pf-conn-acct">${esc(c.account_label || '')} · ${esc(meta)}</div>
          </div>
          <div class="pf-conn-status"><span class="pf-dot ${dot}"></span> ${status}</div>
          <div class="pf-conn-actions">
            <button class="btn primary small pf-sync-btn" data-conn="${c.id}">Sync now</button>
            <button class="btn small pf-disconnect-btn" data-conn="${c.id}">Disconnect</button>
          </div>
        </div>${banner}`;
    }).join('') + `<div style="margin-top:10px;"><span class="helper-copy" style="font-size:11.5px;">+ add another broker from the Connect button above.</span></div>`;
  }

  function brokerModalGoto(step) {
    $('pf-broker-modal').hidden = false; // every step transition opens the modal
    brokerStep = step;
    document.querySelectorAll('#pf-broker-modal .pf-broker-modal-step').forEach((el) => {
      el.classList.toggle('active', el.id === `pf-bs-${step}`);
    });
    $('pf-bs-back').style.visibility = step === 'picker' ? 'hidden' : 'visible';

    // Trade Republic resets to step 1 (credentials) when opening
    if (step === 'traderepublic') {
      const credsStep = $('pf-tr-step-creds');
      const verifyStep = $('pf-tr-step-2fa');
      if (credsStep) credsStep.hidden = false;
      if (verifyStep) verifyStep.hidden = true;
      if ($('pf-tr-pin')) $('pf-tr-pin').value = '';
      if ($('pf-tr-code')) $('pf-tr-code').value = '';
      $('pf-bs-submit').style.display = 'none'; // displayed after 2FA code is requested
    } else {
      $('pf-bs-submit').style.display = ['t212', 'ibkr', 'coinbase', 'binance'].includes(step) ? '' : 'none';
      $('pf-bs-submit').textContent = 'Connect';
    }

    $('pf-bs-status-text').textContent = 'Connecting…';
  }

  async function openBrokerModal() {
    if (!brokerData.brokers.length) await loadBrokers(); // first click may beat the API
    renderPickerTiles();
    brokerModalGoto('picker');
  }

  function closeBrokerModal() {
    $('pf-broker-modal').hidden = true;
    if ($('pf-tr-pin')) $('pf-tr-pin').value = '';
  }

  function renderPickerTiles() {
    const wrap = $('pf-bs-picker-tiles');
    if (wrap) wrap.innerHTML = (brokerData.brokers || []).map(brokerTile).join('');
  }

  async function chooseBroker(brokerId) {
    const broker = (brokerData.brokers || []).find((b) => b.id === brokerId);
    if (!broker) return;
    if (!broker.available) {
      if (typeof showToast === 'function') {
        showToast(`${broker.name} is not available yet - please check back soon.`, 'error');
      }
      return;
    }
    brokerModalGoto(brokerId);
  }

  async function sendTradeRepublicChallenge() {
    const phone = $('pf-tr-phone')?.value.trim();
    const pin = $('pf-tr-pin')?.value.trim();
    const btn = $('pf-tr-send-btn');

    if (!phone || !phone.startsWith('+') || phone.length < 8) {
      if (typeof showToast === 'function') showToast('Please enter your full phone number with country code (e.g. +49...)', 'error');
      return;
    }
    if (!pin || pin.length !== 4 || !/^\d+$/.test(pin)) {
      if (typeof showToast === 'function') showToast('Please enter your 4-digit numeric Trade Republic PIN', 'error');
      return;
    }

    if (btn) { btn.disabled = true; btn.textContent = 'Requesting code…'; }
    try {
      const res = await postJson('/api/portfolio/brokers/traderepublic/connect/start', { phone, pin });
      // Security: immediately clear PIN input field
      if ($('pf-tr-pin')) $('pf-tr-pin').value = '';

      $('pf-tr-step-creds').hidden = true;
      $('pf-tr-step-2fa').hidden = false;
      $('pf-bs-submit').style.display = '';
      $('pf-bs-submit').textContent = 'Verify & Connect';
      $('pf-tr-code')?.focus();
      if (typeof showToast === 'function') showToast('2FA verification code sent to your phone/app', 'info');
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Could not initiate Trade Republic login', 'error');
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = 'Request 2FA code'; }
    }
  }

  async function submitBrokerConnect() {
    let broker, payload;
    if (brokerStep === 't212') {
      broker = 't212';
      payload = {
        key: $('pf-t212-key')?.value.trim(),
        secret: $('pf-t212-secret')?.value.trim(),
        backfill_days: $('pf-t212-backfill')?.value || null,
      };
    } else if (brokerStep === 'ibkr') {
      broker = 'ibkr';
      payload = { token: $('pf-ibkr-token')?.value.trim(), query_id: $('pf-ibkr-query')?.value.trim() };
    } else if (brokerStep === 'coinbase') {
      broker = 'coinbase';
      const key = $('pf-coinbase-key')?.value.trim();
      const secret = $('pf-coinbase-secret')?.value.trim();
      if (!key || !secret) {
        if (typeof showToast === 'function') showToast('Please enter both Coinbase API Key and Secret', 'error');
        return;
      }
      payload = { api_key: key, api_secret: secret };
    } else if (brokerStep === 'traderepublic') {
      broker = 'traderepublic';
      const code = $('pf-tr-code')?.value.trim();
      if (!code) {
        if (typeof showToast === 'function') showToast('Please enter the 4-digit verification code', 'error');
        return;
      }
      payload = { code: code };
    } else if (brokerStep === 'binance') {
      broker = 'binance';
      const key = $('pf-binance-key')?.value.trim();
      const secret = $('pf-binance-secret')?.value.trim();
      const symbols = $('pf-binance-symbols')?.value.trim();
      if (!key || !secret) {
        if (typeof showToast === 'function') showToast('Please enter both Binance API Key and Secret', 'error');
        return;
      }
      payload = { api_key: key, api_secret: secret };
      if (symbols) payload.symbols = symbols;
    } else {
      return;
    }

    const btn = $('pf-bs-submit');
    btn.disabled = true;
    brokerModalGoto('status');
    $('pf-bs-status-text').textContent = 'Validating credentials…';
    try {
      await postJson(`/api/portfolio/brokers/${broker}/connect/keys`, payload);
      closeBrokerModal();
      if (typeof showToast === 'function') showToast('Broker connected - run your first sync', 'success');
      await loadBrokers();
    } catch (err) {
      brokerModalGoto(brokerStep); // back to the form so the user can fix input
      if (typeof showToast === 'function') showToast(err.message || 'Connection failed', 'error');
    } finally {
      btn.disabled = false;
    }
  }

  async function syncConnection(connId) {
    const row = document.querySelector(`.pf-conn-row[data-conn="${connId}"]`);
    const btn = row?.querySelector('.pf-sync-btn');
    const statusEl = row?.querySelector('.pf-conn-status');
    if (btn) { btn.disabled = true; btn.textContent = 'Syncing…'; }
    if (statusEl) statusEl.innerHTML = '<span class="pf-dot busy"></span> SYNCING';
    try {
      const { job_id: jobId } = await postJson(`/api/portfolio/brokers/connection/${connId}/sync`, {});
      await pollBrokerJob(jobId);
      await Promise.all([loadLedger(), loadBrokers()]);
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Sync failed', 'error');
      await loadBrokers();
    }
  }

  function pollBrokerJob(jobId, attempt = 0) {
    return new Promise((resolve, reject) => {
      const timer = setInterval(async () => {
        let job;
        try {
          job = await getJson(`/api/portfolio/job/${jobId}`);
        } catch (err) {
          clearInterval(timer);
          reject(err);
          return;
        }
        if (job.status === 'completed') {
          clearInterval(timer);
          const r = job.result || {};
          const parts = [`${r.imported ?? 0} imported`];
          if (r.duplicates) parts.push(`${r.duplicates} dupes skipped`);
          if (r.skipped_non_usd) parts.push(`${r.skipped_non_usd} non-USD skipped`);
          if (typeof showToast === 'function') showToast(`Synced - ${parts.join(', ')}`, 'success');
          resolve(job);
        } else if (job.status === 'failed' || (job.status === 'orphaned')) {
          clearInterval(timer);
          reject(new Error(job.error || 'Sync failed'));
        } else if (attempt++ > 120) {
          clearInterval(timer);
          reject(new Error('Sync timed out'));
        }
      }, 1500);
    });
  }

  async function disconnectConnection(connId) {
    if (!window.confirm('Disconnect this broker? Imported trades stay in your ledger; credentials are deleted.')) return;
    try {
      await postJson(`/api/portfolio/brokers/connection/${connId}/disconnect`, {});
      if (typeof showToast === 'function') showToast('Broker disconnected', 'success');
      await loadBrokers();
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Disconnect failed', 'error');
    }
  }

  function handleBrokerReturn() {
    const params = new URLSearchParams(window.location.search);
    const flag = params.get('broker_sync');
    if (!flag) return;
    const [status, ...rest] = flag.split(':');
    params.delete('broker_sync');
    const qs = params.toString();
    window.history.replaceState({}, '', window.location.pathname + (qs ? `?${qs}` : ''));
    if (typeof showToast === 'function') {
      if (status === 'connected') {
        showToast('Broker connected - run your first sync', 'success');
      } else {
        showToast(decodeURIComponent(rest.join(':')) || 'Connection failed', 'error');
      }
    }
    loadBrokers();
  }

  window.loadPortfolioScreen = function loadPortfolioScreen() {
    if (!ledgerLoaded) loadLedger();
    else loadLedger();
    loadBrokers();
    handleBrokerReturn();

    let savedCompute = null;
    let savedAtMs = NaN;
    try {
      const key = window.getUserStorageKey ? window.getUserStorageKey('pf_last_compute') : 'pf_last_compute';
      const saved = localStorage.getItem(key);
      if (saved) {
        const parsed = JSON.parse(saved);
        // current format wraps {result, saved_at}; older entries were the bare result
        if (parsed && typeof parsed === 'object' && 'result' in parsed) {
          savedCompute = parsed.result;
          savedAtMs = parsed.saved_at ? new Date(parsed.saved_at).getTime() : NaN;
        } else {
          savedCompute = parsed;
          savedAtMs = parsed?.computed_at ? new Date(parsed.computed_at).getTime() : NaN;
        }
      }
    } catch (e) {
      console.warn("Failed to load saved portfolio compute", e);
    }

    const savedAge = computeAge(savedAtMs);
    const savedStale = !Number.isFinite(savedAtMs) || (Date.now() - savedAtMs) > COMPUTE_FRESH_MS;
    if (savedCompute && !savedStale) {
      lastCompute = savedCompute;
      renderCompute(lastCompute);
    } else {
      // No local copy (or stale) — recover from the DB, which labels stale
      // results instead of rendering them as current.
      if (savedCompute) {
        try {
          const key = window.getUserStorageKey ? window.getUserStorageKey('pf_last_compute') : 'pf_last_compute';
          localStorage.removeItem(key);
        } catch (_) {}
      }
      lastCompute = null;
      recoverLastCompute();
    }

    // Restore active sub-tab from localStorage
    try {
      const key = window.getUserStorageKey ? window.getUserStorageKey('pf_active_tab') : 'pf_active_tab';
      const savedTab = localStorage.getItem(key) || 'ledger';
      switchPortfolioTab(savedTab);
    } catch (_) {
      switchPortfolioTab('ledger');
    }
    resizePortfolioCharts();
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bindEvents);
  } else {
    bindEvents();
  }
})();
