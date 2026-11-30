/* Multi-chart grid engine for the Chart tab (serializable doc + runtime widgets/Plotly fallbacks). */
(function () {
    'use strict';

    const core = window.ChartGridCore;

    const SIZE_OPTIONS = [
        { size: 1, label: '1×1' },
        { size: 4, label: '2×2' },
        { size: 6, label: '2×3' }   // 3 columns × 2 rows
    ];
    const DEFAULT_SYMBOL = 'BINANCE:BTCUSDT';
    const SYMBOL_RE = /^BINANCE:[A-Z0-9]{5,20}$/;
    const SAVE_DEBOUNCE_MS = 1200;
    const LAYOUT_POLL_MS = 5000;
    const SYNC_CHANNEL = 'quantlab-chart-grid';

    const _state = {
        booted: false,
        destroyed: false,
        pendingBoot: false,      // boot deferred until plan limits arrive
        limitsKnown: false,
        doc: null,               // plain serializable grid doc (source of truth)
        runtime: [],             // index-aligned [{el, widget}]
        tierPanels: 1,
        hub: null,
        theme: 'dark',
        saveTimer: null,
        bannerTimer: null,
        hubStatusOff: null,
        channel: null,           // BroadcastChannel for tab sync
        applyingRemote: false,   // inbound-sync re-render guard
        tabId: String(Math.random()).slice(2),
        layoutPoll: null,
        bootFallbackTimer: null
    };

    // helpers

    function $(id) { return document.getElementById(id); }
    function lastSymbolKey() {
        return typeof window.getUserStorageKey === 'function'
            ? window.getUserStorageKey('cg_last_symbol') : 'cg_last_symbol';
    }
    function getLastSymbol() {
        try {
            const v = localStorage.getItem(lastSymbolKey());
            if (v && SYMBOL_RE.test(v)) return v;
        } catch (e) { /* storage unavailable */ }
        const cells = _state.doc && _state.doc.cells;
        if (cells && cells.length) return cells[cells.length - 1].symbol;
        return DEFAULT_SYMBOL;
    }
    function setLastSymbol(symbol) {
        if (!SYMBOL_RE.test(String(symbol || ''))) return;
        try { localStorage.setItem(lastSymbolKey(), symbol); } catch (e) { /* */ }
    }
    function toast(msg, type) {
        if (typeof window.showToast === 'function') window.showToast(msg, type || 'info');
    }
    function tierPanelsNow() {
        const limits = typeof window.getPlanLimits === 'function'
            ? window.getPlanLimits()
            : window.currentPlanLimits;
        const n = limits ? Number(limits.chart_grid_panels) : NaN;
        return Number.isFinite(n) && n >= 1 ? Math.min(n, core.maxGridCells) : 1;
    }
    function visibleCount() {
        return core.visibleCellCount(_state.doc.gridSize, _state.doc.cells.length, _state.tierPanels);
    }

    // persistence

    async function fetchGridDoc() {
        try {
            const res = await fetch('/api/chart/grid');
            if (!res.ok) throw new Error('grid fetch failed');
            const data = await res.json();
            if (data && data.grid) return data.grid;
        } catch (e) { /* offline → defaults */ }
        return null;
    }

    function scheduleSave() {
        if (_state.saveTimer) clearTimeout(_state.saveTimer);
        _state.saveTimer = setTimeout(saveNow, SAVE_DEBOUNCE_MS);
    }

    async function saveNow() {
        _state.saveTimer = null;
        if (_state.destroyed || !_state.doc) return;
        if (!_state.limitsKnown) return; // never persist a fail-closed state
        const snapshot = JSON.parse(JSON.stringify(_state.doc));
        broadcastDoc(snapshot);
        try {
            await fetch('/api/chart/grid', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ grid: snapshot })
            });
        } catch (e) {
            if (!saveNow._warned) {
                saveNow._warned = true;
                toast('Could not save your chart layout — will retry on the next change.', 'error');
            }
        }
    }

    // cross-tab sync (BroadcastChannel, same browser)

    function ensureChannel() {
        if (_state.channel || typeof BroadcastChannel === 'undefined') return;
        try {
            _state.channel = new BroadcastChannel(SYNC_CHANNEL);
            _state.channel.onmessage = (event) => {
                const msg = event.data;
                if (!msg || msg.sender === _state.tabId || msg.type !== 'grid') return;
                applyExternalDoc(msg.grid);
            };
        } catch (e) { /* unsupported — refetch-on-focus still covers most */ }
    }

    function broadcastDoc(grid) {
        if (_state.applyingRemote || !_state.channel) return;
        try {
            _state.channel.postMessage({ type: 'grid', sender: _state.tabId, grid });
        } catch (e) { /* channel closed */ }
    }

    /** Re-render from a doc produced by ANOTHER tab — never re-saves. */
    function applyExternalDoc(grid) {
        if (_state.destroyed || !_state.doc) return;
        const incoming = core.validateGridDoc(grid);
        if (JSON.stringify(incoming) === JSON.stringify(_state.doc)) return;
        _state.applyingRemote = true;
        try {
            _state.doc = incoming;
            renderSizeSelector();
            renderGrid();
            renderLockedPlaceholders();
        } finally {
            _state.applyingRemote = false;
        }
    }

    function stripLayouts(doc) {
        return { version: doc.version, gridSize: doc.gridSize,
                 cells: doc.cells.map((c) => ({ symbol: c.symbol, resolution: c.resolution })) };
    }

    // Reconcile with the server when this tab regains focus (catches changes
    // from windows/devices the BroadcastChannel could not reach).
    async function refetchOnFocus() {
        if (_state.destroyed || !_state.booted) return;
        const grid = await fetchGridDoc();
        if (grid) applyExternalDoc(grid);
    }

    // rendering (derives everything from doc + tier)

    function renderGrid() {
        const grid = $('cg-grid');
        if (!grid || !_state.doc) return;
        grid.dataset.size = String(_state.doc.gridSize); // CSS column hook

        // Grow/shrink the runtime array to match the doc.
        while (_state.runtime.length < _state.doc.cells.length) _state.runtime.push({ el: null, widget: null });
        while (_state.runtime.length > _state.doc.cells.length) {
            const extra = _state.runtime.pop();
            if (extra.widget) { try { extra.widget.remove(); } catch (e) { /* */ } }
            if (extra.el) extra.el.remove();
        }

        const show = visibleCount();
        const revive = [];
        _state.doc.cells.forEach((cell, i) => {
            const rt = _state.runtime[i];
            if (!rt.el) {
                rt.el = makeCellEl(i);
                grid.appendChild(rt.el);
            }
            const visible = i < show;
            rt.el.style.display = visible ? '' : 'none';
            if (!visible && rt.widget) {
                try { rt.widget.remove(); } catch (e) { /* */ }
                rt.widget = null;
            }
            if (visible && !rt.widget) revive.push(i);
        });

        $('cg-empty').hidden = _state.doc.cells.length > 0;

        // Widgets are created on the NEXT frame — the container may have just
        // been inserted/un-hidden and TV must measure a laid-out box.
        if (revive.length) {
            requestAnimationFrame(() => {
                revive.forEach((i) => {
                    const rt = _state.runtime[i];
                    if (!rt.widget && i < visibleCount()) createCellWidget(i);
                });
                resize();
            });
        } else {
            requestAnimationFrame(resize);
        }
    }

    function makeCellEl(index) {
        const el = document.createElement('div');
        el.className = 'cg-cell';
        el.dataset.cellIndex = String(index);
        el.dataset.state = 'loading';
        el.innerHTML = `<div class="cg-tv-container" id="cg-tv-${index}"></div>`;
        return el;
    }

    function renderSizeSelector() {
        const wrap = $('cg-size-selector');
        if (!wrap || !_state.doc) return;
        wrap.innerHTML = '';
        SIZE_OPTIONS.forEach((opt) => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'cg-size-btn' + (_state.doc.gridSize === opt.size ? ' active' : '');
            btn.textContent = opt.label;
            if (opt.size > _state.tierPanels) {
                btn.disabled = true;
                btn.title = 'Grid capped to preserve server capacity';
                btn.appendChild(Object.assign(document.createElement('span'), { className: 'cg-lock', textContent: '🔒' }));
            }
            btn.addEventListener('click', () => setGridSize(opt.size));
            wrap.appendChild(btn);
        });
    }

    function renderLockedPlaceholders() {
        const grid = $('cg-grid');
        if (!grid || !_state.doc) return;
        grid.querySelectorAll('.cg-cell-locked').forEach((n) => n.remove());
        const configured = _state.doc.cells.length;
        const slots = Math.min(_state.doc.gridSize, _state.tierPanels);
        for (let i = configured; i < slots; i++) {
            const locked = document.createElement('div');
            locked.className = 'cg-cell-locked';
            locked.innerHTML = `
                <div class="cg-locked-inner">
                    <div class="cg-locked-title">Chart slot ${i + 1}</div>
                    <div class="cg-locked-sub">Add a pair to stream it live.</div>
                    <button type="button" class="cg-add-mini" data-action="add">+ Add chart</button>
                </div>`;
            locked.querySelector('[data-action="add"]').addEventListener('click', () => addCell());
            grid.appendChild(locked);
        }
    }

    // mutations (doc changes only; rendering is derived)

    function commit() {
        renderSizeSelector();
        renderGrid();
        renderLockedPlaceholders();
        scheduleSave();
    }

    function setGridSize(size) {
        if (size > _state.tierPanels) {
            toast(`Fair-use limit: up to ${_state.tierPanels} simultaneous chart${_state.tierPanels > 1 ? 's' : ''} allowed.`, 'info');
            return;
        }
        if (_state.doc.gridSize === size) return;
        _state.doc.gridSize = size;
        commit();
    }

    function addCell(symbol) {
        if (_state.doc.cells.length >= Math.min(_state.tierPanels, core.maxGridCells)) {
            toast(`Fair-use limit: up to ${_state.tierPanels} simultaneous chart${_state.tierPanels > 1 ? 's' : ''} allowed.`, 'info');
            return null;
        }
        const chosen = SYMBOL_RE.test(String(symbol || '')) ? symbol : getLastSymbol();
        _state.doc.cells.push({ symbol: chosen, resolution: '15' });
        // If the grid is already full-size, grow into the new slot.
        if (_state.doc.cells.length > _state.doc.gridSize
            && _state.doc.gridSize < _state.tierPanels) {
            _state.doc.gridSize = SIZE_OPTIONS
                .filter((o) => o.size >= _state.doc.cells.length && o.size <= _state.tierPanels)
                .map((o) => o.size)
                .sort((a, b) => a - b)[0] || _state.doc.gridSize;
        }
        setLastSymbol(chosen);
        commit();
        return chosen;
    }

    function setCellSymbol(index, symbol) {
        const next = String(symbol || '').toUpperCase();
        if (!_state.doc.cells[index] || !SYMBOL_RE.test(next)) return;
        if (_state.doc.cells[index].symbol === next) return;
        _state.doc.cells[index].symbol = next;
        _state.doc.cells[index].layout = null; // old chart state is for the old symbol
        setLastSymbol(next);
        scheduleSave();
    }

    function setCellResolution(index, resolution) {
        const cell = _state.doc.cells[index];
        if (!cell || !core.mapCryptoInterval(resolution) || cell.resolution === resolution) return;
        cell.resolution = resolution;
        scheduleSave();
    }

    function resetDefaultLayout() {
        _state.doc = { version: 1, gridSize: 1, cells: [{ symbol: DEFAULT_SYMBOL, resolution: '15' }] };
        commit();
    }

    // widget lifecycle

    function _resolveFallbackSymbol(rawSymbol) {
        const s = String(rawSymbol || 'NVDA').trim().toUpperCase();
        const m = /^BINANCE:([A-Z0-9]+)(USDT|USD)$/.exec(s);
        return m ? (m[1] + '-USD') : s;
    }

    async function _renderPlotlyCell(index, container, rt, cell) {
        const resMap = { '1': '1m', '5': '5m', '15': '15m', '30': '30m', '60': '1h', '120': '2h', '180': '1h', '240': '4h', '1D': '1d', 'D': '1d', '1W': '1wk', 'W': '1wk', '1M': '1mo', 'M': '1mo' };
        const res = cell.resolution || '1D';
        const tf = resMap[res] || '1d';
        const nowSec = Math.floor(Date.now() / 1000);
        const fromSec = nowSec - 365 * 86400 * 2;
        const attemptFetch = async (sym) => {
            const r = await fetch('/api/tv/history', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ symbol: sym, resolution: res, timeframe: tf, from: fromSec, to: nowSec, lookback: 200 }),
            });
            if (!r.ok) return null;
            const d = await r.json();
            return (d && d.s === 'ok' && Array.isArray(d.t) && d.t.length) ? { sym, d } : null;
        };

        let payload = await attemptFetch(cell.symbol).catch(() => null);
        if (!payload) {
            const fbSym = _resolveFallbackSymbol(cell.symbol);
            if (fbSym !== cell.symbol) payload = await attemptFetch(fbSym).catch(() => null);
        }
        if (_state.destroyed || !rt.widget || !rt.widget.__plotly) return;
        const el = rt.el;
        if (el) el.dataset.state = 'live';
        if (!payload || typeof window.Plotly === 'undefined') {
            container.innerHTML = `<div style="display:flex;align-items:center;justify-content:center;height:100%;color:var(--muted);font-size:12px;">Chart unavailable (${cell.symbol})</div>`;
            return;
        }
        const d = payload.d;
        const isLight = _state.theme === 'light';
        const bg = isLight ? '#ffffff' : '#18181b';
        const grid = isLight ? 'rgba(0,0,0,0.06)' : 'rgba(255,255,255,0.06)';
        const text = isLight ? '#1e293b' : '#cbd5e1';
        const x = d.t.map((ts) => new Date(ts * 1000).toISOString().slice(0, 16).replace('T', ' '));
        const volColors = d.c.map((c, i) => Number(c) >= Number(d.o[i]) ? 'rgba(57,185,118,0.45)' : 'rgba(214,105,123,0.45)');
        window.Plotly.react(container, [
            {
                type: 'candlestick',
                x, open: d.o, high: d.h, low: d.l, close: d.c,
                name: payload.sym,
                increasing: { line: { color: '#39b976' }, fillcolor: '#39b976' },
                decreasing: { line: { color: '#d6697b' }, fillcolor: '#d6697b' },
                yaxis: 'y2',
            },
            {
                type: 'bar',
                x, y: d.v || d.c.map(() => 0),
                marker: { color: volColors },
                yaxis: 'y',
            },
        ], {
            paper_bgcolor: bg,
            plot_bgcolor: bg,
            font: { color: text, size: 10 },
            margin: { l: 42, r: 14, t: 26, b: 22 },
            showlegend: false,
            title: { text: `${payload.sym} · ${res}`, x: 0.02, font: { size: 11, color: text } },
            xaxis: { rangeslider: { visible: false }, gridcolor: grid, type: 'category', nticks: 6 },
            yaxis: { domain: [0, 0.2], gridcolor: grid, showticklabels: false },
            yaxis2: { domain: [0.24, 1], gridcolor: grid, side: 'right' },
        }, { responsive: true, displaylogo: false });
    }

    function createCellWidget(index) {
        const rt = _state.runtime[index];
        const cell = _state.doc.cells[index];
        if (!rt || !cell || rt.widget) return;
        const container = $('cg-tv-' + index);
        if (!container) return;
        if (typeof TradingView === 'undefined') {
            rt.widget = {
                __plotly: true,
                changeTheme() { _renderPlotlyCell(index, container, rt, cell); },
                remove() {
                    if (typeof window.Plotly !== 'undefined') {
                        try { window.Plotly.purge(container); } catch (e) { /* */ }
                    }
                },
            };
            _renderPlotlyCell(index, container, rt, cell);
            return;
        }
        rt.widget = new TradingView.widget({
            container: 'cg-tv-' + index,
            library_path: '/static/vendor/charting_library/',
            custom_css_url: '/static/css/tv-chart-theme.css?chartgrid1',
            // onSymbolResolved mirrors the library's symbol resolutions into
            // the grid doc (TV's own header search is how users change it).
            datafeed: new window.QuantNeetiDatafeed({
                onSymbolResolved: (symbol) => setCellSymbol(index, symbol)
            }),
            symbol: cell.symbol,
            interval: cell.resolution || '15',
            autosize: true,
            theme: _state.theme === 'dark' ? 'Dark' : 'Light',
            locale: 'en',
            timezone: 'Etc/UTC',
            fullscreen: false,
            auto_save_delay: 2,   // throttles the onAutoSaveNeeded event
            disabled_features: [
                'use_localstorage_for_settings', 'widget_logo',
                'header_compare', 'header_undo_redo', 'header_settings',
                'header_fullscreen_button', 'timeframes_toolbar',
                'display_market_status', 'left_toolbar'
            ],
            enabled_features: ['study_templates'],
            overrides: {
                'mainSeriesProperties.candleStyle.upColor': '#39b976',
                'mainSeriesProperties.candleStyle.downColor': '#d6697b',
                'mainSeriesProperties.candleStyle.borderUpColor': '#39b976',
                'mainSeriesProperties.candleStyle.borderDownColor': '#d6697b',
                'mainSeriesProperties.candleStyle.wickUpColor': '#39b976',
                'mainSeriesProperties.candleStyle.wickDownColor': '#d6697b',
                'paneProperties.background': _state.theme === 'dark' ? '#18181b' : '#ffffff',
                'paneProperties.backgroundType': 'solid',
                // Legend shows ONLY the bare ticker ("BTCUSDT").
                'mainSeriesProperties.statusViewStyle.showInterval': false,
                'mainSeriesProperties.statusViewStyle.showExchange': false
            },
            loading_screen: {
                backgroundColor: _state.theme === 'dark' ? '#18181b' : '#ffffff',
                foregroundColor: _state.theme === 'dark' ? '#39b976' : '#2563eb'
            },
            data_status: 'streaming'
        });
        rt.widget.onChartReady(() => {
            const el = rt.el;
            if (el) el.dataset.state = 'live'; // drops the skeleton
            const chart = rt.widget.activeChart();

            // Restore the saved chart state (indicators, drawings, pane
            // layout) BEFORE wiring change tracking.
            if (cell.layout) {
                try {
                    rt.widget.load(cell.layout);
                } catch (e) {
                    cell.layout = null; // corrupt state — start clean
                }
            }

            // Mirror the library's interval menu into the grid doc.
            try {
                chart.onIntervalChanged().subscribe(null, (interval) => {
                    if (interval) setCellResolution(index, String(interval));
                });
            } catch (e) { /* older library builds */ }

            // Capture chart-state changes (studies, drawings…). Prefer the
            // throttled onAutoSaveNeeded event; the layout poll below is the
            // safety net for builds/events we may miss.
            try {
                chart.subscribeEvent && chart.subscribeEvent('onAutoSaveNeeded', () => captureLayout(index));
            } catch (e) { /* poll covers it */ }

            // Price-scale "Auto (fits data to screen)" OFF + a sane opening
            // window on the time axis (manual zoom on both axes).
            try {
                const off = chart.onDataLoaded().subscribe(null, () => {
                    try { off(); } catch (e) { /* single-shot guard */ }
                    try { chart.priceScale('right').setAutoScale(false); } catch (e) { /* */ }
                    const interval = core.mapCryptoInterval(cell.resolution) || '15m';
                    const range = chart.getVisibleRange();
                    if (range && range.to) {
                        const toSec = Number(range.to);
                        const fromSec = toSec - 120 * core.intervalSeconds(interval);
                        if (fromSec > 0) {
                            chart.setVisibleRange({ from: fromSec, to: toSec }).catch(() => { /* */ });
                        }
                    }
                });
            } catch (e) { /* library variance */ }
        });
    }

    function captureLayout(index) {
        const rt = _state.runtime[index];
        const cell = _state.doc.cells[index];
        if (!rt || !rt.widget || !cell || !rt.widget.save) return;
        try {
            rt.widget.save((state) => {
                if (!state) return;
                const next = JSON.stringify(state);
                if (next === JSON.stringify(cell.layout || null)) return; // unchanged
                cell.layout = state;
                scheduleSave();
            });
        } catch (e) { /* widget mid-teardown */ }
    }

    // Safety net for chart-state changes the event hook may miss (and for
    // builds where subscribeEvent is unavailable): poll visible widgets and
    // save only when the serialized state actually changed.
    function startLayoutPoll() {
        if (_state.layoutPoll) clearInterval(_state.layoutPoll);
        _state.layoutPoll = setInterval(() => {
            if (_state.destroyed || !_state.doc) return;
            const chartActive = document.getElementById('chart')
                && document.getElementById('chart').classList.contains('active');
            if (!chartActive) return;
            for (let i = 0; i < visibleCount(); i++) captureLayout(i);
        }, LAYOUT_POLL_MS);
    }

    // connection banner (failure only)

    function wireHubStatus() {
        if (typeof window.onBinanceHubCreated === 'undefined') {
            window.onBinanceHubCreated = (hub) => attachHub(hub);
        }
        if (window.binanceHub) attachHub(window.binanceHub);
    }

    function attachHub(hub) {
        _state.hub = hub;
        if (_state.hubStatusOff) { try { _state.hubStatusOff(); } catch (e) { /* */ } }
        _state.hubStatusOff = hub.onStatus((status) => {
            const banner = $('cg-conn-banner');
            if (status === 'open') {
                if (_state.bannerTimer) { clearTimeout(_state.bannerTimer); _state.bannerTimer = null; }
                banner.hidden = true;
            } else if (status === 'reconnecting' || status === 'closed') {
                if (!_state.bannerTimer) {
                    _state.bannerTimer = setTimeout(() => { banner.hidden = false; }, 3000);
                }
            }
        });
    }

    // boot / public API

    async function boot() {
        if (_state.destroyed) return;
        const grid = $('cg-grid');
        if (!grid || !core) return;

        // Plan limits gate DISPLAY only — but booting before /api/pricing
        // answers would render the free-tier view of a bigger layout. Defer
        // (applyPlanLimits re-triggers boot when limits land); a fallback
        // timer keeps the tab usable if pricing never resolves. Saves are
        // blocked until limits are known, so a fail-closed boot can never
        // persist a truncated layout.
        const limits = typeof window.getPlanLimits === 'function' ? window.getPlanLimits() : null;
        if (!limits && !_state.pendingBoot) {
            _state.pendingBoot = true;
            _state.bootFallbackTimer = setTimeout(boot, 6000);
            return;
        }
        _state.pendingBoot = false;
        if (_state.bootFallbackTimer) { clearTimeout(_state.bootFallbackTimer); _state.bootFallbackTimer = null; }
        _state.limitsKnown = !!limits;
        _state.tierPanels = tierPanelsNow();

        const stored = await fetchGridDoc();
        _state.doc = core.validateGridDoc(stored);

        grid.innerHTML = '';
        _state.runtime = [];
        renderSizeSelector();
        renderGrid();
        renderLockedPlaceholders();

        bindToolbar();
        wireHubStatus();
        ensureChannel();
        startLayoutPoll();
        _state.booted = true;
    }

    function bindToolbar() {
        const addBtn = $('cg-add-btn');
        if (addBtn && !addBtn.__cgBound) {
            addBtn.__cgBound = true;
            addBtn.addEventListener('click', () => addCell());
        }
        const emptyAdd = document.querySelector('#cg-empty [data-action="add-empty"]');
        if (emptyAdd && !emptyAdd.__cgBound) {
            emptyAdd.__cgBound = true;
            emptyAdd.addEventListener('click', () => addCell());
        }
        const resetBtn = $('cg-reset-btn');
        if (resetBtn && !resetBtn.__cgBound) {
            resetBtn.__cgBound = true;
            resetBtn.addEventListener('click', () => {
                if (resetBtn.dataset.armed === '1') {
                    resetBtn.dataset.armed = '';
                    resetBtn.textContent = 'Reset';
                    resetDefaultLayout();
                } else {
                    resetBtn.dataset.armed = '1';
                    resetBtn.textContent = 'Confirm reset?';
                    setTimeout(() => {
                        resetBtn.dataset.armed = '';
                        resetBtn.textContent = 'Reset';
                    }, 3000);
                }
            });
        }
        window.addEventListener('pagehide', () => {
            if (_state.saveTimer) {
                clearTimeout(_state.saveTimer);
                saveNow();
            }
        });
        window.addEventListener('focus', refetchOnFocus);
    }

    function resize() {
        const grid = $('cg-grid');
        if (!grid || !_state.doc) return;
        // TradingView's autosize re-measures on window resize events; a
        // container that just left display:none needs exactly that nudge.
        try { window.dispatchEvent(new Event('resize')); } catch (e) { /* older engines */ }
        void grid.offsetHeight;
    }

    window.TVGridEngine = {
        /** Activation hook — boots on first visit, resizes afterwards. */
        load() {
            if (!_state.booted) boot();
            else requestAnimationFrame(resize);
        },
        resize,
        applyTheme(theme) {
            _state.theme = theme === 'light' ? 'light' : 'dark';
            if (!_state.doc) return;
            _state.runtime.forEach((rt) => {
                if (rt.widget && typeof rt.widget.changeTheme === 'function') {
                    try { rt.widget.changeTheme(theme === 'light' ? 'Light' : 'Dark', { disableUndo: true }); } catch (e) { /* */ }
                }
            });
        },
        /** Re-gates DISPLAY when /api/pricing arrives or the plan changes.
         *  Never deletes config — shrinking the tier just hides cells. */
        applyPlanLimits() {
            if (_state.pendingBoot) { boot(); return; }
            if (!_state.doc || !_state.booted) return;
            const limits = typeof window.getPlanLimits === 'function' ? window.getPlanLimits() : null;
            if (limits) _state.limitsKnown = true;
            const cap = tierPanelsNow();
            if (cap === _state.tierPanels) return;
            _state.tierPanels = cap;
            renderSizeSelector();
            renderGrid();
            renderLockedPlaceholders();
        },
        /** Logout teardown: widgets, socket, channel, timers — nothing survives. */
        destroyAll() {
            _state.destroyed = true;
            if (_state.saveTimer) { clearTimeout(_state.saveTimer); saveNow(); }
            if (_state.bannerTimer) { clearTimeout(_state.bannerTimer); _state.bannerTimer = null; }
            if (_state.layoutPoll) { clearInterval(_state.layoutPoll); _state.layoutPoll = null; }
            if (_state.bootFallbackTimer) { clearTimeout(_state.bootFallbackTimer); _state.bootFallbackTimer = null; }
            if (_state.hubStatusOff) { try { _state.hubStatusOff(); } catch (e) { /* */ } }
            _state.runtime.forEach((rt) => {
                if (rt.widget) { try { rt.widget.remove(); } catch (e) { /* */ } }
            });
            if (_state.channel) { try { _state.channel.close(); } catch (e) { /* */ } _state.channel = null; }
            if (typeof window.__disposeBinanceHub === 'function') window.__disposeBinanceHub();
            _state.booted = false;
        }
    };

    // Activation hook consumed by app.js activateScreen().
    window.loadChartGridScreen = function () {
        window.TVGridEngine.load();
    };
})();
