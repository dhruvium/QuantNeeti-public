const pageMeta = {
  dashboard: ['Dashboard', 'Live OHLC data, simulation metrics, and forecast distribution.'],
  watchlist: ['Watchlist', 'Track and monitor your favourite instruments in real-time.'],
  research: ['Research', 'Equity underwriting: scorecards, implied growth, and compare for US-listed stocks.'],
  pricing: ['Pricing Lab', 'Option and model pricing.'],
  risk: ['Risk Studio', 'VaR, CVaR, stress tests, and scenario tables.'],
  timeseries: ['Time Series', 'Statistical diagnostics calculated on your price history.'],
  strategies: ['Backtesting', 'Backtest expectancy and equity path on historical data.'],
  portfolio: ['Portfolio', 'Transaction ledger, performance, factors, risk, and rebalancing.'],
  news: ['News', 'Decoupled multi-source financial news terminal.'],
  macro: ['Macro Economics', 'Institutional macro terminal: indicators, calendar, bonds, credit.'],
  chart: ['Chart Grid', 'Live multi-chart crypto terminal, streamed in real time.'],
};

// Topbar ? icon → external Knowledge Base section
const screenHelpUrl = {
  dashboard: 'https://www.quantneeti.com/knowledge-base/dashboard',
  watchlist: 'https://www.quantneeti.com/knowledge-base/watchlist',
  research: 'https://www.quantneeti.com/knowledge-base/research',
  pricing: 'https://www.quantneeti.com/knowledge-base/pricing-lab',
  timeseries: 'https://www.quantneeti.com/knowledge-base/time-series',
  strategies: 'https://www.quantneeti.com/knowledge-base/backtesting',
  portfolio: 'https://www.quantneeti.com/knowledge-base/portfolio',
  news: 'https://www.quantneeti.com/knowledge-base/news',
  macro: 'https://www.quantneeti.com/knowledge-base/macro',
  chart: 'https://www.quantneeti.com/knowledge-base/charts',
};

const pricingModels = {
  vanilla: [
    { key: 'black-scholes', name: 'Black-Scholes', desc: 'Closed-form pricing for European calls and puts.', fields: [['Spot', 100], ['Strike', 105], ['Rate', 0.03], ['Vol', 0.25], ['Maturity', 1.0], ['Option', 'Call'], ['Div yield', 0.0]] },
    { key: 'black', name: 'Black model', desc: 'Forward-style option pricing for futures or rates.', fields: [['Forward', 100], ['Strike', 102], ['Rate', 0.03], ['Vol', 0.22], ['Maturity', 1.0], ['Option', 'Call']] },
  ],
  lattice: [
    { key: 'binomial', name: 'Binomial tree', desc: 'Recombining lattice for European or American options.', fields: [['Spot', 100], ['Strike', 100], ['Rate', 0.03], ['Vol', 0.25], ['Maturity', 1.0], ['Steps', 50], ['Option', 'Call'], ['Style', 'American'], ['Div yield', 0.0]] },
    { key: 'trinomial', name: 'Trinomial tree', desc: 'Three-branch lattice for European or American options.', fields: [['Spot', 100], ['Strike', 100], ['Rate', 0.03], ['Vol', 0.25], ['Maturity', 1.0], ['Steps', 50], ['Option', 'Call'], ['Style', 'American'], ['Div yield', 0.0]] },
  ],
  advanced: [
    { key: 'heston', name: 'Heston stochastic vol', desc: 'Stochastic-variance model with mean reversion and vol-of-vol.', fields: [['Spot', 100], ['Strike', 100], ['Rate', 0.03], ['Maturity', 1.0], ['V0', 0.04], ['Kappa', 1.5], ['Theta', 0.04], ['Xi', 0.3], ['Rho', -0.7], ['Option', 'Call'], ['Div yield', 0.0]] },
    { key: 'merton', name: 'Merton jump-diffusion', desc: 'Diffusion plus Poisson jumps for crash risk and short-tenor skew.', fields: [['Spot', 100], ['Strike', 100], ['Rate', 0.03], ['Vol', 0.22], ['Maturity', 1.0], ['Jump lambda', 0.5], ['Jump mu', -0.04], ['Jump sigma', 0.2], ['Option', 'Call'], ['Div yield', 0.0]] },
    { key: 'rates', name: 'Rates / term structure', desc: 'Interest-rate term structure and zero-coupon curve modeling.', fields: [['Short rate', 0.03], ['Mean rev', 0.8], ['Long run', 0.04], ['Vol', 0.015], ['Tenor', 5], ['Curve pts', 20]] },
  ],
};

let currentPricingCat = 'vanilla';
let currentPricingModel = pricingModels.vanilla[0];
let currentTS = 'arima';
let currentMarket = { ticker: '', exchange: '', currentPrice: null, lastDate: null };
let authMode = 'login';
let activeUser = null;
window.getUserStorageKey = function getUserStorageKey(baseKey) {
  if (activeUser) {
    const userScope = activeUser.username || activeUser.email;
    if (userScope) {
      return `${baseKey}_${userScope}`;
    }
  }
  return baseKey;
};
let isApplyingSettings = false;
let pendingSecuritySetup = false;  // true when user just signed up but hasn't set security questions
let allowedPricingModels = new Set();  // models the current plan has access to
let pricingCooldown = false;  // 3-second cooldown on Run pricing button
let userCredits = { purchased_credits: 0 };

const selectFieldOptions = {
  Option: ['Call', 'Put'],
  Style: ['American', 'European'],
};

const debouncedSaveSettings = debounce(saveAppSettings, 650);
const debouncedSyncLookbackChart = debounce((val) => {
  const bars = Number(val);
  if (bars >= 10 && window.TVChartEngine && typeof window.TVChartEngine.setVisibleBars === 'function') {
    window.TVChartEngine.setVisibleBars(bars);
  }
}, 250);

// ── Auth UI helpers ──

function setAuthState(user) {
  if (!user) {
    activeUser = { username: 'local', email: 'local@localhost', theme: 'dark', plan: 'unlimited' };
  } else {
    activeUser = user;
  }
  const accountLabel = document.getElementById('account-label');
  if (accountLabel) {
    accountLabel.textContent = 'Local Workspace';
  }
  const openAuthBtn = document.getElementById('open-auth');
  if (openAuthBtn) openAuthBtn.hidden = true;
  const logoutBtn = document.getElementById('logout');
  if (logoutBtn) logoutBtn.hidden = true;
  const settingsBtn = document.getElementById('open-settings');
  if (settingsBtn) settingsBtn.hidden = false;

  if (activeUser.theme) {
    applyTheme();
  }
  applyPlanRestrictions(activeUser);
}

async function fetchCredits() {
  try {
    const data = await getJson('/api/credits');
    userCredits = data;
    updateCreditDisplay();
  } catch (e) { /* silent fail */ }
}

function updateCreditDisplay() {
  const valEl = document.getElementById('popover-credits-val');
  if (valEl) {
    valEl.textContent = (userCredits.purchased_credits || 0).toLocaleString();
  }
}

function handleCreditError(errorData) {
  document.querySelectorAll('.credit-error-modal').forEach(m => m.remove());
  const msg = errorData?.message || errorData?.error || 'Request could not be completed.';
  if (typeof showToast === 'function') {
    showToast(msg, 'error');
  }
}

function handleFairUseError(errorData) {
  const msg = errorData?.message || errorData?.error || 'Daily fair-use compute limit reached. Resets at 00:00 UTC.';
  if (typeof showToast === 'function') {
    showToast(msg, 'info');
  }
}

let currentPlanLimits = null;
// Exposed for sibling scripts (tv-grid-engine): a top-level `let` does NOT
// attach to window, so cross-module readers must go through this getter.
window.getPlanLimits = () => currentPlanLimits;

function applyPlanRestrictions(user) {
  if (!user) {
    currentPlanLimits = null;
    greyOutSection('risk', true);
    greyOutSection('strategies', true);
    greyOutSection('timeseries', true);
    greyOutSection('news', true);
    return;
  }
  // Fetch pricing data to determine restrictions
  fetch('/api/pricing').then(r => r.json()).then(data => {
    const limits = data.limits || {};
    currentPlanLimits = limits;
    // Chart grid re-gates its cell count when the plan loads/changes.
    try { window.TVGridEngine && window.TVGridEngine.applyPlanLimits(); } catch (e) { /* not booted yet */ }
    greyOutSection('risk', limits.risk_refreshes === 0);
    greyOutSection('strategies', limits.strategy_refreshes === 0);
    greyOutSection('timeseries', limits.timeseries_refreshes === 0);
    greyOutSection('news', limits.news_enabled === false);
    try { greyOutPricingModels(limits.pricing_models || []); } catch (e) {}
    // Re-run to show/hide banners for the current active screen
    const screen = document.querySelector('.nav-btn.active')?.dataset.screen;
    if (screen) activateScreen(screen);
  }).catch(() => {
    currentPlanLimits = null;
    greyOutSection('risk', true);
    greyOutSection('strategies', true);
    greyOutSection('timeseries', true);
    greyOutSection('news', true);
    const screen = document.querySelector('.nav-btn.active')?.dataset.screen;
    if (screen) activateScreen(screen);
  });
}

function greyOutPricingModels(allowedModels) {
  try {
    if (!Array.isArray(allowedModels) || allowedModels.length === 0) return;
    const allowed = new Set(allowedModels);
    allowedPricingModels = allowed;  // store globally

    // Remove old pricing banners
    document.querySelectorAll('.upgrade-banner[data-owner^="pricing-"]').forEach(b => b.remove());

    // Pre-create upgrade banners for ALL restricted models in configuration
    Object.values(pricingModels).forEach(catModels => {
      catModels.forEach(model => {
        if (!allowed.has(model.key)) {
          const ownerKey = 'pricing-' + model.key;
          if (!document.querySelector(`.upgrade-banner[data-owner="${ownerKey}"]`)) {
            const banner = document.createElement('div');
            banner.className = 'upgrade-banner';
            banner.dataset.owner = ownerKey;
            banner.style.display = 'none';
            banner.innerHTML = '<div><strong>Upgrade to access ' + escapeHtml(model.name) + '</strong><p>Your current plan doesn\'t include this model.</p></div><a href="/pricing" class="btn primary" style="text-decoration:none;">Upgrade</a>';
            document.body.appendChild(banner);
          }
        }
      });
    });

    if (currentPricingModel && !allowed.has(currentPricingModel.key)) {
      const firstAllowed = (pricingModels.vanilla || []).find(m => allowed.has(m.key)) || pricingModels.vanilla[0];
      if (firstAllowed) {
        currentPricingCat = 'vanilla';
        currentPricingModel = firstAllowed;
      }
    }

    // Force complete refresh of pricing selector tabs, list cards, and detail pane
    renderPricingTabs();
    renderPricingList();
    renderPricingDetail();
  } catch (e) {
    // Silently fail — don't block the dashboard
  }
}

function greyOutSection(sectionId, grey) {
  const section = document.getElementById(sectionId);
  if (!section) return;
  if (grey) {
    section.classList.add('greyed-out');
    // Clear all metric values to "-"
    section.querySelectorAll('.metric .value').forEach(el => { el.textContent = '-'; });
    section.querySelectorAll('table tbody').forEach(el => { el.innerHTML = '<tr><td colspan="4" style="text-align:center;color:var(--muted);">—</td></tr>'; });
    section.querySelectorAll('.chart').forEach(el => { if (!el.querySelector('.upgrade-banner')) el.innerHTML = ''; });
    if (!section.querySelector('.upgrade-banner')) {
      const banner = document.createElement('div');
      banner.className = 'upgrade-banner';
      banner.dataset.owner = sectionId;
      banner.style.display = 'none';
      const sectionLabel = sectionId === 'risk' ? 'Risk Studio'
        : sectionId === 'strategies' ? 'Strategies'
        : sectionId === 'news' ? 'News'
        : 'Time Series';
      banner.innerHTML = `<div><strong>Upgrade to access ${sectionLabel}</strong><p>Your current plan doesn't include this section.</p></div><a href="/pricing" class="btn primary" style="text-decoration:none;">Upgrade</a>`;
      document.body.appendChild(banner);
    }
  } else {
    section.classList.remove('greyed-out');
    const banner = document.querySelector(`.upgrade-banner[data-owner="${sectionId}"]`);
    if (banner) banner.remove();
  }
}

// ── HTML escaping utility (XSS prevention) ──

// escapeHtml() is defined in common.js (loaded before this file). It used to be
// declared here as well as in strategies.js — both global, so the later script
// silently won and this file's version was dead.

// ── Toast notifications ──

const toastQueue = [];
const MAX_TOASTS = 3;

function showToast(message, type = 'success', action = null) {
  const existing = toastQueue.find(t => t.dataset?.msg === message);
  if (existing) return;

  while (toastQueue.length >= MAX_TOASTS) {
    const oldest = toastQueue.shift();
    dismissToast(oldest, true);
  }
  const icons = { success: '✓', error: '✕', info: 'i' };
  const toast = document.createElement('div');
  toast.className = 'toast';
  toast.dataset.msg = message;
  const safeType = escapeHtml(type);
  const safeMessage = escapeHtml(message);
  let actionHtml = '';
  if (action && action.href && action.label) {
    actionHtml = ` <a href="${escapeHtml(action.href)}" class="toast-action" style="color:var(--cyan);text-decoration:underline;margin-left:8px;font-weight:600;">${escapeHtml(action.label)}</a>`;
  }
  toast.innerHTML = `<div class="toast-body"><span class="toast-icon ${safeType}">${icons[type] || icons.info}</span><span class="toast-message">${safeMessage}${actionHtml}</span></div><div class="toast-bar"></div>`;
  const container = document.getElementById('toast-container');
  if (container) {
    container.appendChild(toast);
    toastQueue.push(toast);
  }

  const duration = action ? 5000 : 3000;
  const bar = toast.querySelector('.toast-bar');
  if (bar && action) bar.style.animationDuration = `${duration}ms`;

  const timer = setTimeout(() => dismissToast(toast), duration);
  toast._timer = timer;
}

function dismissToast(toast, instant = false) {
  if (toast._dismissed) return;
  toast._dismissed = true;
  clearTimeout(toast._timer);
  const idx = toastQueue.indexOf(toast);
  if (idx > -1) toastQueue.splice(idx, 1);
  if (instant) { toast.remove(); return; }
  toast.classList.add('removing');
  toast.addEventListener('animationend', () => toast.remove(), { once: true });
}

