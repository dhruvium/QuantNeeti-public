/* Quant Neeti Composable Strategy Builder Frontend Logic */

// DEGRADED-MODE FALLBACK ONLY — used when /api/capabilities is unreachable
// (e.g. an API partial outage while static assets still serve). The
// canonical indicator/operator/field metadata is the server-side capability
// registry (core/capability_registry.py), fetched at page load; do NOT grow
// this table — new indicators belong in core/indicators.py and flow to the
// UI through the registry automatically.
let INDICATOR_METADATA = {
  SMA: { params: { period: 20, source: 'close' } },
  EMA: { params: { period: 20, source: 'close' } },
  RSI: { params: { period: 14, source: 'close' } },
  MACD: { params: { fast: 12, slow: 26, signal: 9, source: 'close' }, outputs: ['macd', 'signal', 'histogram'] },
  BBANDS: { params: { period: 20, std_dev: 2, source: 'close' }, outputs: ['upper', 'middle', 'lower', 'width'] },
  ATR: { params: { period: 14 } }
};

let COMPARISON_OPERATORS = [
  { value: '>', text: 'Greater Than (>)' },
  { value: '<', text: 'Less Than (<)' },
  { value: '>=', text: 'Greater Or Equal (>=)' },
  { value: '<=', text: 'Less Or Equal (<=)' },
  { value: '==', text: 'Equal To (==)' },
  { value: '!=', text: 'Not Equal To (!=)' },
  { value: 'CROSSOVER', text: 'Crosses Above' },
  { value: 'CROSSUNDER', text: 'Crosses Below' },
  { value: 'BETWEEN', text: 'Is Between' }
];

let FIELDS = ['close', 'open', 'high', 'low', 'volume'];

let indicatorOptionsHTML = '';
let currentStrategy = null;
let activeBacktestInterval = null;

// Initialize on page load
document.addEventListener('DOMContentLoaded', async () => {
  await loadCapabilityRegistry();
  initIndicatorOptions();
  initSidebar();
  initWorkspaceTabs();
  initFormActions();
  initDropdownMenuDelegation();
  initNLStrategyBox();
});

// Fetch the server-side capability registry (single source of truth for
// indicators / operators / fields) and swap it in before the builder
// initializes. Falls back to the embedded minimal metadata above on any
// failure so the builder keeps working in degraded mode.
async function loadCapabilityRegistry() {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 2000);
  try {
    const res = await fetch('/api/capabilities', { signal: controller.signal });
    if (res.ok) {
      applyCapabilityRegistry(await res.json());
    }
  } catch (err) {
    console.warn('Capability registry unavailable — using built-in fallback metadata.', err);
  } finally {
    clearTimeout(timer);
  }
}

function applyCapabilityRegistry(reg) {
  if (!reg || typeof reg.indicators !== 'object' || !Object.keys(reg.indicators).length) return;

  const meta = {};
  Object.keys(reg.indicators).sort().forEach(name => {
    const ind = reg.indicators[name];
    const params = {};
    (ind.params || []).forEach(p => {
      params[p.name] = (p.default === null || p.default === undefined) ? '' : p.default;
    });
    meta[name] = (ind.outputs && ind.outputs.length)
      ? { params, outputs: ind.outputs }
      : { params };
  });
  INDICATOR_METADATA = meta;

  // Rule-row dropdown offers comparisons and cross/between events only;
  // temporal functions (BARSSINCE) and logical group operators are
  // composed differently and stay out of this list.
  const ops = (reg.operators || []).filter(op => op.family === 'comparison' || op.family === 'event');
  if (ops.length) {
    COMPARISON_OPERATORS = ops.map(op => ({
      value: op.name,
      text: op.symbol ? `${op.label} (${op.symbol})` : op.label
    }));
  }

  if (Array.isArray(reg.fields) && reg.fields.length) {
    FIELDS = reg.fields.map(f => f.name);
  }
}

// Build indicator selection options once
function initIndicatorOptions() {
  let html = '';
  Object.keys(INDICATOR_METADATA).sort().forEach(ind => {
    html += `<option value="${ind}">${ind}</option>`;
  });
  indicatorOptionsHTML = html;
}

// ── Sidebar & Strategy List ──

async function initSidebar() {
  const btnNew = document.getElementById('btn-new-strategy');
  if (btnNew) {
    btnNew.addEventListener('click', createNewStrategy);
  }
  loadStrategies();
}

function initDropdownMenuDelegation() {
  // 1. Toggle dropdown when clicking the three-dots trigger
  document.addEventListener('click', (e) => {
    const trigger = e.target.closest('.strategy-menu-trigger');
    if (!trigger) {
      // Clicked outside: close all dropdowns and return to their items
      document.querySelectorAll('.strategy-menu-dropdown').forEach(d => {
        d.hidden = true;
        d.style.right = '';
        if (d.parentElement === document.body) {
          const origContainer = document.querySelector(`.strategy-item[data-id="${d.dataset.ownerId}"] .strategy-item-menu-container`);
          if (origContainer) origContainer.appendChild(d);
        }
      });
      return;
    }
    
    e.stopPropagation();
    const stratId = trigger.dataset.id;
    const dropdown = document.getElementById(`menu-dropdown-${stratId}`);
    if (!dropdown) return;
    
    // Close other dropdowns
    document.querySelectorAll('.strategy-menu-dropdown').forEach(d => {
      if (d !== dropdown) {
        d.hidden = true;
        d.style.right = '';
        if (d.parentElement === document.body) {
          const origContainer = document.querySelector(`.strategy-item[data-id="${d.dataset.ownerId}"] .strategy-item-menu-container`);
          if (origContainer) origContainer.appendChild(d);
        }
      }
    });
    
    if (dropdown.hidden) {
      // Append to body to bypass overflow clipping
      dropdown.dataset.ownerId = stratId;
      document.body.appendChild(dropdown);
      
      // Position it fixed below the trigger button
      const rect = trigger.getBoundingClientRect();
      dropdown.style.position = 'fixed';
      dropdown.style.top = `${rect.bottom + window.scrollY + 4}px`;
      dropdown.style.left = `${rect.right - 110 + window.scrollX}px`;
      dropdown.style.right = 'auto';
      dropdown.style.margin = '0';
      dropdown.hidden = false;
    } else {
      dropdown.hidden = true;
      dropdown.style.right = '';
      trigger.parentElement.appendChild(dropdown);
    }
  });

  // 2. Global event delegation for dropdown menu items (Clone, Rename, Delete)
  document.addEventListener('click', (e) => {
    const btn = e.target.closest('.menu-item-clone, .menu-item-rename, .menu-item-delete');
    if (!btn) return;
    
    e.stopPropagation();
    const dropdown = btn.closest('.strategy-menu-dropdown');
    const stratId = Number(btn.dataset.id);
    const name = btn.dataset.name;
    
    if (dropdown) {
      dropdown.hidden = true;
      dropdown.style.right = '';
      if (dropdown.parentElement === document.body) {
        const origContainer = document.querySelector(`.strategy-item[data-id="${dropdown.dataset.ownerId}"] .strategy-item-menu-container`);
        if (origContainer) origContainer.appendChild(dropdown);
      }
    }
    
    if (btn.classList.contains('menu-item-clone')) {
      cloneStrategyById(stratId);
    } else if (btn.classList.contains('menu-item-rename')) {
      renameStrategyById(stratId, name);
    } else if (btn.classList.contains('menu-item-delete')) {
      deleteStrategyById(stratId, name);
    }
  });

  // 3. Global event delegation for selecting a strategy
  document.addEventListener('click', (e) => {
    const item = e.target.closest('.strategy-item');
    if (!item || e.target.closest('.strategy-item-menu-container')) return;
    selectStrategy(Number(item.dataset.id));
  });
}

async function loadStrategies() {
  const container = document.getElementById('strategy-list');
  if (!container) return;
  try {
    const res = await fetch('/api/strategies/');
    if (res.status === 401) {
      container.innerHTML = '<p class="empty-text">Please login to manage strategies.</p>';
      return;
    }
    if (!res.ok) {
      container.innerHTML = '<p class="empty-text error">Server error loading strategies — please refresh.</p>';
      return;
    }
    const data = await res.json();
    const list = data.strategies || [];
    if (list.length === 0) {
      container.innerHTML = '<p class="empty-text">No strategies created yet.</p>';
      return;
    }
    container.innerHTML = list.map(s => `
      <div class="strategy-item${currentStrategy && currentStrategy.id === s.id ? ' active' : ''}" data-id="${s.id}">
        <div class="strategy-item-info">
          <span class="name">${escapeHtml(s.name)}</span>
          <span class="desc">${escapeHtml(s.description || 'No description')}</span>
        </div>
        <div class="strategy-item-menu-container">
          <button type="button" class="strategy-menu-trigger" data-id="${s.id}">⋮</button>
          <div class="strategy-menu-dropdown" id="menu-dropdown-${s.id}" hidden>
            <button type="button" class="menu-item-clone" data-id="${s.id}">Clone</button>
            <button type="button" class="menu-item-rename" data-id="${s.id}" data-name="${escapeHtml(s.name)}">Rename</button>
            <button type="button" class="menu-item-delete" data-id="${s.id}" data-name="${escapeHtml(s.name)}">Delete</button>
          </div>
        </div>
      </div>
    `).join('');
  } catch (error) {
    console.error('Failed to load strategies:', error);
    container.innerHTML = '<p class="empty-text error">Could not load strategies — the server was unreachable. Refresh to retry.</p>';
  }
}

