/* Portfolio AI intelligence layer — frontend controller.
 *
 * Renders the deterministic health score + rule insights (free, instant),
 * the click-to-generate AI briefing, the scenario simulator, the portfolio
 * chat (via the shared AI Assist component), and per-metric Explain
 * buttons injected next to existing KPI tiles.
 *
 * Ground rules honored here: the AI only narrates platform-computed
 * numbers; nothing on this layer ever places orders or edits the ledger;
 * the briefing is generated ONLY on the user's click (never auto-fired on
 * compute or page load).
 */

(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  let healthData = null;
  let chatHistory = [];

  const EXPLAIN_TARGETS = {
    'pf-kpi-sharpe': 'sharpe',
    'pf-kpi-sortino': 'sortino',
    'pf-kpi-calmar': 'calmar',
    'pf-kpi-mdd': 'drawdown',
    'pf-kpi-annvol': 'volatility',
    'pf-kpi-alpha': 'alpha',
    'pf-kpi-r2': 'r2',
    'pf-kpi-var': 'var',
    'pf-kpi-cvar': 'cvar',
    'pf-kpi-active': 'excess',
    'pf-kpi-nav': 'score',
  };

  const EXPLAIN_TITLES = {
    sharpe: 'Sharpe ratio', sortino: 'Sortino ratio', calmar: 'Calmar ratio',
    drawdown: 'Maximum drawdown', volatility: 'Annualized volatility',
    alpha: 'Alpha', r2: 'R-squared (factor model fit)', var: 'Value at Risk',
    cvar: 'Expected shortfall (CVaR)', excess: 'Excess return vs benchmark',
    score: 'Portfolio Health Score',
  };

  function fmtMoney(v) {
    if (v == null || Number.isNaN(Number(v))) return '—';
    return Number(v).toLocaleString(undefined, { maximumFractionDigits: 2 });
  }
  function fmtPct(v, digits = 1) {
    if (v == null || Number.isNaN(Number(v))) return '—';
    return `${(Number(v) * 100).toFixed(digits)}%`;
  }
  function scoreBand(score) {
    if (score == null) return '';
    if (score >= 80) return 'good';
    if (score >= 55) return 'mid';
    return 'bad';
  }
  function worstSeverity(rules) {
    if ((rules || []).some((r) => r.severity === 'critical')) return 'crit';
    if ((rules || []).some((r) => r.severity === 'warn')) return 'warn';
    return '';
  }
  function dismissedKey(hash) {
    const getUserStorageKey = window.getUserStorageKey || ((k) => k);
    return getUserStorageKey('pf_ai_dismissed_' + hash);
  }
  function dismissedIds(hash) {
    try { return JSON.parse(localStorage.getItem(dismissedKey(hash)) || '[]'); }
    catch (e) { return []; }
  }

  /* health + insights */

  async function loadHealth() {
    const chip = $('pf-health-score');
    if (!chip) return; // not on the portfolio screen
    try {
      const data = await getJson('/api/portfolio-ai/health');
      healthData = data;
      renderHealth(data);
    } catch (err) {
      // deterministic layer failing is unusual — keep the strip quiet
      if ($('pf-briefing-text')) {
        $('pf-briefing-text').textContent = 'Health score unavailable right now.';
      }
    }
  }

  function renderHealth(data) {
    const chip = $('pf-health-chip');
    const scoreEl = $('pf-health-score');
    if (!scoreEl) return;

    if (data.status === 'no_compute') {
      scoreEl.textContent = '—';
      chip.classList.remove('good', 'mid', 'bad');
      $('pf-briefing-text').textContent =
        'Run the asynchronous compute on the Performance tab — the health score and insights are built from those verified numbers.';
      $('pf-briefing-meta').textContent = '';
      renderSubScores(null);
      renderInsights([], '');
      return;
    }

    scoreEl.textContent = String(data.score);
    chip.classList.remove('good', 'mid', 'bad');
    chip.classList.add(scoreBand(data.score));

    const counts = data.counts || { critical: 0, warn: 0, info: 0 };
    const strip = $('pf-briefing-strip');
    if (strip) {
      strip.classList.remove('is-warn', 'is-crit');
      if (counts.critical > 0) strip.classList.add('is-crit');
      else if (counts.warn > 0) strip.classList.add('is-warn');
    }

    const asOf = data.prices_as_of ? ` · prices ${data.prices_as_of}` : '';
    $('pf-briefing-text').textContent = counts.critical + counts.warn + counts.info === 0
      ? 'No risk or discipline flags on your latest analytics — press "Generate briefing" for the plain-language summary.'
      : `${counts.critical} critical · ${counts.warn} warning${counts.warn === 1 ? '' : 's'} · ${counts.info} note${counts.info === 1 ? '' : 's'} need your attention${asOf}.`;
    $('pf-briefing-meta').textContent = `Health v${data.score_version} · score 0–100`;

    renderSubScores(data.sub_scores || {});
    renderInsights(data.rules || [], data.snapshot_hash || '');
    injectExplainButtons();
    populateTickers();
  }

  function renderSubScores(sub) {
    const host = $('pf-ai-subscores');
    if (!host) return;
    const names = {
      concentration: 'Concentration', risk: 'Risk', performance: 'Performance',
      discipline: 'Discipline', data_quality: 'Data quality',
    };
    host.innerHTML = Object.entries(names).map(([key, label]) => {
      const v = sub ? (sub[key] != null ? sub[key] : '—') : '—';
      return `<div class="pf-ai-subscore"><div class="pf-ai-subscore-name">${label}</div>` +
        `<div class="pf-ai-subscore-value ${scoreBand(v == null ? null : Number(v))}">${v}</div></div>`;
    }).join('');
  }

  function renderInsights(rules, hash) {
    const host = $('pf-ai-insights');
    if (!host) return;
    const dismissed = dismissedIds(hash);
    const active = (rules || []).filter((r) => !dismissed.includes(r.id));
    if (!active.length) {
      host.innerHTML = '<div class="helper-copy">No active insights for the latest analytics.</div>';
      return;
    }
    host.innerHTML = active.map((r) => `
      <div class="pf-ai-insight sev-${r.severity}" data-rule="${r.id}">
        <div class="pf-ai-insight-title">${r.title}</div>
        <div class="pf-ai-insight-numbers">${Object.entries(r.numbers || {})
          .map(([k, v]) => `${k}: ${v}`).join(' · ')}</div>
        <div class="pf-ai-insight-actions">
          <button class="btn pf-ai-explain-rule" data-rule="${r.id}">Explain</button>
          <button class="btn pf-ai-view-rule" data-rule="${r.id}">View</button>
          <button class="btn pf-ai-dismiss-rule" data-rule="${r.id}">Dismiss</button>
        </div>
        <div class="pf-ai-insight-narration helper-copy" data-narration="${r.id}" hidden></div>
      </div>
    `).join('');
  }

  function ruleById(id) {
    return ((healthData && healthData.rules) || []).find((r) => r.id === id) || null;
  }

  async function explainRule(ruleId) {
    const rule = ruleById(ruleId);
    if (!rule) return;
    const host = document.querySelector(`[data-narration="${ruleId}"]`);
    if (host) {
      host.hidden = false;
      host.textContent = 'Explaining…';
    }
    try {
      const res = await postJson('/api/portfolio-ai/insight', { rule_id: ruleId });
      const ins = res.insight || {};
      const text = `${ins.what} ${ins.why_matters} ${ins.action ? 'Next step: ' + ins.action : ''}`;
      if (host) host.textContent = text;
    } catch (err) {
      if (host) host.textContent = '';
      if (typeof showToast === 'function') showToast(err.message || 'Explanation failed', 'error');
    }
  }

  function viewRule(ruleId) {
    const tabByRule = {
      concentration: 'ledger', risk: 'risk', performance: 'performance',
      discipline: 'rebalance', data_quality: 'performance',
    };
    const rule = ruleById(ruleId);
    const tab = tabByRule[(rule && rule.category) || ''] || 'performance';
    const btn = document.querySelector(`#portfolio-tabs .workspace-tab[data-pf-tab="${tab}"]`);
    if (btn) btn.click();
  }

  function dismissRule(ruleId) {
    const hash = (healthData && healthData.snapshot_hash) || '';
    const ids = dismissedIds(hash);
    if (!ids.includes(ruleId)) ids.push(ruleId);
    try { localStorage.setItem(dismissedKey(hash), JSON.stringify(ids)); } catch (e) { /* private mode */ }
    if (healthData) renderInsights(healthData.rules, hash);
  }

  /* briefing (click-to-generate — never auto-fired) */

  async function generateBriefing() {
    const btn = $('pf-briefing-btn');
    const textEl = $('pf-briefing-text');
    if (!btn || !textEl) return;
    if ((healthData && healthData.status === 'no_compute')) {
      if (typeof showToast === 'function') {
        showToast('Run the portfolio compute first, then generate the briefing.', 'error');
      }
      return;
    }
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Generating…';
    textEl.textContent = 'Reading your latest analytics…';
    try {
      const res = await postJson('/api/portfolio-ai/briefing', { force: false });
      const b = res.briefing || {};
      const items = (b.items || []).map((it) =>
        `<li><span class="pf-ai-sev-${it.severity}">${it.title}</span> — ${it.detail}</li>`).join('');
      textEl.innerHTML = `${b.headline ? '<strong>' + b.headline + '</strong><ul class="pf-ai-briefing-items">' + items + '</ul>' : ''}` +
        (b.note ? `<div class="helper-copy">${b.note}</div>` : '');
      const meta = $('pf-briefing-meta');
      if (meta) {
        meta.textContent = res.cached
          ? `Cached for this snapshot${res.prices_as_of ? ' (prices ' + res.prices_as_of + ')' : ''} · explanations, not advice`
          : `Generated from analytics${res.prices_as_of ? ' as of ' + res.prices_as_of : ''} · explanations, not advice`;
      }
    } catch (err) {
      textEl.textContent = 'Briefing unavailable right now — your health score and insights above are still live.';
      if (typeof showToast === 'function') showToast(err.message || 'Briefing failed', 'error');
    } finally {
      btn.disabled = false;
      btn.textContent = original;
    }
  }

  /* simulator */

  function syncSimInputs() {
    const type = $('pf-ai-sim-type') ? $('pf-ai-sim-type').value : 'price_shock';
    const isRebalance = type === 'rebalance';
    const isWeight = type === 'weight_override';
    if ($('pf-ai-sim-ticker-wrap')) $('pf-ai-sim-ticker-wrap').style.display = isRebalance ? 'none' : '';
    if ($('pf-ai-sim-pct-wrap')) $('pf-ai-sim-pct-wrap').style.display = isRebalance ? 'none' : '';
    if ($('pf-ai-sim-preset-wrap')) $('pf-ai-sim-preset-wrap').style.display = isRebalance ? '' : 'none';
    if (isWeight && $('pf-ai-sim-pct')) {
      $('pf-ai-sim-pct').value = 50;
      const label = document.querySelector('label[for="pf-ai-sim-pct"]');
      if (label) label.textContent = 'Target weight (%)';
    } else if ($('pf-ai-sim-pct')) {
      const label = document.querySelector('label[for="pf-ai-sim-pct"]');
      if (label) label.textContent = 'Shock (%)';
    }
  }

  function populateTickers() {
    const sel = $('pf-ai-sim-ticker');
    if (!sel || sel.options.length) return;
    const positions = (window.__pfLedgerPositions)
      || ((healthData && healthData.positions) || []);
    const tickers = positions.map((p) => p.ticker);
    if (tickers.length) {
      sel.innerHTML = tickers.map((t) => `<option value="${t}">${t}</option>`).join('');
    }
  }

  async function runSimulation() {
    const type = $('pf-ai-sim-type') ? $('pf-ai-sim-type').value : '';
    const scenario = { type };
    if (type === 'price_shock') {
      const t = $('pf-ai-sim-ticker') ? $('pf-ai-sim-ticker').value : '';
      const pct = Number($('pf-ai-sim-pct') ? $('pf-ai-sim-pct').value : 0);
      if (!t || !Number.isFinite(pct) || pct === 0) {
        if (typeof showToast === 'function') showToast('Pick a holding and a non-zero shock.', 'error');
        return;
      }
      scenario.shocks = { [t]: pct / 100 };
    } else if (type === 'weight_override') {
      const t = $('pf-ai-sim-ticker') ? $('pf-ai-sim-ticker').value : '';
      const pct = Number($('pf-ai-sim-pct') ? $('pf-ai-sim-pct').value : 0);
      if (!t || !Number.isFinite(pct) || pct <= 0 || pct > 100) {
        if (typeof showToast === 'function') showToast('Pick a holding and a target weight between 1 and 100%.', 'error');
        return;
      }
      scenario.weights = { [t]: pct / 100 };
    } else if (type === 'rebalance') {
      scenario.preset = $('pf-ai-sim-preset') ? $('pf-ai-sim-preset').value : 'MVO';
    }

    const btn = $('pf-ai-run-sim');
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Simulating…';
    try {
      const res = await postJson('/api/portfolio-ai/simulate', { scenario });
      renderSimulation(res.simulation || {});
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Simulation failed', 'error');
    } finally {
      btn.disabled = false;
      btn.textContent = original;
    }
  }

  function kpi(label, value, color) {
    return `<div class="pf-ai-sim-kpi"><div class="label">${label}</div>` +
      `<div class="value" ${color ? `style="color:${color}"` : ''}>${value}</div></div>`;
  }

  function renderSimulation(sim) {
    const host = $('pf-ai-sim-result');
    if (!host) return;
    host.hidden = false;

    const before = sim.before || {};
    const after = sim.after || {};
    const delta = sim.delta || {};
    const navChange = delta.nav_change;
    const navColor = navChange == null ? '' : (navChange >= 0 ? '#39b976' : '#ff5a5a');

    let kpis = '';
    kpis += kpi('NAV before', fmtMoney(before.nav));
    kpis += kpi('NAV after', fmtMoney(after.nav), navColor);
    if (sim.type === 'price_shock') {
      kpis += kpi('P&L impact', `${navChange >= 0 ? '+' : ''}${fmtMoney(navChange)} (${fmtPct(delta.nav_change_pct)})`, navColor);
      kpis += kpi('Pro-forma max drawdown', fmtPct(after.proforma_max_drawdown));
    } else {
      kpis += kpi('HHI before → after', `${(before.hhi ?? 0).toFixed(2)} → ${(after.hhi ?? 0).toFixed(2)}`);
      kpis += kpi('Est. turnover', fmtPct(sim.turnover));
      kpis += kpi('Est. cost', fmtMoney(sim.est_cost));
      if (after.ann_vol != null) {
        kpis += kpi('Est. volatility (proxy)', fmtPct(after.ann_vol));
      }
    }
    kpis += kpi('Cash after', fmtMoney(after.cash));
    $('pf-ai-sim-kpis').innerHTML = kpis;

    const body = $('pf-ai-orders-body');
    if (body) {
      body.innerHTML = (sim.orders_preview || []).map((o) => `
        <tr>
          <td class="mono">${o.ticker}</td>
          <td>${o.action}</td>
          <td class="mono">${Number(o.quantity).toFixed(4)}</td>
          <td class="mono">${fmtMoney(o.price)}</td>
          <td class="mono">${fmtMoney((o.notional || 0) + (o.commission || 0))}</td>
        </tr>`).join('') || '<tr><td colspan="5">No orders needed for this scenario</td></tr>';
    }
    const warn = $('pf-ai-sim-warnings');
    if (warn) {
      warn.textContent = (sim.warnings || []).length
        ? `⚠ ${(sim.warnings || []).join(' · ')}`
        : 'Preview only — nothing was booked. Assumptions: prices as of ' +
          ((sim.assumptions || {}).prices_as_of || '—') +
          `, slippage ${(sim.assumptions || {}).slippage_bps ?? '—'} bps.`;
    }
    renderSimChart(sim);
    if (typeof resizePortfolioCharts === 'function') resizePortfolioCharts();
  }

  function renderSimChart(sim) {
    const el = $('pf-ai-sim-chart');
    if (!el || !window.Plotly) return;
    const before = sim.before || {};
    const after = sim.after || {};
    const tickers = Array.from(new Set([
      ...Object.keys(before.weights || {}),
      ...Object.keys(after.weights || {}),
    ])).filter((t) => t !== 'CASH').sort();
    const traces = [
      { name: 'Before', x: tickers, y: tickers.map((t) => (before.weights || {})[t] || 0), type: 'bar', marker: { color: '#3aa0ff' } },
      { name: 'After', x: tickers, y: tickers.map((t) => (after.weights || {})[t] || 0), type: 'bar', marker: { color: '#39b976' } },
    ];
    Plotly.react(el, traces, {
      barmode: 'group',
      margin: { t: 8, r: 8, b: 28, l: 40 },
      paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
      font: { color: '#a1a1aa', size: 10 },
      showlegend: true, legend: { orientation: 'h', y: -0.15 },
      yaxis: { tickformat: ',.0%', gridcolor: '#3f3f46' },
    }, { responsive: true, displayModeBar: false });
  }

  /* explain buttons next to existing KPI tiles */

  function injectExplainButtons() {
    Object.entries(EXPLAIN_TARGETS).forEach(([kpiId, target]) => {
      const el = $(kpiId);
      if (!el || el.parentElement.querySelector('.pf-explain-btn')) return;
      const btn = document.createElement('button');
      btn.className = 'pf-explain-btn';
      btn.textContent = 'Explain';
      btn.title = 'Explain this number in plain language';
      btn.addEventListener('click', () => explainKpi(target));
      el.parentElement.appendChild(btn);
    });
  }

  async function explainKpi(target) {
    const btn = document.querySelector(`#portfolio-tabs .workspace-tab[data-pf-tab="ai"]`);
    if (btn) btn.click();
    const card = $('pf-ai-explain');
    const plain = $('pf-ai-explain-plain');
    if (!card || !plain) return;
    card.hidden = false;
    $('pf-ai-explain-title').textContent = EXPLAIN_TITLES[target] || target;
    plain.textContent = 'Reading your latest analytics…';
    $('pf-ai-explain-drivers').innerHTML = '';
    $('pf-ai-explain-caveat').textContent = '';
    try {
      const res = await postJson('/api/portfolio-ai/explain', { target });
      const e = res.explanation || {};
      plain.textContent = e.plain || '';
      $('pf-ai-explain-drivers').innerHTML = (e.drivers || [])
        .map((d) => `<li>${d}</li>`).join('');
      $('pf-ai-explain-caveat').textContent = e.caveat || '';
      card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    } catch (err) {
      plain.textContent = 'Explanation unavailable right now.';
      if (typeof showToast === 'function') showToast(err.message || 'Explain failed', 'error');
    }
  }

  /* chat (shared AI Assist component, multi-turn) */

  function initChat() {
    if (typeof initAIAssist !== 'function' || !$('pfai-box')) return;
    let currentQuestion = '';
    initAIAssist({
      prefix: 'pfai',
      endpoint: '/api/portfolio-ai/chat',
      minLength: 5,
      tooShortMsg: 'Ask a question with at least 5 characters.',
      stages: [
        'Reading your latest computed analytics…',
        'Checking your health rules and holdings…',
        'Writing the explanation…',
      ],
      decorateBody(body) {
        body.question = body.text;
        body.history = chatHistory.slice(-6);
        currentQuestion = body.text;
      },
      multiTurn: true,
      renderResult(res) {
        chatHistory.push({ role: 'user', text: currentQuestion });
        const answer = res.answer || {};
        chatHistory.push({ role: 'assistant', text: answer.answer || '' });
        const thread = $('pfai-thread');
        if (!thread) return;
        const msg = document.createElement('div');
        msg.className = 'ai-msg ai';
        const avatar = document.createElement('span');
        avatar.className = 'ai-msg-avatar';
        avatar.textContent = 'AI';
        const wrap = document.createElement('div');
        const p = document.createElement('p');
        p.textContent = answer.answer || '';
        wrap.appendChild(p);
        if (res.simulated) {
          const note = document.createElement('p');
          note.className = 'helper-copy';
          note.textContent = 'Scenario computed by the platform engine — preview only, nothing booked.';
          wrap.appendChild(note);
        }
        if (answer.caveat) {
          const c = document.createElement('p');
          c.className = 'helper-copy';
          c.textContent = answer.caveat;
          wrap.appendChild(c);
        }
        msg.appendChild(avatar);
        msg.appendChild(wrap);
        thread.appendChild(msg);
      },
    });
  }

  /* v1.1: risk profile + educational recommendations */

  let lastRecommendation = null;

  async function loadProfileStatus() {
    const el = $('pf-ai-profile-status');
    if (!el) return;
    try {
      const res = await getJson('/api/portfolio-ai/profile');
      const p = res.profile;
      el.textContent = p
        ? `Profile: ${p.goal} · ${p.horizon_years}y · ${p.risk_tolerance}`
        : 'No risk profile yet';
    } catch (err) {
      el.textContent = '';
    }
  }

  async function openProfile() {
    const backdrop = $('pf-ai-profile-backdrop');
    if (!backdrop) return;
    try {
      const res = await getJson('/api/portfolio-ai/profile');
      const p = res.profile;
      if (p) {
        if ($('pf-ai-profile-goal')) $('pf-ai-profile-goal').value = p.goal;
        if ($('pf-ai-profile-horizon')) $('pf-ai-profile-horizon').value = p.horizon_years;
        if ($('pf-ai-profile-tolerance')) $('pf-ai-profile-tolerance').value = p.risk_tolerance;
        if ($('pf-ai-profile-dd')) $('pf-ai-profile-dd').value = p.max_drawdown_pct;
        if ($('pf-ai-profile-bench')) $('pf-ai-profile-bench').value = p.benchmark;
        if ($('pf-ai-profile-restrictions')) {
          $('pf-ai-profile-restrictions').value = (p.restrictions || []).join(', ');
        }
      }
    } catch (err) { /* defaults are fine */ }
    backdrop.hidden = false;
  }

  async function saveProfile() {
    const btn = $('pf-ai-profile-save');
    const original = btn.textContent;
    btn.disabled = true;
    try {
      const res = await postJson('/api/portfolio-ai/profile', {
        goal: $('pf-ai-profile-goal')?.value || 'growth',
        horizon_years: $('pf-ai-profile-horizon')?.value || '5-10',
        risk_tolerance: $('pf-ai-profile-tolerance')?.value || 'moderate',
        max_drawdown_pct: Number($('pf-ai-profile-dd')?.value || 30),
        benchmark: $('pf-ai-profile-bench')?.value || 'SPY',
        restrictions: ($('pf-ai-profile-restrictions')?.value || '')
          .split(',').map((s) => s.trim()).filter(Boolean),
      });
      $('pf-ai-profile-backdrop').hidden = true;
      if (typeof showToast === 'function') showToast('Risk profile saved', 'success');
      loadProfileStatus();
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Save failed', 'error');
    } finally {
      btn.disabled = false;
      btn.textContent = original;
    }
  }

  async function getRecommendation() {
    const btn = $('pf-ai-get-rec');
    const host = $('pf-ai-rec-result');
    if (!btn) return;
    const original = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Working…';
    if (host) host.hidden = true;
    try {
      const res = await postJson('/api/portfolio-ai/recommendations', {});
      lastRecommendation = res;
      renderRecommendation(res);
    } catch (err) {
      if (typeof showToast === 'function') showToast(err.message || 'Recommendation failed', 'error');
    } finally {
      btn.disabled = false;
      btn.textContent = original;
    }
  }

  function renderRecommendation(rec) {
    const host = $('pf-ai-rec-result');
    if (!host) return;
    const current = (rec.rationale_inputs || {}).current_weights_pct || {};
    const proposed = rec.proposed_weights || {};
    const tickers = Array.from(new Set([...Object.keys(current), ...Object.keys(proposed)]))
      .filter((t) => t !== 'CASH').sort();
    const rows = tickers.map((t) => `
      <tr>
        <td class="mono">${t}</td>
        <td class="mono">${current[t] != null ? current[t] + '%' : '—'}</td>
        <td class="mono">${proposed[t] != null ? proposed[t] + '%' : '—'}</td>
      </tr>`).join('');
    const cashRow = (proposed.CASH != null || current.CASH != null)
      ? `<tr><td class="mono">CASH</td><td class="mono">${current.CASH != null ? current.CASH + '%' : '—'}</td>` +
        `<td class="mono">${proposed.CASH != null ? proposed.CASH + '%' : '—'}</td></tr>`
      : '';
    $('pf-ai-rec-body').innerHTML = rows + cashRow;
    $('pf-ai-rec-narration').textContent = (rec.narration || {}).answer || '';
    $('pf-ai-rec-caveat').textContent = (rec.narration || {}).caveat || '';
    host.hidden = false;
  }

  function openInBridge() {
    if (!lastRecommendation) return;
    const sel = $('pf-preset');
    if (sel && lastRecommendation.preset) {
      const opt = [...sel.options].find((o) => o.value === lastRecommendation.preset);
      if (opt) sel.value = lastRecommendation.preset;
    }
    const btn = document.querySelector('#portfolio-tabs .workspace-tab[data-pf-tab="rebalance"]');
    if (btn) btn.click();
    if (typeof showToast === 'function') {
      showToast('Preset applied in the Rebalancing Bridge — review it, preview the orders, and book them yourself.', 'info');
    }
  }

  function exportRecommendationCsv() {
    if (!lastRecommendation) return;
    const current = (lastRecommendation.rationale_inputs || {}).current_weights_pct || {};
    const proposed = lastRecommendation.proposed_weights || {};
    const tickers = Array.from(new Set([...Object.keys(current), ...Object.keys(proposed)])).sort();
    const lines = ['Ticker,CurrentWeightPct,ProposedWeightPct'];
    tickers.forEach((t) => {
      lines.push(`${t},${current[t] != null ? current[t] : ''},${proposed[t] != null ? proposed[t] : ''}`);
    });
    lines.push(`# preset,${lastRecommendation.preset || ''}`);
    lines.push(`# educational simulation,not investment advice`);
    const blob = new Blob([lines.join('\n')], { type: 'text/csv' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'portfolio_recommendation.csv';
    a.click();
    URL.revokeObjectURL(a.href);
  }

  /* wiring */

  function bindEvents() {
    $('pf-briefing-btn')?.addEventListener('click', generateBriefing);
    $('pf-ai-run-sim')?.addEventListener('click', runSimulation);
    $('pf-ai-sim-type')?.addEventListener('change', syncSimInputs);

    $('pf-ai-insights')?.addEventListener('click', (e) => {
      const explainBtn = e.target.closest('.pf-ai-explain-rule');
      const viewBtn = e.target.closest('.pf-ai-view-rule');
      const dismissBtn = e.target.closest('.pf-ai-dismiss-rule');
      if (explainBtn) explainRule(explainBtn.dataset.rule);
      if (viewBtn) viewRule(viewBtn.dataset.rule);
      if (dismissBtn) dismissRule(dismissBtn.dataset.rule);
    });

    // Toggle info tooltips on click or tap
    document.addEventListener('click', (e) => {
      const clickedIcon = e.target.closest('.info-icon');
      document.querySelectorAll('.info-icon.active').forEach((icon) => {
        if (icon !== clickedIcon) icon.classList.remove('active');
      });
      if (clickedIcon) {
        clickedIcon.classList.toggle('active');
      }
    });

    // After a fresh compute the deterministic layer refreshes itself; the
    // briefing is NOT auto-fired — the Generate button stays as the trigger.
    document.addEventListener('pf-compute-complete', () => {
      loadHealth();
    });

    // v1.1: risk profile + recommendations
    $('pf-ai-open-profile')?.addEventListener('click', openProfile);
    $('pf-ai-profile-close')?.addEventListener('click', () => {
      const b = $('pf-ai-profile-backdrop');
      if (b) b.hidden = true;
    });
    $('pf-ai-profile-cancel')?.addEventListener('click', () => {
      const b = $('pf-ai-profile-backdrop');
      if (b) b.hidden = true;
    });
    $('pf-ai-profile-save')?.addEventListener('click', saveProfile);
    $('pf-ai-get-rec')?.addEventListener('click', getRecommendation);
    $('pf-ai-rec-open-bridge')?.addEventListener('click', openInBridge);
    $('pf-ai-rec-export')?.addEventListener('click', exportRecommendationCsv);
  }

  // The ledger exposes its positions so the simulator dropdown stays in sync.
  window.__pfSetLedgerPositions = function (positions) {
    window.__pfLedgerPositions = positions || [];
    populateTickers();
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
      bindEvents(); initChat(); loadHealth(); loadProfileStatus();
    });
  } else {
    bindEvents(); initChat(); loadHealth(); loadProfileStatus();
  }

  // Re-render when the user returns to the portfolio screen.
  const origLoad = window.loadPortfolioScreen;
  if (typeof origLoad === 'function') {
    window.loadPortfolioScreen = function () {
      const out = origLoad.apply(this, arguments);
      loadHealth();
      populateTickers();
      return out;
    };
  }
})();