function openSettings(section = 'account') {
  document.getElementById('settings-panel').hidden = false;
  document.querySelectorAll('.settings-nav-btn').forEach(b => b.classList.toggle('active', b.dataset.section === section));
  document.querySelectorAll('.settings-section').forEach(s => s.classList.toggle('active', s.id === `settings-${section}`));
  if (activeUser) {
    document.getElementById('set-first-name').value = activeUser.first_name || '';
    document.getElementById('set-last-name').value = activeUser.last_name || '';
    const addr = activeUser.address || {};
    document.getElementById('set-addr-line1').value = addr.line1 || '';
    document.getElementById('set-addr-line2').value = addr.line2 || '';
    document.getElementById('set-addr-postal').value = addr.postal || '';
    document.getElementById('set-addr-district').value = addr.district || '';
    document.getElementById('set-addr-city').value = addr.city || '';
    document.getElementById('set-addr-country').value = addr.country || '';
    const setThemeEl = document.getElementById('set-theme');
    if (setThemeEl) setThemeEl.value = activeUser.theme || 'dark';
  }
  // Load plan and usage when those sections open
  if (section === 'myplan' || section === 'myusage') loadPlanAndUsage();
  if (section === 'security') loadSecurityStatus();
}

function closeSettings() {
  document.getElementById('settings-panel').hidden = true;
  ['set-old-password', 'set-new-password-1', 'set-new-password-2', 'delete-confirm-password'].forEach(id => {
    const el = document.getElementById(id); if (el) el.value = '';
  });
  ['set-account-error', 'set-privacy-error', 'set-pref-error', 'set-data-error'].forEach(id => {
    const el = document.getElementById(id); if (el) el.hidden = true;
  });
}

function switchSettingsSection(section) {
  document.querySelectorAll('.settings-nav-btn').forEach(b => b.classList.toggle('active', b.dataset.section === section));
  document.querySelectorAll('.settings-section').forEach(s => s.classList.toggle('active', s.id === `settings-${section}`));
  if (section === 'myplan' || section === 'myusage') loadPlanAndUsage();
  if (section === 'security') loadSecurityStatus();
}

let currentPlanData = null;

async function loadPlanAndUsage() {
  try {
    const data = await getJson('/api/pricing');
    currentPlanData = data;
    renderMyPlan(data);
    if (data.credits) {
      userCredits = data.credits;
      updateCreditDisplay();
    }
    loadBillingHistory();
    // My Usage
    const limits = data.limits || {};
    const usage = data.usage || {};
    const grid = document.getElementById('settings-usage-grid');
    const creditBal = (data.credits && data.credits.purchased_credits) || 0;
    const items = [
      { key: 'dashboard_refreshes', label: 'Dashboard refreshes (fair-use)' },
      { key: 'strategy_refreshes', label: 'Backtests & strategy runs' },
      { key: 'risk_refreshes', label: 'Portfolio risk runs' },
      { key: 'timeseries_refreshes', label: 'Time series runs' },
      { key: 'pricing_refreshes', label: 'Options pricing calculations' },
      { key: 'watchlist_symbols', label: 'Watchlist symbols' },
    ];
    grid.innerHTML = `
      <div class="settings-usage-item">
        <div>
          <div class="label">${'AI Credit Balance'}</div>
          <div class="value">${Number(creditBal).toLocaleString()}</div>
        </div>
      </div>
    ` + items.map(item => {
      const used = usage[item.key] || 0;
      const max = limits[item.key] || 0;
      const pct = max > 0 ? Math.min(100, (used / max) * 100) : 0;
      return `<div class="settings-usage-item">
        <div>
          <div class="label">${item.label}</div>
          <div class="value">${used} / ${max > 999 ? '∞' : max}</div>
          ${max > 0 && max < 999 ? `<div class="settings-usage-bar"><div class="settings-usage-bar-fill" style="width:${pct}%"></div></div>` : ''}
        </div>
      </div>`;
    }).join('');
  } catch (e) { /* silently fail */ }
}

function formatDate(iso) {
  if (!iso) return '';
  // Backend timestamps are naive UTC — parse as UTC to avoid local-time drift
  const hasZone = /Z$|[+-]\d\d:\d\d$/.test(String(iso));
  const d = new Date(hasZone ? iso : iso + 'Z');
  if (isNaN(d.getTime())) return String(iso);
  return d.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' });
}

function renderMyPlan(data) {
  const plan = String(data.plan || 'free').toLowerCase();
  const planNameEl = document.getElementById('plan-name');
  const subsEnabled = data.subscriptions_enabled === true;
  if (planNameEl) {
    if (plan === 'unlimited') {
      planNameEl.textContent = 'Unlimited (Admin)';
    } else if (!subsEnabled) {
      planNameEl.textContent = 'Free Quant Core + AI Credits';
    } else {
      planNameEl.textContent = plan.charAt(0).toUpperCase() + plan.slice(1);
    }
  }

  const interval = data.billing_interval === 'annual' ? 'annual' : 'monthly';
  const cancelPending = !!data.cancel_at_period_end;
  const isPaid = plan === 'pro' || plan === 'elite';
  const prices = (data.plan_prices && data.plan_prices[plan]) || {};
  const price = interval === 'annual' ? prices.annual : prices.monthly;
  const creditBal = (data.credits && data.credits.purchased_credits) || 0;

  const infoEl = document.getElementById('plan-billing-info');
  if (infoEl) {
    let text = `All quant tools free with daily caps · AI credit balance: ${Number(creditBal).toLocaleString()}`;
    if (plan === 'unlimited') {
      text = 'Admin-managed unlimited access';
    } else if (isPaid) {
      const priceLabel = (typeof price === 'number' && price > 0)
        ? `$${price}/` + (interval === 'annual' ? 'year' : 'month')
        : (interval === 'annual' ? 'Billed annually' : 'Billed monthly');
      const date = data.plan_expiry ? formatDate(data.plan_expiry) : '';
      if (cancelPending && date) {
        text = `Legacy ${priceLabel} · ${'Access until {date}'.replace('{date}', date)}`;
      } else if (date) {
        text = `Legacy ${priceLabel} · ${'Renews {date}'.replace('{date}', date)}`;
      } else {
        text = `Legacy ${priceLabel}`;
      }
    }
    infoEl.textContent = text;
  }

  const manageBtn = document.getElementById('manage-billing-btn');
  const cancelBtn = document.getElementById('cancel-subscription-btn');
  const resumeBtn = document.getElementById('resume-subscription-btn');
  const endingBanner = document.getElementById('plan-ending-banner');
  const endingDate = document.getElementById('plan-ending-date');

  // "Manage billing" (Stripe Customer Portal) is only meaningful when the user
  // actually has a Stripe billing profile — hide it for legacy/manual plans.
  if (manageBtn) manageBtn.hidden = !(isPaid && data.manage_billing_available === true);
  if (cancelBtn) cancelBtn.hidden = !(isPaid && !cancelPending);
  if (resumeBtn) resumeBtn.hidden = !(isPaid && cancelPending);
  if (endingBanner && endingDate) {
    if (isPaid && cancelPending && data.plan_expiry) {
      endingDate.textContent = formatDate(data.plan_expiry);
      endingBanner.hidden = false;
    } else {
      endingBanner.hidden = true;
    }
  }
}

// ==================== BILLING HISTORY (SETTINGS) ====================
async function loadBillingHistory() {
  const box = document.getElementById('billing-history');
  if (!box) return;
  try {
    const data = await getJson('/api/billing/history');
    const payments = Array.isArray(data.payments) ? data.payments : [];
    if (!payments.length) {
      box.innerHTML = '<div style="color: var(--muted); font-size: 11.5px;">No payments yet.</div>';
      return;
    }
    box.innerHTML = payments.map(p => `
      <div class="settings-card" style="align-items:center;">
        <div>
          <strong>${escapeHtml(p.item)}</strong>
          <p>${[p.date, p.invoice_number ? 'Invoice ' + escapeHtml(p.invoice_number) : '', escapeHtml(p.card || '')].filter(Boolean).join(' · ')}</p>
        </div>
        <div style="display:flex; align-items:center; gap:10px;">
          <span style="font-weight:700;">${escapeHtml(p.amount)}</span>
          ${p.invoice_url ? `<a class="btn small" href="${escapeHtml(p.invoice_url)}" target="_blank" rel="noopener" style="text-decoration:none;">Invoice</a>` : ''}
        </div>
      </div>`).join('');
  } catch (e) {
    box.innerHTML = '<div style="color: var(--muted); font-size: 11.5px;">Billing history unavailable.</div>';
  }
}

// ==================== CANCEL / RESUME SUBSCRIPTION (SETTINGS) ====================
function openCancelSubscriptionModal() {
  const data = currentPlanData || {};
  const plan = String(data.plan || 'free').toLowerCase();
  const planLabel = plan.charAt(0).toUpperCase() + plan.slice(1);
  const expiry = data.plan_expiry ? formatDate(data.plan_expiry) : 'the end of your current billing period';

  const title = document.getElementById('cancel-sub-title');
  const summary = document.getElementById('cancel-sub-summary');
  const consequences = document.getElementById('cancel-sub-consequences');
  const err = document.getElementById('cancel-sub-error');

  if (title) title.textContent = 'Cancel {plan} subscription?'.replace('{plan}', planLabel);
  if (summary) {
    summary.innerHTML = 'Your <strong>{plan}</strong> access continues until <strong>{expiry}</strong>. After that you\'ll move to the free plan — no charge after that date.'.replace('{plan}', planLabel).replace('{expiry}', expiry);
  }
  if (consequences) {
    consequences.innerHTML = [
      `<li>${'You keep full access until the end of your billing period.'}</li>`,
      `<li>${'Your saved research, portfolios, and watchlists stay intact.'}</li>`,
      `<li>${'Purchased credits remain yours and never expire.'}</li>`,
      `<li>${'You can resume your subscription any time before it ends.'}</li>`,
    ].join('');
  }
  if (err) err.hidden = true;
  document.getElementById('cancel-sub-backdrop').hidden = false;
}

function closeCancelSubscriptionModal() {
  document.getElementById('cancel-sub-backdrop').hidden = true;
}

async function confirmCancellation() {
  const confirmBtn = document.getElementById('confirm-cancel-btn');
  const err = document.getElementById('cancel-sub-error');
  if (!confirmBtn) return;
  if (err) err.hidden = true;
  confirmBtn.disabled = true;
  const prev = confirmBtn.textContent;
  confirmBtn.textContent = 'Cancelling...';
  try {
    await postJson('/api/stripe/cancel-subscription', {});
    showToast('Your subscription has been cancelled.', 'success');
    closeCancelSubscriptionModal();
    loadPlanAndUsage();
  } catch (e) {
    if (err) { err.textContent = e.message || 'Failed to cancel subscription.'; err.hidden = false; }
  } finally {
    confirmBtn.disabled = false;
    confirmBtn.textContent = prev;
  }
}