function showModalForm(title, fields, onSubmitLabel, onSubmit) {
  // Create overlay
  const overlay = document.createElement('div');
  overlay.className = 'custom-popup-overlay';

  // Create card
  const card = document.createElement('div');
  card.className = 'custom-popup-card';

  // Title
  const tEl = document.createElement('h2');
  tEl.className = 'custom-popup-title';
  tEl.textContent = title;
  card.appendChild(tEl);

  // Body
  const body = document.createElement('div');
  body.className = 'custom-popup-body';

  const inputs = {};
  fields.forEach(f => {
    const fieldWrap = document.createElement('div');
    fieldWrap.className = 'custom-popup-field';

    const label = document.createElement('label');
    label.setAttribute('for', f.id);
    label.textContent = f.label;
    fieldWrap.appendChild(label);

    let input;
    if (f.type === 'textarea') {
      input = document.createElement('textarea');
      input.id = f.id;
      input.placeholder = f.placeholder || '';
      input.value = f.value || '';
    } else {
      input = document.createElement('input');
      input.id = f.id;
      input.type = f.type || 'text';
      input.placeholder = f.placeholder || '';
      input.value = f.value || '';
      input.autocomplete = 'off';
    }
    fieldWrap.appendChild(input);
    body.appendChild(fieldWrap);
    inputs[f.key] = input;
  });
  card.appendChild(body);

  // Actions
  const actions = document.createElement('div');
  actions.className = 'custom-popup-actions';

  const btnCancel = document.createElement('button');
  btnCancel.className = 'btn secondary';
  btnCancel.type = 'button';
  btnCancel.textContent = 'Cancel';
  btnCancel.addEventListener('click', closePopup);
  actions.appendChild(btnCancel);

  const btnSubmit = document.createElement('button');
  btnSubmit.className = 'btn primary';
  btnSubmit.type = 'button';
  btnSubmit.textContent = onSubmitLabel;
  btnSubmit.addEventListener('click', () => {
    const values = {};
    fields.forEach(f => {
      values[f.key] = inputs[f.key].value;
    });
    onSubmit(values);
    closePopup();
  });
  actions.appendChild(btnSubmit);
  card.appendChild(actions);

  overlay.appendChild(card);
  document.body.appendChild(overlay);

  // Auto-focus first input
  if (fields.length > 0) {
    setTimeout(() => {
      const firstInput = document.getElementById(fields[0].id);
      if (firstInput) {
        firstInput.focus();
        if (firstInput.select) firstInput.select();
      }
    }, 50);
  }

  // Handle escape to close, Enter to submit
  function handleKeyDown(e) {
    if (e.key === 'Escape') {
      closePopup();
    } else if (e.key === 'Enter' && e.target.tagName !== 'TEXTAREA') {
      btnSubmit.click();
    }
  }
  document.addEventListener('keydown', handleKeyDown);

  // Close on backdrop click
  overlay.addEventListener('click', (e) => {
    if (e.target === overlay) {
      closePopup();
    }
  });

  function closePopup() {
    document.removeEventListener('keydown', handleKeyDown);
    if (overlay.parentNode) {
      overlay.parentNode.removeChild(overlay);
    }
  }
}

async function createNewStrategy() {
  showModalForm('Create New Strategy', [
    { key: 'name', label: 'Strategy Name', id: 'modal-strat-name', type: 'text', placeholder: 'e.g. Trend Follower', value: '' },
    { key: 'description', label: 'Description (Optional)', id: 'modal-strat-desc', type: 'textarea', placeholder: 'Describe your strategy rules...', value: '' }
  ], 'Create', async (values) => {
    const name = values.name;
    if (!name || !name.trim()) return;
    const description = values.description || '';
    
    // Default AST structure
    const rule_ast = {
      op: 'AND',
      conditions: [
        {
          op: '>',
          left: { field: 'close' },
          right: { indicator: 'SMA', params: { period: 200 } }
        }
      ]
    };

    const settings = {
      initial_capital: 100000,
      position_sizing: 'fixed_pct',
      position_size_value: 10,
      timeframe: '1d',
      stop_loss_pct: null,
      take_profit_pct: null,
      trailing_stop_pct: null,
      max_holding_days: null,
      max_concurrent_positions: 5,
      max_allocation_pct: 20,
      commission_bps: 10,
      slippage_bps: 5,
      tickers: 'AAPL',
      start_date: '2020-01-01',
      end_date: '2023-12-31'
    };

    try {
      const res = await postJson('/api/strategies/', {
        name: name.trim(),
        description: description.trim(),
        rule_ast,
        settings
      });
      showToast('Strategy created successfully!');
      currentStrategy = res;
      await loadStrategies();
      selectStrategy(res.id);
    } catch (error) {
      showSaveError(error);
    }
  });
}

async function selectStrategy(id) {
  // Highlight in list
  document.querySelectorAll('.strategy-list-container .strategy-item').forEach(item => {
    item.classList.toggle('active', Number(item.dataset.id) === id);
  });

  try {
    const res = await fetch(`/api/strategies/${id}`);
    if (!res.ok) throw new Error('Failed to fetch strategy details');
    const strat = await res.json();
    currentStrategy = strat;

    // Show workspace
    document.getElementById('strategy-workspace').removeAttribute('hidden');
    const emptyWs = document.getElementById('strategy-empty-workspace');
    if (emptyWs) emptyWs.style.display = 'none';

    applyStrategyToForm(strat);
  } catch (error) {
    showToast(error.message, 'error');
  }
}

// Populate every settings field + ruleset card from a strategy object.
// Used after loading a saved strategy and after applying an AI proposal.
function applyStrategyToForm(strat) {
  // Set text labels
  document.getElementById('strategy-display-name').textContent = strat.name;
  document.getElementById('strategy-display-desc').textContent = strat.description || 'No description provided.';

    // Set Settings fields
    const s = strat.settings || {};
    document.getElementById('strat-initial-capital').value = s.initial_capital || 100000;
    document.getElementById('strat-sizing-method').value = s.position_sizing || 'fixed_pct';
    document.getElementById('strat-sizing-value').value = s.position_size_value || 10;
    document.getElementById('strat-timeframe').value = s.timeframe || '1d';
    document.getElementById('strat-stop-loss').value = s.stop_loss_pct || '';
    document.getElementById('strat-take-profit').value = s.take_profit_pct || '';
    document.getElementById('strat-trailing-stop').value = s.trailing_stop_pct || '';
    document.getElementById('strat-max-holding').value = s.max_holding_days || '';
    document.getElementById('strat-max-concurrent').value = s.max_concurrent_positions || 5;
    document.getElementById('strat-max-allocation').value = s.max_allocation_pct || 20;
    document.getElementById('strat-commission').value = s.commission_bps || 10;
    document.getElementById('strat-slippage').value = s.slippage_bps || 5;
    document.getElementById('strat-tickers').value = s.tickers || 'AAPL';
    document.getElementById('strat-start-date').value = s.start_date || '2020-01-01';
    document.getElementById('strat-end-date').value = s.end_date || '2023-12-31';

    // Populate Rulesets
    const rules = strat.rule_ast || {};
    let rulesets = rules.rulesets;
    if (!rulesets) {
      // Legacy fallback migration
      const entryRules = rules.entry_rules || (rules.conditions ? rules : { op: 'AND', conditions: [] });
      const exitRules = rules.exit_rules || { op: 'OR', conditions: [] };
      rulesets = [{
        id: 'legacy_default',
        name: 'Default Ruleset',
        action: 'buy',
        entry_rules: entryRules,
        exit_rules: [{
          id: 'legacy_exit',
          name: 'Exit Signal',
          exit_pct: 100,
          rules: exitRules
        }]
      }];
    }

    const wrapper = document.getElementById('rulesets-wrapper');
    if (wrapper) {
      wrapper.innerHTML = '';
      rulesets.forEach(rset => {
        addRulesetCard(rset);
      });
    }

    // Switch to settings tab
    switchWorkspaceTab('rules-settings');

    // Reset results tab; the populate itself must not count as a user edit
    resetResultsTab();
    clearBuilderDirty();
}

