/* Quant Neeti Watchlist — groups, symbols, TradingView widgets */

(function () {
  'use strict';

  let groups = [];
  let limits = { used: 0, max: 15, plan: 'free' };
  let activeGroupId = null;
  let loaded = false;
  let loading = false;
  let notesVisible = false;
  let searchActiveIndex = -1;
  let searchResults = [];
  let notesSaveTimers = {};

  const $ = (id) => document.getElementById(id);

  async function deleteJson(url) {
    const response = await fetch(url, {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    });
    const text = await response.text();
    let payload;
    try {
      payload = text ? JSON.parse(text) : {};
    } catch (err) {
      throw new Error('Server returned non-JSON response');
    }
    if (!response.ok) {
      throw new Error(payload.error || payload.message || `Request failed: ${response.status}`);
    }
    return payload;
  }

  function toast(msg, type) {
    if (typeof showToast === 'function') showToast(msg, type || 'success');
  }

  function totalItems() {
    return groups.reduce((n, g) => n + (g.items ? g.items.length : 0), 0);
  }

  const wlScoreCache = new Map(); // symbol -> { score, ok }

  function wlScoreBadgeEl(symbol) {
    const span = document.createElement('span');
    const cached = wlScoreCache.get(String(symbol).toUpperCase());
    if (!cached) {
      span.className = 'wl-score-badge is-na';
      span.textContent = '—';
      span.title = 'Not scored yet';
      return span;
    }
    if (!cached.ok) {
      span.className = 'wl-score-badge is-na';
      span.textContent = 'n/a';
      span.title = cached.error || 'Scorecard unavailable';
      return span;
    }
    const score = cached.score;
    span.className = `wl-score-badge ${score === null || score === undefined ? 'is-na' : score >= 70 ? 'is-good' : score >= 45 ? 'is-mid' : 'is-bad'}`;
    span.textContent = score === null || score === undefined ? 'n/a' : String(score);
    span.title = `Underwriting score ${score === null || score === undefined ? 'n/a (insufficient evidence)' : score + '/100'}`;
    return span;
  }

  async function wlScoreAll() {
    const group = getActiveGroup();
    const items = (group && group.items) || [];
    const symbols = [];
    items.forEach((it) => {
      const sym = String(it.symbol || '').toUpperCase();
      if (sym && symbols.indexOf(sym) === -1) symbols.push(sym);
    });
    if (!symbols.length) {
      toast('Add symbols first', 'error');
      return;
    }
    const batch = symbols.slice(0, 10);
    if (symbols.length > 10) toast(`Scoring first 10 of ${symbols.length} symbols`);
    try {
      const res = await postJson('/api/research/scorecards', { symbols: batch });
      (res.results || []).forEach((r) => {
        const score = r.ok ? ((r.scorecard || {}).underwriting_score || {}).value : null;
        wlScoreCache.set(r.symbol, r.ok
          ? { ok: true, score }
          : { ok: false, error: r.error });
      });
      renderSymbolList();
    } catch (err) {
      toast(err.message || 'Scoring failed', 'error');
    }
  }

  function getActiveGroup() {
    if (!groups.length) return null;
    return groups.find((g) => g.id === activeGroupId) || groups[0];
  }

  function allItemsFlat() {
    const out = [];
    groups.forEach((g) => {
      (g.items || []).forEach((it) => out.push({ ...it, group_name: g.name }));
    });
    return out;
  }

  function uniqueTvSymbols() {
    const seen = new Set();
    const list = [];
    allItemsFlat().forEach((it) => {
      const tv = it.tv_symbol || it.symbol;
      if (tv && !seen.has(tv)) {
        seen.add(tv);
        list.push({
          proName: tv,
          title: (it.display_name || it.symbol || '').slice(0, 24),
        });
      }
    });
    return list;
  }

  function updateLimitBadge() {
    const el = $('wl-limit-badge');
    if (!el) return;
    const used = limits.used != null ? limits.used : totalItems();
    const max = limits.max != null ? limits.max : 15;
    el.textContent = `${used} / ${max}`;
    el.title = `Watchlist symbols (${limits.plan || 'free'} plan)`;
    el.classList.toggle('wl-limit-near', used >= max * 0.8 && used < max);
    el.classList.toggle('wl-limit-full', used >= max);
  }

  function setEmptyState(isEmpty) {
    const empty = $('wl-empty-state');
    const content = $('wl-content');
    if (empty) empty.hidden = !isEmpty;
    if (content) content.hidden = isEmpty;
  }

  function destroyWidget(container) {
    if (!container) return;
    container.innerHTML = '';
  }

  function injectTvScript(container, widgetType, config) {
    if (!container) return;
    destroyWidget(container);
    if (!container.classList.contains('tradingview-widget-container')) {
      container.classList.add('tradingview-widget-container');
    }
    const inner = document.createElement('div');
    inner.className = 'tradingview-widget-container__widget';
    container.appendChild(inner);
    const script = document.createElement('script');
    script.type = 'text/javascript';
    script.src = `https://s3.tradingview.com/external-embedding/embed-widget-${widgetType}.js`;
    script.nonce = (document.querySelector('meta[name="csp-nonce"]') || {}).content || '';
    script.async = true;
    script.text = JSON.stringify(config);
    container.appendChild(script);
  }

  function isDarkTheme() {
    return true;
  }

  const GLOBAL_TICKER_SYMBOLS = [
    /* === 1. GLOBAL & REGIONAL INDICES === */
    { proName: "FOREXCOM:SPXUSD", title: "S&P 500" },
    { proName: "FOREXCOM:NSXUSD", title: "Nasdaq 100" },
    { proName: "FOREXCOM:DJI", title: "Dow Jones" },
    { proName: "INDEX:NKY", title: "Nikkei 225" },
    { proName: "FOREXCOM:DE30", title: "DAX 40" },
    { proName: "FOREXCOM:UK100", title: "FTSE 100" },

    /* === 2. KEY COMMODITIES === */
    { proName: "TVC:GOLD", title: "Gold" },
    { proName: "TVC:SILVER", title: "Silver" },
    { proName: "TVC:USOIL", title: "Crude Oil (WTI)" },
    { proName: "TVC:NGAS", title: "Natural Gas" },

    /* === 3. FOREX PAIRS === */
    { proName: "FX:EURUSD", title: "EUR/USD" },
    { proName: "FX:GBPUSD", title: "GBP/USD" },
    { proName: "FX:USDJPY", title: "USD/JPY" },
    { proName: "FX:USDCHF", title: "USD/CHF" },
    { proName: "FX:AUDUSD", title: "AUD/USD" },
    { proName: "FX:USDINR", title: "USD/INR" },

    /* === 4. CRYPTOCURRENCIES === */
    { proName: "BINANCE:BTCUSDT", title: "Bitcoin" },
    { proName: "BINANCE:ETHUSDT", title: "Ethereum" },
    { proName: "BINANCE:SOLUSDT", title: "Solana" },
    { proName: "BINANCE:BNBUSDT", title: "BNB" },
    { proName: "BINANCE:XRPUSDT", title: "XRP" },

    /* === 5. TOP US MEGA-CAP STOCKS === */
    { proName: "NASDAQ:AAPL", title: "Apple" },
    { proName: "NASDAQ:MSFT", title: "Microsoft" },
    { proName: "NASDAQ:NVDA", title: "NVIDIA" },
    { proName: "NASDAQ:AMZN", title: "Amazon" },
    { proName: "NASDAQ:GOOGL", title: "Alphabet" },
    { proName: "NASDAQ:META", title: "Meta" },
    { proName: "NASDAQ:TSLA", title: "Tesla" },
    { proName: "NYSE:BRK.B", title: "Berkshire" },
    { proName: "NYSE:LLY", title: "Eli Lilly" },
    { proName: "NYSE:V", title: "Visa" },
    { proName: "NYSE:JNJ", title: "J&J" },
    { proName: "NYSE:WMT", title: "Walmart" },
    { proName: "NYSE:JPM", title: "JPMorgan" },
    { proName: "NASDAQ:AVGO", title: "Broadcom" },
    { proName: "NYSE:MA", title: "Mastercard" },
    { proName: "NYSE:UNH", title: "UnitedHealth" },
    { proName: "NYSE:HD", title: "Home Depot" },
    { proName: "NYSE:XOM", title: "ExxonMobil" },
    { proName: "NASDAQ:COST", title: "Costco" },
    { proName: "NASDAQ:NFLX", title: "Netflix" },
    { proName: "NASDAQ:AMD", title: "AMD" }
  ];

  function renderTickerTape(force) {
    const host = $('wl-ticker-inner');
    if (!host) return;

    const tape = $('wl-ticker-tape');
    if (tape) tape.classList.remove('wl-tape-empty');

    const currentTheme = 'dark';

    // Prevent resetting ticker scroll position if widget is already mounted in current theme
    if (!force && host.dataset.mountedTheme === currentTheme && host.querySelector('iframe')) {
      return;
    }

    host.dataset.mountedTheme = currentTheme;

    injectTvScript(host, 'ticker-tape', {
      symbols: GLOBAL_TICKER_SYMBOLS,
      showSymbolLogo: false,
      isTransparent: false,
      displayMode: 'adaptive',
      colorTheme: currentTheme,
      locale: 'en',
    });
  }

  function renderMarketQuotes() {
    const container = $('wl-quotes-container');
    const wrapper = $('wl-quotes-wrapper');
    if (!container || !wrapper) return;

    const nameShield = wrapper.querySelector('.name-column-shield');
    const logoShield = wrapper.querySelector('.logo-shield');

    // Remove any existing empty state notice in wrapper
    const oldNotice = wrapper.querySelector('.wl-empty-quotes-notice');
    if (oldNotice) oldNotice.remove();

    const active = getActiveGroup();
    const activeItems = active ? (active.items || []) : [];

    if (!activeItems.length) {
      destroyWidget(container);

      // Hide shields when no widget is active
      if (nameShield) nameShield.style.display = 'none';
      if (logoShield) logoShield.style.display = 'none';

      // Reset wrapper height completely
      wrapper.style.height = 'auto';
      container.style.height = '0px';

      const notice = document.createElement('div');
      notice.className = 'wl-empty-quotes-notice';
      notice.innerHTML = `
        <div class="wl-empty-notice-inner">
          <div class="wl-empty-icon-sm">📊</div>
          <h4>No symbols in <strong>${escapeHtml(active ? active.name : 'this group')}</strong></h4>
          <p>Search above to add stocks, crypto, forex, or commodities to this list.</p>
          <button class="btn small primary" type="button" onclick="document.getElementById('wl-search')?.focus()">+ Add Symbol</button>
        </div>
      `;
      wrapper.appendChild(notice);
      return;
    }

    // Show shields when widget is active
    if (nameShield) nameShield.style.display = 'block';
    if (logoShield) logoShield.style.display = 'block';

    const symbolsGroups = [{
      name: active.name,
      originalName: active.name,
      symbols: activeItems.map((it) => ({
        name: it.tv_symbol || it.symbol,
        displayName: it.display_name || it.symbol,
      })),
    }];

    // Dynamic height: header-row (38px) + footer (36px) + data-rows (38px each) + buffer (10px)
    const rowCount = activeItems.length;
    const computedHeight = 38 + 36 + (rowCount * 38) + 10;

    wrapper.style.height = computedHeight + 'px';
    container.style.height = computedHeight + 'px';

    injectTvScript(container, 'market-quotes', {
      width: '100%',
      height: computedHeight,
      symbolsGroups,
      showSymbolLogo: false,
      isTransparent: true,
      colorTheme: 'dark',
      locale: 'en',
    });
  }

  function renderGroupsBar() {
    const bar = $('wl-groups-bar');
    if (!bar) return;
    bar.innerHTML = '';

    groups.forEach((g) => {
      const pill = document.createElement('div');
      pill.className = 'watchlist-group-pill' + (g.id === activeGroupId ? ' active' : '');
      pill.dataset.groupId = g.id;

      const nameBtn = document.createElement('button');
      nameBtn.type = 'button';
      nameBtn.className = 'wl-group-name';
      nameBtn.textContent = g.name;
      nameBtn.title = 'Switch group';
      nameBtn.addEventListener('click', () => {
        activeGroupId = g.id;
        persistUiState();
        renderAll(true);
      });
      nameBtn.addEventListener('dblclick', (e) => {
        e.preventDefault();
        e.stopPropagation();
        startRenameGroup(g, nameBtn);
      });

      const count = document.createElement('span');
      count.className = 'wl-group-count';
      count.textContent = String((g.items || []).length);

      const actions = document.createElement('div');
      actions.className = 'wl-group-actions';

      const renameBtn = document.createElement('button');
      renameBtn.type = 'button';
      renameBtn.className = 'wl-group-icon-btn';
      renameBtn.title = 'Rename group';
      renameBtn.innerHTML = '✎';
      renameBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        startRenameGroup(g, nameBtn);
      });

      const delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'wl-group-icon-btn wl-danger';
      delBtn.title = 'Delete group';
      delBtn.innerHTML = '×';
      delBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        if (groups.length <= 1) {
          toast('Cannot delete the last group', 'error');
          return;
        }
        showCustomConfirm({
          title: 'Delete Group',
          message: `Are you sure you want to delete "${g.name}" and all its symbols?`,
          confirmText: 'Delete Group',
          isDanger: true,
          onConfirm: async () => {
            try {
              await deleteJson(`/api/watchlist/groups/${g.id}`);
              if (activeGroupId === g.id) activeGroupId = null;
              await loadData(true);
              toast('Group deleted');
            } catch (err) {
              toast(err.message || 'Delete failed', 'error');
            }
          },
        });
      });

      actions.appendChild(renameBtn);
      actions.appendChild(delBtn);

      pill.appendChild(nameBtn);
      pill.appendChild(count);
      pill.appendChild(actions);
      bar.appendChild(pill);
    });
  }

  function startRenameGroup(group, nameEl) {
    if (!nameEl || nameEl.tagName === 'INPUT') return;
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'wl-group-rename-input';
    input.value = group.name;
    input.maxLength = 64;
    nameEl.replaceWith(input);
    input.focus();
    input.select();

    let done = false;
    const finish = async (save) => {
      if (done) return;
      done = true;
      const next = input.value.trim();
      if (save && next && next !== group.name) {
        try {
          await putJson(`/api/watchlist/groups/${group.id}`, { name: next });
          group.name = next;
          toast('Group renamed');
        } catch (err) {
          toast(err.message || 'Rename failed', 'error');
        }
      }
      renderGroupsBar();
      const title = $('wl-manage-title');
      const ag = getActiveGroup();
      if (title && ag) title.textContent = ag.name;
    };

    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        finish(true);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        finish(false);
      }
    });
    input.addEventListener('blur', () => finish(true));
  }

  function renderSymbolList() {
    const list = $('wl-symbol-list');
    const title = $('wl-manage-title');
    if (!list) return;

    const group = getActiveGroup();
    if (title) title.textContent = group ? group.name : 'Symbols';
    list.innerHTML = '';

    const items = group ? (group.items || []) : [];
    if (!items.length) {
      const empty = document.createElement('div');
      empty.className = 'wl-symbol-empty';
      empty.textContent = 'No symbols in this group yet. Use search above to add one.';
      list.appendChild(empty);
      return;
    }

    items.forEach((it) => {
      const row = document.createElement('div');
      row.className = 'watchlist-symbol-item';
      row.dataset.itemId = it.id;

      const main = document.createElement('div');
      main.className = 'wl-symbol-main';
      main.innerHTML = `
        <span class="wl-symbol-ticker mono">${escapeHtml(it.symbol)}</span>
        <span class="wl-symbol-name">${escapeHtml(it.display_name || '')}</span>
      `;

      const actions = document.createElement('div');
      actions.className = 'wl-symbol-actions';

      const analyseBtn = document.createElement('button');
      analyseBtn.type = 'button';
      analyseBtn.className = 'btn wl-mini-btn';
      analyseBtn.textContent = 'Analyse';
      analyseBtn.title = 'Open on Dashboard';
      analyseBtn.addEventListener('click', () => analyseOnDashboard(it));

      const researchBtn = document.createElement('button');
      researchBtn.type = 'button';
      researchBtn.className = 'btn wl-mini-btn';
      researchBtn.textContent = 'Research';
      researchBtn.title = 'Open the equity research scorecard';
      researchBtn.addEventListener('click', () => {
        if (typeof window.openResearch === 'function') window.openResearch(it.symbol);
      });

      const delBtn = document.createElement('button');
      delBtn.type = 'button';
      delBtn.className = 'btn wl-mini-btn wl-danger-btn';
      delBtn.textContent = 'Remove';
      delBtn.title = 'Remove from watchlist';
      delBtn.addEventListener('click', async () => {
        try {
          const res = await deleteJson(`/api/watchlist/items/${it.id}`);
          if (res.limits) limits = res.limits;
          await loadData(true);
          toast(`${it.symbol} removed`);
        } catch (err) {
          toast(err.message || 'Remove failed', 'error');
        }
      });

      actions.appendChild(wlScoreBadgeEl(it.symbol));
      actions.appendChild(analyseBtn);
      actions.appendChild(researchBtn);
      actions.appendChild(delBtn);
      row.appendChild(main);
      row.appendChild(actions);
      list.appendChild(row);
    });
  }

  function renderNotes() {
    const card = $('wl-notes-card');
    const list = $('wl-notes-list');
    if (!card || !list) return;
    card.hidden = !notesVisible;
    list.innerHTML = '';
    if (!notesVisible) return;

    const items = allItemsFlat();
    if (!items.length) {
      list.innerHTML = '<div class="wl-symbol-empty">Add symbols to attach personal notes.</div>';
      return;
    }

    items.forEach((it) => {
      const row = document.createElement('div');
      row.className = 'wl-note-row';
      row.innerHTML = `
        <div class="wl-note-meta">
          <span class="mono">${escapeHtml(it.symbol)}</span>
          <span class="wl-note-group">${escapeHtml(it.group_name || '')}</span>
        </div>
      `;
      const ta = document.createElement('textarea');
      ta.className = 'wl-note-input';
      ta.rows = 2;
      ta.placeholder = 'Add a note…';
      ta.value = it.notes || '';
      ta.addEventListener('input', () => {
        clearTimeout(notesSaveTimers[it.id]);
        notesSaveTimers[it.id] = setTimeout(async () => {
          try {
            await putJson(`/api/watchlist/items/${it.id}`, { notes: ta.value });
            it.notes = ta.value;
            const g = groups.find((x) => x.id === it.group_id);
            const local = g && (g.items || []).find((x) => x.id === it.id);
            if (local) local.notes = ta.value;
          } catch (err) {
            toast(err.message || 'Note save failed', 'error');
          }
        }, 500);
      });
      row.appendChild(ta);
      list.appendChild(row);
    });
  }

  function renderQuickAdd() {
    const host = $('wl-quick-add');
    if (!host) return;
    host.innerHTML = '';

    let picks = [];
    if (typeof trendingInstruments !== 'undefined' && Array.isArray(trendingInstruments) && trendingInstruments.length) {
      picks = trendingInstruments.slice(0, 6);
    } else {
      picks = [
        { symbol: 'AAPL', name: 'Apple Inc.', exchange: 'NASDAQ' },
        { symbol: 'MSFT', name: 'Microsoft', exchange: 'NASDAQ' },
        { symbol: 'TSLA', name: 'Tesla', exchange: 'NASDAQ' },
        { symbol: 'RELIANCE.NS', name: 'Reliance', exchange: 'NSE' },
        { symbol: 'NVDA', name: 'NVIDIA', exchange: 'NASDAQ' },
      ];
    }

    picks.forEach((p) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'btn wl-quick-btn';
      btn.textContent = p.symbol.split('.')[0];
      btn.title = p.name || p.symbol;
      btn.addEventListener('click', () => addSymbol(p));
      host.appendChild(btn);
    });
  }

  function renderAll(rebuildWidgets) {
    if (!groups.length) {
      setEmptyState(true);
      renderGroupsBar();
      renderQuickAdd();
      updateLimitBadge();
      if (rebuildWidgets !== false) {
        renderTickerTape();
        destroyWidget($('wl-quotes-container'));
      }
      return;
    }

    if (!activeGroupId || !groups.some((g) => g.id === activeGroupId)) {
      activeGroupId = groups[0].id;
    }

    const empty = totalItems() === 0;
    setEmptyState(empty);
    renderGroupsBar();
    updateLimitBadge();

    if (empty) {
      renderQuickAdd();
      if (rebuildWidgets !== false) {
        renderTickerTape();
        destroyWidget($('wl-quotes-container'));
      }
      return;
    }

    renderSymbolList();
    renderNotes();
    if (rebuildWidgets !== false) {
      renderTickerTape();
      renderMarketQuotes();
    }
  }

  // escapeHtml() comes from common.js (loaded before this file). The local
  // copy that used to sit here shadowed it — this file was the one place on
  // the page escaping '&' '<' '>' and '"' but not "'".

  async function loadData(rebuildWidgets) {
    if (loading) return;
    loading = true;
    try {
      const data = await getJson('/api/watchlist/groups');
      groups = data.groups || [];
      if (data.limits) limits = data.limits;
      loaded = true;
      restoreUiState();
      renderAll(rebuildWidgets !== false);
    } catch (err) {
      toast(err.message || 'Failed to load watchlist', 'error');
      setEmptyState(true);
      renderQuickAdd();
    } finally {
      loading = false;
    }
  }

  async function addSymbol(item) {
    if (!item || !item.symbol) return;
    const group = getActiveGroup();
    const payload = {
      symbol: item.symbol,
      display_name: item.name || item.display_name || item.symbol,
      exchange: item.exchange || '',
      group_id: group ? group.id : undefined,
    };
    try {
      const res = await postJson('/api/watchlist/items', payload);
      if (res.limits) limits = res.limits;
      if (res.item && group) {
        // optimistically keep active group
        activeGroupId = res.item.group_id;
      }
      await loadData(true);
      toast(`${payload.symbol} added`);
      const search = $('wl-search');
      const dd = $('wl-search-dropdown');
      if (search) search.value = '';
      if (dd) dd.hidden = true;
    } catch (err) {
      toast(err.message || 'Add failed', 'error');
    }
  }

  function analyseOnDashboard(item) {
    const symbolInput = $('instrument-symbol');
    const searchInput = $('instrument-search');
    if (symbolInput) symbolInput.value = item.symbol;
    if (searchInput) {
      if (typeof formatSymbolForInput === 'function') {
        searchInput.value = formatSymbolForInput(item.symbol);
      } else {
        searchInput.value = item.symbol;
      }
    }
    if (typeof addRecentInstrument === 'function') {
      addRecentInstrument({
        symbol: item.symbol,
        name: item.display_name || item.symbol,
        exchange: '',
        type: 'Equity',
      });
    }
    if (typeof activateScreen === 'function') {
      activateScreen('dashboard');
    }
    if (typeof debouncedSaveSettings === 'function') {
      debouncedSaveSettings();
    }
    toast(`Dashboard set to ${item.symbol}`);
  }

  function persistUiState() {
    try {
      const activeGroupKey = window.getUserStorageKey ? window.getUserStorageKey('wl_active_group') : 'wl_active_group';
      const notesVisibleKey = window.getUserStorageKey ? window.getUserStorageKey('wl_notes_visible') : 'wl_notes_visible';
      localStorage.setItem(activeGroupKey, String(activeGroupId || ''));
      localStorage.setItem(notesVisibleKey, notesVisible ? '1' : '0');
    } catch (_) { /* ignore */ }
    if (typeof debouncedSaveSettings === 'function') debouncedSaveSettings();
  }

  function restoreUiState() {
    try {
      const activeGroupKey = window.getUserStorageKey ? window.getUserStorageKey('wl_active_group') : 'wl_active_group';
      const notesVisibleKey = window.getUserStorageKey ? window.getUserStorageKey('wl_notes_visible') : 'wl_notes_visible';
      const saved = localStorage.getItem(activeGroupKey);
      if (saved) {
        const id = Number(saved);
        if (groups.some((g) => g.id === id)) activeGroupId = id;
      }
      notesVisible = localStorage.getItem(notesVisibleKey) === '1';
    } catch (_) { /* ignore */ }
  }

  // Search

  function initSearch() {
    const input = $('wl-search');
    const dropdown = $('wl-search-dropdown');
    if (!input || !dropdown) return;

    function renderDropdown(items, title) {
      dropdown.innerHTML = '';
      searchResults = items;
      searchActiveIndex = -1;

      if (!items.length) {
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
        const tickerDisplay = String(item.symbol || '').split('.')[0];
        row.innerHTML = `
          <div class="ir-ticker">${escapeHtml(tickerDisplay)}</div>
          <div class="ir-name">${escapeHtml(item.name || '')}</div>
          <div class="ir-meta">
            <span class="ir-badge exchange">${escapeHtml(item.exchange || 'US')}</span>
            <span class="ir-badge type">${escapeHtml(item.type || 'Equity')}</span>
          </div>
        `;
        row.addEventListener('click', () => addSymbol(item));
        dropdown.appendChild(row);
      });
      dropdown.hidden = false;
    }

    function renderDefaultPicks() {
      dropdown.innerHTML = '';
      searchResults = [];
      searchActiveIndex = -1;
      let has = false;

      const trending = (typeof trendingInstruments !== 'undefined' && Array.isArray(trendingInstruments))
        ? trendingInstruments.slice(0, 6)
        : [];
      if (trending.length) {
        has = true;
        const header = document.createElement('div');
        header.className = 'instrument-section-title';
        header.textContent = 'Trending';
        dropdown.appendChild(header);
        trending.forEach((item) => {
          const row = document.createElement('div');
          row.className = 'instrument-result';
          const index = searchResults.length;
          searchResults.push(item);
          row.dataset.index = index;
          row.innerHTML = `
            <div class="ir-ticker">${escapeHtml(String(item.symbol || '').split('.')[0])}</div>
            <div class="ir-name">${escapeHtml(item.name || '')}</div>
            <div class="ir-meta">
              <span class="ir-badge exchange">${escapeHtml(item.exchange || 'US')}</span>
              <span class="ir-badge type">${escapeHtml(item.type || 'Equity')}</span>
            </div>
          `;
          row.addEventListener('click', () => addSymbol(item));
          dropdown.appendChild(row);
        });
      }
      dropdown.hidden = !has;
    }

    const debouncedSearch = (typeof debounce === 'function' ? debounce : (fn) => fn)(async (query) => {
      if (!query) {
        renderDefaultPicks();
        return;
      }
      try {
        const data = await getJson(`/api/search-instrument?q=${encodeURIComponent(query)}`);
        renderDropdown(data.results || [], 'Search Results');
      } catch (_) {
        renderDropdown([], 'Search Results');
      }
    }, 250);

    input.addEventListener('input', (e) => debouncedSearch(e.target.value.trim()));
    input.addEventListener('focus', () => {
      if (!input.value.trim()) renderDefaultPicks();
      else debouncedSearch(input.value.trim());
    });
    document.addEventListener('click', (e) => {
      if (!input.contains(e.target) && !dropdown.contains(e.target)) dropdown.hidden = true;
    });
    input.addEventListener('keydown', (e) => {
      if (dropdown.hidden) return;
      const rows = dropdown.querySelectorAll('.instrument-result');
      if (!rows.length) return;
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        searchActiveIndex = (searchActiveIndex + 1) % rows.length;
        rows.forEach((r, i) => r.classList.toggle('active', i === searchActiveIndex));
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        searchActiveIndex = searchActiveIndex <= 0 ? rows.length - 1 : searchActiveIndex - 1;
        rows.forEach((r, i) => r.classList.toggle('active', i === searchActiveIndex));
      } else if (e.key === 'Enter' && searchActiveIndex >= 0 && searchResults[searchActiveIndex]) {
        e.preventDefault();
        addSymbol(searchResults[searchActiveIndex]);
      } else if (e.key === 'Escape') {
        dropdown.hidden = true;
      }
    });
  }

  // Custom Modal Helpers
  function getOrBuildModal() {
    let backdrop = $('wl-modal-backdrop');
    if (!backdrop) {
      backdrop = document.createElement('div');
      backdrop.id = 'wl-modal-backdrop';
      backdrop.className = 'wl-modal-backdrop';
      backdrop.hidden = true;
      backdrop.innerHTML = `
        <div class="wl-modal-card">
          <div class="wl-modal-header">
            <h3 id="wl-modal-title" class="wl-modal-title">New Group</h3>
            <button id="wl-modal-close" class="wl-modal-close-btn" type="button" aria-label="Close">&times;</button>
          </div>
          <div class="wl-modal-body">
            <p id="wl-modal-desc" class="wl-modal-desc" hidden></p>
            <input id="wl-modal-input" class="wl-modal-input" type="text" placeholder="Group name" autocomplete="off" spellcheck="false">
          </div>
          <div class="wl-modal-actions">
            <button id="wl-modal-cancel" class="btn secondary" type="button">Cancel</button>
            <button id="wl-modal-confirm" class="btn primary" type="button">Confirm</button>
          </div>
        </div>
      `;
      document.body.appendChild(backdrop);
    }
    return backdrop;
  }

  function showCustomModal({ title, desc, inputVal, inputPlaceholder, isConfirmOnly, confirmText, isDanger, onConfirm }) {
    const backdrop = getOrBuildModal();
    const titleEl = $('wl-modal-title');
    const descEl = $('wl-modal-desc');
    const inputEl = $('wl-modal-input');
    const cancelBtn = $('wl-modal-cancel');
    const confirmBtn = $('wl-modal-confirm');
    const closeBtn = $('wl-modal-close');

    if (!backdrop || !titleEl || !inputEl || !confirmBtn || !cancelBtn) return;

    titleEl.textContent = title || 'Dialog';

    if (desc) {
      descEl.textContent = desc;
      descEl.hidden = false;
    } else {
      descEl.textContent = '';
      descEl.hidden = true;
    }

    if (isConfirmOnly) {
      inputEl.hidden = true;
    } else {
      inputEl.hidden = false;
      inputEl.value = inputVal || '';
      inputEl.placeholder = inputPlaceholder || 'Enter text…';
    }

    confirmBtn.textContent = confirmText || 'Confirm';
    confirmBtn.className = 'btn ' + (isDanger ? 'wl-danger-btn' : 'primary');

    const closeModal = () => {
      backdrop.hidden = true;
      document.removeEventListener('keydown', handleKeyDown);
    };

    const handleConfirm = () => {
      const val = inputEl.value.trim();
      if (!isConfirmOnly && !val) return;
      closeModal();
      if (onConfirm) onConfirm(isConfirmOnly ? true : val);
    };

    const handleKeyDown = (e) => {
      if (e.key === 'Escape') {
        closeModal();
      } else if (e.key === 'Enter') {
        e.preventDefault();
        handleConfirm();
      }
    };

    cancelBtn.onclick = closeModal;
    if (closeBtn) closeBtn.onclick = closeModal;
    confirmBtn.onclick = handleConfirm;
    backdrop.onclick = (e) => {
      if (e.target === backdrop) closeModal();
    };

    backdrop.hidden = false;
    document.removeEventListener('keydown', handleKeyDown);
    document.addEventListener('keydown', handleKeyDown);

    if (!isConfirmOnly) {
      setTimeout(() => {
        inputEl.focus();
        inputEl.select();
      }, 50);
    } else {
      setTimeout(() => confirmBtn.focus(), 50);
    }
  }

  function showCustomPrompt({ title, defaultValue, placeholder, confirmText, onConfirm }) {
    showCustomModal({
      title: title || 'New Group',
      inputVal: defaultValue || '',
      inputPlaceholder: placeholder || 'Group name',
      isConfirmOnly: false,
      confirmText: confirmText || 'Create',
      isDanger: false,
      onConfirm,
    });
  }

  function showCustomConfirm({ title, message, confirmText, isDanger, onConfirm }) {
    showCustomModal({
      title: title || 'Confirm Action',
      desc: message || 'Are you sure?',
      isConfirmOnly: true,
      confirmText: confirmText || 'Confirm',
      isDanger: !!isDanger,
      onConfirm,
    });
  }

  function initActions() {
    const newGroupBtn = $('wl-new-group');
    if (newGroupBtn) {
      newGroupBtn.addEventListener('click', () => {
        showCustomPrompt({
          title: 'Create New Group',
          defaultValue: 'New Group',
          placeholder: 'Enter group name…',
          confirmText: 'Create Group',
          onConfirm: async (name) => {
            try {
              const res = await postJson('/api/watchlist/groups', { name });
              if (res.group) activeGroupId = res.group.id;
              await loadData(true);
              toast('Group created');
            } catch (err) {
              toast(err.message || 'Create failed', 'error');
            }
          },
        });
      });
    }

    const notesBtn = $('wl-toggle-notes');
    if (notesBtn) {
      notesBtn.addEventListener('click', () => {
        notesVisible = !notesVisible;
        notesBtn.classList.toggle('active', notesVisible);
        persistUiState();
        renderNotes();
      });
    }

  }

  // Settings bridge
  window.collectWatchlistSettings = function collectWatchlistSettings() {
    return {
      activeGroupId: activeGroupId,
      notesVisible: notesVisible,
    };
  };

  window.applyWatchlistSettings = function applyWatchlistSettings(settings) {
    if (!settings) return;
    if (settings.activeGroupId != null) {
      activeGroupId = Number(settings.activeGroupId) || activeGroupId;
    }
    if (typeof settings.notesVisible === 'boolean') {
      notesVisible = settings.notesVisible;
    }
  };

  window.loadWatchlistScreen = function loadWatchlistScreen() {
    if (!loaded) {
      loadData(true);
    } else {
      // Re-inject widgets when returning to the screen (TV iframes can stall offscreen)
      renderAll(true);
    }
  };

  document.addEventListener('DOMContentLoaded', () => {
    initSearch();
    initActions();
    const notesBtn = $('wl-toggle-notes');
    if (notesBtn) notesBtn.classList.toggle('active', notesVisible);
    const scoreAllBtn = $('wl-score-all');
    if (scoreAllBtn) scoreAllBtn.addEventListener('click', () => wlScoreAll());
  });
})();