async function resumeSubscription() {
  const btn = document.getElementById('resume-subscription-btn');
  if (!btn) return;
  btn.disabled = true;
  const prev = btn.textContent;
  btn.textContent = 'Resuming...';
  try {
    await postJson('/api/stripe/reactivate-subscription', {});
    showToast('Your subscription has been resumed.', 'success');
    loadPlanAndUsage();
  } catch (e) {
    showToast(e.message || 'Failed to resume subscription.', 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = prev;
  }
}

async function openBillingPortal() {
  const btn = document.getElementById('manage-billing-btn');
  if (!btn) return;
  btn.disabled = true;
  const prev = btn.textContent;
  btn.textContent = 'Opening...';
  try {
    const data = await postJson('/api/stripe/customer-portal', {});
    if (data.url) window.location.href = data.url;
  } catch (e) {
    showToast(e.message && !e.message.includes('No Stripe billing profile')
      ? e.message
      : 'Billing management is available for Stripe-managed subscriptions. Contact support for assistance.', 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = prev;
  }
}

// ==================== TWO-FACTOR AUTH (SETTINGS) ====================
let securityStatus = null;
let twoFaModalAction = null; // email_enable|email_disable|totp_setup|totp_disable|recovery_regenerate

async function loadSecurityStatus() {
  const err = document.getElementById('set-2fa-error');
  if (err) err.hidden = true;
  try {
    securityStatus = await getJson('/api/account/security');
    const emailBtn = document.getElementById('set-2fa-email-btn');
    const totpBtn = document.getElementById('set-2fa-totp-btn');
    if (emailBtn) emailBtn.textContent = securityStatus.email_2fa_enabled ? 'Disable' : 'Enable';
    if (totpBtn) totpBtn.textContent = securityStatus.totp_enabled ? 'Disable' : 'Set up';
    const recoveryCard = document.getElementById('set-2fa-recovery-card');
    if (recoveryCard) {
      recoveryCard.hidden = !securityStatus.recovery_codes_created;
      const statusEl = document.getElementById('set-2fa-recovery-status');
      if (statusEl) statusEl.textContent = securityStatus.recovery_ack ? 'Generated — saved' : 'Generated — save these now!';
    }
    const devicesCard = document.getElementById('set-2fa-devices-card');
    if (devicesCard) {
      devicesCard.hidden = (securityStatus.devices || []).length === 0;
      const dstatus = document.getElementById('set-2fa-devices-status');
      if (dstatus) {
        const n = (securityStatus.devices || []).length;
        dstatus.textContent = (n === 1 ? '{n} device trusted' : '{n} device(s) trusted').replace('{n}', n);
      }
    }
  } catch (e) {
    if (err) { err.textContent = 'Could not load 2FA status.'; err.hidden = false; }
  }
}

function open2FaModal(action) {
  twoFaModalAction = action;
  const title = document.getElementById('set-2fa-modal-title');
  const hint1 = document.getElementById('set-2fa-step1-hint');
  const codeWrap = document.getElementById('set-2fa-step1-code-wrap');
  const qrWrap = document.getElementById('set-2fa-qr-wrap');

  document.getElementById('set-2fa-modal').hidden = false;
  document.getElementById('set-2fa-modal-error').hidden = true;
  document.getElementById('set-2fa-step1').style.display = 'flex';
  document.getElementById('set-2fa-step2').style.display = 'none';
  document.getElementById('set-2fa-password').value = '';
  document.getElementById('set-2fa-code').value = '';
  document.getElementById('set-2fa-code-2').value = '';
  if (qrWrap) qrWrap.style.display = 'none';
  document.getElementById('set-2fa-step1-next').textContent = 'Continue';

  if (action === 'email_enable') {
    title.textContent = 'Enable Email OTP';
    hint1.textContent = "Enter your password, then we'll email you a 6-digit code to confirm.";
    codeWrap.style.display = 'none';
  } else if (action === 'email_disable') {
    title.textContent = 'Disable Email OTP';
    hint1.textContent = 'Enter your password and a current 2FA code to confirm.';
    codeWrap.style.display = 'flex';
    document.getElementById('set-2fa-send-code-btn').style.display = 'inline-flex';
  } else if (action === 'totp_setup') {
    title.textContent = 'Set up Authenticator App';
    hint1.textContent = 'Enter your password to generate a QR code.';
    codeWrap.style.display = 'none';
  } else if (action === 'totp_disable') {
    title.textContent = 'Disable Authenticator App';
    hint1.textContent = 'Enter your password and a current 2FA code to confirm.';
    codeWrap.style.display = 'flex';
    document.getElementById('set-2fa-send-code-btn').style.display = 'inline-flex';
  } else if (action === 'recovery_regenerate') {
    title.textContent = 'Regenerate Recovery Codes';
    hint1.textContent = 'Enter your password and a current 2FA code to confirm.';
    codeWrap.style.display = 'flex';
    document.getElementById('set-2fa-send-code-btn').style.display = 'inline-flex';
  }
  document.getElementById('set-2fa-password').focus();
}

function close2FaModal() {
  document.getElementById('set-2fa-modal').hidden = true;
}

async function set2FaSendCode() {
  const err = document.getElementById('set-2fa-modal-error');
  err.hidden = true;
  const password = document.getElementById('set-2fa-password').value;
  try {
    await postJson('/api/account/2fa/email/send-code', { password });
    showToast('Code sent to your email', 'success');
  } catch (e) {
    err.textContent = e.message; err.hidden = false;
  }
}

async function set2FaStep1Next() {
  const err = document.getElementById('set-2fa-modal-error');
  err.hidden = true;
  const password = document.getElementById('set-2fa-password').value;
  const code = document.getElementById('set-2fa-code').value.trim();
  const action = twoFaModalAction;

  if (action === 'email_enable') {
    try {
      await postJson('/api/account/2fa/email/send-code', { password });
      showToast('Code sent to your email', 'success');
      go2FaStep2('Enter the 6-digit code we emailed you.');
    } catch (e) { err.textContent = e.message; err.hidden = false; }
    return;
  }
  if (action === 'totp_setup') {
    let data;
    try {
      data = await postJson('/api/account/2fa/totp/setup', { password });
    } catch (e) { err.textContent = e.message; err.hidden = false; return; }
    const qr = document.getElementById('set-2fa-qr');
    const qrWrap = document.getElementById('set-2fa-qr-wrap');
    if (qr) qr.src = data.qr || '';
    if (qrWrap) qrWrap.style.display = 'block';
    go2FaStep2('Scan the QR with your authenticator app, then enter the 6-digit code.');
    return;
  }
  if (action === 'email_disable' || action === 'totp_disable' || action === 'recovery_regenerate') {
    if (!code) { err.textContent = 'Enter the 6-digit code.'; err.hidden = false; return; }
    try {
      if (action === 'email_disable') {
        await postJson('/api/account/2fa/email/disable', { password, code });
      } else if (action === 'totp_disable') {
        await postJson('/api/account/2fa/totp/disable', { password, code });
      } else {
        const data = await postJson('/api/account/2fa/recovery/regenerate', { password, code });
        close2FaModal();
        openRecoveryModal(data.recovery_codes || []);
        return;
      }
      close2FaModal();
      showToast('Two-factor authentication updated', 'success');
      loadSecurityStatus();
    } catch (e) { err.textContent = e.message; err.hidden = false; }
  }
}

function go2FaStep2(hint) {
  document.getElementById('set-2fa-step1').style.display = 'none';
  document.getElementById('set-2fa-step2').style.display = 'flex';
  document.getElementById('set-2fa-step2-hint').textContent = hint;
  const codeInput = document.getElementById('set-2fa-code-2');
  if (codeInput) codeInput.focus();
}

async function set2FaStep2Confirm() {
  const err = document.getElementById('set-2fa-modal-error');
  err.hidden = true;
  const code = document.getElementById('set-2fa-code-2').value.trim();
  const action = twoFaModalAction;
  if (code.length !== 6) { err.textContent = 'Enter the full 6-digit code.'; err.hidden = false; return; }
  try {
    if (action === 'email_enable') {
      const data = await postJson('/api/account/2fa/email/enable', { code });
      close2FaModal();
      showToast('Email OTP enabled', 'success');
      if (data.recovery_codes && data.recovery_codes.length) openRecoveryModal(data.recovery_codes);
    } else if (action === 'totp_setup') {
      const data = await postJson('/api/account/2fa/totp/enable', { code });
      close2FaModal();
      showToast('Authenticator app enabled', 'success');
      if (data.recovery_codes && data.recovery_codes.length) openRecoveryModal(data.recovery_codes);
    }
    loadSecurityStatus();
  } catch (e) { err.textContent = e.message; err.hidden = false; }
}

function openRecoveryModal(codes) {
  const list = document.getElementById('set-2fa-recovery-list');
  if (list) list.innerHTML = codes.map(c => `<div>${c}</div>`).join('');
  document.getElementById('set-2fa-recovery-modal').hidden = false;
}

async function closeRecoveryModal() {
  document.getElementById('set-2fa-recovery-modal').hidden = true;
  try { await postJson('/api/account/2fa/recovery/ack', {}); } catch (e) { /* non-fatal */ }
  loadSecurityStatus();
}

async function set2FaRevokeAll() {
  try {
    await postJson('/api/account/devices/revoke', { all: true });
    showToast('All trusted devices revoked', 'success');
    loadSecurityStatus();
  } catch (e) {
    const err = document.getElementById('set-2fa-error');
    if (err) { err.textContent = e.message; err.hidden = false; }
  }
}

async function saveAccountSettings() {
  const err = document.getElementById('set-account-error');
  err.hidden = true;
  try {
    const accountData = await postJson('/api/account/update', {
      first_name: document.getElementById('set-first-name').value.trim(),
      last_name: document.getElementById('set-last-name').value.trim(),
      addr_line1: document.getElementById('set-addr-line1').value.trim(),
      addr_line2: document.getElementById('set-addr-line2').value.trim(),
      addr_postal: document.getElementById('set-addr-postal').value.trim(),
      addr_district: document.getElementById('set-addr-district').value.trim(),
      addr_city: document.getElementById('set-addr-city').value.trim(),
      addr_country: document.getElementById('set-addr-country').value.trim(),
    });

    setAuthState(accountData.user);
    showToast('Account updated', 'success');
  } catch (e) { err.textContent = e.message; err.hidden = false; }
}

async function savePrivacySettings() {
  const err = document.getElementById('set-privacy-error');
  err.hidden = true;
  try {
    await postJson('/api/account/change-password', {
      old_password: document.getElementById('set-old-password').value,
      new_password_1: document.getElementById('set-new-password-1').value,
      new_password_2: document.getElementById('set-new-password-2').value,
    });
    document.getElementById('set-old-password').value = '';
    document.getElementById('set-new-password-1').value = '';
    document.getElementById('set-new-password-2').value = '';
    showToast('Password changed', 'success');
  } catch (e) { err.textContent = e.message; err.hidden = false; }
}

async function savePrefSettings() {
  const err = document.getElementById('set-pref-error');
  if (err) err.hidden = true;
  try {
    const theme = document.getElementById('set-theme')?.value || 'dark';
    const prefData = await postJson('/api/account/preferences', { theme });
    if (prefData?.user) Object.assign(activeUser, prefData.user);
    applyTheme();
    showToast('Preferences saved', 'success');
  } catch (e) {
    if (err) { err.textContent = e.message; err.hidden = false; }
  }
}

async function exportSettings() {
  const err = document.getElementById('set-data-error');
  if (err) err.hidden = true;
  try {
    const data = await getJson('/api/account/export');
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `quant-lab-settings-${activeUser?.username || 'export'}.json`;
    a.click();
    URL.revokeObjectURL(url);
    showToast('Settings exported', 'success');
  } catch (e) {
    if (err) { err.textContent = e.message; err.hidden = false; }
  }
}
function openDeleteAccountModal() {
  document.getElementById('delete-confirm-password').value = '';
  document.getElementById('delete-confirm-checkbox').checked = false;
  
  const continueBtn = document.getElementById('delete-continue-btn');
  if (continueBtn) {
    continueBtn.disabled = false;
    continueBtn.innerHTML = 'Continue';
  }

  document.getElementById('delete-step1-error').hidden = true;
  document.getElementById('delete-step2-error').hidden = true;
  document.getElementById('delete-other-reason-text').value = '';
  document.getElementById('delete-other-reason-container').hidden = true;

  document.querySelectorAll('input[name="delete-reason"]').forEach(r => r.checked = false);

  const closeBtn = document.getElementById('close-delete-modal');
  if (closeBtn) closeBtn.style.display = 'block';

  document.getElementById('delete-step-1').hidden = false;
  document.getElementById('delete-step-2').hidden = true;
  document.getElementById('delete-step-3').hidden = true;

  document.getElementById('delete-account-backdrop').hidden = false;
}

function closeDeleteAccountModal() {
  document.getElementById('delete-account-backdrop').hidden = true;
}

async function handleDeleteStep1Continue() {
  const err = document.getElementById('delete-step1-error');
  err.hidden = true;
  const password = document.getElementById('delete-confirm-password').value;
  const acknowledged = document.getElementById('delete-confirm-checkbox').checked;

  if (!password && !acknowledged) {
    err.textContent = 'Please enter your password and check the acknowledgment box.';
    err.hidden = false;
    return;
  }
  if (!password) {
    err.textContent = 'Please enter your password.';
    err.hidden = false;
    return;
  }
  if (!acknowledged) {
    err.textContent = 'Please check the acknowledgment box stating you understand this action is permanent.';
    err.hidden = false;
    return;
  }

  const continueBtn = document.getElementById('delete-continue-btn');
  continueBtn.disabled = true;
  continueBtn.innerHTML = `<span class="spinner"></span> ${'Checking...'}`;

  try {
    await postJson('/api/account/verify-password', { password });
    document.getElementById('delete-step-1').hidden = true;
    document.getElementById('delete-step-2').hidden = false;
  } catch (e) {
    err.textContent = e.message;
    err.hidden = false;
  } finally {
    continueBtn.disabled = false;
    continueBtn.innerHTML = 'Continue';
  }
}

function watchDeleteStep2Reasons() {
  document.querySelectorAll('input[name="delete-reason"]').forEach(radio => {
    radio.addEventListener('change', () => {
      const container = document.getElementById('delete-other-reason-container');
      container.hidden = (radio.value !== 'Other');
    });
  });
}

async function handleDeleteFinal() {
  const err = document.getElementById('delete-step2-error');
  err.hidden = true;
  const password = document.getElementById('delete-confirm-password').value;

  const selectedRadio = document.querySelector('input[name="delete-reason"]:checked');
  if (!selectedRadio) {
    err.textContent = 'Please select a reason for deleting your account.';
    err.hidden = false;
    return;
  }

  const reason = selectedRadio.value;
  const otherReason = reason === 'Other' ? document.getElementById('delete-other-reason-text').value.trim() : '';
  if (reason === 'Other' && !otherReason) {
    err.textContent = 'Please specify your reason in the text box.';
    err.hidden = false;
    return;
  }

  const finalBtn = document.getElementById('delete-final-btn');
  finalBtn.disabled = true;
  finalBtn.innerHTML = `<span class="spinner"></span> ${'Deleting...'}`;

  try {
    await postJson('/api/account/delete', { password, reason, other_reason: otherReason });
    
    document.getElementById('delete-step-2').hidden = true;
    const closeBtn = document.getElementById('close-delete-modal');
    if (closeBtn) closeBtn.style.display = 'none';
    
    document.getElementById('delete-step-3').hidden = false;
  } catch (e) {
    err.textContent = e.message;
    err.hidden = false;
    finalBtn.disabled = false;
    finalBtn.innerHTML = 'Permanently Delete Account';
  }
}

function handleDeleteDone() {
  closeSettings();
}
async function importSettings() {
  const err = document.getElementById('set-data-error');
  if (err) err.hidden = true;
  const fileInput = document.getElementById('import-settings-file');
  const file = fileInput.files[0];
  if (!file) { if (err) { err.textContent = 'Select a JSON file first.'; err.hidden = false; } return; }
  try {
    const text = await file.text();
    const data = JSON.parse(text);
    const settings = data.settings?.app || data;
    if (typeof settings !== 'object') throw new Error('Invalid settings format.');
    applyAppSettings(settings);
    // Save imported settings to server
    if (activeUser) {
      await postJson('/api/settings', { section: 'app', settings: collectAppSettings() });
    }
    if (settings.dashboard?.instrument || (settings.dashboard?.ticker && settings.dashboard?.exchange)) await runDashboard();
    fileInput.value = '';
    showToast('Settings imported', 'success');
  } catch (e) { err.textContent = e.message || 'Failed to parse JSON file.'; err.hidden = false; }
}

// ── Collect / apply settings (light wrappers) ──

function setInputValue(id, value) {
  const element = document.getElementById(id);
  if (element && value !== undefined && value !== null) {
    element.value = value;
  }
}

function _safeNumVal(id, fallback = 0) {
  const el = document.getElementById(id);
  return el ? Number(el.value) : fallback;
}

function _safeStrVal(id, fallback = '') {
  const el = document.getElementById(id);
  return el ? el.value : fallback;
}

function collectDashboardSettings() {
  return {
    instrument: _safeStrVal('instrument-symbol').trim(),
    timeframe: _safeStrVal('timeframe', '1d'),
    lookback: _safeNumVal('lookback', 500),
    simulations: _safeNumVal('simulations', 400),
    horizon: _safeNumVal('horizon', 60),
    drift: _safeNumVal('drift', 0.1),
    volatility: _safeNumVal('volatility', 0.28),
  };
}

function collectPricingFields() {
  const fields = {};
  document.querySelectorAll('.pricing-input').forEach((input) => {
    // Exclude lab-chrome inputs (MC paths / VaR level overrides) — they are
    // not model parameters and must not pollute the pricing request/cache key
    if (input.closest('.pl-param-overrides')) return;
    fields[input.dataset.label] = input.type === 'number' ? Number(input.value) : input.value;
  });
  return fields;
}

function collectPricingAutoSources() {
  const sources = {};
  document.querySelectorAll('.spot-source').forEach((sel) => { sources[sel.dataset.label] = sel.value; });
  return sources;
}

function syncAutomaticPricingInputs() {
  document.querySelectorAll('.spot-source').forEach((select) => {
    const input = document.querySelector(`.pricing-input[data-label="${select.dataset.label}"]`);
    if (!input) return;
    const hasMarketPrice = Number.isFinite(currentMarket?.currentPrice);
    const useAuto = select.value === 'auto' && hasMarketPrice;
    input.disabled = useAuto;
    if (useAuto) input.value = currentMarket.currentPrice.toFixed(4);
  });
}

function collectPricingSettings() {
  return { category: currentPricingCat, model: currentPricingModel.key, fields: collectPricingFields(), spotSources: collectPricingAutoSources() };
}

function collectRiskSettings() {
  return {
    portfolioValue: _safeNumVal('portfolio-value', 100000),
    volatility: _safeNumVal('risk-vol', 0.22),
    horizon: _safeNumVal('risk-horizon', 10),
    confidence: _safeNumVal('confidence', 0.95),
    equityShock: _safeNumVal('shock-equity', -0.08),
    rateShock: _safeNumVal('shock-rate', 0.01),
  };
}

function collectStrategySettings() {
  return {
    grossExposure: _safeNumVal('gross-exposure', 1.5),
    hitRate: _safeNumVal('hit-rate', 0.54),
    avgWin: _safeNumVal('avg-win', 0.018),
    avgLoss: _safeNumVal('avg-loss', -0.012),
    slippage: _safeNumVal('slippage', 0.0015),
  };
}

function collectTimeSeriesSettings() {
  return {
    method: currentTS,
    window: _safeNumVal('ts-window', 252),
    strength: _safeNumVal('ts-strength', 0.6),
  };
}

function collectAppSettings() {
  return {
    activeScreen: document.querySelector('.nav-btn.active')?.dataset.screen || 'dashboard',
    dashboard: collectDashboardSettings(),
    pricing: collectPricingSettings(),
    risk: collectRiskSettings(),
    strategy: collectStrategySettings(),
    timeSeries: collectTimeSeriesSettings(),
    watchlist: typeof window.collectWatchlistSettings === 'function'
      ? window.collectWatchlistSettings()
      : {},
  };
}

function formatSymbolForInput(symbol) {
  if (!symbol) return '';
  const parts = symbol.split('.');
  if (parts.length === 2) {
    const sfx = '.' + parts[1];
    const exchMap = {
      '.NS': 'NSE', '.BO': 'BSE', '.L': 'LSE', '.DE': 'XETRA', '.F': 'Frankfurt',
      '.PA': 'Euronext Paris', '.AS': 'Euronext Amsterdam', '.MI': 'Borsa Italiana',
      '.MC': 'BME Madrid', '.SW': 'SIX Swiss', '.ST': 'Stockholm', '.HE': 'Helsinki',
      '.CO': 'Copenhagen', '.OL': 'Oslo', '.HK': 'HKEX', '.T': 'TSE Tokyo',
      '.SS': 'Shanghai', '.SZ': 'Shenzhen', '.SI': 'SGX', '.AX': 'ASX',
      '.KS': 'KRX', '.TW': 'TWSE', '.TO': 'TSX', '.SA': 'B3 Brazil',
      '.JO': 'JSE'
    };
    const exch = exchMap[sfx] || parts[1].toUpperCase();
    return `${parts[0]} · ${exch}`;
  }
  return symbol;
}

function getSuffixForExchange(exchange) {
  if (!exchange) return '';
  const ex = exchange.toUpperCase().trim();
  const maps = {
    'NSE': '.NS', 'BSE': '.BO', 'LSE': '.L', 'LON': '.L',
    'XETRA': '.DE', 'FRA': '.F', 'FRANKFURT': '.F',
    'EURONEXT_PARIS': '.PA', 'EPA': '.PA', 'PARIS': '.PA',
    'EURONEXT_AMSTERDAM': '.AS', 'AMS': '.AS',
    'EURONEXT_BRUSSELS': '.BR', 'EBR': '.BR',
    'EURONEXT_LISBON': '.LS', 'ELI': '.LS',
    'MIL': '.MI', 'BORSA_ITALIANA': '.MI',
    'BME': '.MC', 'MADRID': '.MC',
    'SIX': '.SW', 'SWX': '.SW',
    'VIE': '.VI', 'VIENNA': '.VI',
    'STO': '.ST', 'STOCKHOLM': '.ST',
    'HEL': '.HE', 'HELSINKI': '.HE',
    'CPH': '.CO', 'COPENHAGEN': '.CO',
    'OSL': '.OL', 'OSLO': '.OL',
    'WSE': '.WA', 'WARSAW': '.WA',
    'BUD': '.BU', 'BUDAPEST': '.BU',
    'PRA': '.PR', 'PRAGUE': '.PR',
    'ATH': '.AT', 'ATHENS': '.AT',
    'IST': '.IS', 'ISTANBUL': '.IS',
    'ISE': '.IR',
    'HKEX': '.HK', 'HKG': '.HK',
    'TSE': '.T', 'TYO': '.T', 'TOKYO': '.T',
    'SSE': '.SS', 'SHANGHAI': '.SS',
    'SZSE': '.SZ', 'SHENZHEN': '.SZ',
    'SGX': '.SI', 'SINGAPORE': '.SI',
    'ASX': '.AX', 'AUSTRALIA': '.AX',
    'KRX': '.KS', 'KOSPI': '.KS',
    'KOSDAQ': '.KQ',
    'TWSE': '.TW', 'TPE': '.TW', 'TAIWAN': '.TW',
    'IDX': '.JK', 'JAKARTA': '.JK',
    'NZX': '.NZ',
    'BKK': '.BK', 'SET': '.BK',
    'KLSE': '.KL',
    'TSX': '.TO', 'TORONTO': '.TO',
    'TSXV': '.V',
    'BVMF': '.SA', 'B3': '.SA', 'SAO': '.SA',
    'BMV': '.MX', 'MEXICO': '.MX',
    'BCBA': '.BA', 'BUENOSAIRES': '.BA',
    'SGO': '.SN', 'SANTIAGO': '.SN',
    'TASE': '.TA', 'TELAVIV': '.TA',
    'JSE': '.JO', 'JOHANNESBURG': '.JO',
    'TADAWUL': '.SR', 'SAU': '.SR'
  };
  return maps[ex] || '';
}

function applyAppSettings(settings = {}) {
  isApplyingSettings = true;
  try {
    const dashboard = settings.dashboard || {};
    let instrument = dashboard.instrument || '';
    if (!instrument && dashboard.ticker) {
      instrument = dashboard.ticker + getSuffixForExchange(dashboard.exchange || '');
    }
    setInputValue('instrument-symbol', instrument);
    setInputValue('instrument-search', formatSymbolForInput(instrument));

    [['timeframe', 'timeframe', '1d'],
     ['lookback', 'lookback', 500], ['simulations', 'simulations', 400], ['horizon', 'horizon', 60],
     ['drift', 'drift', 0.1], ['volatility', 'volatility', 0.28]]
      .forEach(([key, id, fallback]) => setInputValue(id, dashboard[key] ?? fallback));

    const pricing = settings.pricing || {};
    if (pricing.category && pricingModels[pricing.category]) currentPricingCat = pricing.category;
    const model = pricingModels[currentPricingCat].find(m => m.key === pricing.model);
    currentPricingModel = model || pricingModels[currentPricingCat][0];
    renderPricingTabs();
    renderPricingList();
    renderPricingDetail();
    Object.entries(pricing.fields || {}).forEach(([label, value]) => {
      const input = document.querySelector(`.pricing-input[data-label="${label}"]`);
      if (input && value !== undefined && value !== null) input.value = value;
    });
    Object.entries(pricing.spotSources || {}).forEach(([label, value]) => {
      const sel = document.querySelector(`.spot-source[data-label="${label}"]`);
      if (sel) sel.value = value;
    });
    syncAutomaticPricingInputs();

    const risk = settings.risk || {};
    setInputValue('portfolio-value', risk.portfolioValue ?? 100000);
    setInputValue('risk-vol', risk.volatility ?? 0.22);
    setInputValue('risk-horizon', risk.horizon ?? 10);
    setInputValue('confidence', risk.confidence ?? 0.95);
    setInputValue('shock-equity', risk.equityShock ?? -0.08);
    setInputValue('shock-rate', risk.rateShock ?? 0.01);

    const strategy = settings.strategy || {};
    setInputValue('gross-exposure', strategy.grossExposure ?? 1.5);
    setInputValue('hit-rate', strategy.hitRate ?? 0.54);
    setInputValue('avg-win', strategy.avgWin ?? 0.018);
    setInputValue('avg-loss', strategy.avgLoss ?? -0.012);
    setInputValue('slippage', strategy.slippage ?? 0.0015);

    const ts = settings.timeSeries || {};
    currentTS = ts.method || currentTS;
    setInputValue('ts-window', ts.window ?? 252);
    setInputValue('ts-strength', ts.strength ?? 0.6);
    document.querySelectorAll('#ts-tabs .tab').forEach(tab => {
      tab.classList.toggle('active', tab.dataset.ts === currentTS);
    });

    if (settings.watchlist && typeof window.applyWatchlistSettings === 'function') {
      window.applyWatchlistSettings(settings.watchlist);
    }

    // A ?tab= deep link takes precedence over the saved settings tab so a
    // shared link isn't overridden by the async settings restore.
    if (!getUrlTab() && settings.activeScreen) activateScreen(settings.activeScreen);
  } finally {
    isApplyingSettings = false;
  }
}

async function refreshAuthState() {
  try {
    const data = await getJson('/api/auth/me');
    setAuthState(data.user);
    return data.user;
  } catch (error) {
    setAuthState(null);
    return null;
  }
}

async function saveAppSettings() {
  if (!activeUser || isApplyingSettings || pendingSecuritySetup) return;
  try {
    await postJson('/api/settings', { section: 'app', settings: collectAppSettings() });
  } catch (error) {
    if (String(error.message).includes('Login required')) { setAuthState(null); return; }
  }
}

async function loadAppSettings() {
  if (!activeUser) return null;
  try {
    const data = await getJson('/api/settings');
    const settings = data.settings?.app;
    if (settings) {
      applyAppSettings(settings);
    }
    return settings;
  } catch (error) {
    return null;
  }
}

function setStatus(message, state = '') {
  // Status bar removed — no-op
}

// Shared response parser for the JSON helpers below. Gateway/proxy error
// pages (502/504/524 HTML from nginx or Cloudflare) and auth redirects mean
// the request was cut or the session expired — say so plainly instead of
// letting JSON.parse surface "Unexpected token '<'".
function parseJsonBody(response, text) {
  let payload;
  try {
    payload = text ? JSON.parse(text) : {};
  } catch (err) {
    if (response.status === 502 || response.status === 504 || response.status === 524) {
      throw new Error(`Server temporarily unavailable (${response.status}). Please retry in a moment.`);
    }
    if (response.redirected || /^\s*(<!DOCTYPE|<html)/i.test(text || '')) {
      const err401 = new Error('Your session may have expired — please sign in again.');
      err401.status = 401;
      throw err401;
    }
    const snippet = (text || '').replace(/\s+/g, ' ').trim().slice(0, 300);
    throw new Error(`Server returned non-JSON response: ${snippet}${(text || '').length > 300 ? '...' : ''}`);
  }
  return payload;
}

async function postJson(url, body, opts = {}) {
  const response = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: opts.signal,
  });
  const text = await response.text();
  const payload = parseJsonBody(response, text);
  if (!response.ok) {
    if (response.status === 402 && payload.blocked) {
      if (payload.credit_error && !opts.silent && !opts.isBoot) {
        handleCreditError(payload);
      }
      const err = new Error(payload.message || 'AI features require credits. Purchase credits to continue.');
      err.creditError = payload;
      throw err;
    }
    if ((response.status === 429 || response.status === 503) && (payload.fair_use_limit || payload.reason === 'queue_full' || payload.reason === 'user_job_active')) {
      if (!opts.silent && !opts.isBoot) {
        handleFairUseError(payload);
      }
      const err = new Error(payload.message || payload.error || 'Fair-use compute limit reached. Resets at 00:00 UTC.');
      err.fairUseLimit = true;
      throw err;
    }
    const err = new Error(payload.error || `Request failed: ${response.status}`);
    if (Array.isArray(payload.details)) err.details = payload.details;
    throw err;
  }
  return payload;
}