// NL-to-AST strategy generation controller
const NL_STAGE_MESSAGES = [
  'Reading your strategy description…',
  'Checking against supported indicators & rules…',
  'Composing entry and exit rules…',
  'Validating the rules in the backtest engine…',
  'Writing the plain-English summary…',
];

function initNLStrategyBox() {
  initAIAssist({
    prefix: 'nl',
    endpoint: '/api/strategies/generate',
    minLength: 10,
    tooShortMsg: 'Describe the strategy in at least 10 characters.',
    stages: NL_STAGE_MESSAGES,
    renderResult: renderNLResult,
  });
  const btnCode = document.getElementById('btn-view-code');
  const btnCopy = document.getElementById('btn-copy-strategy-code');
  const btnClose = document.getElementById('btn-close-strategy-code');
  if (btnCode) btnCode.addEventListener('click', toggleCodeView);
  if (btnCopy) btnCopy.addEventListener('click', copyStrategyCode);
  if (btnClose) btnClose.addEventListener('click', () => {
    document.getElementById('strategy-code-panel').hidden = true;
  });
}

// Feature card for proposed|refused|error. Clarify rounds are handled by
// the shared component before this is called.
function renderNLResult(res) {
  const card = document.getElementById('nl-result');
  const esc = escapeHtml;
  card.hidden = false;
  if (res.status === 'refused') {
    const alts = Object.entries(res.alternatives || {})
      .map(([f, a]) => `<li><b>${esc(f)}</b>: ${esc(a)}</li>`).join('');
    card.innerHTML = `<div class="eyebrow">Not buildable as described</div>
      <p class="ai-result-reason">${esc(res.reason)}</p>
      ${alts ? `<p class="ai-result-list-title">Nearby supported paths:</p><ul class="ai-result-list">${alts}</ul>` : ''}`;
    return;
  }
  if (res.status === 'error') {
    card.innerHTML = `<div class="eyebrow">Generation failed</div>
      <p class="ai-result-reason">${esc(res.reason)}</p>
      <ul class="ai-result-list warn">${(res.warnings || []).map(w => `<li>${esc(w)}</li>`).join('')}</ul>`;
    return;
  }
  // proposed — the human-confirm card; nothing is saved until Apply + Save
  const assumptions = (res.assumptions || []).map(a => `<li>${esc(a)}</li>`).join('');
  const warnings = (res.warnings || []).map(w => `<li>${esc(w)}</li>`).join('');
  card.innerHTML = `
    <div class="eyebrow">AI interpretation — review before applying</div>
    <pre class="ai-result-interpretation">${esc(res.interpretation)}</pre>
    ${assumptions ? `<p class="ai-result-list-title">Assumptions</p><ul class="ai-result-list">${assumptions}</ul>` : ''}
    ${warnings ? `<p class="ai-result-list-title">Warnings</p><ul class="ai-result-list warn">${warnings}</ul>` : ''}
    <div class="ai-result-actions">
      <button type="button" class="btn small primary" id="btn-nl-apply">Apply to Builder</button>
      <button type="button" class="btn small" id="btn-nl-discard">Discard</button>
    </div>`;
  document.getElementById('btn-nl-apply').addEventListener('click', () => applyGeneratedStrategy(res));
  document.getElementById('btn-nl-discard').addEventListener('click', () => {
    card.hidden = true;
    card.innerHTML = '';
  });
}

// Read-only AST -> Python projection of the current builder state.
async function toggleCodeView() {
  const panel = document.getElementById('strategy-code-panel');
  if (!panel.hidden) { panel.hidden = true; return; }
  try {
    const res = await postJson('/api/strategies/code-preview', {
      rule_ast: { rulesets: collectRulesets() },
      settings: collectSettings()
    });
    document.getElementById('strategy-code-view').textContent = res.code;
    panel.hidden = false;
    panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  } catch (error) {
    showToast(error.message, 'error');
  }
}

function copyStrategyCode() {
  const code = document.getElementById('strategy-code-view').textContent;
  navigator.clipboard.writeText(code)
    .then(() => showToast('Code copied to clipboard.', 'success'))
    .catch(() => showToast('Clipboard unavailable.', 'error'));
}

function applyGeneratedStrategy(res) {
  if (!currentStrategy) {
    showToast('Open or create a strategy first.', 'error');
    return;
  }
  currentStrategy.rule_ast = res.rule_ast;
  if (res.settings && Object.keys(res.settings).length) {
    currentStrategy.settings = { ...(currentStrategy.settings || {}), ...res.settings };
  }
  applyStrategyToForm(currentStrategy);
  // The applied proposal IS an unsaved change — but the populate above ends
  // with clearBuilderDirty(), whose suppress guard releases on a timeout.
  // Defer the mark to the next macrotask so it lands after the release.
  setTimeout(markBuilderDirty, 0);
  document.getElementById('nl-result').hidden = true;
  showToast('Applied — review the rulesets and press Save Changes when ready.', 'success');
}

// ── Tabs ──

function initWorkspaceTabs() {
  document.querySelectorAll('#strategy-workspace .workspace-tab').forEach(btn => {
    btn.addEventListener('click', () => {
      switchWorkspaceTab(btn.dataset.tab);
    });
  });
}

function switchWorkspaceTab(tabId) {
  document.querySelectorAll('#strategy-workspace .workspace-tab').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.tab === tabId);
  });
  document.querySelectorAll('#strategy-workspace .tab-pane').forEach(pane => {
    pane.classList.toggle('active', pane.id === `pane-${tabId}`);
  });

  if (tabId === 'historical-runs') {
    loadHistoricalRuns();
  }
}

// ── Composable Rule Builder Rows ──

function populateRulesContainer(containerOrId, ast) {
  const container = typeof containerOrId === 'string' ? document.getElementById(containerOrId) : containerOrId;
  if (!container) return;
  container.innerHTML = '';
  let conditions = [];
  if (ast && Array.isArray(ast.conditions)) {
    conditions = ast.conditions;
  } else if (ast && ast.op) {
    // Bare condition node (valid engine shape — e.g. an AI-proposed
    // entry_rules like {"op":"CROSSOVER",...} with no group wrapper).
    // Render it as a single row; collectRules() re-wraps rows in the
    // container's group operator (AND for entry, OR for exit) on save.
    // Previously this fell through to an empty list and the builder
    // showed — and then saved — no conditions at all.
    conditions = [ast];
  }
  conditions.forEach(cond => {
    addRuleRow(container, cond);
  });
}

