/* Research screen — deterministic equity underwriting workbench.
 *
 * The engine computes every number server-side (SEC XBRL + market data);
 * this module only renders. No model output lands here, so no markdown
 * rendering is needed — everything is built with createElement/textContent
 * (CSP-safe, XSS-safe by construction).
 */
(function () {
  'use strict';

  const $ = (id) => document.getElementById(id);
  let initialized = false;
  let lastSymbol = null;

  // ── tiny fetch helpers (GET is not covered by app.js's postJson) ──

  async function getJson(url) {
    const response = await fetch(url);
    const text = await response.text();
    let payload = null;
    try { payload = text ? JSON.parse(text) : null; } catch (e) { payload = null; }
    if (!response.ok) {
      throw new Error((payload && payload.error) || `Request failed: ${response.status}`);
    }
    return payload;
  }

  function postJson(url, body) {
    if (typeof window.postJson === 'function') return window.postJson(url, body);
    return fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }).then(async (response) => {
      const payload = await response.json().catch(() => null);
      if (!response.ok) throw new Error((payload && payload.error) || 'Request failed');
      return payload;
    });
  }

  // ── DOM helpers ──

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function fmtPct(v, digits = 1) {
    if (v === null || v === undefined || Number.isNaN(v)) return '—';
    return `${(v * 100).toFixed(digits)}%`;
  }

  function fmtNum(v, digits = 2) {
    if (v === null || v === undefined || Number.isNaN(v)) return '—';
    return Number(v).toFixed(digits);
  }

  function fmtMoneySigned(v) {
    if (v === null || v === undefined || Number.isNaN(v)) return '—';
    const av = Math.abs(v);
    const sign = v >= 0 ? '+' : '−';
    if (av >= 1e9) return `${sign}$${(av / 1e9).toFixed(1)}B`;
    if (av >= 1e6) return `${sign}$${(av / 1e6).toFixed(1)}M`;
    if (av >= 1e3) return `${sign}$${(av / 1e3).toFixed(0)}K`;
    return `${sign}$${av.toFixed(0)}`;
  }

  function scoreClass(score) {
    if (score === null || score === undefined) return 'is-na';
    if (score >= 70) return 'is-good';
    if (score >= 45) return 'is-mid';
    return 'is-bad';
  }

  /* Engine-computed verdict (card.verdict: {word, tone, score}) — one
   * plain word under the score. Never rendered when absent, so cached
   * cards from before the field existed simply skip the chip. */
  function verdictChip(card) {
    const v = (card || {}).verdict;
    if (!v || !v.word) return el('span', 'rs-verdict-empty', '');
    return el('span', `rs-verdict is-${v.tone || 'na'}`, v.word);
  }

  function setError(message) {
    const box = $('rs-error');
    if (!box) return;
    box.textContent = message || '';
    box.hidden = !message;
  }

  function setNotice(message, symbol) {
    /* Scoped "not available here" notice — dismiss-once per session per
     * symbol (unlike the credit modal there is nothing to upsell; once
     * acknowledged it should not nag). */
    const box = $('rs-notice');
    if (!box) return;
    if (!message) { box.hidden = true; box.textContent = ''; return; }
    if (symbol) {
      try {
        if (sessionStorage.getItem(`rs:notice:${symbol}`) === '1') return;
      } catch (e) { /* private mode */ }
    }
    box.textContent = '';
    const text = el('span', '', message);
    box.appendChild(text);
    const close = el('button', 'btn small rs-notice-close', 'Dismiss');
    close.type = 'button';
    close.addEventListener('click', () => {
      box.hidden = true;
      if (symbol) {
        try { sessionStorage.setItem(`rs:notice:${symbol}`, '1'); } catch (e) { /* noop */ }
      }
    });
    box.appendChild(close);
    box.hidden = false;
  }

  function setLoading(on, text) {
    const box = $('rs-loading');
    if (!box) return;
    box.hidden = !on;
    if (text) $('rs-loading-text').textContent = text;
  }

  // ── scorecard rendering ──

  function chip(label, valueText, band, note) {
    const chipEl = el('div', 'rs-chip');
    chipEl.appendChild(el('span', 'rs-chip-label', label));
    const valueEl = el('span', `rs-chip-value rs-band-${band || ''}`, valueText);
    chipEl.appendChild(valueEl);
    if (note) chipEl.appendChild(el('span', 'rs-chip-note', note));
    return chipEl;
  }

  function componentChip(label, comp, formatter) {
    if (!comp) return chip(label, '—', '', 'no data');
    if (comp.status === 'unavailable' || (comp.status === 'partial' && comp.value === null)) {
      return chip(label, 'n/a', '', (comp.note || '').slice(0, 60));
    }
    return chip(label, formatter(comp.value), comp.band, comp.note || '');
  }

  const TRIGGER_NAMES = {
    fcf_yield: 'FCF yield', net_debt_ebitda: 'Net debt/EBITDA',
    implied_growth: 'Implied growth', piotroski_f: 'Piotroski F',
    short_days_to_cover: 'Days to cover', put_call_oi: 'Put/call OI',
    funding_pct_window: 'Funding percentile', oi_change_7d_pct: 'OI 7d change',
    fear_greed: 'Fear & Greed', carry_pp: 'Carry', ret_3m_pct: '3m return',
    mvrv_z: 'MVRV Z-score', etf_avg_daily_usd_m: 'ETF avg daily flow ($m)',
  };

  function triggerSentence(t) {
    const name = TRIGGER_NAMES[t.metric] || t.metric;
    const verb = t.state === 'tripped' ? 'has tripped' : 'is near';
    return `${name} ${verb}: ${t.current} vs ${t.op} ${t.threshold}`;
  }

  function headlineSentence(card, val, growth) {
    const price = card.last_price;
    if (growth.status === 'ok' && price) {
      const a = ((val.scenarios || {}).assumptions) || {};
      return `At $${Number(price).toFixed(2)}, ${card.symbol} prices ` +
        `~${fmtPct(growth.value)} growth` +
        (a.wacc ? ` (WACC ${fmtPct(a.wacc, 1)})` : '');
    }
    if (val.growth_ladder && val.growth_ladder.length) {
      const a = val.growth_ladder[val.growth_ladder.length - 1];
      return `Price sits above even ${Math.round(a.growth * 100)}% growth - ` +
        `the ladder shows what each rate would be worth`;
    }
    return growth.note || 'Valuation unavailable for this name.';
  }

  function renderScorecard(card) {
    if (card && card.asset_class && card.asset_class !== 'equity') {
      renderMacroCard(card);
      return;
    }
    const host = $('rs-card');
    host.textContent = '';
    host.hidden = false;
    const val = card.valuation || {};
    const growth = val.implied_growth || {};
    const score = card.underwriting_score || {};

    // header: company, sector, price, as-of
    const head = el('div', 'rs-head');
    const identity = el('div', 'rs-identity');
    identity.appendChild(el('div', 'rs-name',
      card.name && card.name !== card.symbol ? card.name : (card.symbol || '')));
    const badges = el('div', 'rs-badges');
    badges.appendChild(el('span', 'chip mono', card.symbol || ''));
    if (card.sector) badges.appendChild(el('span', 'chip', card.sector));
    badges.appendChild(el('span', 'chip', card.issuer_type || ''));
    identity.appendChild(badges);
    head.appendChild(identity);
    const metaBits = [];
    if (card.last_price) metaBits.push(`$${Number(card.last_price).toFixed(2)} · ${card.as_of || ''}`);
    if (card.filing_vintage) metaBits.push(`filings ${card.filing_vintage}`);
    head.appendChild(el('span', 'rs-meta', metaBits.join(' · ')));
    host.appendChild(head);

    if (card.compat_note) host.appendChild(el('div', 'rs-compat-note', card.compat_note));

    // headline strip: terminal score meter + the sentence that matters
    const strip = el('div', 'rs-headline-strip');
    const scoreBlock = el('div', 'rs-score-block');
    const scoreLine = el('div', 'rs-score-line');
    scoreLine.appendChild(el('div', `rs-score-value ${scoreClass(score.value)}`,
      score.value === null || score.value === undefined ? '—' : String(score.value)));
    scoreLine.appendChild(el('div', 'rs-score-label', 'score / 100'));
    scoreBlock.appendChild(scoreLine);
    scoreBlock.appendChild(verdictChip(card));
    const band = scoreClass(score.value);
    const meterFill = score.value === null || score.value === undefined
      ? 0 : Math.max(0, Math.min(20, Math.round(score.value / 5)));
    const meter = el('div', 'rs-meter');
    for (let i = 0; i < 20; i++) {
      meter.appendChild(el('i', i < meterFill ? (band === 'is-good' ? 'on hot' : band === 'is-bad' ? 'on low' : 'on') : ''));
    }
    scoreBlock.appendChild(meter);
    const scale = el('div', 'rs-meter-scale');
    scale.appendChild(el('span', '', '0 · avoid'));
    scale.appendChild(el('span', '', '50 · mixed'));
    scale.appendChild(el('span', '', '100 · strong'));
    scoreBlock.appendChild(scale);
    strip.appendChild(scoreBlock);
    const headline = el('div', 'rs-headline');
    headline.appendChild(el('div', 'rs-headline-sentence', headlineSentence(card, val, growth)));
    const scenarios = val.scenarios;
    if (scenarios) {
      const chips = el('div', 'rs-scenario-chips');
      [['bear', 'Bear'], ['base', 'Base'], ['bull', 'Bull']].forEach(([key, label]) => {
        const s = scenarios[key] || {};
        const pct = s.pct_vs_last;
        chips.appendChild(el('span', 'rs-scenario-chip',
          `${label} ${s.per_share ? `$${Number(s.per_share).toFixed(0)}` : '—'}` +
          (pct === null || pct === undefined ? '' : ` (${pct > 0 ? '+' : ''}${pct}%)`)));
      });
      headline.appendChild(chips);
    }
    strip.appendChild(headline);
    host.appendChild(strip);

    // growth ladder (when implied growth is unsolvable)
    const ladder = val.growth_ladder;
    if (ladder && ladder.length) {
      host.appendChild(el('div', 'rs-section-head', 'Growth ladder — per-share value'));
      const grid = el('div', 'rs-scenarios');
      ladder.forEach((step) => {
        const box = el('div', 'rs-scenario');
        box.appendChild(el('div', 'rs-scenario-label', `${Math.round(step.growth * 100)}% growth`));
        box.appendChild(el('div', 'rs-scenario-value mono',
          step.per_share ? `$${Number(step.per_share).toFixed(2)}` : '—'));
        const pct = step.pct_vs_last;
        box.appendChild(el('div', 'rs-scenario-label',
          pct === null || pct === undefined ? '' : `${pct > 0 ? '+' : ''}${pct}% vs last`));
        if (step.per_share && card.last_price) {
          const share = (Number(step.per_share) / Number(card.last_price)) * 100;
          const bar = el('div', 'rs-scenario-bar');
          const fillBar = el('i');
          fillBar.style.width = Math.max(2, Math.min(100, share)) + '%';
          bar.appendChild(fillBar);
          box.appendChild(bar);
          box.appendChild(el('div', 'rs-scenario-pct', `${Math.round(share)}% of last`));
        }
        grid.appendChild(box);
      });
      host.appendChild(grid);
    }

    // three columns in English: For / Against / Walk away
    host.appendChild(el('div', 'rs-section-head', 'The case'));
    const columns = el('div', 'rs-columns');
    const passes = (card.checklist || []).filter((i) => i.status === 'pass');
    const fails = (card.checklist || []).filter((i) => i.status === 'fail');
    const activeTriggers = (card.triggers || []).filter((t) => t.state !== 'clear');

    const colFor = el('div', 'rs-col rs-col-for');
    colFor.appendChild(el('div', 'rs-col-title', `For (${passes.length})`));
    (passes.slice(0, 4).length ? passes.slice(0, 4) : passes).forEach((i) =>
      colFor.appendChild(el('div', 'rs-col-item', i.detail)));
    if (!passes.length) colFor.appendChild(el('div', 'rs-col-item muted', 'No checks passed.'));

    const colAgainst = el('div', 'rs-col rs-col-against');
    colAgainst.appendChild(el('div', 'rs-col-title', `Against (${fails.length})`));
    fails.slice(0, 4).forEach((i) => colAgainst.appendChild(el('div', 'rs-col-item', i.detail)));
    if (!fails.length) colAgainst.appendChild(el('div', 'rs-col-item muted', 'No failed checks.'));

    const colWalk = el('div', 'rs-col rs-col-walk');
    colWalk.appendChild(el('div', 'rs-col-title', 'Walk away if'));
    if (activeTriggers.length) {
      activeTriggers.forEach((t) =>
        colWalk.appendChild(el('div', `rs-col-item ${t.state === 'tripped' ? 'rs-col-hot' : ''}`,
          triggerSentence(t))));
    } else {
      colWalk.appendChild(el('div', 'rs-col-item muted',
        'No live triggers - re-check after the next filing.'));
    }
    columns.appendChild(colFor);
    columns.appendChild(colAgainst);
    columns.appendChild(colWalk);
    host.appendChild(columns);

    // forensic details (collapsed): F/Z/M, multiples, timing, raw checklist
    const details = el('details', 'rs-forensic');
    details.appendChild(el('summary', '', 'Forensic details - scores, multiples, raw checklist'));

    const forensic = el('div', 'rs-chip-row');
    forensic.appendChild(componentChip('Piotroski F', card.quality, (v) => `${v}/9`));
    forensic.appendChild(componentChip('Altman Z', card.distress, (v) => fmtNum(v)));
    forensic.appendChild(componentChip('Beneish M', card.manipulation, (v) => fmtNum(v)));
    const multiples = val.multiples || {};
    const multLabels = { pe_ttm: 'P/E', pb: 'P/B', ps: 'P/S', fcf_yield: 'FCF yield %', ev_ebitda: 'EV/EBITDA' };
    Object.keys(multLabels).forEach((key) => {
      forensic.appendChild(componentChip(multLabels[key], multiples[key] || {}, (v) => fmtNum(v, 1)));
    });
    details.appendChild(forensic);

    // Phase-1 market signals (context chips — analyst data never scores)
    const sig = card.signals || {};
    const sigRow = el('div', 'rs-chip-row');
    let hasSig = false;
    if (sig.analyst) {
      hasSig = true;
      const a = sig.analyst;
      sigRow.appendChild(chip('Analysts',
        a.consensus ? `${a.consensus} · ${a.n_analysts || '—'}` : '—', '',
        a.target_mean ? `mean target $${Number(a.target_mean).toFixed(0)}`
          + (a.surprise_pct !== undefined && a.surprise_pct !== null
            ? ` · last EPS ${a.surprise_pct > 0 ? '+' : ''}${a.surprise_pct}%` : '') : ''));
    }
    if (sig.insider && (sig.insider.filings || 0) >= 3) {
      hasSig = true;
      sigRow.appendChild(chip('Insider 90d',
        fmtMoneySigned(sig.insider.net_usd), '', `${sig.insider.filings} Form 4 filings`));
    }
    if (sig.institutional && (sig.institutional.held_percent_institutions !== null && sig.institutional.held_percent_institutions !== undefined)) {
      hasSig = true;
      sigRow.appendChild(chip('Institutions',
        `${(sig.institutional.held_percent_institutions * 100).toFixed(1)}%`, '',
        '13F-aggregated ownership'));
    }
    if (sig.short && sig.short.pct_float !== null && sig.short.pct_float !== undefined) {
      hasSig = true;
      sigRow.appendChild(chip('Short % float', `${sig.short.pct_float}%`, '',
        sig.short.days_to_cover !== undefined && sig.short.days_to_cover !== null
          ? `${sig.short.days_to_cover} days to cover` : ''));
    }
    if (sig.options && (sig.options.iv_atm || sig.options.pc_oi)) {
      hasSig = true;
      if (sig.options.iv_atm) {
        sigRow.appendChild(chip('ATM IV', fmtPct(sig.options.iv_atm), '', `exp ${sig.options.expiry || '—'}`));
      }
      if (sig.options.pc_oi) sigRow.appendChild(chip('P/C OI', fmtNum(sig.options.pc_oi, 2), '', 'put/call open interest'));
    }
    if (sig.tone && sig.tone.score_7d !== null && sig.tone.score_7d !== undefined) {
      hasSig = true;
      sigRow.appendChild(chip('News tone 7d',
        `${sig.tone.score_7d > 0 ? '+' : ''}${(sig.tone.score_7d * 100).toFixed(0)}`, '',
        `vs prior 30d ${sig.tone.score_prior_30d !== null && sig.tone.score_prior_30d !== undefined
          ? (sig.tone.score_prior_30d > 0 ? '+' : '') + (sig.tone.score_prior_30d * 100).toFixed(0) : '—'}`));
    }
    if (sig.gdelt && sig.gdelt.avg_30d !== null && sig.gdelt.avg_30d !== undefined) {
      hasSig = true;
      sigRow.appendChild(chip('Web tone 30d', `${sig.gdelt.avg_30d > 0 ? '+' : ''}${sig.gdelt.avg_30d}`, '', 'GDELT avg document tone'));
    }
    if (hasSig) details.appendChild(sigRow);

    const timing = card.timing || {};
    const timingRow = el('div', 'rs-chip-row');
    timingRow.appendChild(componentChip('12-1 return', timing.twelve_minus_one || {}, (v) => fmtPct(v)));
    timingRow.appendChild(componentChip('SMA200', timing.sma200 || {}, (v) => fmtNum(v, 1)));
    timingRow.appendChild(componentChip('1y vol', timing.vol_1y || {}, (v) => fmtPct(v)));
    details.appendChild(timingRow);

    const checklist = el('div', 'rs-checklist');
    (card.checklist || []).forEach((item) => {
      const row = el('div', 'rs-check-row');
      row.appendChild(el('span', `rs-check-status ${item.status}`, item.status));
      row.appendChild(el('span', '', item.detail || ''));
      row.appendChild(el('span', 'rs-check-item', item.item));
      checklist.appendChild(row);
    });
    details.appendChild(checklist);

    if ((score.deductions || []).length) {
      const dedWrap = el('div', 'rs-deductions');
      score.deductions.forEach((d) => {
        const row = el('div', 'rs-deduction');
        row.appendChild(el('span', 'rs-lost', `−${d.lost}`));
        row.appendChild(el('span', '', `${d.item}: ${d.why || ''}`));
        dedWrap.appendChild(row);
      });
      details.appendChild(dedWrap);
    }
    if (scenarios && scenarios.assumptions) {
      const a = scenarios.assumptions;
      details.appendChild(el('div', 'rs-assumptions',
        `Assumptions: FCF base $${Number(a.fcf_base || 0).toLocaleString()} · WACC ${fmtPct(a.wacc, 1)} ` +
        `(β ${fmtNum(a.beta, 2)}, rf ${fmtPct(a.rf, 1)}) · terminal ${fmtPct(a.terminal_growth, 1)} · ` +
        `${a.growth_years || 10}y + ${a.fade_years || 5}y fade`));
    }
    if ((card.insufficient || []).length) {
      const insuff = el('div', 'rs-insufficient');
      card.insufficient.forEach((note) => insuff.appendChild(el('div', '', `• ${note}`)));
      details.appendChild(insuff);
    }
    host.appendChild(details);
  }

  // ── macro (crypto / forex / commodity) card rendering ──

  function macroSignalChips(card) {
    const sig = card.signals || {};
    const chips = [];
    const ec = card.event_context;
    if (ec && ec.next_event && ec.next_event.name) {
      const h = ec.next_event.hours_until;
      const eta = h < 48 ? `${Math.max(0, Math.round(h))}h` : `${Math.round(h / 24)}d`;
      chips.push(['Next event', `${ec.next_event.name} in ${eta}`,
        ec.in_event_window ? 'inside the event window — expect volatility'
          : `${ec.next_event.currency} · ${ec.next_event.impact} impact`]);
    }
    if (sig.funding && sig.funding.pct_window !== undefined && sig.funding.pct_window !== null) {
      chips.push(['Funding', `${Math.round(sig.funding.pct_window * 100)}th pct`,
        sig.funding.ann_current_pct !== undefined && sig.funding.ann_current_pct !== null
          ? `~${sig.funding.ann_current_pct}% ann.` : '']);
    }
    if (sig.open_interest && sig.open_interest.oi_change_7d_pct !== undefined && sig.open_interest.oi_change_7d_pct !== null) {
      const chg = sig.open_interest.oi_change_7d_pct;
      chips.push(['OI 7d', `${chg > 0 ? '+' : ''}${chg.toFixed(1)}%`, 'open interest change']);
    }
    if (sig.fear_greed && sig.fear_greed.value !== undefined && sig.fear_greed.value !== null) {
      chips.push(['Fear & Greed', `${sig.fear_greed.value}`, sig.fear_greed.label || '']);
    }
    if (sig.base_rate !== undefined && sig.base_rate !== null && sig.quote_rate !== undefined && sig.quote_rate !== null) {
      chips.push(['Carry', `${(sig.base_rate - sig.quote_rate).toFixed(2)}pp`, 'policy-rate differential']);
    }
    if (sig.cot && sig.cot.net_pct_oi !== undefined && sig.cot.net_pct_oi !== null) {
      chips.push(['COT net', `${sig.cot.net_pct_oi > 0 ? '+' : ''}${sig.cot.net_pct_oi}% of OI`,
        `${Math.round((sig.cot.percentile || 0) * 100)}th pct · ${sig.cot.as_of || ''}`]);
    }
    if (sig.macro_backdrop && sig.macro_backdrop.change_1y_pp !== undefined && sig.macro_backdrop.change_1y_pp !== null) {
      chips.push(['10y 1y chg', `${sig.macro_backdrop.change_1y_pp > 0 ? '+' : ''}${sig.macro_backdrop.change_1y_pp}pp`, 'yields backdrop']);
    }
    if (sig.curve && sig.curve.front_close && sig.curve.deferred_close && sig.curve.months_gap) {
      const spread = (sig.curve.front_close / sig.curve.deferred_close - 1) * 100;
      chips.push(['Curve', `${spread > 0 ? '+' : ''}${spread.toFixed(1)}%`,
        `${spread > 0 ? 'backwardation' : 'contango'} · ${sig.curve.months_gap}m · ${sig.curve.front_contract} vs ${sig.curve.deferred_contract}`]);
    }
    if (sig.inventories && sig.inventories.pct_vs_5y !== undefined && sig.inventories.pct_vs_5y !== null) {
      const p = sig.inventories.pct_vs_5y;
      chips.push(['Stocks vs 5y', `${p > 0 ? '+' : ''}${p.toFixed(1)}%`,
        `EIA weekly${sig.inventories.seasonal ? ' (seasonal avg)' : ''} · ${sig.inventories.as_of || ''}`]);
    }
    if (sig.fear_greed && sig.fear_greed.percentile_1y !== undefined && sig.fear_greed.percentile_1y !== null && sig.fear_greed.state) {
      chips.push(['F&G regime', `${sig.fear_greed.state.toLowerCase()} ${sig.fear_greed.days_in_state || '—'}d`,
        `${Math.round(sig.fear_greed.percentile_1y * 100)}th pct of 1y`]);
    }
    if (sig.onchain && sig.onchain.mvrv_z !== undefined && sig.onchain.mvrv_z !== null) {
      const oc = sig.onchain;
      const bits = [];
      if (oc.aviv !== undefined && oc.aviv !== null) bits.push(`AVIV ${Number(oc.aviv).toFixed(2)}`);
      if (oc.rp_lth) bits.push(`LTH cost $${Math.round(oc.rp_lth).toLocaleString()}`);
      chips.push(['MVRV-Z', Number(oc.mvrv_z).toFixed(2), bits.join(' · ')]);
    }
    if (sig.etf_flows && sig.etf_flows.avg_daily_usd_m !== undefined && sig.etf_flows.avg_daily_usd_m !== null) {
      const f = sig.etf_flows;
      chips.push(['ETF flow', `${f.avg_daily_usd_m > 0 ? '+' : ''}${Math.round(f.avg_daily_usd_m)}$m/d`,
        `${f.window_days || '—'}d window · ${f.last_date || ''}`]);
    }
    if (sig.stablecoins && sig.stablecoins.change_30d_pct !== undefined && sig.stablecoins.change_30d_pct !== null) {
      const s = sig.stablecoins;
      const total = s.total_supply_usd ? `$${Math.round(s.total_supply_usd / 1e9)}bn` : '—';
      chips.push(['Stablecoins', `${s.change_30d_pct > 0 ? '+' : ''}${s.change_30d_pct}% (30d)`, total]);
    }
    if (sig.macro_regime) {
      const r = sig.macro_regime;
      if (r.dxy_slope_30d !== undefined && r.dxy_slope_30d !== null) {
        chips.push(['Dollar 30d', `${r.dxy_slope_30d > 0 ? '+' : ''}${r.dxy_slope_30d.toFixed(1)}pts`, 'DTWEXBGS slope']);
      }
      if (r.real10_slope_30d !== undefined && r.real10_slope_30d !== null) {
        chips.push(['Real 10y 30d', `${r.real10_slope_30d > 0 ? '+' : ''}${r.real10_slope_30d.toFixed(2)}pp`, 'DFII10 slope']);
      }
      if (r.m2_yoy_pct !== undefined && r.m2_yoy_pct !== null) {
        chips.push(['US M2', `${r.m2_yoy_pct > 0 ? '+' : ''}${r.m2_yoy_pct}% YoY`, 'liquidity tide']);
      }
      if (r.fed_front_end_pp !== undefined && r.fed_front_end_pp !== null) {
        chips.push(['Fed path', `${r.fed_front_end_pp > 0 ? '+' : ''}${r.fed_front_end_pp.toFixed(2)}pp`,
          `1y−1m slope · ${r.fed_front_end_chg_30d_pp > 0 ? '+' : ''}${r.fed_front_end_chg_30d_pp.toFixed(2)}pp (30d)`]);
      }
      if (r.vix !== undefined && r.vix !== null) {
        chips.push(['VIX', r.vix.toFixed(1), `${r.vix_chg_30d > 0 ? '+' : ''}${r.vix_chg_30d.toFixed(1)} (30d)`]);
      }
    }
    if (sig.carry_quality && sig.carry_quality.ratio !== undefined && sig.carry_quality.ratio !== null) {
      chips.push(['Carry/vol', sig.carry_quality.ratio.toFixed(2),
        `${sig.carry_quality.carry_pp}pp carry vs ${sig.carry_quality.vol_ann_pct}% vol`]);
    }
    return chips;
  }

  function layerScoreChips(card) {
    // Per-layer rollups from the graded scorecard engine
    const score = card.underwriting_score || {};
    const layers = score.layers;
    if (!layers) return null;
    const labels = card.layer_labels || {};
    const chips = [];
    let supportive = 0;
    let liveLayers = 0;
    Object.keys(layers).forEach((key) => {
      const layer = layers[key];
      if (layer.score === null || layer.score === undefined) return;
      liveLayers += 1;
      if (layer.score >= 60) supportive += 1;
      chips.push(`${labels[key] || key} ${layer.score} (${layer.live}/${layer.total})`);
    });
    return { chips, supportive, liveLayers };
  }

  function renderMacroCard(card) {
    const host = $('rs-card');
    host.textContent = '';
    host.hidden = false;
    const score = card.underwriting_score || {};
    const isFx = card.asset_class === 'fx';
    const priceDigits = card.asset_class === 'crypto' ? 0 : (isFx ? 4 : 2);

    // header
    const head = el('div', 'rs-head');
    const identity = el('div', 'rs-identity');
    identity.appendChild(el('div', 'rs-name', card.name || card.symbol || ''));
    const badges = el('div', 'rs-badges');
    badges.appendChild(el('span', 'chip mono', card.symbol || ''));
    badges.appendChild(el('span', 'chip', card.asset_class_label || card.asset_class || ''));
    identity.appendChild(badges);
    head.appendChild(identity);
    if (card.last_price) {
      head.appendChild(el('span', 'rs-meta',
        `${Number(card.last_price).toFixed(priceDigits)} · ${card.as_of || ''}`));
    }
    host.appendChild(head);

    // score meter + headline (same visual language as the equity card)
    const strip = el('div', 'rs-headline-strip');
    const scoreBlock = el('div', 'rs-score-block');
    const scoreLine = el('div', 'rs-score-line');
    scoreLine.appendChild(el('div', `rs-score-value ${scoreClass(score.value)}`,
      score.value === null || score.value === undefined ? '—' : String(score.value)));
    scoreLine.appendChild(el('div', 'rs-score-label', 'score / 100'));
    scoreBlock.appendChild(scoreLine);
    scoreBlock.appendChild(verdictChip(card));
    const band = scoreClass(score.value);
    const meterFill = score.value === null || score.value === undefined
      ? 0 : Math.max(0, Math.min(20, Math.round(score.value / 5)));
    const meter = el('div', 'rs-meter');
    for (let i = 0; i < 20; i++) {
      meter.appendChild(el('i', i < meterFill ? (band === 'is-good' ? 'on hot' : band === 'is-bad' ? 'on low' : 'on') : ''));
    }
    scoreBlock.appendChild(meter);
    const scale = el('div', 'rs-meter-scale');
    scale.appendChild(el('span', '', '0 · avoid'));
    scale.appendChild(el('span', '', '50 · mixed'));
    scale.appendChild(el('span', '', '100 · strong'));
    scoreBlock.appendChild(scale);
    strip.appendChild(scoreBlock);

    const headline = el('div', 'rs-headline');
    const items = card.checklist || [];
    const applicable = items.filter((i) => i.status === 'pass' || i.status === 'fail');
    const passList = applicable.filter((i) => i.status === 'pass');
    const failList = applicable.filter((i) => i.status === 'fail');
    const layers = layerScoreChips(card);
    if (layers) {
      const liveDrivers = applicable.length + items.filter((i) => i.status === 'mixed').length;
      headline.appendChild(el('div', 'rs-headline-sentence',
        `${layers.supportive} of ${layers.liveLayers} layers supportive · ${liveDrivers} of ${items.length} drivers live` +
        (score.capped ? ' · score capped (thin coverage)' : '') +
        (score.note ? ` — ${score.note}` : '')));
    } else {
      headline.appendChild(el('div', 'rs-headline-sentence',
        `${passList.length} of ${applicable.length} ${card.asset_class_label || 'asset'} driver checks pass — ` +
        (score.note ? 'score withheld: too little evidence.' : 'trend, positioning and fragility drivers.')));
    }
    const chips = el('div', 'rs-scenario-chips');
    macroSignalChips(card).forEach(([label, value, note]) => {
      chips.appendChild(el('span', 'rs-scenario-chip', `${label} ${value}${note ? ` · ${note}` : ''}`));
    });
    if (chips.childNodes.length) headline.appendChild(chips);
    if (layers && layers.chips.length) {
      const layerRow = el('div', 'rs-scenario-chips');
      layers.chips.forEach((text) => layerRow.appendChild(el('span', 'rs-scenario-chip', text)));
      headline.appendChild(layerRow);
    }
    strip.appendChild(headline);
    host.appendChild(strip);

    // For / Against / Watch columns (same three-column layout)
    host.appendChild(el('div', 'rs-section-head', 'The setup'));
    const columns = el('div', 'rs-columns');
    const activeTriggers = (card.triggers || []).filter((t) => t.state !== 'clear');

    const colFor = el('div', 'rs-col rs-col-for');
    colFor.appendChild(el('div', 'rs-col-title', `For (${passList.length})`));
    passList.forEach((i) => colFor.appendChild(el('div', 'rs-col-item', i.detail)));
    if (!passList.length) colFor.appendChild(el('div', 'rs-col-item muted', 'No driver checks passed.'));

    const colAgainst = el('div', 'rs-col rs-col-against');
    colAgainst.appendChild(el('div', 'rs-col-title', `Against (${failList.length})`));
    failList.forEach((i) => colAgainst.appendChild(el('div', 'rs-col-item', i.detail)));
    if (!failList.length) colAgainst.appendChild(el('div', 'rs-col-item muted', 'No failed checks.'));

    const colWalk = el('div', 'rs-col rs-col-walk');
    colWalk.appendChild(el('div', 'rs-col-title', 'Watch if'));
    if (activeTriggers.length) {
      activeTriggers.forEach((t) =>
        colWalk.appendChild(el('div', `rs-col-item ${t.state === 'tripped' ? 'rs-col-hot' : ''}`,
          triggerSentence(t))));
    } else {
      colWalk.appendChild(el('div', 'rs-col-item muted', 'No live triggers.'));
    }
    columns.appendChild(colFor);
    columns.appendChild(colAgainst);
    columns.appendChild(colWalk);
    host.appendChild(columns);

    const risk = card.risk;
    if (risk && risk.allocations_pct) {
      host.appendChild(el('div', 'rs-section-head', 'Risk & sizing — how much, not whether'));
      const riskRow = el('div', 'rs-chip-row');
      riskRow.appendChild(chip('1y vol', fmtPct(risk.vol_1y), '',
        risk.drawdown_ath !== null && risk.drawdown_ath !== undefined
          ? `${(risk.drawdown_ath * 100).toFixed(0)}% from window high` : ''));
      ['conservative', 'moderate', 'aggressive'].forEach((profile) => {
        const pct = risk.allocations_pct[profile];
        if (pct !== undefined && pct !== null) {
          riskRow.appendChild(chip(`${profile[0].toUpperCase()}${profile.slice(1)} alloc`,
            `${pct}%`, '', 'of portfolio'));
        }
      });
      host.appendChild(riskRow);
      if (risk.note) host.appendChild(el('div', 'rs-col-item muted', risk.note));
    }

    // details: raw checklist, deductions, timing
    const details = el('details', 'rs-forensic');
    details.appendChild(el('summary', '', 'Driver details - raw checklist, deductions, timing'));
    const checklist = el('div', 'rs-checklist');
    (card.checklist || []).forEach((item) => {
      const row = el('div', 'rs-check-row');
      row.appendChild(el('span', `rs-check-status ${item.status}`, item.status));
      row.appendChild(el('span', '', item.detail || ''));
      row.appendChild(el('span', 'rs-check-item', item.item));
      checklist.appendChild(row);
    });
    details.appendChild(checklist);
    if ((score.deductions || []).length) {
      const dedWrap = el('div', 'rs-deductions');
      score.deductions.forEach((d) => {
        const row = el('div', 'rs-deduction');
        row.appendChild(el('span', 'rs-lost', `−${d.lost}`));
        row.appendChild(el('span', '', `${d.item}: ${d.why || ''}`));
        dedWrap.appendChild(row);
      });
      details.appendChild(dedWrap);
    }
    const timing = card.timing || {};
    const timingRow = el('div', 'rs-chip-row');
    timingRow.appendChild(componentChip('SMA200', timing.sma200 || {}, (v) => fmtNum(v, 2)));
    timingRow.appendChild(componentChip('1y vol', timing.vol_1y || {}, (v) => fmtPct(v)));
    details.appendChild(timingRow);
    if (card.asset_class === 'crypto') {
      details.appendChild(el('div', 'rs-col-item muted',
        'Data: on-chain researchbitcoin.net · ETF flows farside.co.uk · stablecoins DefiLlama · funding/OI Binance · sentiment alternative.me'));
    }
    host.appendChild(details);
  }

  // ── compare rendering ──

  function renderCompare(results) {
    const host = $('rs-compare');
    host.textContent = '';
    host.hidden = false;
    host.appendChild(el('div', 'rs-section-title', 'Compare'));

    const table = el('table', 'rs-compare-table');
    const thead = el('thead');
    const headRow = el('tr');
    ['', 'Score', 'Base/share', 'Piotroski F', 'Altman Z', 'Beneish M', 'Implied g', 'P/E', 'FCF yld'].forEach((h) => {
      headRow.appendChild(el('th', '', h));
    });
    thead.appendChild(headRow);
    table.appendChild(thead);

    const tbody = el('tbody');
    results.forEach((r) => {
      const row = el('tr');
      if (!r.ok) {
        const cell = el('td', '', r.symbol);
        row.appendChild(cell);
        const errCell = el('td', '', r.error || 'unavailable');
        errCell.colSpan = 8;
        row.appendChild(errCell);
        tbody.appendChild(row);
        return;
      }
      const c = r.scorecard || {};
      const val = c.valuation || {};
      const mult = val.multiples || {};
      row.appendChild(el('td', 'mono', c.symbol || r.symbol));
      const score = (c.underwriting_score || {}).value;
      const scoreCell = el('td', `rs-band-${scoreClass(score)}`,
        score === null || score === undefined ? '—' : String(score));
      row.appendChild(scoreCell);
      const baseShare = ((((c.valuation || {}).scenarios || {}).base || {}).per_share);
      const baseCell = el('td', 'mono',
        baseShare === null || baseShare === undefined ? '—' : `$${Number(baseShare).toFixed(0)}`);
      baseCell.dataset.placeholder = '';
      row.appendChild(el('td', '', (c.quality || {}).value === null || (c.quality || {}).value === undefined
        ? '—' : `${c.quality.value}/9`));
      row.appendChild(baseCell);
      row.appendChild(el('td', '', ((c.distress || {}).value ?? '—')));
      row.appendChild(el('td', '', ((c.manipulation || {}).value ?? '—')));
      const g = (val.implied_growth || {}).value;
      row.appendChild(el('td', '', g === null || g === undefined ? '—' : fmtPct(g)));
      row.appendChild(el('td', '', ((mult.pe_ttm || {}).value ?? '—')));
      row.appendChild(el('td', '', ((mult.fcf_yield || {}).value ?? '—')));
      tbody.appendChild(row);
    });
    table.appendChild(tbody);
    host.appendChild(table);
  }

  // ── actions ──

  async function score(symbol) {
    const clean = String(symbol || '').trim().toUpperCase();
    if (!clean) {
      setError('Enter a US-listed ticker, e.g. AAPL.');
      return;
    }
    setError('');
    setNotice('', null);
    $('rs-compare').hidden = true;
    $('rs-card').hidden = true;
    setLoading(true, `Computing ${clean} scorecard… (first look at a ticker takes a few seconds)`);
    try {
      const payload = await getJson(`/api/research/scorecard?symbol=${encodeURIComponent(clean)}`);
      if (payload && payload.ok === false && payload.status === 'asset_unsupported') {
        setNotice(payload.message || 'Underwriting is not available for this symbol.', clean);
        lastSymbol = clean;
        try { localStorage.setItem('rs:lastSymbol', clean); } catch (e) { /* private mode */ }
        return;
      }
      lastSymbol = clean;
      try { localStorage.setItem('rs:lastSymbol', clean); } catch (e) { /* private mode */ }
      renderScorecard(payload.scorecard);
      showReportButton();
    } catch (err) {
      setError(err.message || 'Scorecard failed.');
    } finally {
      setLoading(false);
    }
  }

  async function compare(raw) {
    const symbols = String(raw || '').split(',').map((s) => s.trim().toUpperCase()).filter(Boolean);
    if (symbols.length < 2 || symbols.length > 3) {
      setError('Compare takes 2–3 tickers, e.g. AAPL,MSFT,NVDA.');
      return;
    }
    setError('');
    setLoading(true, 'Loading scorecards…');
    try {
      const payload = await postJson('/api/research/scorecards', { symbols });
      renderCompare(payload.results || []);
    } catch (err) {
      setError(err.message || 'Compare failed.');
    } finally {
      setLoading(false);
    }
  }

  function initSearch() {
    const input = $('rs-symbol');
    const dropdown = $('rs-symbol-dropdown');
    if (!input || !dropdown) return;
    let results = [];
    let activeIndex = -1;

    const hide = () => { dropdown.hidden = true; activeIndex = -1; };

    const render = (rows) => {
      dropdown.textContent = '';
      rows.slice(0, 8).forEach((r, i) => {
        const row = document.createElement('div');
        row.className = 'instrument-result' + (i === activeIndex ? ' active' : '');
        const sym = document.createElement('span');
        sym.className = 'mono';
        sym.textContent = r.symbol || r.ticker || '';
        const name = document.createElement('span');
        name.textContent = ` ${r.name || r.shortname || r.longname || ''}`;
        row.appendChild(sym);
        row.appendChild(name);
        row.addEventListener('click', () => {
          input.value = r.symbol || r.ticker || input.value;
          hide();
          score(input.value);
        });
        dropdown.appendChild(row);
      });
      dropdown.hidden = rows.length === 0;
    };

    let timer = null;
    input.addEventListener('input', () => {
      clearTimeout(timer);
      const q = input.value.trim();
      timer = setTimeout(async () => {
        if (!q) { hide(); return; }
        try {
          const data = await getJson(`/api/search-instrument?q=${encodeURIComponent(q)}`);
          results = data.results || [];
          activeIndex = -1;
          render(results);
        } catch (_) { hide(); }
      }, 250);
    });
    input.addEventListener('keydown', (e) => {
      if (!dropdown.hidden && ['ArrowDown', 'ArrowUp'].includes(e.key)) {
        e.preventDefault();
        const n = Math.min(results.length, 8);
        activeIndex = e.key === 'ArrowDown'
          ? (activeIndex + 1) % n : (activeIndex <= 0 ? n - 1 : activeIndex - 1);
        render(results);
        return;
      }
      if (e.key === 'Enter') {
        const pick = activeIndex >= 0 ? results[activeIndex] : null;
        if (pick && !dropdown.hidden && (pick.symbol || pick.ticker)) {
          input.value = pick.symbol || pick.ticker;
          hide();
        }
        score(input.value);
      } else if (e.key === 'Escape') {
        hide();
      }
    });
    document.addEventListener('click', (e) => {
      if (!input.contains(e.target) && !dropdown.contains(e.target)) hide();
    });
  }

  async function restoreSession() {
    let saved = null;
    try { saved = localStorage.getItem('rs:lastSymbol'); } catch (e) { saved = null; }
    if (!saved) return;
    const input = $('rs-symbol');
    if (input && !input.value) input.value = saved;
    await score(saved);
    // a refresh must never lose a running job or a paid report
    try {
      const st = await getJson(`/api/research/report/state?symbol=${encodeURIComponent(saved)}`);
      if (st.active_job) {
        setLoading(true, 'Deep report in progress — resuming where it left off…');
        pollReportJob(st.active_job.job_id, (outcome) => {
          setLoading(false);
          if (outcome.report) renderReport(outcome.report);
          else if (outcome.error) setError(outcome.error);
        });
      } else if (st.report) {
        renderReport(st.report);
      }
    } catch (e) { /* state probe is best-effort */ }
  }

  function init() {
    if (initialized) return;
    initialized = true;
    initSearch();
    const input = $('rs-symbol');
    const btn = $('rs-score-btn');
    if (btn) btn.addEventListener('click', () => score(input.value));
    const cmpInput = $('rs-compare-input');
    const cmpBtn = $('rs-compare-btn');
    if (cmpBtn) cmpBtn.addEventListener('click', () => compare(cmpInput.value));
    if (cmpInput) cmpInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') compare(cmpInput.value);
    });
    const reportBtn = $('rs-report-btn');
    if (reportBtn) reportBtn.addEventListener('click', () => {
      generateReport($('rs-symbol') && $('rs-symbol').value || lastSymbol);
    });
  }

  let restored = false;

  // app.js calls this when the screen activates
  window.loadResearchScreen = function () {
    init();
    if (!restored) {
      restored = true;
      restoreSession();
    }
  };

  // deep-link entry point used by other screens (watchlist, portfolio, …)
  window.openResearch = function (symbol) {
    const btn = document.querySelector('.nav-btn[data-screen="research"]');
    if (btn) btn.click();
    init();
    if (symbol) {
      const input = $('rs-symbol');
      if (input) input.value = String(symbol).toUpperCase();
      score(symbol);
    }
  };

  // ── dashboard scorecard strip (lazy, placeholders-first) ──

  window.renderResearchStrip = function (ticker, profile) {
    const strip = $('research-strip');
    if (!strip) return;
    const type = profile && profile.quote_type;
    if (!ticker || (type && String(type).toUpperCase() !== 'EQUITY')) {
      strip.hidden = true;  // crypto/forex/ETF-style instruments: out of scope
      return;
    }
    strip.hidden = false;
    const chips = $('rs-strip-chips');
    chips.textContent = '';
    const placeholders = ['Quality', 'Distress', 'Manipulation', 'Price', 'Score'];
    placeholders.forEach((label) => {
      const chipEl = el('span', 'rs-strip-chip', `${label} …`);
      chips.appendChild(chipEl);
    });
    const openBtn = $('rs-strip-open');
    openBtn.onclick = () => window.openResearch(ticker);
    getJson(`/api/research/scorecard?symbol=${encodeURIComponent(ticker)}`)
      .then((payload) => {
        if (!strip.isConnected || strip.hidden) return;
        if (!payload || payload.ok === false || !payload.scorecard) {
          strip.hidden = true;  // unsupported asset / degraded → no strip
          return;
        }
        renderStripChips(chips, payload.scorecard);
      })
      .catch(() => { strip.hidden = true; });  // no CIK / unconfigured → hide
  };

  function renderStripChips(host, card) {
    host.textContent = '';
    const items = [
      ['Quality', (card.quality || {}).value, (v) => `${v}/9`],
      ['Distress', (card.distress || {}).value, (v) => v],
      ['Manip.', (card.manipulation || {}).value, (v) => v],
      ['P. growth', (card.valuation || {}).implied_growth ?
        ((card.valuation.implied_growth || {}).value) : null, (v) => `${(v * 100).toFixed(1)}%`],
      ['Score', (card.underwriting_score || {}).value, (v) => `${v}`],
    ];
    items.forEach(([label, value, fmt]) => {
      const chipEl = el('span', 'rs-strip-chip');
      chipEl.appendChild(el('span', 'rs-strip-label', label));
      if (value === null || value === undefined) {
        chipEl.appendChild(el('span', 'rs-strip-value', 'n/a'));
      } else {
        chipEl.appendChild(el('span', 'rs-strip-value', String(fmt(value))));
      }
      host.appendChild(chipEl);
    });
  }

  // ── deep report (M4): generation, polling, safe rendering, export ──

  const SECTION_ORDER = [
    ['business', 'Business'],
    ['financials', 'Financial trajectory'],
    ['valuation', 'Valuation — what the price pays for'],
    ['bull', 'Bull case'],
    ['bear', 'Bear case'],
    ['red_flags', 'Red flags'],
    ['synthesis', 'Synthesis & watch items'],
  ];

  const MACRO_SECTION_ORDER = [
    ['business', 'Asset overview'],
    ['financials', 'Drivers & data'],
    ['valuation', 'Setup & positioning'],
    ['bull', 'Bull case'],
    ['bear', 'Bear case'],
    ['red_flags', 'Risks & triggers'],
    ['synthesis', 'Synthesis & watch items'],
  ];

  // Whitelist markdown renderer built with textContent only (no raw HTML injection).
  function appendInline(node, text) {
    const parts = String(text).split(/(\*\*[^*]+\*\*|\*[^*]+\*)/g);
    parts.forEach((part) => {
      if (/^\*\*[^*]+\*\*$/.test(part)) {
        node.appendChild(el('b', '', part.slice(2, -2)));
      } else if (/^\*[^*]+\*$/.test(part)) {
        node.appendChild(el('i', '', part.slice(1, -1)));
      } else {
        node.appendChild(document.createTextNode(part));
      }
    });
  }

  function renderMarkdown(mdText) {
    const frag = document.createDocumentFragment();
    const lines = String(mdText || '').replace(/\r/g, '').split('\n');
    let list = null;
    let para = [];
    const flushPara = () => {
      if (!para.length) return;
      const p = el('p');
      appendInline(p, para.join(' '));
      frag.appendChild(p);
      para = [];
    };
    const flushList = () => {
      if (list) { frag.appendChild(list); list = null; }
    };
    lines.forEach((raw) => {
      const line = raw.trim();
      const heading = line.match(/^#{1,4}\s+(.*)$/);
      const bullet = line.match(/^[-*•]\s+(.*)$/);
      if (heading) {
        flushPara(); flushList();
        frag.appendChild(el('h5', '', heading[1]));
      } else if (bullet) {
        flushPara();
        if (!list) list = el('ul', 'rs-md-list');
        const li = el('li');
        appendInline(li, bullet[1]);
        list.appendChild(li);
      } else if (!line) {
        flushPara(); flushList();
      } else {
        para.push(line);
      }
    });
    flushPara(); flushList();
    return frag;
  }

  /* Colored confidence chip — the second-most-important signal after the
   * headline, so it stays visible on the collapsed summary row. */
  function confidenceChip(confidence) {
    const level = ['high', 'medium', 'low'].includes(confidence) ? confidence : 'medium';
    return el('span', `rs-conf is-${level}`, `${level} confidence`);
  }

  function reportSectionOrder(wrap) {
    return ((wrap.scorecard || {}).asset_class
      && wrap.scorecard.asset_class !== 'equity')
      ? MACRO_SECTION_ORDER : SECTION_ORDER;
  }

  function renderReport(report) {
    const host = $('rs-report');
    host.textContent = '';
    host.hidden = false;

    const wrap = (report.sections || {});
    const sections = wrap.sections || {};
    const failed = wrap.failed_sections || [];
    const order = reportSectionOrder(wrap);

    const head = el('div', 'rs-head');
    head.appendChild(el('span', 'rs-symbol mono', report.symbol || ''));
    const badges = el('div', 'rs-badges');
    badges.appendChild(el('span', 'chip', report.status || ''));
    const reportVerdict = (wrap.scorecard || {}).verdict;
    if (reportVerdict && reportVerdict.word) {
      badges.appendChild(el('span',
        `rs-verdict is-${reportVerdict.tone || 'na'}`, reportVerdict.word));
    }
    head.appendChild(badges);
    if (report.created_at) {
      head.appendChild(el('span', 'rs-meta', `generated ${String(report.created_at).slice(0, 10)}`));
    }
    host.appendChild(head);

    order.forEach(([key, label]) => {
      const sec = sections[key];
      if (!sec) {
        const missing = el('div', 'rs-report-section');
        missing.appendChild(el('div', 'rs-section-title', label));
        missing.appendChild(el('div', 'rs-compat-note', 'Section unavailable.'));
        host.appendChild(missing);
        return;
      }
      // Accordion: headline + confidence + trust flags stay visible; the
      // prose, key points and citations unfold on click (default collapsed).
      const block = el('details', 'rs-report-section');
      const summary = el('summary', 'rs-report-summary');
      summary.appendChild(el('span', 'rs-section-title', label));
      const headRow = el('div', 'rs-report-headline');
      headRow.appendChild(el('span', 'rs-report-headline-text', sec.headline || ''));
      headRow.appendChild(confidenceChip(sec.confidence));
      if (sec.deterministic) headRow.appendChild(el('span', 'chip', 'deterministic'));
      if ((sec.unverified_numbers || []).length) {
        headRow.appendChild(el('span', 'chip rs-chip-warn', 'contains unverified figures'));
      }
      summary.appendChild(headRow);
      block.appendChild(summary);

      const body = el('div', 'rs-report-body');
      body.appendChild(renderMarkdown(sec.body_markdown));

      if ((sec.key_points || []).length) {
        const ul = el('ul', 'rs-md-list');
        sec.key_points.forEach((k) => {
          const li = el('li');
          appendInline(li, k);
          ul.appendChild(li);
        });
        body.appendChild(ul);
      }
      if ((sec.citations || []).length) {
        const details = el('details', 'rs-citations');
        details.appendChild(el('summary', '', `Citations (${sec.citations.length})`));
        sec.citations.forEach((c) => {
          details.appendChild(el('div', 'rs-cite-row', `${c.type}: ${c.ref}`));
        });
        body.appendChild(details);
      }
      block.appendChild(body);
      host.appendChild(block);
    });

    if (failed.length) {
      host.appendChild(el('div', 'rs-compat-note',
        `Sections unavailable: ${failed.join(', ')}. Credits partially refunded where due.`));
    }

    const exportBtn = el('button', 'btn small rs-export-btn', 'Export .md');
    exportBtn.addEventListener('click', () => exportReportMarkdown(report));
    host.appendChild(exportBtn);
  }

  function exportReportMarkdown(report) {
    const wrap = report.sections || {};
    const sections = wrap.sections || {};
    const order = reportSectionOrder(wrap);
    const verdict = (wrap.scorecard || {}).verdict;
    const metaBits = [`Generated ${report.created_at}`, `status: ${report.status}`];
    if (verdict && verdict.word) metaBits.push(`engine verdict: ${verdict.word}`);
    metaBits.push('not investment advice');
    const lines = [`# Research report — ${report.symbol}`, '',
                   `_(${metaBits.join(' · ')})_`, ''];
    order.forEach(([key, label]) => {
      const sec = sections[key];
      lines.push(`## ${label}`);
      if (!sec) { lines.push('_Section unavailable._', ''); return; }
      lines.push(`**${sec.headline}**`, '');
      lines.push(sec.body_markdown || '', '');
      if ((sec.key_points || []).length) {
        sec.key_points.forEach((k) => lines.push(`- ${k}`));
        lines.push('');
      }
      if ((sec.citations || []).length) {
        lines.push('Citations: ' + sec.citations.map((c) => `${c.type}: ${c.ref}`).join(' · '), '');
      }
    });
    const blob = new Blob([lines.join('\n')], { type: 'text/markdown' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = `research-${(report.symbol || 'report').toLowerCase()}.md`;
    a.click();
    URL.revokeObjectURL(a.href);
  }

  async function pollReportJob(jobId, onDone) {
    for (let i = 0; i < 120; i++) {
      let payload;
      try {
        payload = await getJson(`/api/research/report/job/${encodeURIComponent(jobId)}`);
      } catch (err) {
        onDone({ error: err.message || 'Polling failed.' });
        return;
      }
      const job = (payload || {}).job || {};
      setLoading(true, `Deep report: ${job.stage || job.status || 'working'} (${job.progress || 0}%)`);
      if (job.status === 'complete' || job.status === 'partial') {
        onDone({ report: job.report || null, status: job.status });
        return;
      }
      if (job.status === 'failed') {
        onDone({ error: job.error || 'Report generation failed.' });
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 2500));
    }
    onDone({ error: 'Report is taking unusually long — try again shortly.' });
  }

  function showReportButton() {
    const btn = $('rs-report-btn');
    const hint = $('rs-report-hint');
    if (btn) btn.hidden = false;
    if (hint) hint.hidden = false;
  }

  async function generateReport(symbol) {
    const clean = String(symbol || '').trim().toUpperCase();
    if (!clean) return;
    setError('');
    $('rs-report').hidden = true;
    setLoading(true, 'Starting deep report…');
    try {
      const res = await postJson('/api/research/report', { symbol: clean });
      if (res.cached && res.report) {
        renderReport(res.report);
        setLoading(false);
        return;
      }
      pollReportJob(res.job_id, (outcome) => {
        setLoading(false);
        if (outcome.error) {
          setError(outcome.error);
          return;
        }
        if (outcome.report) {
          renderReport(outcome.report);
        } else {
          setError('Report finished but could not be loaded.');
        }
      });
    } catch (err) {
      setLoading(false);
      setError(err.message || 'Report request failed.');
    }
  }
})();