async function putJson(url, body) {
  const response = await fetch(url, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const text = await response.text();
  const payload = parseJsonBody(response, text);
  if (!response.ok) {
    const err = new Error(payload.error || `Request failed: ${response.status}`);
    if (Array.isArray(payload.details)) err.details = payload.details;
    throw err;
  }
  return payload;
}

async function getJson(url) {
  const response = await fetch(url);
  const text = await response.text();
  const payload = parseJsonBody(response, text);
  if (!response.ok) {
    const err = new Error(payload.error || `Request failed: ${response.status}`);
    err.status = response.status;
    throw err;
  }
  return payload;
}

const layoutBase = {
  get paper_bgcolor() { return 'rgba(0,0,0,0)'; },
  get plot_bgcolor() { return 'rgba(0,0,0,0)'; },
  get font() {
    return {
      color: document.body.classList.contains('light') ? '#1a1f2e' : '#e4e4e7',
      family: 'Inter, sans-serif',
      size: 10.5
    };
  },
  get margin() { return { l: 44, r: 14, t: 14, b: 34 }; },
  get xaxis() {
    const isLight = document.body.classList.contains('light');
    return {
      gridcolor: isLight ? 'rgba(0,0,0,.08)' : '#3f3f46',
      linecolor: isLight ? 'rgba(0,0,0,.08)' : '#3f3f46',
      tickcolor: isLight ? 'rgba(0,0,0,.08)' : '#3f3f46'
    };
  },
  get yaxis() {
    const isLight = document.body.classList.contains('light');
    return {
      gridcolor: isLight ? 'rgba(0,0,0,.08)' : '#3f3f46',
      linecolor: isLight ? 'rgba(0,0,0,.08)' : '#3f3f46',
      tickcolor: isLight ? 'rgba(0,0,0,.08)' : '#3f3f46'
    };
  }
};

function applyTheme() {
  const saved = activeUser?.theme || 'dark';
  const light = saved === 'light' || (saved === 'system' && window.matchMedia('(prefers-color-scheme: light)').matches);
  document.body.classList.toggle('light', light);
  applyChartTheme();
}

function applyChartTheme() {
  const isLight = document.body.classList.contains('light');
  const textColor = isLight ? '#18181b' : '#e4e4e7';
  const gridColor = isLight ? 'rgba(0,0,0,.08)' : '#3f3f46';

  // Sync TradingView chart theme
  if (window.TVChartEngine) {
    window.TVChartEngine.applyTheme(isLight ? 'light' : 'dark');
  }
  if (window.TVGridEngine) {
    window.TVGridEngine.applyTheme(isLight ? 'light' : 'dark');
  }

  const update = {
    font: { color: textColor, family: 'Inter, sans-serif' },
    'xaxis.gridcolor': gridColor,
    'xaxis.linecolor': gridColor,
    'xaxis.tickcolor': gridColor,
    'yaxis.gridcolor': gridColor,
    'yaxis.linecolor': gridColor,
    'yaxis.tickcolor': gridColor
  };

  const chartIds = [
    'dashboard-ohlc-chart',
    'dashboard-hist-chart',
    'dashboard-forecast-chart',
    'pricing-chart',
    'risk-loss-chart',
    'strategy-equity-chart',
    'ts-chart'
  ];

  chartIds.forEach(id => {
    const el = document.getElementById(id);
    if (el && el.classList.contains('js-plotly-plot')) {
      Plotly.relayout(id, update);
    }
  });

  // Dynamically update Monte Carlo forecast fan colors on theme toggle
  const forecastEl = document.getElementById('dashboard-forecast-chart');
  if (forecastEl && forecastEl.classList.contains('js-plotly-plot') && forecastEl.data) {
    const pathColor = isLight ? 'rgba(27, 122, 72, .32)' : 'rgba(57, 185, 118, .22)';
    const meanColor = isLight ? '#1b7a48' : '#39b976';
    const numTraces = forecastEl.data.length;
    if (numTraces > 1) {
      try {
        Plotly.restyle('dashboard-forecast-chart', { 'line.color': pathColor }, Array.from({ length: numTraces - 1 }, (_, i) => i));
        Plotly.restyle('dashboard-forecast-chart', { 'line.color': meanColor }, [numTraces - 1]);
      } catch (err) {
        console.warn('Failed to restyle forecast fan colors:', err);
      }
    }
  }
}

function resizeDashboardCharts() {
  requestAnimationFrame(() => {
    ['dashboard-hist-chart', 'dashboard-forecast-chart'].forEach((id) => {
      const element = document.getElementById(id);
      if (element && element.classList.contains('js-plotly-plot')) {
        // Drop Plotly's fixed inline pixel size first so it re-measures the
        // fluid parent (fixes charts stuck at desktop width on mobile/tablet).
        const svgContainer = element.querySelector('.svg-container');
        if (svgContainer) {
          svgContainer.style.width = '';
          svgContainer.style.height = '';
        }
        Plotly.Plots.resize(element);
      }
    });
    // TradingView auto-resizes with autosize: true
  });
}

// Re-flow the Plotly charts whenever the viewport changes (mobile rotate,
// desktop ↔ tablet ↔ phone resize) without re-running the dashboard.
let _dashboardResizeTimer = null;
window.addEventListener('resize', () => {
  if (_dashboardResizeTimer) clearTimeout(_dashboardResizeTimer);
  _dashboardResizeTimer = setTimeout(() => {
    const dashActive = document.getElementById('dashboard')?.classList.contains('active');
    if (dashActive) resizeDashboardCharts();
  }, 150);
});

// TradingView Advanced Chart Dashboard Integration

// 3-second cooldown tracker
let _dashboardCooldown = 0;
let _dashboardCooldownTimer = null;

// Timeframe to TradingView interval mapping
function _mapTimeframeToTV(tf) {
  const map = {
    '1m': '1', '5m': '5', '15m': '15', '30m': '30',
    '1h': '60', '2h': '120', '4h': '240',
    '1d': '1D', '1wk': '1W', '1mo': '1M'
  };
  return map[tf] || '1D';
}

function renderDashboardChart(data, forceRefresh = false) {
  if (!window.TVChartEngine) {
    console.warn('Chart engine not loaded yet — skipping chart render');
    return;
  }

  const card = document.getElementById('dashboard-chart-card');
  if (card) card.hidden = false;

  const symbol = data.symbol || data.ticker;
  const tfSelect = document.getElementById('timeframe');
  const interval = _mapTimeframeToTV(tfSelect ? tfSelect.value : '1d');
  const lookbackInput = document.getElementById('lookback');
  const lookback = lookbackInput ? Number(lookbackInput.value) : (data.lookback || 500);

  if (data.ohlc && typeof window.TVChartEngine.setOhlcData === 'function') {
    window.TVChartEngine.setOhlcData(data.ohlc);
  }

  if (!window.TVChartEngine.getWidget()) {
    window.TVChartEngine.init('tv-chart-container', symbol, interval, 'dark', lookback, data.ohlc);
  } else if (forceRefresh && typeof window.TVChartEngine.refresh === 'function') {
    window.TVChartEngine.refresh(lookback, data.ohlc);
  } else {
    window.TVChartEngine.setSymbol(symbol, interval, lookback, data.ohlc);
  }

  if (typeof window.TVChartEngine.setVisibleBars === 'function') {
    window.TVChartEngine.setVisibleBars(lookback, data.ohlc);
  }

  _updateCachedBadge(false);
}

function _updateCachedBadge(isCached) {
  // Toggle a cached badge near the chart if showing stored data
  let badge = document.getElementById('chart-cached-badge');
  if (isCached) {
    if (!badge) {
      badge = document.createElement('span');
      badge.id = 'chart-cached-badge';
      badge.className = 'chart-cached-badge';
      badge.textContent = '📦 Cached';
      const card = document.getElementById('dashboard-chart-card');
      if (card) card.appendChild(badge);
    }
    badge.hidden = false;
  } else if (badge) {
    badge.hidden = true;
  }
}

function _startDashboardCooldown(btn) {
  if (_dashboardCooldownTimer) return;
  _dashboardCooldown = 3;
  btn.disabled = true;
  btn.textContent = `Wait ${_dashboardCooldown}s…`;
  _dashboardCooldownTimer = setInterval(() => {
    _dashboardCooldown--;
    if (_dashboardCooldown <= 0) {
      clearInterval(_dashboardCooldownTimer);
      _dashboardCooldownTimer = null;
      btn.disabled = false;
      btn.textContent = 'Refresh dashboard' || 'Refresh dashboard';
    } else {
      btn.textContent = `Wait ${_dashboardCooldown}s…`;
    }
  }, 1000);
}

// Throttle tracker for ticker/timeframe changes
let _changeThrottleTimer = null;
function _throttledDashboardRefresh() {
  if (_changeThrottleTimer) clearTimeout(_changeThrottleTimer);
  _changeThrottleTimer = setTimeout(() => {
    _changeThrottleTimer = null;
    runDashboard();
  }, 3000);
}

// ── Chart Toolbar Event Bindings ──

function _saveChartSettingsExplicitly() {
  try {
    const symbol = document.getElementById('instrument-symbol').value;
    const searchInput = document.getElementById('instrument-search');
    const tickerDisplay = searchInput ? searchInput.value.trim() : (symbol.split('.')[0]);
    const timeframe = document.getElementById('timeframe').value;

    // Save global settings (TradingView handles indicator/drawing persistence internally)
    const state = {
      symbol,
      tickerDisplay,
      timeframe,
      ts: Date.now()
    };
    localStorage.setItem(window.getUserStorageKey('quant_dashboard_state'), JSON.stringify(state));

    // Trigger TradingView's native save
    if (window.TVChartEngine) {
      window.TVChartEngine.saveChart();
    }

    showToast('Chart settings saved successfully!', 'success');
  } catch (e) {
    console.error('Failed to save chart settings:', e);
    showToast('Failed to save settings.', 'error');
  }
}

function _bindChartToolbar() {
  // Delayed data banner dismiss
  const dismissBtn = document.getElementById('chart-delay-dismiss');
  if (dismissBtn) {
    const banner = document.getElementById('chart-delay-banner');
    if (localStorage.getItem('chart_delay_dismissed') === '1' && banner) {
      banner.hidden = true;
    }
    dismissBtn.addEventListener('click', () => {
      if (banner) banner.hidden = true;
      localStorage.setItem('chart_delay_dismissed', '1');
    });
  }
}

// Collapsible Sidebar Setup
const appShellEl = document.getElementById('app-shell');
const sidebarEl = document.querySelector('.sidebar');
const toggleBtnEl = document.getElementById('sidebar-toggle');

if (appShellEl && sidebarEl && toggleBtnEl) {
  const COLLAPSE_ICON = `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="11 17 6 12 11 7"/><polyline points="18 17 13 12 18 7"/></svg>`;
  const EXPAND_ICON = `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="13 17 18 12 13 7"/><polyline points="6 17 11 12 6 7"/></svg>`;

  const updateToggleIcon = (collapsed) => {
    toggleBtnEl.innerHTML = collapsed ? EXPAND_ICON : COLLAPSE_ICON;
    toggleBtnEl.setAttribute('title', collapsed ? 'Expand sidebar' : 'Collapse sidebar');
  };

  // Load initial state
  const isCollapsed = localStorage.getItem('sidebar-collapsed') === 'true';
  appShellEl.classList.toggle('sidebar-collapsed', isCollapsed);
  updateToggleIcon(isCollapsed);

  // Toggle state click handler
  toggleBtnEl.addEventListener('click', () => {
    const currentlyCollapsed = appShellEl.classList.toggle('sidebar-collapsed');
    localStorage.setItem('sidebar-collapsed', currentlyCollapsed ? 'true' : 'false');
    updateToggleIcon(currentlyCollapsed);
  });
}

document.querySelectorAll('.nav-btn').forEach((btn) => {
  btn.addEventListener('click', () => {
    activateScreen(btn.dataset.screen);
    syncUrlTab(btn.dataset.screen);
    debouncedSaveSettings();
  });
});

function _safeBindClick(id, fn) {
  const el = document.getElementById(id);
  if (el) el.addEventListener('click', fn);
}

function openLogoutModal() {
  document.getElementById('logout-confirm-backdrop').hidden = false;
}

function closeLogoutModal() {
  document.getElementById('logout-confirm-backdrop').hidden = true;
}

_safeBindClick('logout', () => {
  openLogoutModal();
});

_safeBindClick('close-logout-modal', closeLogoutModal);
_safeBindClick('logout-cancel-btn', closeLogoutModal);

_safeBindClick('logout-confirm-btn', async () => {
  closeLogoutModal();
});

// Settings panel
// Settings Popover Menu binding
const settingsPopover = document.getElementById('settings-popover');
const openSettingsBtn = document.getElementById('open-settings');
const popoverSettingsBtn = document.getElementById('popover-settings-btn');
const popoverLogoutBtn = document.getElementById('popover-logout-btn');

if (openSettingsBtn) {
  openSettingsBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    openSettings('preferences');
  });
}
_safeBindClick('close-settings', closeSettings);
document.querySelectorAll('.settings-nav-btn').forEach(btn => {
  btn.addEventListener('click', () => switchSettingsSection(btn.dataset.section));
});
_safeBindClick('save-account', saveAccountSettings);
_safeBindClick('save-privacy', savePrivacySettings);
_safeBindClick('save-preferences', savePrefSettings);
_safeBindClick('export-settings', exportSettings);
_safeBindClick('import-settings', importSettings);