function addRuleRow(containerOrId, initialData = null) {
  const container = typeof containerOrId === 'string' ? document.getElementById(containerOrId) : containerOrId;
  if (!container) return;
  const rowId = 'rule-row-' + Math.random().toString(36).substr(2, 9);
  
  const div = document.createElement('div');
  div.className = 'rule-row';
  div.id = rowId;

  // Initial bindings
  const initOp = initialData ? initialData.op : '>';
  const leftData = initialData ? initialData.left : { field: 'close' };
  const rightData = initialData ? initialData.right : { constant: 50 };
  const upperData = initialData ? initialData.upper : null;
  const lowerData = initialData ? initialData.lower : null;

  div.innerHTML = `
    <!-- Left Operand -->
    <div class="operand-block" data-side="left">
      <select class="rule-operand-select select-type">
        <option value="field" ${leftData.field ? 'selected' : ''}>Price Field</option>
        <option value="indicator" ${leftData.indicator ? 'selected' : ''}>Technical Indicator</option>
        <option value="constant" ${leftData.constant !== undefined ? 'selected' : ''}>Constant Number</option>
      </select>
      <div class="operand-params-wrap"></div>
    </div>

    <!-- Comparison Operator -->
    <div>
      <select class="rule-op-select select-operator">
        ${COMPARISON_OPERATORS.map(op => `<option value="${op.value}" ${initOp === op.value ? 'selected' : ''}>${op.text}</option>`).join('')}
      </select>
    </div>

    <!-- Right Operand (or Upper/Lower) -->
    <div class="operand-block" data-side="right">
      <div class="right-standard-wrap">
        <select class="rule-operand-select select-type">
          <option value="field" ${rightData && rightData.field ? 'selected' : ''}>Price Field</option>
          <option value="indicator" ${rightData && rightData.indicator ? 'selected' : ''}>Technical Indicator</option>
          <option value="constant" ${rightData && rightData.constant !== undefined ? 'selected' : ''}>Constant Number</option>
        </select>
        <div class="operand-params-wrap"></div>
      </div>
      <div class="right-between-wrap" style="display:none;">
        <div class="operand-block-inner" data-side="lower">
          <span style="font-size:11px;color:var(--muted)">Lower Limit</span>
          <select class="rule-operand-select select-type">
            <option value="constant" ${lowerData && lowerData.constant !== undefined ? 'selected' : ''}>Constant</option>
            <option value="field" ${lowerData && lowerData.field ? 'selected' : ''}>Field</option>
            <option value="indicator" ${lowerData && lowerData.indicator ? 'selected' : ''}>Indicator</option>
          </select>
          <div class="operand-params-wrap"></div>
        </div>
        <div class="operand-block-inner" data-side="upper" style="margin-top:8px;">
          <span style="font-size:11px;color:var(--muted)">Upper Limit</span>
          <select class="rule-operand-select select-type">
            <option value="constant" ${upperData && upperData.constant !== undefined ? 'selected' : ''}>Constant</option>
            <option value="field" ${upperData && upperData.field ? 'selected' : ''}>Field</option>
            <option value="indicator" ${upperData && upperData.indicator ? 'selected' : ''}>Indicator</option>
          </select>
          <div class="operand-params-wrap"></div>
        </div>
      </div>
    </div>

    <!-- Delete action -->
    <div style="display:flex;align-items:center;justify-content:center;">
      <button type="button" class="rule-delete-btn" title="Remove Condition">✕</button>
    </div>
  `;

  container.appendChild(div);

  // Hook Type Changes
  const selectTypes = div.querySelectorAll('.select-type');
  selectTypes.forEach(sel => {
    sel.addEventListener('change', (e) => {
      const sideBlock = e.target.closest('.operand-block') || e.target.closest('.operand-block-inner');
      renderOperandInputs(sideBlock, e.target.value);
    });
  });

  // Hook Operator changes for BETWEEN vs Standard
  const opSelect = div.querySelector('.select-operator');
  opSelect.addEventListener('change', () => {
    toggleBetweenUI(div);
  });

  // Delete event
  div.querySelector('.rule-delete-btn').addEventListener('click', () => {
    div.remove();
  });

  // Render initial inputs
  const leftBlock = div.querySelector('.operand-block[data-side="left"]');
  renderOperandInputs(leftBlock, leftBlock.querySelector('.select-type').value, leftData);

  const rightStandardBlock = div.querySelector('.right-standard-wrap');
  renderOperandInputs(rightStandardBlock, rightStandardBlock.querySelector('.select-type').value, rightData);

  const lowerInnerBlock = div.querySelector('.operand-block-inner[data-side="lower"]');
  renderOperandInputs(lowerInnerBlock, lowerInnerBlock.querySelector('.select-type').value, lowerData);

  const upperInnerBlock = div.querySelector('.operand-block-inner[data-side="upper"]');
  renderOperandInputs(upperInnerBlock, upperInnerBlock.querySelector('.select-type').value, upperData);

  // Trigger between check
  toggleBetweenUI(div);
}

function toggleBetweenUI(rowEl) {
  const op = rowEl.querySelector('.select-operator').value;
  const standardWrap = rowEl.querySelector('.right-standard-wrap');
  const betweenWrap = rowEl.querySelector('.right-between-wrap');
  if (op === 'BETWEEN') {
    standardWrap.style.display = 'none';
    betweenWrap.style.display = 'block';
  } else {
    standardWrap.style.display = 'block';
    betweenWrap.style.display = 'none';
  }
}

function renderOperandInputs(blockEl, type, existingData = null) {
  const wrap = blockEl.querySelector('.operand-params-wrap');
  if (!wrap) return;
  
  if (type === 'constant') {
    const val = existingData ? (existingData.constant !== undefined ? existingData.constant : 50) : 50;
    wrap.innerHTML = `
      <div class="operand-config">
        <div class="operand-config-row">
          <label>Value</label>
          <input type="number" class="param-constant-val" value="${escapeHtml(val)}" step="any">
        </div>
      </div>
    `;
  } else if (type === 'field') {
    const val = existingData ? (existingData.field || 'close') : 'close';
    wrap.innerHTML = `
      <div class="operand-config">
        <div class="operand-config-row">
          <label>Field</label>
          <select class="param-field-val">
            ${FIELDS.map(f => `<option value="${f}" ${val === f ? 'selected' : ''}>${f}</option>`).join('')}
          </select>
        </div>
      </div>
    `;
  } else if (type === 'indicator') {
    const initInd = existingData ? (existingData.indicator || 'SMA') : 'SMA';
    const initOut = existingData ? (existingData.output || '') : '';
    
    wrap.innerHTML = `
      <div class="operand-config">
        <div class="operand-config-row">
          <label>Indicator</label>
          <select class="param-indicator-name select-ind-name">
            ${indicatorOptionsHTML}
          </select>
        </div>
        <div class="ind-params-inputs-wrap"></div>
        <div class="ind-output-select-wrap" style="display:none;"></div>
      </div>
    `;

    const indSel = wrap.querySelector('.select-ind-name');
    indSel.value = initInd;
    
    indSel.addEventListener('change', () => {
      renderIndicatorParams(wrap, indSel.value);
    });

    renderIndicatorParams(wrap, initInd, existingData ? existingData.params : null, initOut);
  }
}

function renderIndicatorParams(wrapEl, indName, existingParams = null, selectedOutput = '') {
  const paramsWrap = wrapEl.querySelector('.ind-params-inputs-wrap');
  const outWrap = wrapEl.querySelector('.ind-output-select-wrap');
  
  const meta = INDICATOR_METADATA[indName] || { params: { period: 14 } };
  const schema = meta.params || {};

  let html = '';
  Object.keys(schema).forEach(pKey => {
    let defaultVal = schema[pKey];
    let val = existingParams && existingParams[pKey] !== undefined ? existingParams[pKey] : defaultVal;
    
    if (pKey === 'source') {
      html += `
        <div class="operand-config-row" style="margin-top:4px;">
          <label>${pKey}</label>
          <select class="ind-param-input" data-param="${pKey}">
            ${FIELDS.map(f => `<option value="${f}" ${val === f ? 'selected' : ''}>${f}</option>`).join('')}
          </select>
        </div>
      `;
    } else {
      const step = typeof defaultVal === 'number' ? (Number.isInteger(defaultVal) ? '1' : '0.01') : 'any';
      const type = typeof defaultVal === 'number' ? 'number' : 'text';
      html += `
        <div class="operand-config-row" style="margin-top:4px;">
          <label>${pKey}</label>
          <input type="${type}" class="ind-param-input" data-param="${pKey}" value="${escapeHtml(val)}" step="${step}">
        </div>
      `;
    }
  });
  paramsWrap.innerHTML = html;

  // Render Multi-output select if available
  if (meta.outputs) {
    outWrap.style.display = 'block';
    outWrap.innerHTML = `
      <div class="operand-config-row" style="margin-top:4px;">
        <label>Output Line</label>
        <select class="ind-output-select">
          ${meta.outputs.map(out => `<option value="${out}" ${selectedOutput === out ? 'selected' : ''}>${out}</option>`).join('')}
        </select>
      </div>
    `;
  } else {
    outWrap.style.display = 'none';
    outWrap.innerHTML = '';
  }
}

// ── Collect Rules back to AST dictionary ──

function collectRules(containerOrId) {
  const container = typeof containerOrId === 'string' ? document.getElementById(containerOrId) : containerOrId;
  if (!container) return { op: 'AND', conditions: [] };
  const rows = container.querySelectorAll('.rule-row');
  const conditions = [];

  rows.forEach(row => {
    const op = row.querySelector('.select-operator').value;
    const leftNode = collectOperand(row.querySelector('.operand-block[data-side="left"]'));
    
    if (op === 'BETWEEN') {
      const lowerNode = collectOperand(row.querySelector('.operand-block-inner[data-side="lower"]'));
      const upperNode = collectOperand(row.querySelector('.operand-block-inner[data-side="upper"]'));
      conditions.push({
        op,
        left: leftNode,
        value: leftNode,
        lower: lowerNode,
        upper: upperNode
      });
    } else {
      const rightNode = collectOperand(row.querySelector('.right-standard-wrap'));
      conditions.push({
        op,
        left: leftNode,
        right: rightNode
      });
    }
  });

  // If container is entry conditions we want AND logic, otherwise exit rules we use OR logic
  const isEntry = typeof containerOrId === 'string' ? containerOrId.includes('entry') : container.classList.contains('entry-conditions-container');
  return {
    op: isEntry ? 'AND' : 'OR',
    conditions
  };
}

