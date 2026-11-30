/* DOM-free helpers for the Chart grid (resolution maps, doc validation, kline fold, stream hub). */
(function (global) {
    'use strict';

    // Resolution maps
    // Equity map mirrors the legacy yfinance-flavored timeframes the backend
    // expects for non-crypto symbols ('1W'→'1wk'). '180' (3h) is new and only
    // offered for crypto; for equities the backend maps unknown → '1d', same
    // as before.

    const RESOLUTION_TO_TIMEFRAME = {
        '1': '1m', '5': '5m', '15': '15m', '30': '30m', '60': '1h',
        '120': '2h', '180': '3h', '240': '4h',
        '1D': '1d', 'D': '1d', '1W': '1wk', 'W': '1wk', '1M': '1mo', 'M': '1mo'
    };

    // Crypto intervals are Binance-native (server resolves them identically).
    const RESOLUTION_TO_BINANCE = {
        '1': '1m', '5': '5m', '15': '15m', '30': '30m', '60': '1h',
        '120': '2h', '180': '3h', '240': '4h',
        '1D': '1d', 'D': '1d', '1W': '1w', 'W': '1w', '1M': '1M', 'M': '1M'
    };

    const BINANCE_INTERVAL_SECONDS = {
        '1m': 60, '5m': 300, '15m': 900, '30m': 1800, '1h': 3600,
        '2h': 7200, '3h': 10800, '4h': 14400, '1d': 86400, '1w': 604800, '1M': 2592000
    };

    const CRYPTO_RESOLUTIONS = ['1', '5', '15', '30', '60', '120', '180', '240', '1D', '1W', '1M'];

    function mapResolution(resolution) {
        const key = String(resolution == null ? '' : resolution);
        return RESOLUTION_TO_TIMEFRAME[key] || '1d';
    }

    function mapCryptoInterval(resolution) {
        const key = String(resolution == null ? '' : resolution);
        return RESOLUTION_TO_BINANCE[key] || null;
    }

    function intervalSeconds(interval) {
        return BINANCE_INTERVAL_SECONDS[interval] || 3600;
    }

    // Grid document validation

    const VALID_GRID_SIZES = [1, 4, 6];  // 1×1, 2×2, 2×3 (3 cols × 2 rows)
    const MAX_GRID_CELLS = 6;
    const SYMBOL_RE = /^BINANCE:[A-Z0-9]{5,20}$/;

    const DEFAULT_GRID = Object.freeze({
        version: 1,
        gridSize: 1,
        cells: [{ symbol: 'BINANCE:BTCUSDT', resolution: '15' }]
    });

    /**
     * Normalize + validate a grid doc. Invalid CELLS are dropped (never
     * fatal); an unusable doc falls back to the default single-cell grid.
     *
     * CONFIG-PRESERVING BY DESIGN: cells are capped only by the grid maximum
     * (MAX_GRID_CELLS) — never by the viewer's tier. Tier gating is a
     * DISPLAY concern (see visibleCellCount): a downgraded or not-yet-loaded
     * plan must never destroy a user's saved layout. Each cell may carry an
     * opaque `layout` object (a TradingView widget.save() state) — it is
     * passed through untouched.
     */
    function validateGridDoc(doc) {
        if (!doc || typeof doc !== 'object' || Array.isArray(doc)) {
            return cloneDefault();
        }
        const size = VALID_GRID_SIZES.indexOf(doc.gridSize) !== -1 ? doc.gridSize : 1;
        const cells = [];
        if (Array.isArray(doc.cells)) {
            for (const cell of doc.cells) {
                if (cells.length >= MAX_GRID_CELLS) break;
                if (!cell || typeof cell !== 'object') continue;
                const symbol = String(cell.symbol || '').trim().toUpperCase();
                const resolution = String(cell.resolution || '').trim();
                if (SYMBOL_RE.test(symbol) && CRYPTO_RESOLUTIONS.indexOf(resolution) !== -1) {
                    const out = { symbol, resolution };
                    if (cell.layout && typeof cell.layout === 'object') {
                        out.layout = cell.layout; // opaque TV chart state
                    }
                    cells.push(out);
                }
            }
        }
        return { version: 1, gridSize: size, cells };
    }

    /**
     * How many configured cells actually render: the first min(grid size,
     * tier cap) cells show; the rest stay hidden (config preserved).
     */
    function visibleCellCount(gridSize, cellsLength, tierPanels) {
        const size = VALID_GRID_SIZES.indexOf(gridSize) !== -1 ? gridSize : 1;
        const tier = Number.isFinite(tierPanels) && tierPanels >= 1 ? Math.min(tierPanels, MAX_GRID_CELLS) : 1;
        return Math.max(0, Math.min(cellsLength, size, tier));
    }

    function cloneDefault() {
        return { version: 1, gridSize: DEFAULT_GRID.gridSize, cells: [{ ...DEFAULT_GRID.cells[0] }] };
    }

    // foldKline: live 1h → 3h aggregation
    // Each WS kline update carries a FULL snapshot of the current 1h bar —
    // volume must be REPLACED per contributing bar, never accumulated, or a
    // double-count bug inflates the 3h volume every tick.

    const GROUP_MS_3H = 10_800_000;

    function groupStart3h(timeMs) {
        return Math.floor(timeMs / GROUP_MS_3H) * GROUP_MS_3H;
    }

    /**
     * Fold one 1h kline update (parsed bar {time,o,h,l,c,v}) into the forming
     * 3h accumulator. Returns {state, bar} where bar has TV semantics
     * (time = group open). A group rollover emits the time jump TV needs to
     * open a new bar.
     */
    function foldKline(state, h1, groupMs) {
        const g = groupStart3h(h1.time);
        if (!state || g > state.time) {
            state = {
                time: g, open: h1.open, high: h1.high, low: h1.low,
                close: h1.close, volume: h1.volume, lastH1T: h1.time, h1Vol: h1.volume
            };
        } else if (h1.time === state.lastH1T) {
            // Same 1h bar updated intra-hour: replace its volume contribution.
            state.high = Math.max(state.high, h1.high);
            state.low = Math.min(state.low, h1.low);
            state.close = h1.close;
            state.volume = state.volume - state.h1Vol + h1.volume;
            state.h1Vol = h1.volume;
        } else if (h1.time > state.lastH1T) {
            // Next 1h bar inside the group.
            state.high = Math.max(state.high, h1.high);
            state.low = Math.min(state.low, h1.low);
            state.close = h1.close;
            state.volume += h1.volume;
            state.h1Vol = h1.volume;
            state.lastH1T = h1.time;
        }
        // h1.time < lastH1T (out-of-order) → state unchanged.
        return {
            state,
            bar: { time: state.time, open: state.open, high: state.high, low: state.low, close: state.close, volume: state.volume }
        };
    }

    // BinanceStreamHub
    // One combined-stream WebSocket per browser tab, shared by every grid
    // cell via refcounting. Browsers answer protocol pings natively — no JS
    // heartbeat; the watchdog covers zombified sockets instead.

    const HUB_DEFAULT_ENDPOINTS = [
        'wss://stream.binance.com:9443/stream',
        'wss://data-stream.binance.vision/stream'
    ];
    const MAX_STREAMS = 18;
    const ACK_TIMEOUT_MS = 10_000;

    class BinanceStreamHub {
        constructor(options) {
            options = options || {};
            this._endpoints = (options.endpoints && options.endpoints.length)
                ? options.endpoints.slice() : HUB_DEFAULT_ENDPOINTS.slice();
            this._endpointIdx = 0;
            this._consecutiveFailures = 0;
            this._ws = null;
            this._status = 'closed';
            this._statusCbs = new Set();
            this._subs = new Map();       // streamName -> Set(subId)
            this._handlers = new Map();   // subId -> {stream, fn}
            this._lastMsgByStream = new Map(); // streamName -> epoch ms (staleness chips)
            this._nextSubId = 1;
            this._reqId = 1;
            this._pendingAcks = new Map();
            this._lastMsgAt = 0;
            this._openedAt = 0;
            this._watchdog = null;
            this._proactive24h = null;
            this._hiddenTimer = null;
            this._paused = false;
            this._destroyed = false;
            this._connectTimer = null;
            this._attempt = 0;
            if (options.WS) this._WS = options.WS; // injectable for tests
        }

        // Public API ---------------------------------------------------------

        get status() { return this._status; }

        /** Age of the last message on a stream (ms), or null if none yet. */
        streamAgeMs(streamName) {
            const at = this._lastMsgByStream.get(streamName);
            return typeof at === 'number' ? Date.now() - at : null;
        }

        onStatus(cb) {
            if (typeof cb === 'function') this._statusCbs.add(cb);
            return () => this._statusCbs.delete(cb);
        }

        /** subscribe(streamName, handler) → unsubscribe fn (refcounted). */
        subscribe(streamName, handler) {
            if (this._destroyed || typeof handler !== 'function') return () => { };
            let isNewStream = false;
            if (!this._subs.has(streamName)) {
                if (this._subs.size >= MAX_STREAMS) {
                    console.error('[BinanceStreamHub] stream cap reached (' + MAX_STREAMS + ')');
                    return () => { };
                }
                this._subs.set(streamName, new Set());
                isNewStream = true;
            }
            const subId = this._nextSubId++;
            this._subs.get(streamName).add(subId);
            this._handlers.set(subId, { stream: streamName, fn: handler });
            // Only the FIRST subscriber of a stream triggers a frame — extra
            // subscribers share it (and every control frame counts against
            // Binance's ≤5 messages/s budget).
            if (isNewStream) this._sendControl('SUBSCRIBE', [streamName]);
            this._ensureConnected();
            this._armVisibilityPause();
            let released = false;
            return () => {
                if (released || this._destroyed) return;
                released = true;
                this.unsubscribe(subId);
            };
        }

        unsubscribe(subId) {
            const entry = this._handlers.get(subId);
            if (!entry) return;
            this._handlers.delete(subId);
            const set = this._subs.get(entry.stream);
            if (set) {
                set.delete(subId);
                if (set.size === 0) {
                    this._subs.delete(entry.stream);
                    this._sendControl('UNSUBSCRIBE', [entry.stream]);
                }
            }
            if (this._handlers.size === 0) {
                // No subscribers: no reason to hold a socket or a watchdog.
                this._teardownTimers();
                this._closeSocket(1000);
            }
        }

        destroy() {
            this._destroyed = true;
            this._teardownTimers();
            this._handlers.clear();
            this._subs.clear();
            this._closeSocket(1000);
            this._setStatus('closed');
        }

        // Internals -----------------------------------------------------------

        _setStatus(next) {
            if (this._status === next) return;
            this._status = next;
            this._statusCbs.forEach((cb) => { try { cb(next); } catch (e) { /* consumer bug */ } });
        }

        _ensureConnected() {
            if (this._destroyed || this._paused) return;
            if (this._ws && (this._ws.readyState === 0 || this._ws.readyState === 1)) return;
            this._connect();
        }

        _connect() {
            const WS = this._WS || (typeof WebSocket !== 'undefined' ? WebSocket : null);
            if (!WS) return;
            this._clearConnectTimer();
            const url = this._endpoints[this._endpointIdx % this._endpoints.length];
            this._setStatus(this._attempt === 0 ? 'connecting' : 'reconnecting');
            let ws;
            try {
                ws = new WS(url);
            } catch (e) {
                this._scheduleReconnect();
                return;
            }
            this._ws = ws;

            ws.onopen = () => {
                this._attempt = 0;
                this._consecutiveFailures = 0;
                this._openedAt = Date.now();
                this._lastMsgAt = Date.now();
                this._setStatus('open');
                this._resubscribeAll();
                this._startWatchdog();
                this._startProactive24h();
            };
            ws.onmessage = (event) => {
                this._lastMsgAt = Date.now();
                let msg = null;
                try { msg = JSON.parse(event.data); } catch (e) { return; }
                if (msg && msg.id != null && (msg.result === null || msg.result)) {
                    const cb = this._pendingAcks.get(msg.id);
                    if (cb) { this._pendingAcks.delete(msg.id); cb(); }
                    return;
                }
                if (msg && typeof msg.stream === 'string' && msg.data) {
                    this._dispatch(msg.stream, msg.data);
                }
            };
            ws.onerror = () => { /* onclose follows; reconnect handled there */ };
            ws.onclose = () => {
                if (this._ws !== ws) return;
                this._ws = null;
                this._teardownTimers();
                if (this._destroyed || this._paused) return;
                if (this._handlers.size === 0) {
                    this._setStatus('closed');
                    return;
                }
                this._consecutiveFailures += 1;
                // Advance the endpoint chain after two consecutive failures.
                if (this._consecutiveFailures >= 2) {
                    this._endpointIdx = (this._endpointIdx + 1) % this._endpoints.length;
                    this._consecutiveFailures = 0;
                }
                this._scheduleReconnect();
            };
        }

        _scheduleReconnect() {
            this._attempt += 1;
            const base = Math.min(1000 * Math.pow(2, this._attempt - 1), 30000);
            const jittered = base * (0.5 + Math.random());
            this._setStatus('reconnecting');
            this._clearConnectTimer();
            this._connectTimer = setTimeout(() => this._connect(), jittered);
        }

        _clearConnectTimer() {
            if (this._connectTimer) { clearTimeout(this._connectTimer); this._connectTimer = null; }
        }

        _sendControl(method, params) {
            if (!this._ws || this._ws.readyState !== 1) return; // buffered by resubscribe-on-open
            const id = this._reqId++;
            try {
                this._ws.send(JSON.stringify({ method, params, id }));
                this._pendingAcks.set(id, () => { /* acked */ });
                setTimeout(() => this._pendingAcks.delete(id), ACK_TIMEOUT_MS);
            } catch (e) { /* socket died mid-send; onclose reconnects */ }
        }

        _resubscribeAll() {
            const names = Array.from(this._subs.keys());
            if (!names.length) return;
            // Binance allows ≤5 incoming messages/s — always one batched frame.
            this._sendControl('SUBSCRIBE', names);
        }

        _dispatch(streamName, data) {
            const set = this._subs.get(streamName);
            if (!set) return;
            this._lastMsgByStream.set(streamName, Date.now());
            set.forEach((subId) => {
                const entry = this._handlers.get(subId);
                if (entry) {
                    try { entry.fn(data, streamName); } catch (e) {
                        console.error('[BinanceStreamHub] handler error', e);
                    }
                }
            });
        }

        _startWatchdog() {
            this._stopWatchdog();
            this._watchdog = setInterval(() => {
                if (!this._ws || this._ws.readyState !== 1) return;
                // Kline cadence is 2s; 60s of silence = dead socket.
                if (Date.now() - this._lastMsgAt > 60000) {
                    this._closeSocket(4000);
                }
            }, 15000);
        }

        _stopWatchdog() {
            if (this._watchdog) { clearInterval(this._watchdog); this._watchdog = null; }
        }

        _startProactive24h() {
            this._stopProactive24h();
            // Binance force-disconnects at 24h — reconnect early (23h) so no
            // session ever sees the drop.
            this._proactive24h = setTimeout(() => {
                this._closeSocket(1000);
            }, 23 * 3600 * 1000);
        }

        _stopProactive24h() {
            if (this._proactive24h) { clearTimeout(this._proactive24h); this._proactive24h = null; }
        }

        _closeSocket(code) {
            if (this._ws) {
                const ws = this._ws;
                this._ws = null;
                this._stopWatchdog();
                this._stopProactive24h();
                try { ws.close(code); } catch (e) { /* already closed */ }
            }
        }

        // Visibility: keep streaming while the tab is open, but unsubscribe
        // everything after 5 minutes hidden (gentle to Binance + battery).
        _armVisibilityPause() {
            if (this._hiddenTimer || typeof document === 'undefined' || !document.addEventListener) return;
            document.addEventListener('visibilitychange', this._onVisibility = () => {
                if (document.hidden) {
                    this._hiddenTimer = setTimeout(() => {
                        this._paused = true;
                        this._teardownTimers();
                        this._closeSocket(1000);
                    }, 5 * 60 * 1000);
                } else {
                    if (this._hiddenTimer) { clearTimeout(this._hiddenTimer); this._hiddenTimer = null; }
                    if (this._paused) {
                        this._paused = false;
                        this._ensureConnected();
                    }
                }
            });
        }

        _teardownTimers() {
            this._stopWatchdog();
            this._stopProactive24h();
            this._clearConnectTimer();
            if (this._hiddenTimer) { clearTimeout(this._hiddenTimer); this._hiddenTimer = null; }
        }
    }

    // Exports

    const ChartGridCore = {
        mapResolution,
        mapCryptoInterval,
        intervalSeconds,
        cryptoResolutions: CRYPTO_RESOLUTIONS,
        validateGridDoc,
        visibleCellCount,
        maxGridCells: MAX_GRID_CELLS,
        defaultGrid: DEFAULT_GRID,
        foldKline,
        groupStart3h,
        BinanceStreamHub
    };

    if (typeof window !== 'undefined') window.ChartGridCore = ChartGridCore;
    if (typeof module !== 'undefined' && module.exports) module.exports = ChartGridCore;
})(typeof window !== 'undefined' ? window : this);