// Two-Factor Authentication settings wiring
_safeBindClick('set-2fa-email-btn', () => open2FaModal(securityStatus && securityStatus.email_2fa_enabled ? 'email_disable' : 'email_enable'));
_safeBindClick('set-2fa-totp-btn', () => open2FaModal(securityStatus && securityStatus.totp_enabled ? 'totp_disable' : 'totp_setup'));
_safeBindClick('set-2fa-recovery-btn', () => open2FaModal('recovery_regenerate'));
_safeBindClick('set-2fa-revoke-all-btn', set2FaRevokeAll);
_safeBindClick('set-2fa-modal-close', close2FaModal);
_safeBindClick('set-2fa-step1-cancel', close2FaModal);
_safeBindClick('set-2fa-step2-back', () => {
  document.getElementById('set-2fa-step2').style.display = 'none';
  document.getElementById('set-2fa-step1').style.display = 'flex';
  document.getElementById('set-2fa-password').focus();
});
_safeBindClick('set-2fa-step1-next', set2FaStep1Next);
_safeBindClick('set-2fa-step2-confirm', set2FaStep2Confirm);
_safeBindClick('set-2fa-send-code-btn', set2FaSendCode);
_safeBindClick('set-2fa-recovery-close', closeRecoveryModal);
_safeBindClick('set-2fa-recovery-done', closeRecoveryModal);

// Red Zone Custom File input name changer
const fileInput = document.getElementById('import-settings-file');
if (fileInput) {
  fileInput.addEventListener('change', () => {
    const fileNameSpan = document.getElementById('import-file-name');
    if (fileNameSpan) {
      fileNameSpan.textContent = fileInput.files[0] ? fileInput.files[0].name : 'No file chosen';
    }
  });
}

// Delete Account Modal navigation and actions
_safeBindClick('delete-account-trigger-btn', openDeleteAccountModal);
_safeBindClick('close-delete-modal', closeDeleteAccountModal);
_safeBindClick('delete-cancel-btn', closeDeleteAccountModal);
_safeBindClick('delete-continue-btn', handleDeleteStep1Continue);
_safeBindClick('delete-final-btn', handleDeleteFinal);
_safeBindClick('delete-done-btn', handleDeleteDone);

// Cancel subscription modal + subscription management
_safeBindClick('cancel-subscription-btn', openCancelSubscriptionModal);
_safeBindClick('close-cancel-sub-modal', closeCancelSubscriptionModal);
_safeBindClick('keep-plan-btn', closeCancelSubscriptionModal);
_safeBindClick('confirm-cancel-btn', confirmCancellation);
_safeBindClick('resume-subscription-btn', resumeSubscription);
_safeBindClick('manage-billing-btn', openBillingPortal);
_safeBindClick('cancel-sub-backdrop', (e) => {
  if (e.target.id === 'cancel-sub-backdrop') closeCancelSubscriptionModal();
});

_safeBindClick('delete-back-btn', () => {
  document.getElementById('delete-step-1').hidden = false;
  document.getElementById('delete-step-2').hidden = true;
});

// Setup delete modal state watchers
watchDeleteStep2Reasons();

_safeBindClick('settings-panel', (e) => {
  if (e.target.id === 'settings-panel') closeSettings();
});

document.addEventListener('input', (event) => {
  const target = event.target;
  if (!(target instanceof HTMLElement)) return;
  if (target.closest('#auth-modal')) return;
  if (target.id === 'lookback') {
    debouncedSyncLookbackChart(target.value);
  }
  if (target.matches('#instrument-search, #instrument-symbol, #timeframe, #lookback, #simulations, #horizon, #drift, #volatility, #gross-exposure, #hit-rate, #avg-win, #avg-loss, #slippage, #ts-window, #ts-strength, .pricing-input')) {
    debouncedSaveSettings();
  }
}, true);