function collectOperand(blockEl) {
  const type = blockEl.querySelector('.select-type').value;
  if (type === 'constant') {
    return { constant: Number(blockEl.querySelector('.param-constant-val').value) };
  }
  if (type === 'field') {
    return { field: blockEl.querySelector('.param-field-val').value };
  }
  if (type === 'indicator') {
    const indName = blockEl.querySelector('.param-indicator-name').value;
    const params = {};
    blockEl.querySelectorAll('.ind-param-input').forEach(input => {
      const pName = input.dataset.param;
      const isNum = input.type === 'number';
      params[pName] = isNum ? Number(input.value) : input.value;
    });
    
    const outputSel = blockEl.querySelector('.ind-output-select');
    const output = outputSel ? outputSel.value : undefined;
    
    return {
      indicator: indName,
      params,
      output
    };
  }
  return null;
}

// Unsaved-changes indicator
// Any input/change inside the strategy form or any structural ruleset change
// marks the builder dirty; a successful save or loading a strategy clears it.
// bfSuppressDirty guards the programmatic populate in applyStrategyToForm —
// the MutationObserver fires async, so the flag is released on a timeout.
let bfSuppressDirty = false;

function markBuilderDirty() {
  if (bfSuppressDirty) return;
  const el = document.getElementById('bf-unsaved');
  if (el) el.hidden = false;
}

function clearBuilderDirty() {
  bfSuppressDirty = true;
  const el = document.getElementById('bf-unsaved');
  if (el) el.hidden = true;
  setTimeout(() => { bfSuppressDirty = false; }, 0);
}

// ── Workspace Form Actions ──

function initFormActions() {
  const btnAddRuleset = document.getElementById('btn-add-ruleset');
  if (btnAddRuleset) {
    btnAddRuleset.addEventListener('click', () => {
      const newRuleset = {
        id: 'ruleset_' + Math.random().toString(36).substr(2, 9),
        name: 'Ruleset ' + (document.querySelectorAll('.ruleset-card').length + 1),
        action: 'buy',
        entry_rules: { op: 'AND', conditions: [] },
        exit_rules: [
          {
            id: 'exit_' + Math.random().toString(36).substr(2, 9),
            name: 'Exit 1',
            exit_pct: 100,
            rules: { op: 'OR', conditions: [] }
          }
        ]
      };
      addRulesetCard(newRuleset);
    });
  }

  document.getElementById('btn-save-strategy').addEventListener('click', saveStrategyChanges);
  document.getElementById('btn-run-backtest').addEventListener('click', triggerBacktest);
  document.getElementById('btn-cancel-backtest').addEventListener('click', cancelBacktestJob);

  // Unsaved-changes tracking: capture-phase input/change covers every field,
  // select, and checkbox in the form (including dynamically added rule rows);
  // the observer covers structural ruleset edits (add/remove rows & blocks).
  const bfForm = document.getElementById('strategy-form');
  bfForm.addEventListener('input', markBuilderDirty, true);
  bfForm.addEventListener('change', markBuilderDirty, true);
  new MutationObserver(markBuilderDirty).observe(
    document.getElementById('rulesets-wrapper'), { childList: true, subtree: true });

  // Exports
  document.getElementById('btn-export-csv').addEventListener('click', () => exportResults('csv'));
  document.getElementById('btn-export-json').addEventListener('click', () => exportResults('json'));

  // Sort History by Date Click
  const thRunDate = document.getElementById('th-run-date');
  if (thRunDate) {
    thRunDate.addEventListener('click', () => {
      historySortOrder = historySortOrder === 'desc' ? 'asc' : 'desc';
      renderHistoryTable();
    });
  }
}

async function saveStrategyChanges() {
  if (!currentStrategy) return false;
  const settings = collectSettings();
  const rulesets = collectRulesets();
  const rule_ast = { rulesets };

  try {
    const data = await putJson(`/api/strategies/${currentStrategy.id}`, {
      name: currentStrategy.name,
      description: currentStrategy.description,
      rule_ast,
      settings,
      is_public: currentStrategy.is_public || 0
    });
    showToast('Changes saved successfully!');
    currentStrategy = data;
    clearBuilderDirty();
    loadStrategies();
    return true;
  } catch (error) {
    showSaveError(error);
    return false;
  }
}

function collectSettings() {
  return {
    initial_capital: Number(document.getElementById('strat-initial-capital').value),
    position_sizing: document.getElementById('strat-sizing-method').value,
    position_size_value: Number(document.getElementById('strat-sizing-value').value),
    timeframe: document.getElementById('strat-timeframe').value,
    stop_loss_pct: document.getElementById('strat-stop-loss').value ? Number(document.getElementById('strat-stop-loss').value) : null,
    take_profit_pct: document.getElementById('strat-take-profit').value ? Number(document.getElementById('strat-take-profit').value) : null,
    trailing_stop_pct: document.getElementById('strat-trailing-stop').value ? Number(document.getElementById('strat-trailing-stop').value) : null,
    max_holding_days: document.getElementById('strat-max-holding').value ? Number(document.getElementById('strat-max-holding').value) : null,
    max_concurrent_positions: Number(document.getElementById('strat-max-concurrent').value),
    max_allocation_pct: Number(document.getElementById('strat-max-allocation').value),
    commission_bps: Number(document.getElementById('strat-commission').value),
    slippage_bps: Number(document.getElementById('strat-slippage').value),
    // The tickers field is a resizable textarea — newlines the user types
    // for readability are folded back into the comma list the engine expects.
    tickers: document.getElementById('strat-tickers').value.replace(/\s*\n\s*/g, ','),
    start_date: document.getElementById('strat-start-date').value,
    end_date: document.getElementById('strat-end-date').value
  };
}

async function cloneStrategyById(id) {
  try {
    const res = await fetch(`/api/strategies/${id}/clone`, { method: 'POST' });
    if (!res.ok) throw await errorFromResponse(res, 'Failed to clone strategy');
    const strat = await res.json();
    showToast('Strategy cloned!');
    currentStrategy = strat;
    await loadStrategies();
    selectStrategy(strat.id);
  } catch (error) {
    showSaveError(error);
  }
}

async function renameStrategyById(id, oldName) {
  showModalForm('Rename Strategy', [
    { key: 'name', label: 'New Strategy Name', id: 'modal-rename-name', type: 'text', placeholder: 'Strategy Name', value: oldName }
  ], 'Rename', async (values) => {
    const newName = values.name;
    if (!newName) return;
    const trimmed = newName.trim();
    if (!trimmed) {
      showToast('Strategy name cannot be empty', 'error');
      return;
    }
    try {
      const fetchRes = await fetch(`/api/strategies/${id}`);
      if (!fetchRes.ok) throw new Error('Failed to fetch strategy details');
      const strat = await fetchRes.json();
      
      const updateRes = await fetch(`/api/strategies/${id}`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          name: trimmed,
          description: strat.description,
          rule_ast: strat.rule_ast,
          settings: strat.settings
        })
      });
      if (!updateRes.ok) throw await errorFromResponse(updateRes, 'Failed to rename strategy');
      showToast('Strategy renamed.');
      if (currentStrategy && currentStrategy.id === id) {
        currentStrategy.name = trimmed;
        document.getElementById('strategy-display-name').textContent = trimmed;
      }
      await loadStrategies();
    } catch (error) {
      showSaveError(error);
    }
  });
}

async function deleteStrategyById(id, name) {
  if (!confirm(`Are you sure you want to permanently delete the strategy "${name}"?`)) return;
  try {
    const res = await fetch(`/api/strategies/${id}`, {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
    if (!res.ok) throw new Error('Failed to delete strategy');
    showToast('Strategy deleted.');
    if (currentStrategy && currentStrategy.id === id) {
      currentStrategy = null;
      document.getElementById('strategy-workspace').setAttribute('hidden', '');
      const emptyWs = document.getElementById('strategy-empty-workspace');
      if (emptyWs) emptyWs.style.display = 'flex';
    }
    await loadStrategies();
  } catch (error) {
    showToast(error.message, 'error');
  }
}

// ── Backtest Job Polling & Results Rendering ──

let currentJobId = null;

async function triggerBacktest() {
  if (!currentStrategy) return;
  
  // Auto-save changes first; abort if the save failed (e.g. invalid rule set)
  const saved = await saveStrategyChanges();
  if (!saved) return;

  const settings = currentStrategy.settings;
  const tickers = settings.tickers.split(',').map(t => t.trim()).filter(Boolean);

  if (tickers.length === 0) {
    showToast('Tickers field cannot be empty.', 'error');
    return;
  }

  // Switch to results tab & reset
  switchWorkspaceTab('backtest-results');
  document.getElementById('backtest-progress-container').removeAttribute('hidden');
  document.getElementById('backtest-results-wrap').setAttribute('hidden', '');
  document.getElementById('backtest-empty-state').style.display = 'none';

  updateProgressBar('Queueing job...', 0);

  try {
    const payload = {
      strategy_id: currentStrategy.id,
      tickers: tickers,
      start_date: settings.start_date,
      end_date: settings.end_date,
      timeframe: settings.timeframe
    };
    const fastPreview = document.getElementById('strat-fast-preview');
    if (fastPreview && fastPreview.checked) payload.executor = 'vectorized';

    const response = await postJson('/api/backtests/', payload);
    
    currentJobId = response.job_id;
    const runId = response.run_id;

    // Show cancel button
    document.getElementById('btn-cancel-backtest').removeAttribute('hidden');

    // Start polling
    startPollingJob(currentJobId, runId);
  } catch (error) {
    document.getElementById('backtest-progress-container').setAttribute('hidden', '');
    document.getElementById('backtest-empty-state').style.display = 'block';
    showToast(error.message, 'error');
  }
}

function updateProgressBar(status, pct) {
  document.getElementById('backtest-progress-status').textContent = status;
  document.getElementById('backtest-progress-pct').textContent = `${pct}%`;
  document.getElementById('backtest-progress-fill').style.width = `${pct}%`;
}

function cancelBacktestJob() {
  if (activeBacktestInterval) {
    clearInterval(activeBacktestInterval);
    activeBacktestInterval = null;
  }
  currentJobId = null;
  document.getElementById('backtest-progress-container').setAttribute('hidden', '');
  document.getElementById('backtest-empty-state').style.display = 'block';
  showToast('Backtest run cancelled.', 'info');
}

function startPollingJob(jobId, runId) {
  if (activeBacktestInterval) clearInterval(activeBacktestInterval);

  activeBacktestInterval = setInterval(async () => {
    if (!currentJobId || currentJobId !== jobId) {
      clearInterval(activeBacktestInterval);
      return;
    }
    try {
      const res = await fetch(`/api/backtests/jobs/${jobId}`);
      if (!res.ok) throw new Error('Failed to query job status');
      const data = await res.json();
      
      const pct = data.progress || 0;
      updateProgressBar(data.status || 'Running...', pct);

      if (data.status === 'completed') {
        clearInterval(activeBacktestInterval);
        document.getElementById('backtest-progress-container').setAttribute('hidden', '');
        loadBacktestResults(runId);
      } else if (data.status === 'failed') {
        clearInterval(activeBacktestInterval);
        document.getElementById('btn-cancel-backtest').setAttribute('hidden', '');
        updateProgressBar('Failed', 100);
        showToast(data.error || 'Backtest execution failed.', 'error');
      }
    } catch (err) {
      clearInterval(activeBacktestInterval);
      showToast(err.message, 'error');
    }
  }, 1000);
}

async function loadBacktestResults(runId) {
  try {
    const res = await fetch(`/api/backtests/results/${runId}`);
    if (!res.ok) throw new Error('Failed to load results');
    const data = await res.json();
    
    // Store current run ID for exports
    document.getElementById('backtest-results-wrap').dataset.runId = runId;

    // Show wrap
    document.getElementById('backtest-results-wrap').removeAttribute('hidden');
    document.getElementById('backtest-empty-state').style.display = 'none';

    // Renders
    renderKpis(data.metrics);
    renderRobustness(data.metrics);
    renderPlotlyChart(data.equity_curve, data.metrics);
    renderHeatmap(data.metrics.monthly_returns || []);
    renderAuditLogs(data.warnings || [], data.error_message);
    renderTradesTable(data.trade_log || []);

    showToast('Backtest run completed successfully!', 'success');
  } catch (error) {
    showToast(error.message, 'error');
  }
}

function renderKpis(m) {
  const cap = m.initial_capital || 100000;
  const final = m.final_equity || cap;
  
  document.getElementById('backtest-kpi-return').textContent = `${m.total_return_pct >= 0 ? '+' : ''}${m.total_return_pct}%`;
  document.getElementById('backtest-kpi-final-equity').textContent = `Final Equity: $${final.toLocaleString()}`;
  document.getElementById('backtest-kpi-cagr').textContent = `${m.cagr}%`;
  document.getElementById('backtest-kpi-sharpe').textContent = m.sharpe_ratio;
  document.getElementById('backtest-kpi-maxdd').textContent = `${m.max_drawdown_pct}%`;
  document.getElementById('backtest-kpi-sortino').textContent = m.sortino_ratio;
  document.getElementById('backtest-kpi-calmar').textContent = m.calmar_ratio;
  document.getElementById('backtest-kpi-winrate').textContent = `${m.win_rate_pct}%`;
  document.getElementById('backtest-kpi-profitfactor').textContent = m.profit_factor;
  // Fidelity badge: which executor produced this result
  const badge = m.executor === 'vectorized' ? ' · ⚡ fast preview' : ' · ✓ verified';
  document.getElementById('backtest-kpi-trades').textContent = `Trades: ${m.total_trades}${badge}`;
}

function renderRobustness(m) {
  const card = document.getElementById('backtest-robustness-card');
  const box = document.getElementById('backtest-robustness');
  const r = m && m.robustness;
  if (!card || !box || !r) { if (card) card.hidden = true; return; }
  card.hidden = false;

  const chips = [];
  if (r.psr != null) chips.push(`PSR ${(r.psr * 100).toFixed(1)}%`);
  if (r.deflated_sharpe != null) chips.push(`Deflated Sharpe ${(r.deflated_sharpe * 100).toFixed(1)}%`);
  chips.push(`${r.trials} trial${r.trials === 1 ? '' : 's'}`);
  if (r.top10_win_concentration != null) chips.push(`Top-10 wins ${(r.top10_win_concentration * 100).toFixed(0)}%`);
  if (r.cost_sensitivity && r.cost_sensitivity.delta_pct_of_capital != null) {
    chips.push(`2x costs: ${r.cost_sensitivity.delta_pct_of_capital}% of capital`);
  }
  if (r.benchmark_buy_hold) chips.push(`Buy & hold ${r.benchmark_buy_hold.total_return_pct}%`);
  if (r.random_entry_baseline) chips.push(`Random entries ${r.random_entry_baseline.total_return_pct}%`);

  const verdicts = (r.verdicts || []).map(v => `<li>${escapeHtml(v)}</li>`).join('');
  box.innerHTML = `
    <div style="display:flex;flex-wrap:wrap;gap:6px;margin:8px 0;">
      ${chips.map(c => `<span style="font-size:11px;padding:3px 8px;border:1px solid var(--muted, #9ca3af);border-radius:10px;">${escapeHtml(c)}</span>`).join('')}
    </div>
    ${verdicts ? `<ul style="margin:4px 0 0 16px;font-size:12px;">${verdicts}</ul>`
               : `<p style="font-size:12px;">No robustness red flags detected on this run.</p>`}`;
}

function renderPlotlyChart(curve, metrics) {
  const xs = curve.map(c => c.date);
  const ys = curve.map(c => c.equity);
  const cashes = curve.map(c => c.cash);

  const traceEquity = {
    x: xs,
    y: ys,
    mode: 'lines',
    name: 'Total Equity',
    line: { color: '#2563eb', width: 2.5 }
  };

  const traceCash = {
    x: xs,
    y: cashes,
    mode: 'lines',
    name: 'Cash Balance',
    line: { color: '#8880ff', width: 1.5, dash: 'dash' }
  };

  const layout = {
    paper_bgcolor: 'rgba(0,0,0,0)',
    plot_bgcolor: 'rgba(0,0,0,0)',
    font: { family: 'Inter, sans-serif', color: '#a1a1aa' },
    margin: { l: 48, r: 14, t: 22, b: 34 },
    hovermode: 'x unified',
    xaxis: {
      gridcolor: '#3f3f46',
      zeroline: false
    },
    yaxis: {
      gridcolor: '#3f3f46',
      zeroline: false
    },
    legend: { orientation: 'h', y: 1.1 }
  };

  // Benchmark-honesty overlay: cost-matched buy & hold when available
  const traces = [traceEquity, traceCash];
  const bh = metrics && metrics.robustness && metrics.robustness.benchmark_buy_hold;
  if (bh && bh.series) {
    traces.push({
      x: curve.map(c => c.date),
      y: bh.series,
      mode: 'lines',
      name: 'Benchmark Buy & Hold (cost-matched)',
      line: { color: '#9ca3af', width: 1.5, dash: 'dot' }
    });
  }
  Plotly.newPlot('backtest-chart', traces, layout, { responsive: true, displayModeBar: false });
}

function renderHeatmap(monthly) {
  const container = document.getElementById('backtest-heatmap-grid');
  container.innerHTML = '';
  
  if (monthly.length === 0) {
    container.innerHTML = '<p class="empty-text">No heatmap data available.</p>';
    return;
  }

  // Extract years
  const years = [...new Set(monthly.map(m => m.month.split('-')[0]))].sort();
  const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  // Table structure
  let html = '<table><thead><tr><th>Year</th>';
  months.forEach(m => html += `<th>${m}</th>`);
  html += '<th>YTD</th></tr></thead><tbody>';

  years.forEach(yr => {
    html += `<tr><td class="mono font-bold">${yr}</td>`;
    let ytd = 0;
    
    for (let i = 1; i <= 12; i++) {
      const mStr = i.toString().padStart(2, '0');
      const mKey = `${yr}-${mStr}`;
      const match = monthly.find(m => m.month === mKey);
      
      if (match) {
        const val = match.return_pct;
        ytd += val;
        const cls = val > 0 ? 'positive' : val < 0 ? 'negative' : 'empty';
        html += `<td class="heatmap-cell ${cls} mono">${val > 0 ? '+' : ''}${val}%</td>`;
      } else {
        html += `<td class="heatmap-cell empty mono">-</td>`;
      }
    }
    const ytdCls = ytd > 0 ? 'positive' : ytd < 0 ? 'negative' : 'empty';
    html += `<td class="heatmap-cell ${ytdCls} mono font-bold" style="border-left: 1px dashed var(--line-2);">${ytd > 0 ? '+' : ''}${ytd.toFixed(2)}%</td></tr>`;
  });

  html += '</tbody></table>';
  container.innerHTML = html;
}

function renderAuditLogs(warnings, errorMsg) {
  const container = document.getElementById('backtest-audit-log');
  container.innerHTML = '';
  let html = '';
  
  if (errorMsg) {
    html += `<div class="audit-item error"><span>[ERROR]</span> <span>${escapeHtml(errorMsg)}</span></div>`;
  }
  
  if (warnings.length > 0) {
    warnings.forEach(w => {
      html += `<div class="audit-item warning"><span>[WARN]</span> <span>${escapeHtml(w)}</span></div>`;
    });
  }

  if (!errorMsg && warnings.length === 0) {
    html += `<div class="audit-item success"><span>[INFO]</span> <span>No anomalies detected. Backtest run is statistically clean.</span></div>`;
  }

  container.innerHTML = html;
}

function renderTradesTable(trades) {
  const body = document.getElementById('backtest-trade-body');
  body.innerHTML = '';

  if (trades.length === 0) {
    body.innerHTML = '<tr><td colspan="10" style="text-align:center;">No trades executed.</td></tr>';
    return;
  }

  body.innerHTML = trades.map(t => {
    const pnlCls = t.pnl > 0 ? 'positive' : t.pnl < 0 ? 'negative' : '';
    return `
      <tr>
        <td class="mono font-bold">${escapeHtml(t.ticker)}</td>
        <td class="mono">${t.entry_date}</td>
        <td class="mono">${t.exit_date}</td>
        <td class="mono">$${t.entry_price.toFixed(2)}</td>
        <td class="mono">$${t.exit_price.toFixed(2)}</td>
        <td class="mono">${t.shares}</td>
        <td class="mono ${pnlCls}">$${t.pnl.toLocaleString()}</td>
        <td class="mono ${pnlCls}">${t.pnl_pct > 0 ? '+' : ''}${t.pnl_pct}%</td>
        <td class="mono">${t.duration_days} bars</td>
        <td><span class="badge ${t.exit_reason}">${t.exit_reason}</span></td>
      </tr>
    `;
  }).join('');
}

// ── Run History ──

let historySortOrder = 'desc'; // 'desc' or 'asc'
let currentHistoryRuns = []; // holds fetched runs

function formatRunDate(isoString) {
  if (!isoString) return '-';
  try {
    const m = isoString.match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})/);
    if (m) {
      return `${m[1]} | ${m[2]}`;
    }
    const date = new Date(isoString);
    if (isNaN(date.getTime())) return isoString;
    const yyyy = date.getFullYear();
    const mm = String(date.getMonth() + 1).padStart(2, '0');
    const dd = String(date.getDate()).padStart(2, '0');
    const hh = String(date.getHours()).padStart(2, '0');
    const min = String(date.getMinutes()).padStart(2, '0');
    const ss = String(date.getSeconds()).padStart(2, '0');
    return `${yyyy}-${mm}-${dd} | ${hh}:${min}:${ss}`;
  } catch (e) {
    return isoString;
  }
}