document.addEventListener('change', (event) => {
  const target = event.target;
  if (!(target instanceof HTMLElement)) return;
  if (target.closest('#auth-modal')) return;
  if (target.id === 'lookback') {
    debouncedSyncLookbackChart(target.value);
  }
  if (target.matches('#instrument-search, #instrument-symbol, #timeframe, #lookback, #simulations, #horizon, #drift, #volatility, #gross-exposure, #hit-rate, #avg-win, #avg-loss, #slippage, #ts-window, #ts-strength, .pricing-input, .spot-source, #ts-tabs .tab')) {
    debouncedSaveSettings();
  }
}, true);

// Screen ids used by the sidebar tabs (validated against the URL ?tab= param).
const SCREEN_IDS = ['dashboard', 'research', 'portfolio', 'watchlist', 'chart', 'news', 'macro', 'timeseries', 'pricing', 'strategies'];

// Read the active tab from the URL (?tab=...), if present and valid.
function getUrlTab() {
  try {
    const tab = new URLSearchParams(window.location.search).get('tab');
    return tab && SCREEN_IDS.indexOf(tab) !== -1 ? tab : null;
  } catch (e) { return null; }
}

// Reflect the current tab in the URL without reloading or spamming history.
function syncUrlTab(screenId) {
  if (SCREEN_IDS.indexOf(screenId) === -1) return;
  try {
    const url = new URL(window.location.href);
    if (url.searchParams.get('tab') === screenId) return;
    url.searchParams.set('tab', screenId);
    history.replaceState(null, '', url.toString());
  } catch (e) { /* ignore */ }
}

function activateScreen(screenId) {
  const btn = document.querySelector(`.nav-btn[data-screen="${screenId}"]`);
  if (!btn || !pageMeta[screenId]) return;
  document.querySelectorAll('.nav-btn').forEach((b) => b.classList.remove('active'));
  document.querySelectorAll('.screen').forEach((s) => s.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById(screenId).classList.add('active');
  document.getElementById('page-title').textContent = pageMeta[screenId][0];
  document.getElementById('page-subtitle').textContent = pageMeta[screenId][1];
  const helpLink = document.getElementById('screen-help-link');
  if (helpLink) helpLink.href = screenHelpUrl[screenId] || 'https://www.quantneeti.com/knowledge-base';
  // Show upgrade banners only for the active restricted section
  document.querySelectorAll('.upgrade-banner[data-owner]').forEach(b => {
    const owner = b.dataset.owner;
    const show = owner === screenId
      || (screenId === 'pricing' && owner === `pricing-${currentPricingModel.key}`);
    b.style.display = show ? '' : 'none';
  });

  if (screenId === 'dashboard') {
    resizeDashboardCharts();
  } else if (screenId === 'news') {
    loadNews();
  } else if (screenId === 'portfolio' && typeof window.loadPortfolioScreen === 'function') {
    window.loadPortfolioScreen();
  } else if (screenId === 'watchlist' && typeof window.loadWatchlistScreen === 'function') {
    window.loadWatchlistScreen();
  } else if (screenId === 'research' && typeof window.loadResearchScreen === 'function') {
    window.loadResearchScreen();
  } else if (screenId === 'chart' && typeof window.loadChartGridScreen === 'function') {
    window.loadChartGridScreen();
  } else if (screenId === 'macro' && typeof window.loadMacroScreen === 'function') {
    window.loadMacroScreen();
  }
}

let _refreshAgeTimer = null;

function startRefreshAgeTracker(timestamp) {
  if (_refreshAgeTimer) clearInterval(_refreshAgeTimer);
  
  function updateAgeText() {
    const el = document.getElementById('dashboard-last-refreshed');
    if (!el) return;
    if (!timestamp) {
      el.textContent = '';
      return;
    }
    
    const diffMs = Date.now() - timestamp;
    const diffMins = Math.floor(diffMs / 60000);
    
    if (diffMins < 1) {
      el.textContent = 'Last refreshed: Just now';
    } else if (diffMins < 60) {
      el.textContent = `Last refreshed: ${diffMins}m ago`;
    } else {
      const days = Math.floor(diffMins / 1440);
      const hours = Math.floor((diffMins % 1440) / 60);
      const mins = diffMins % 60;
      
      if (days > 0) {
        el.textContent = `Last refreshed: ${days}d ${hours}h ${mins}m ago`;
      } else {
        el.textContent = `Last refreshed: ${hours}h ${mins}m ago`;
      }
    }
  }
  
  updateAgeText();
  _refreshAgeTimer = setInterval(updateAgeText, 60000);
}

// ── Asset overview & price statistics panels ──

let _assetProfile = null;      // last fetched Yahoo profile (or null)
let _assetStatsContext = null; // OHLC-derived fallback for the overview panel

function _fmtCompact(value) {
  const num = Number(value);
  if (value === null || value === undefined || Number.isNaN(num)) return null;
  const abs = Math.abs(num);
  if (abs >= 1e12) return `${(num / 1e12).toFixed(2)}T`;
  if (abs >= 1e9) return `${(num / 1e9).toFixed(2)}B`;
  if (abs >= 1e6) return `${(num / 1e6).toFixed(2)}M`;
  if (abs >= 1e3) return `${(num / 1e3).toFixed(1)}K`;
  return String(Math.round(num * 100) / 100);
}

function _fmtSignedPct(fraction, digits = 1) {
  const pct = fraction * 100;
  return `${pct >= 0 ? '+' : ''}${pct.toFixed(digits)}%`;
}

function _timeframeLabel(value) {
  return ({
    '1d': 'Daily', '1h': '1 hour', '1wk': 'Weekly', '1mo': 'Monthly',
    '5m': '5 min', '15m': '15 min', '30m': '30 min',
  })[value] || value;
}

function renderAssetOverview() {
  const ctx = _assetStatsContext || {};
  const profile = _assetProfile;
  const set = (id, value) => {
    document.getElementById(id).textContent =
      (value === null || value === undefined || value === '') ? '—' : value;
  };
  set('ov-name', (profile && profile.name) || ctx.name || ctx.ticker);
  set('ov-ticker', ctx.ticker);
  set('ov-type', profile && profile.quote_type);
  set('ov-exchange', (profile && profile.exchange) || ctx.exchange);
  set('ov-currency', profile && profile.currency);
  set('ov-sector', profile && profile.sector);
  set('ov-industry', profile && profile.industry);
  set('ov-mcap', profile && profile.market_cap != null ? _fmtCompact(profile.market_cap) : null);
  set('ov-pe', profile && profile.trailing_pe != null ? profile.trailing_pe.toFixed(2) : null);
  set('ov-beta', profile && profile.beta != null ? profile.beta.toFixed(2) : null);
  // Server stores dividend_yield already in percent (Yahoo dividendYield unit).
  set('ov-div', profile && profile.dividend_yield != null ? `${profile.dividend_yield.toFixed(2)}%` : null);
  set('ov-shares', profile && profile.shares_outstanding != null ? _fmtCompact(profile.shares_outstanding) : null);
  set('ov-avgvol', profile && profile.average_volume != null ? _fmtCompact(profile.average_volume) : null);

  // 52-week range bar: prefer the Yahoo profile, fall back to the loaded window.
  const high = Number(profile && profile.fifty_two_week_high) || ctx.high52;
  const low = Number(profile && profile.fifty_two_week_low) || ctx.low52;
  const last = Number(ctx.last);
  const bar = document.getElementById('ov-range-bar');
  if (high && low && high > low && last) {
    const pos = Math.min(100, Math.max(0, ((last - low) / (high - low)) * 100));
    document.getElementById('ov-range-marker').style.left = `${pos}%`;
    document.getElementById('ov-range-low').textContent = fmt(low);
    document.getElementById('ov-range-high').textContent = fmt(high);
    bar.classList.add('active');
    bar.classList.remove('empty');
    document.getElementById('ov-range-note').textContent =
      `${(((high - last) / high) * 100).toFixed(1)}% below 52-week high · ${pos.toFixed(0)}% of range`;
  } else {
    bar.classList.remove('active');
    bar.classList.add('empty');
    document.getElementById('ov-range-note').textContent = '52-week range unavailable for this instrument.';
  }

  // Research scorecard strip (equity underwriting) — lazy, never blocks the
  // profile card; renders placeholders and fills when the scorecard lands.
  if (typeof window.renderResearchStrip === 'function') {
    window.renderResearchStrip(ctx.ticker, profile);
  }
}

function renderAssetStats(stats, data) {
  const s = stats || {};
  const el = (id) => document.getElementById(id);
  const last = data ? data.current_price : null;
  _assetStatsContext = {
    name: data ? data.name : null,
    ticker: data ? data.ticker : null,
    exchange: data ? data.exchange : null,
    last,
    high52: s.high_52w,
    low52: s.low_52w,
  };

  el('ast-price').textContent = fmt(last);
  const change = el('ast-change');
  if (s.last_change_pct === null || s.last_change_pct === undefined) {
    change.textContent = '—';
    change.className = 'chip change';
  } else {
    change.textContent = _fmtSignedPct(s.last_change_pct, 2);
    change.className = `chip change ${s.last_change_pct >= 0 ? 'pos' : 'neg'}`;
  }

  const returns = s.returns || {};
  [['ast-r-w1', 'w1'], ['ast-r-m1', 'm1'], ['ast-r-m3', 'm3'], ['ast-r-m6', 'm6'], ['ast-r-ytd', 'ytd'], ['ast-r-y1', 'y1']].forEach(([id, key]) => {
    const node = el(id);
    const value = returns[key];
    if (value === null || value === undefined) {
      node.textContent = '—';
      node.className = 'mono';
    } else {
      node.textContent = _fmtSignedPct(value, 1);
      node.className = `mono ${value >= 0 ? 'pos' : 'neg'}`;
    }
  });

  el('ast-dd').textContent = (s.max_drawdown === null || s.max_drawdown === undefined) ? '—' : `${(s.max_drawdown * 100).toFixed(1)}%`;
  el('ast-atr').textContent = (s.atr14 === null || s.atr14 === undefined) ? '—' : fmt(s.atr14);
  el('ast-atr-note').textContent = (s.atr_pct === null || s.atr_pct === undefined)
    ? 'Mean true range.'
    : `${(s.atr_pct * 100).toFixed(1)}% of last price.`;
  el('ast-avgvol').textContent = _fmtCompact(s.avg_vol_20) || '—';
  let volNote = 'Mean of last 20 bars.';
  if (s.last_vol && s.avg_vol_20) {
    const delta = (s.last_vol - s.avg_vol_20) / s.avg_vol_20;
    volNote = `Latest ${_fmtCompact(s.last_vol)} (${_fmtSignedPct(delta, 0)}).`;
  }
  el('ast-avgvol-note').textContent = volNote;
  el('ast-upshare').textContent = (s.up_day_share === null || s.up_day_share === undefined) ? '—' : `${(s.up_day_share * 100).toFixed(0)}%`;

  const timeframeValue = document.getElementById('timeframe').value;
  el('ast-window').textContent =
    `${s.window_bars || (data ? data.ohlc.length : 0)} bars · ${_timeframeLabel(timeframeValue)} · stats computed on the loaded window`;

  renderAssetOverview();
}

// ── Dashboard cache helpers (user-scoped with legacy fallback, persistent across sessions) ──

function _getDashboardCacheKey(symbol) {
  return window.getUserStorageKey
    ? window.getUserStorageKey(`quant_dash_cache_${symbol}`)
    : `quant_dash_cache_${symbol}`;
}

function _getDashboardCache(symbol) {
  try {
    const key = _getDashboardCacheKey(symbol);
    const raw = localStorage.getItem(key) || localStorage.getItem(`quant_dash_cache_${symbol}`);
    return raw ? JSON.parse(raw) : null;
  } catch (e) {
    return null;
  }
}

function _setDashboardCache(symbol, cachedData) {
  try {
    const key = _getDashboardCacheKey(symbol);
    localStorage.setItem(key, JSON.stringify(cachedData));
  } catch (e) {
    console.warn('Failed to save dashboard cache to localStorage:', e);
  }
}

async function loadAssetProfile(symbol) {
  try {
    const payload = await getJson(`/api/asset-profile?symbol=${encodeURIComponent(symbol)}`);
    _assetProfile = (payload && payload.available && payload.profile) ? payload.profile : null;
    // Best-effort write-back so a cache restore shows the profile instantly.
    const cached = _getDashboardCache(symbol);
    if (cached) {
      cached.profile = _assetProfile;
      _setDashboardCache(symbol, cached);
    }
  } catch (err) {
    _assetProfile = null;
  }
  renderAssetOverview();
}

function _displayDashboardResults(data, timestamp, forceRefresh = false) {
  document.getElementById('kpi-ticker').textContent = data.name || data.ticker;
  document.getElementById('kpi-price').textContent = fmt(data.current_price);
  document.getElementById('kpi-return').textContent = `${(data.expected_return * 100).toFixed(2)}%`;
  document.getElementById('kpi-pgain').textContent = `${(data.prob_gain * 100).toFixed(1)}%`;
  document.getElementById('kpi-vol').textContent = `${(data.annualized_vol * 100).toFixed(1)}%`;
  document.getElementById('kpi-var').textContent = `-${(data.var_loss_pct * 100).toFixed(2)}%`;
  document.getElementById('kpi-cvar').textContent = `-${(data.cvar_loss_pct * 100).toFixed(2)}%`;
  document.getElementById('kpi-rr').textContent = data.risk_reward.toFixed(2);
  renderAssetStats(data.asset_stats, data);
  loadAssetProfile(data.symbol);
  currentMarket = {
    ticker: data.ticker,
    exchange: data.exchange,
    currentPrice: data.current_price,
    lastDate: data.ohlc.length ? data.ohlc[data.ohlc.length - 1].datetime : null,
    symbol: data.symbol,
  };
  syncAutomaticPricingInputs();

  const dates = data.ohlc.map((row) => row.datetime);

  // Load TradingView chart with OHLC data
  renderDashboardChart(data, forceRefresh);
  _saveDashboardState(data.symbol, data.ticker);
  if (window.QuantTimeSeries && typeof window.QuantTimeSeries.setPrimarySymbol === 'function') {
    window.QuantTimeSeries.setPrimarySymbol(data.symbol);
  }

  const lastDate = dates.length ? new Date(dates[dates.length - 1].replace(' ', 'T')) : new Date();
  const futureX = Array.from({ length: data.mean_path.length }, (_, i) => {
    const date = new Date(lastDate);
    date.setDate(date.getDate() + i);
    return date.toISOString().slice(0, 10);
  });
  const pathColor = 'rgba(57, 185, 118, .22)';
  const meanColor = '#39b976';

  const forecastTraces = data.paths.map((path) => ({
    x: futureX,
    y: path,
    mode: 'lines',
    type: 'scatter',
    line: { color: pathColor, width: 1 },
    hoverinfo: 'skip',
    showlegend: false,
  }));
  forecastTraces.push({
    x: futureX,
    y: data.mean_path,
    mode: 'lines',
    type: 'scatter',
    name: 'Forecast mean',
    line: { color: meanColor, width: 3 },
  });

  // Un-hide the chart sections BEFORE plotting so Plotly can measure the real
  // (responsive) container width instead of falling back to its 700px default
  // and overflowing the layout on small screens.
  document.getElementById('dashboard-empty').hidden = true;
  document.querySelectorAll('.dashboard-upper, .dashboard-lower').forEach((el) => {
    el.hidden = false;
  });

  Plotly.newPlot('dashboard-hist-chart', [{
    x: data.terminal,
    type: 'histogram',
    marker: { color: '#8b80ff' },
    // No explicit xbins: a hardcoded bin width breaks on price scales it wasn't
    // tuned for (one 0-10 bin for a $4 stock, ~7k empty bins for BTC). Plotly's
    // autobin picks a sane width for whatever range the terminal data spans.
    hovertemplate: '%{x}<br>Count: %{y}<extra></extra>',
  }], {
    ...layoutBase,
    hovermode: 'x',
    dragmode: false,
    xaxis: {
      ...layoutBase.xaxis,
      title: 'Terminal price',
      fixedrange: true,          // disable zoom-in/out on the x axis
      showspikes: true,          // vertical guide line that follows the cursor
      spikemode: 'across',
      spikesnap: 'cursor',
      spikethickness: 1,
      spikecolor: 'rgba(139, 128, 255, 0.45)',
      spikedash: 'dot',
    },
    yaxis: {
      ...layoutBase.yaxis,
      title: 'Count',
      fixedrange: true,          // disable zoom-in/out on the y axis
    },
    shapes: [{
      type: 'line',
      xref: 'x',
      yref: 'paper',
      x0: data.current_price,
      x1: data.current_price,
      y0: 0,
      y1: 1,
      line: {
        color: '#ef5350',
        width: 2,
        dash: 'dash'
      }
    }]
  }, {
    responsive: true,
    displayModeBar: false,
    scrollZoom: false,           // disable mouse-wheel zoom
    doubleClick: false,          // disable double-click zoom/reset
  });

  if (Array.isArray(data.paths) && data.paths.length > 0) {
    Plotly.newPlot('dashboard-forecast-chart', forecastTraces, {
      ...layoutBase,
      height: 340,
      hovermode: 'x unified',
      xaxis: {
        ...layoutBase.xaxis,
        title: 'Forecast dates',
        type: 'date',
        rangeslider: { visible: false },
        fixedrange: true,
      },
      yaxis: {
        ...layoutBase.yaxis,
        title: 'Simulated price',
        fixedrange: true,
      },
      showlegend: false,
    }, {
      responsive: true,
      displaylogo: false,
      displayModeBar: false,
      scrollZoom: false,
    });
  }
  resizeDashboardCharts();
  setStatus('Ready');
  debouncedSaveSettings();
  
  // Start relative age tracker
  startRefreshAgeTracker(timestamp);
}

async function runDashboard(forceRefresh = false, isBoot = false) {
  const btn = document.getElementById('run-dashboard');
  const errorBox = document.getElementById('dashboard-error');
  errorBox.hidden = true;

  let symbol = document.getElementById('instrument-symbol').value.trim();
  if (!symbol) {
    symbol = document.getElementById('instrument-search').value.trim().toUpperCase();
  }
  if (!symbol) {
    if (!isBoot) {
      errorBox.textContent = 'Please select an instrument to refresh the dashboard.';
      errorBox.hidden = false;
    }
    setStatus('Waiting for instrument');
    return null;
  }

  const timeframe = document.getElementById('timeframe').value;
  const lookback = Number(document.getElementById('lookback').value);
  const simulations = Number(document.getElementById('simulations').value);
  const horizon = Number(document.getElementById('horizon').value);
  const drift = Number(document.getElementById('drift').value);
  const volatility = Number(document.getElementById('volatility').value);

  // ── Cache Lookup (used on page boot, tab restore, and parameter checks) ──
  if (!forceRefresh) {
    const cached = _getDashboardCache(symbol);
    if (cached) {
      try {
        const match = cached.timeframe === timeframe &&
                      cached.lookback === lookback &&
                      cached.simulations === simulations &&
                      cached.horizon === horizon &&
                      cached.drift === drift &&
                      cached.volatility === volatility;

        const hasValidPaths = Array.isArray(cached.data?.paths) && cached.data.paths.length > 0;

        // Restore cached calculation indefinitely (no artificial TTL expiration)
        if (match && cached.data && hasValidPaths) {
          _assetProfile = cached.profile || null;
          _displayDashboardResults(cached.data, cached.ts, false);
          return cached.data;
        }
      } catch (err) {
        console.warn('Failed to restore dashboard cache:', err);
      }
    }

    // Cache miss or configuration mismatch when forceRefresh is false:
    // DO NOT make a network call to /api/dashboard. Only explicit user clicks
    // on the "Refresh dashboard" button may trigger network calculation.
    if (isBoot) {
      setStatus('Waiting for refresh');
    } else {
      setStatus('Ready');
    }
    return null;
  }

  // ── Manual Network Calculation (Only when forceRefresh === true) ──
  // 3-second cooldown for network calculation
  if (_dashboardCooldownTimer) return;
  _startDashboardCooldown(btn);

  btn.classList.add('loading');
  setStatus('Loading OHLC', 'loading');
  try {
    const data = await postJson('/api/dashboard', {
      symbol,
      timeframe,
      lookback,
      simulations,
      horizon,
      drift,
      volatility,
    }, { isBoot, silent: isBoot });

    const timestamp = Date.now();
    _displayDashboardResults(data, timestamp, forceRefresh);

    // Save to Cache indefinitely
    _setDashboardCache(symbol, {
      timeframe,
      lookback,
      simulations,
      horizon,
      drift,
      volatility,
      data,
      ts: timestamp,
    });

    btn.classList.remove('loading');
    return data;
  } catch (error) {
    btn.classList.remove('loading');
    if (isBoot) {
      console.warn('Dashboard boot load deferred or limit reached:', error.message);
      setStatus('Waiting for ticker');
      return null;
    }
    if (error.creditError || error.message.includes('402')) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
      setStatus('Credits required', 'error');
    } else if (error.fairUseLimit || error.message.toLowerCase().includes('fair-use') || error.message.toLowerCase().includes('limit')) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
      setStatus('Fair-use limit reached', 'error');
    } else {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
      setStatus('Data error', 'error');
    }
    return null;
  }
}