function renderHistoryTable() {
  const container = document.getElementById('runs-history-body');
  if (!container) return;

  // Sort currentHistoryRuns
  const sorted = [...currentHistoryRuns].sort((a, b) => {
    const dA = new Date(a.created_at).getTime() || 0;
    const dB = new Date(b.created_at).getTime() || 0;
    return historySortOrder === 'desc' ? dB - dA : dA - dB;
  });

  // Update sort icon
  const icon = document.getElementById('sort-direction-icon');
  if (icon) {
    icon.textContent = historySortOrder === 'desc' ? ' ↓' : ' ↑';
  }

  container.innerHTML = sorted.map(r => {
    const m = r.metrics || {};
    const ret = m.total_return_pct !== undefined ? `${m.total_return_pct}%` : '-';
    const maxdd = m.max_drawdown_pct !== undefined ? `${m.max_drawdown_pct}%` : '-';
    const sharpe = m.sharpe_ratio !== undefined ? m.sharpe_ratio : '-';
    const winrate = m.win_rate_pct !== undefined ? `${m.win_rate_pct}%` : '-';
    const numTrades = m.total_trades !== undefined ? m.total_trades : '-';

    const retCls = m.total_return_pct > 0 ? 'positive' : m.total_return_pct < 0 ? 'negative' : '';

    return `
      <tr>
        <td class="mono">${formatRunDate(r.created_at)}</td>
        <td class="mono">${escapeHtml(r.tickers.join(', '))}</td>
        <td class="mono">${escapeHtml(r.timeframe)}</td>
        <td class="mono ${retCls}">${ret}</td>
        <td class="mono negative">${maxdd}</td>
        <td class="mono">${sharpe}</td>
        <td class="mono">${winrate}</td>
        <td class="mono">${numTrades}</td>
        <td><span class="badge ${r.status}">${r.status}</span></td>
        <td>
          ${r.status === 'completed' ? `<button class="btn small btn-view-run" data-run-id="${r.id}">View Results</button>` : ''}
        </td>
      </tr>
    `;
  }).join('');

  container.querySelectorAll('.btn-view-run').forEach(btn => {
    btn.addEventListener('click', () => {
      switchWorkspaceTab('backtest-results');
      loadBacktestResults(Number(btn.dataset.runId));
    });
  });
}

async function loadHistoricalRuns() {
  if (!currentStrategy) return;
  const tableWrap = document.getElementById('runs-table-wrap');
  const emptyState = document.getElementById('runs-empty-state');
  
  try {
    const res = await fetch(`/api/backtests/history?strategy_id=${currentStrategy.id}`);
    if (!res.ok) throw new Error('Failed to fetch runs');
    const data = await res.json();
    currentHistoryRuns = data.runs || [];
    
    if (currentHistoryRuns.length === 0) {
      tableWrap.setAttribute('hidden', '');
      emptyState.style.display = 'block';
      return;
    }

    emptyState.style.display = 'none';
    tableWrap.removeAttribute('hidden');

    renderHistoryTable();
  } catch (error) {
    showToast(error.message, 'error');
  }
}

// ── Export Results ──

function exportResults(format) {
  const runId = document.getElementById('backtest-results-wrap').dataset.runId;
  if (!runId) return;
  
  // Simple link redirect to download
  window.open(`/api/backtests/results/${runId}/export?format=${format}`, '_blank');
}

// ── Reset ──

function resetResultsTab() {
  document.getElementById('backtest-progress-container').setAttribute('hidden', '');
  document.getElementById('backtest-results-wrap').setAttribute('hidden', '');
  document.getElementById('backtest-empty-state').style.display = 'block';
}

// ── Helpers ──

// escapeHtml() is defined in common.js (loaded before this file). The copy that
// used to live here declared a second global of the same name on index.html.

// ── Save error surfacing ──

// Show a failed save via the standard toast. API 400s may carry a details
// array of validation messages (e.g. invalid rule set) — surface them too.
function showSaveError(error) {
  const details = Array.isArray(error && error.details) ? error.details.filter(Boolean) : [];
  const summary = (error && error.message) || 'Failed to save strategy.';
  if (details.length === 0) {
    showToast(summary, 'error');
    return;
  }
  const MAX_SHOWN = 3;
  const shown = details.slice(0, MAX_SHOWN).join(' • ');
  const extra = details.length > MAX_SHOWN ? ` (+${details.length - MAX_SHOWN} more)` : '';
  showToast(`${summary} ${shown}${extra}`, 'error');
}

// Build an Error from a non-2xx Response, carrying error/details when present.
async function errorFromResponse(res, fallbackMessage) {
  const err = new Error(fallbackMessage);
  try {
    const body = await res.json();
    if (body && body.error) err.message = body.error;
    if (body && Array.isArray(body.details)) err.details = body.details;
  } catch (e) { /* non-JSON body — keep the fallback message */ }
  return err;
}

// ── Multi-Ruleset UI Helpers ──

function addRulesetCard(rset) {
  const wrapper = document.getElementById('rulesets-wrapper');
  if (!wrapper) return;

  const card = document.createElement('div');
  card.className = 'card ruleset-card';
  card.dataset.id = rset.id;
  card.style.marginTop = '14px';

  card.innerHTML = `
    <div class="rset-head">
      <span class="ruleset-title">${escapeHtml(rset.name)}</span>
      <span class="bf-chip">All conditions must match</span>
      <label class="rset-action">
        <span>Action</span>
        <select class="ruleset-action-select">
          <option value="buy" ${rset.action === 'buy' ? 'selected' : ''}>Buy (Long)</option>
          <option value="sell" ${rset.action === 'sell' ? 'selected' : ''}>Sell Short</option>
        </select>
      </label>
      <span class="rset-head-actions">
        <button type="button" class="rset-icon-btn btn-rename-ruleset" title="Rename ruleset">✎</button>
        <button type="button" class="rset-icon-btn rset-danger btn-delete-ruleset" title="Remove ruleset">✕</button>
      </span>
    </div>

    <div class="rset-cols">
      <!-- Entry Conditions Section: one collapsible block (all rows are
           AND-combined, so a ruleset has exactly one entry block) -->
      <div class="rset-col">
        <h4>Entry conditions</h4>
        <div class="entry-block-card">
          <div class="entry-block-head">
            <span class="entry-block-title">Entry signal</span>
            <span class="entry-block-note" title="Position size comes from Portfolio &amp; Sizing — the engine has no per-entry size.">size from Portfolio &amp; Sizing</span>
            <span class="entry-block-actions">
              <button type="button" class="entry-collapse-btn" aria-expanded="true" title="Collapse conditions">
                <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="4 6 8 10 12 6"/></svg>
              </button>
            </span>
          </div>
          <div class="entry-block-body">
            <div class="rules-container entry-conditions-container">
              <!-- Dynamic entry conditions rows go here -->
            </div>
            <button type="button" class="add-cond btn-add-entry-cond">+ Add entry condition</button>
          </div>
        </div>
      </div>

      <!-- Exit Conditions Section -->
      <div class="rset-col">
        <h4>Exit conditions — exit if any match</h4>
        <div class="exit-blocks-list-container">
          <!-- List of exit rule blocks -->
        </div>
        <button type="button" class="add-cond btn-add-exit-block">+ Add exit condition</button>
      </div>
    </div>
  `;

  wrapper.appendChild(card);

  // Collapse toggle for the entry block (same interaction as exit blocks)
  const entryCollapseBtn = card.querySelector('.entry-collapse-btn');
  entryCollapseBtn.addEventListener('click', () => {
    const collapsed = card.querySelector('.entry-block-card').classList.toggle('collapsed');
    entryCollapseBtn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    entryCollapseBtn.title = collapsed ? 'Expand conditions' : 'Collapse conditions';
  });

  // Hook Rename Ruleset Button
  card.querySelector('.btn-rename-ruleset').addEventListener('click', () => {
    showModalForm('Rename Ruleset', [
      { key: 'name', label: 'Ruleset Name', id: 'modal-ruleset-name', type: 'text', placeholder: 'e.g. Trend Follower', value: rset.name }
    ], 'Rename', (values) => {
      if (values.name && values.name.trim()) {
        rset.name = values.name.trim();
        card.querySelector('.ruleset-title').textContent = rset.name;
      }
    });
  });

  // Hook Delete Ruleset Button
  card.querySelector('.btn-delete-ruleset').addEventListener('click', () => {
    if (confirm(`Remove ruleset "${rset.name}"?`)) {
      card.remove();
    }
  });

  // Populate Entry Conditions Container
  const entryContainer = card.querySelector('.entry-conditions-container');
  populateRulesContainer(entryContainer, rset.entry_rules);

  // Hook Add Entry Condition Button
  card.querySelector('.btn-add-entry-cond').addEventListener('click', () => {
    addRuleRow(entryContainer);
  });

  // Populate Exit Conditions Blocks
  const exitBlocksContainer = card.querySelector('.exit-blocks-list-container');
  const exitRulesList = rset.exit_rules || [];
  exitRulesList.forEach(erule => {
    addExitBlockElement(exitBlocksContainer, erule);
  });

  // Hook Add Exit Block Button
  card.querySelector('.btn-add-exit-block').addEventListener('click', () => {
    const newExitRule = {
      id: 'exit_' + Math.random().toString(36).substr(2, 9),
      name: 'Exit ' + (exitBlocksContainer.querySelectorAll('.exit-block-card').length + 1),
      exit_pct: 100,
      rules: { op: 'OR', conditions: [] }
    };
    addExitBlockElement(exitBlocksContainer, newExitRule);
  });
}

function addExitBlockElement(container, erule) {
  const block = document.createElement('div');
  block.className = 'exit-block-card';
  block.dataset.id = erule.id;

  block.innerHTML = `
    <div class="exit-block-head">
      <input type="text" class="exit-block-name" value="${escapeHtml(erule.name)}" placeholder="Exit name (e.g. Scale 70%)">
      <label class="exit-size">
        <span>Exit size</span>
        <input type="number" class="exit-block-pct" value="${erule.exit_pct}" min="1" max="100">%
      </label>
      <span class="exit-block-actions">
        <button type="button" class="exit-collapse-btn" aria-expanded="true" title="Collapse conditions">
          <svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="4 6 8 10 12 6"/></svg>
        </button>
        <button type="button" class="rule-delete-btn btn-delete-exit-block" title="Remove Exit Block">✕</button>
      </span>
    </div>
    <div class="exit-block-body">
      <div class="rules-container exit-conditions-container">
        <!-- Dynamic exit conditions rows go here -->
      </div>
      <button type="button" class="add-cond btn-add-exit-cond">+ Add condition</button>
    </div>
  `;

  container.appendChild(block);

  // Collapse toggle: hide the condition rows, keep the header visible
  const collapseBtn = block.querySelector('.exit-collapse-btn');
  collapseBtn.addEventListener('click', () => {
    const collapsed = block.classList.toggle('collapsed');
    collapseBtn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    collapseBtn.title = collapsed ? 'Expand conditions' : 'Collapse conditions';
  });

  // Hook Delete Exit Block Button
  block.querySelector('.btn-delete-exit-block').addEventListener('click', () => {
    block.remove();
  });

  // Populate Exit Block Conditions
  const condContainer = block.querySelector('.exit-conditions-container');
  populateRulesContainer(condContainer, erule.rules);

  // Hook Add Condition Button
  block.querySelector('.btn-add-exit-cond').addEventListener('click', () => {
    addRuleRow(condContainer);
  });
}

function collectRulesets() {
  const wrapper = document.getElementById('rulesets-wrapper');
  if (!wrapper) return [];

  const rulesetCards = wrapper.querySelectorAll('.ruleset-card');
  const rulesets = [];

  rulesetCards.forEach(card => {
    const id = card.dataset.id;
    const name = card.querySelector('.ruleset-title').textContent;
    const action = card.querySelector('.ruleset-action-select').value;
    
    // Collect Entry conditions
    const entryContainer = card.querySelector('.entry-conditions-container');
    const entry_rules = collectRules(entryContainer);

    // Collect Exit conditions blocks
    const exitBlocks = card.querySelectorAll('.exit-block-card');
    const exit_rules = [];

    exitBlocks.forEach(block => {
      const exitId = block.dataset.id;
      const exitName = block.querySelector('.exit-block-name').value || 'Exit';
      const exitPct = Number(block.querySelector('.exit-block-pct').value) || 100;
      
      const condContainer = block.querySelector('.exit-conditions-container');
      const rules = collectRules(condContainer);

      exit_rules.push({
        id: exitId,
        name: exitName,
        exit_pct: exitPct,
        rules: rules
      });
    });

    rulesets.push({
      id,
      name,
      action,
      entry_rules,
      exit_rules
    });
  });

  return rulesets;
}