function renderPricingTabs() {
  const holder = document.getElementById('pricing-tabs');
  holder.innerHTML = '';
  [['vanilla', 'Vanilla'], ['lattice', 'Lattice'], ['advanced', 'Advanced']].forEach(([key, label]) => {
    const btn = document.createElement('button');
    btn.className = `tab${key === currentPricingCat ? ' active' : ''}`;
    btn.textContent = label;
    if (allowedPricingModels.size > 0) {
      const catModels = pricingModels[key] || [];
      const hasAccess = catModels.some(m => allowedPricingModels.has(m.key));
      btn.style.opacity = hasAccess ? '1' : '0.4';
      btn.style.pointerEvents = hasAccess ? '' : 'none';
      btn.title = hasAccess ? '' : 'Upgrade to access';
    }
    btn.addEventListener('click', () => {
      currentPricingCat = key;
      currentPricingModel = pricingModels[key][0];
      renderPricingTabs();
      renderPricingList();
      renderPricingDetail();
      debouncedSaveSettings();
    });
    holder.appendChild(btn);
  });
}

function renderPricingList() {
  const holder = document.getElementById('pricing-model-list');
  if (!holder) return;
  holder.innerHTML = '';

  const catSelect = document.getElementById('pl-cat-select');
  if (catSelect && catSelect.value !== currentPricingCat) {
    catSelect.value = currentPricingCat;
  }

  const models = pricingModels[currentPricingCat] || [];
  models.forEach((model) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    const isRestricted = allowedPricingModels.size > 0 && !allowedPricingModels.has(model.key);
    const isActive = model.key === currentPricingModel.key;
    btn.className = `pl-model-btn model-card${isActive ? ' active' : ''}${isRestricted ? ' greyed-out' : ''}`;
    btn.setAttribute('role', 'tab');
    btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
    btn.setAttribute('data-model', model.key);
    btn.title = isRestricted ? `${model.name} — Upgrade to access` : model.desc;
    btn.innerHTML = `<span class="pl-model-btn-name">${model.name}</span>${isRestricted ? '<span class="pl-model-lock" aria-hidden="true">🔒</span>' : ''}`;
    btn.addEventListener('click', () => {
      currentPricingModel = model;
      renderPricingList();
      renderPricingDetail();
      debouncedSaveSettings();
    });
    holder.appendChild(btn);
  });
}

const pricingFieldTooltips = {
  'Spot': 'Current market price of the underlying asset.',
  'Forward': 'Delivery price agreed upon in a forward contract.',
  'Strike': 'The set price at which the option holder can buy or sell the underlying asset.',
  'Rate': 'Annualized risk-free interest rate (e.g. US Treasury yield).',
  'Vol': 'Annualized expected volatility of the underlying asset price.',
  'Maturity': 'Time remaining until option expiration, expressed in years.',
  'Steps': 'Number of time steps/nodes in the lattice tree calculations.',
  'Option': 'Option contract type: Call (right to buy) or Put (right to sell).',
  'Style': 'Option execution style: American (anytime before expiry) or European (expiry only).',
  'V0': 'Initial variance (square of volatility) of the asset price.',
  'Kappa': 'Speed of mean reversion of the variance process.',
  'Theta': 'Long-term mean level of the variance process.',
  'Short rate': 'Instantaneous risk-free interest rate.',
  'Mean rev': 'Speed at which the short rate reverts back to its long-term average.',
  'Long run': 'Long-term average short rate level.',
  'Tenor': 'Option maturity or contract term length in years.',
  'Curve pts': 'Number of points to generate along the interest rate curve.',
  'Jump lambda': 'Annual expected frequency of price jumps.',
  'Jump mu': 'Average percentage change in asset price when a jump occurs.',
  'Jump sigma': 'Volatility of the jump size (how much jump sizes vary).',
  'Div yield': 'Expected continuous dividend yield of the underlying. Raises put prices, lowers call prices.',
  'Xi': 'Vol of vol: how much the variance process itself fluctuates.',
  'Rho': 'Correlation between the spot process and the variance process. Negative = vol spikes on down-moves.'
};

/**
 * Dispatch entry kept under the historical name so all existing call sites
 * are untouched. Pricing Lab registers QN.onPricingDetailRendered (explicit
 * registration replaces the legacy window monkey-patch).
 */
function renderPricingDetail() {
  const result = renderPricingDetailBase();
  if (window.QN && typeof QN.onPricingDetailRendered === 'function') {
    try { QN.onPricingDetailRendered(); } catch (e) { console.error('pricing render hook failed', e); }
  }
  return result;
}

function renderPricingDetailBase() {
  document.getElementById('pricing-title').textContent = currentPricingModel.name;
  document.getElementById('pricing-desc').textContent = currentPricingModel.desc;
  const holder = document.getElementById('pricing-fields');
  holder.innerHTML = '';
  currentPricingModel.fields.forEach(([label, val]) => {
    const isSelect = Object.prototype.hasOwnProperty.call(selectFieldOptions, label);
    const type = typeof val === 'number' ? 'number' : 'text';
    const step = Number.isInteger(val) ? '1' : '0.01';
    const div = document.createElement('div');
    div.className = 'field';
    const canAuto = label === 'Spot' || label === 'Forward';
    const autoControls = canAuto
      ? `<select class="spot-source" data-label="${label}"><option value="auto" selected>Automatic</option><option value="manual">Manual</option></select>`
      : '';
    const control = isSelect
      ? `<select class="pricing-input" data-label="${label}">${selectFieldOptions[label].map((option) => `<option value="${option}"${option === val ? ' selected' : ''}>${option}</option>`).join('')}</select>`
      : `<input class="pricing-input" data-label="${label}" type="${type}" value="${val}" ${type === 'number' ? `step="${step}"` : ''}>`;
    const tooltipText = pricingFieldTooltips[label] || 'Parameter for the pricing model.';
    div.innerHTML = `<label>${label} <span class="info-icon" data-tooltip="${tooltipText}">ⓘ</span></label>${autoControls}${control}`;
    holder.appendChild(div);
  });
  holder.querySelectorAll('.pricing-input').forEach((input) => {
    input.addEventListener(input.tagName === 'SELECT' ? 'change' : 'input', () => {
      debouncedSaveSettings();
    });
  });
  holder.querySelectorAll('.spot-source').forEach((select) => {
    select.addEventListener('change', () => {
      syncAutomaticPricingInputs();
      debouncedSaveSettings();
    });
  });
  syncAutomaticPricingInputs();

  // Disable inputs and add greyed-out class if current model is restricted (only after plan data loaded)
  const restricted = allowedPricingModels.size > 0 && !allowedPricingModels.has(currentPricingModel.key);
  const workbench = document.getElementById('pricing-workbench');
  if (workbench) {
    workbench.classList.toggle('greyed-out', restricted);
  }

  holder.querySelectorAll('.pricing-input').forEach(input => {
    // Don't re-enable auto-disabled inputs (they're managed by syncAutomaticPricingInputs)
    if (!restricted && input.disabled) return;
    input.disabled = restricted;
  });
  holder.querySelectorAll('.spot-source').forEach(sel => { sel.disabled = restricted; });
  const runBtn = document.getElementById('run-pricing');
  if (runBtn) runBtn.disabled = restricted;

  // Show only the banner for the currently selected model
  document.querySelectorAll('.upgrade-banner[data-owner^="pricing-"]').forEach(b => {
    b.style.display = b.dataset.owner === `pricing-${currentPricingModel.key}` ? '' : 'none';
  });
}

async function runPricing() {
  // Skip if current model is restricted by plan
  if (allowedPricingModels.size > 0 && !allowedPricingModels.has(currentPricingModel.key)) return;
  const btn = document.getElementById('run-pricing');
  const errorBox = document.getElementById('pricing-error');
  if (!btn) return;

  // 3-second cooldown
  if (pricingCooldown) return;
  pricingCooldown = true;
  setTimeout(() => { pricingCooldown = false; }, 3000);

  // Clear previous error state
  if (errorBox) errorBox.hidden = true;
  document.querySelectorAll('#pricing-fields .field').forEach(f => f.classList.remove('field-missing'));
  document.querySelectorAll('#pricing-fields .pricing-input').forEach(el => el.style.borderColor = '');

  // Validate: collect fields and check for missing numeric values
  const fields = {};
  const missing = [];
  document.querySelectorAll('#pricing-fields .pricing-input').forEach(input => {
    const label = input.dataset.label;
    const raw = input.value.trim();
    if (input.type === 'number') {
      if (raw === '' || isNaN(Number(raw))) {
        missing.push(label);
        input.style.borderColor = '#d6697b';
        input.closest('.field')?.classList.add('field-missing');
      } else {
        fields[label] = Number(raw);
      }
    } else {
      if (raw === '') {
        missing.push(label);
        input.style.borderColor = '#d6697b';
        input.closest('.field')?.classList.add('field-missing');
      } else {
        fields[label] = raw;
      }
    }
  });

  if (missing.length > 0) {
    if (errorBox) {
      errorBox.innerHTML = `<strong>Missing values:</strong> ${missing.join(', ')}`;
      errorBox.hidden = false;
    }
    pricingCooldown = false;  // reset cooldown on validation failure so user can retry immediately
    return;
  }

  btn.classList.add('loading');
  setStatus('Pricing', 'loading');
  try {
    const data = await postJson('/api/pricing', { model: currentPricingModel.key, fields });
    document.getElementById('pricing-kpi-price').textContent = fmt(data.price);
    document.getElementById('pricing-kpi-delta').textContent = fmt(data.delta, 3);
    document.getElementById('pricing-kpi-vega').textContent = fmt(data.vega, 3);
    Plotly.newPlot('pricing-chart', [{
      x: data.spot_series,
      y: data.price_series,
      mode: 'lines',
      type: 'scatter',
      line: { color: '#2563eb', width: 3 },
    }], {
      ...layoutBase,
      xaxis: { ...layoutBase.xaxis, title: 'Underlying / state' },
      yaxis: { ...layoutBase.yaxis, title: 'Model price' },
    }, { responsive: true, displayModeBar: false });
    btn.classList.remove('loading');
    setStatus('Ready');
  } catch (error) {
    btn.classList.remove('loading');
    if (error.creditError || error.message.includes('402')) {
      if (errorBox) { errorBox.textContent = error.message; errorBox.hidden = false; }
    } else {
      if (errorBox) { errorBox.textContent = error.message; errorBox.hidden = false; }
    }
    setStatus('Data error', 'error');
  }
}

async function runStrategy() {
  if (document.getElementById('strategies')?.classList.contains('greyed-out')) return;
  const btn = document.getElementById('run-strategy');
  btn.classList.add('loading');
  setStatus('Backtest', 'loading');
  try {
    const data = await postJson('/api/strategy', {
      gross: Number(document.getElementById('gross-exposure').value),
      hit_rate: Number(document.getElementById('hit-rate').value),
      avg_win: Number(document.getElementById('avg-win').value),
      avg_loss: Number(document.getElementById('avg-loss').value),
      slippage: Number(document.getElementById('slippage').value),
    });
    document.getElementById('strategy-kpi-edge').textContent = `${(data.edge * 100).toFixed(2)}%`;
    document.getElementById('strategy-kpi-net').textContent = `${(data.net * 100).toFixed(2)}%`;
    document.getElementById('strategy-kpi-kelly').textContent = data.kelly.toFixed(2);
    Plotly.newPlot('strategy-equity-chart', [{
      x: data.x,
      y: data.equity,
      mode: 'lines',
      type: 'scatter',
      line: { color: '#39b976', width: 3 },
    }], {
      ...layoutBase,
      xaxis: { ...layoutBase.xaxis, title: 'Trades' },
      yaxis: { ...layoutBase.yaxis, title: 'Equity' },
    }, { responsive: true, displayModeBar: false });
    btn.classList.remove('loading');
    setStatus('Ready');
  } catch (error) {
    btn.classList.remove('loading');
    setStatus(error.message, 'error');
  }
}

_safeBindClick('run-dashboard', () => runDashboard(true));
_safeBindClick('run-pricing', runPricing);
_safeBindClick('run-strategy', runStrategy);

// ── TradingView Chart toolbar bindings ──
if (document.readyState === 'complete' || document.readyState === 'interactive') {
  _bindChartToolbar();
} else {
  document.addEventListener('DOMContentLoaded', _bindChartToolbar);
}

// ── Auto-refresh on ticker change (throttled) ──
const instrumentSearch = document.getElementById('instrument-search');
if (instrumentSearch) {
  instrumentSearch.addEventListener('instrumentSelected', () => {
    // Custom event dispatched by instrument picker when a result is selected
    _throttledDashboardRefresh();
  });
}

// ── Auto-refresh on timeframe change (throttled) ──
const timeframeSelect = document.getElementById('timeframe');
if (timeframeSelect) {
  timeframeSelect.addEventListener('change', () => {
    _throttledDashboardRefresh();
  });
}

// ── Restore last ticker from localStorage on page load ──
function restoreDashboardState() {
  try {
    const saved = JSON.parse(localStorage.getItem(window.getUserStorageKey('quant_dashboard_state')) || '{}');
    if (saved.symbol && saved.timeframe) {
      const symbolInput = document.getElementById('instrument-symbol');
      const searchInput = document.getElementById('instrument-search');
      const tfSelect = document.getElementById('timeframe');
      const lookbackInput = document.getElementById('lookback');
      if (symbolInput) symbolInput.value = saved.symbol;
      if (searchInput) searchInput.value = saved.tickerDisplay || saved.symbol;
      if (tfSelect && saved.timeframe) tfSelect.value = saved.timeframe;
      if (lookbackInput && saved.lookback) lookbackInput.value = saved.lookback;

      // Auto-load after a short delay (boot mode)
      setTimeout(() => { runDashboard(false, true); }, 200);
    }
  } catch (e) { /* ignore */ }
}

// ── Save dashboard state on successful refresh ──
function _saveDashboardState(symbol, tickerDisplay) {
  try {
    const lookbackInput = document.getElementById('lookback');
    localStorage.setItem(window.getUserStorageKey('quant_dashboard_state'), JSON.stringify({
      symbol,
      tickerDisplay,
      timeframe: document.getElementById('timeframe').value,
      lookback: lookbackInput ? Number(lookbackInput.value) : 500,
      ts: Date.now(),
    }));
  } catch (e) { /* ignore */ }
}
// Note: Time Series Tab switcher logic is fully handled in timeseries.js

let trendingInstruments = [];

async function loadTrendingInstruments() {
  try {
    const data = await getJson('/api/trending-instruments');
    trendingInstruments = data.trending || [];
  } catch (e) {
    trendingInstruments = [
      {symbol: 'AAPL', name: 'Apple Inc.', type: 'Equity', exchange: 'NASDAQ'},
      {symbol: 'TSLA', name: 'Tesla Inc.', type: 'Equity', exchange: 'NASDAQ'},
      {symbol: 'RELIANCE.NS', name: 'Reliance Industries', type: 'Equity', exchange: 'NSE'},
      {symbol: 'ASML.AS', name: 'ASML Holding N.V.', type: 'Equity', exchange: 'Amsterdam'},
      {symbol: '0700.HK', name: 'Tencent Holdings', type: 'Equity', exchange: 'HKEX'}
    ];
  }
}

function getRecentInstruments() {
  try {
    return JSON.parse(localStorage.getItem(window.getUserStorageKey('recent_instruments'))) || [];
  } catch (e) {
    return [];
  }
}

function addRecentInstrument(item) {
  let recents = getRecentInstruments();
  recents = recents.filter(x => x.symbol !== item.symbol);
  recents.unshift(item);
  if (recents.length > 5) recents.pop();
  localStorage.setItem(window.getUserStorageKey('recent_instruments'), JSON.stringify(recents));
}

function initInstrumentSearch() {
  const searchInput = document.getElementById('instrument-search');
  const symbolInput = document.getElementById('instrument-symbol');
  const dropdown = document.getElementById('instrument-dropdown');
  let activeIndex = -1;
  let currentResults = [];

  if (!searchInput || !dropdown) return;

  function renderDropdown(items, title = '') {
    dropdown.innerHTML = '';
    currentResults = items;
    activeIndex = -1;

    if (items.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'no-results';
      empty.textContent = 'No instruments found';
      dropdown.appendChild(empty);
      dropdown.hidden = false;
      return;
    }

    if (title) {
      const header = document.createElement('div');
      header.className = 'instrument-section-title';
      header.textContent = title;
      dropdown.appendChild(header);
    }

    items.forEach((item, index) => {
      const row = document.createElement('div');
      row.className = 'instrument-result';
      row.dataset.index = index;

      const tickerDisplay = item.symbol.split('.')[0];
      const exch = item.exchange || 'US';

      row.innerHTML = `
        <div class="ir-ticker">${tickerDisplay}</div>
        <div class="ir-name">${item.name}</div>
        <div class="ir-meta">
          <span class="ir-badge exchange">${exch}</span>
          <span class="ir-badge type">${item.type || 'Equity'}</span>
        </div>
      `;

      row.addEventListener('click', () => selectItem(item));
      dropdown.appendChild(row);
    });

    dropdown.hidden = false;
  }

  function renderDefaultPicks() {
    const recents = getRecentInstruments();
    dropdown.innerHTML = '';
    currentResults = [];
    activeIndex = -1;

    let hasContent = false;

    if (recents.length > 0) {
      hasContent = true;
      const header = document.createElement('div');
      header.className = 'instrument-section-title';
      header.textContent = 'Recent Picks';
      dropdown.appendChild(header);

      recents.forEach((item) => {
        const row = document.createElement('div');
        row.className = 'instrument-result';
        const index = currentResults.length;
        currentResults.push(item);
        row.dataset.index = index;

        const tickerDisplay = item.symbol.split('.')[0];
        row.innerHTML = `
          <div class="ir-ticker">${tickerDisplay}</div>
          <div class="ir-name">${item.name}</div>
          <div class="ir-meta">
            <span class="ir-badge exchange">${item.exchange || 'US'}</span>
            <span class="ir-badge type">${item.type || 'Equity'}</span>
          </div>
        `;
        row.addEventListener('click', () => selectItem(item));
        dropdown.appendChild(row);
      });
    }

    const trendingToShow = trendingInstruments.slice(0, 5);
    if (trendingToShow.length > 0) {
      hasContent = true;
      const header = document.createElement('div');
      header.className = 'instrument-section-title';
      header.textContent = 'Trending Instruments';
      dropdown.appendChild(header);

      trendingToShow.forEach((item) => {
        const row = document.createElement('div');
        row.className = 'instrument-result';
        const index = currentResults.length;
        currentResults.push(item);
        row.dataset.index = index;

        const tickerDisplay = item.symbol.split('.')[0];
        row.innerHTML = `
          <div class="ir-ticker">${tickerDisplay}</div>
          <div class="ir-name">${item.name}</div>
          <div class="ir-meta">
            <span class="ir-badge exchange">${item.exchange || 'US'}</span>
            <span class="ir-badge type">${item.type || 'Equity'}</span>
          </div>
        `;
        row.addEventListener('click', () => selectItem(item));
        dropdown.appendChild(row);
      });
    }

    dropdown.hidden = !hasContent;
  }

  function selectItem(item) {
    symbolInput.value = item.symbol;
    searchInput.value = formatSymbolForInput(item.symbol);
    addRecentInstrument(item);
    dropdown.hidden = true;
    debouncedSaveSettings();
    if (instrumentSearch) {
      instrumentSearch.dispatchEvent(new CustomEvent('instrumentSelected', { detail: item }));
    }
  }

  const debouncedSearch = debounce(async (query) => {
    if (!query) {
      renderDefaultPicks();
      return;
    }
    try {
      const data = await getJson(`/api/search-instrument?q=${encodeURIComponent(query)}`);
      renderDropdown(data.results || [], 'Search Results');
    } catch (e) {
      renderDropdown([], 'Search Results');
    }
  }, 250);

  searchInput.addEventListener('input', (e) => {
    debouncedSearch(e.target.value.trim());
  });

  searchInput.addEventListener('focus', () => {
    if (searchInput.value.trim() === '') {
      renderDefaultPicks();
    } else {
      debouncedSearch(searchInput.value.trim());
    }
  });

  document.addEventListener('click', (e) => {
    if (!searchInput.contains(e.target) && !dropdown.contains(e.target)) {
      dropdown.hidden = true;
    }
  });

  searchInput.addEventListener('keydown', (e) => {
    if (dropdown.hidden) return;

    const rows = dropdown.querySelectorAll('.instrument-result');
    if (rows.length === 0) return;

    if (e.key === 'ArrowDown') {
      e.preventDefault();
      activeIndex++;
      if (activeIndex >= rows.length) activeIndex = 0;
      updateActiveRow(rows);
    } else if (e.key === 'ArrowUp') {
      e.preventDefault();
      activeIndex--;
      if (activeIndex < 0) activeIndex = rows.length - 1;
      updateActiveRow(rows);
    } else if (e.key === 'Enter') {
      if (activeIndex >= 0 && activeIndex < currentResults.length) {
        e.preventDefault();
        selectItem(currentResults[activeIndex]);
      }
    } else if (e.key === 'Escape') {
      dropdown.hidden = true;
      searchInput.blur();
    }
  });

  function updateActiveRow(rows) {
    rows.forEach((row, idx) => {
      row.classList.toggle('active', idx === activeIndex);
      if (idx === activeIndex) {
        row.scrollIntoView({ block: 'nearest' });
      }
    });
  }
}

// Activate the URL tab before the first paint (defer scripts run pre-paint),
// so refreshing or opening a shared link lands on the right screen without
// the dashboard flashing first.
const urlTab = getUrlTab();
if (urlTab) activateScreen(urlTab);

window.addEventListener('load', () => {
  renderPricingTabs();
  renderPricingList();
  renderPricingDetail();
  initInstrumentSearch();
  loadTrendingInstruments();

  const storedToast = sessionStorage.getItem('toast_message');
  const storedType = sessionStorage.getItem('toast_type') || 'info';
  if (storedToast) {
    showToast(storedToast, storedType);
    sessionStorage.removeItem('toast_message');
    sessionStorage.removeItem('toast_type');
  }

  refreshAuthState().then(async () => {
    if (activeUser) {
      const settings = await loadAppSettings();
      let hasServerSettings = false;
      if (settings?.dashboard?.instrument || (settings?.dashboard?.ticker && settings?.dashboard?.exchange)) {
        hasServerSettings = true;
      }
      if (!hasServerSettings) {
        restoreDashboardState();
      } else {
        await runDashboard(false, true);
      }
    }
    setStatus('Waiting for ticker');
  });
});

// TradingView Integration — imported from static/tv-chart.js & static/tv-datafeed.js

// NEWS TERMINAL — Fetch, render, filter, stats
