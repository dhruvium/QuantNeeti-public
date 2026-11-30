(function () {
    'use strict';

    // Equity timeframe mapping lives in chart-grid-core.js (single source of
    // truth, node-tested). '180' → '3h' is new and only offered for crypto —
    // for equities the backend maps unknown timeframes to '1d', as before.
    function mapResolution(resolution) {
        if (window.ChartGridCore) return window.ChartGridCore.mapResolution(resolution);
        const res = resolution.toString();
        switch (res) {
            case '1': return '1m';
            case '5': return '5m';
            case '15': return '15m';
            case '30': return '30m';
            case '60': return '1h';
            case '120': return '2h';
            case '180': return '3h';
            case '240': return '4h';
            case '1D':
            case 'D': return '1d';
            case '1W':
            case 'W': return '1wk';
            case '1M':
            case 'M': return '1mo';
            default: return '1d';
        }
    }

    function isCrypto(symbolInfo) {
        return !!symbolInfo && (
            symbolInfo.exchange === 'BINANCE' ||
            String(symbolInfo.ticker || '').startsWith('BINANCE:') ||
            String(symbolInfo.name || '').startsWith('BINANCE:')
        );
    }

    const configurationData = {
        supported_resolutions: ['1', '5', '15', '30', '60', '120', '180', '240', '1D', '1W', '1M'],
        supports_marks: false,
        supports_timescale_marks: false,
        supports_time: false,
        exchanges: [
            { value: '', name: 'All', desc: '' }
        ],
        symbols_types: [
            { name: 'All', value: '' }
        ]
    };

    // Lazy per-tab hub singleton. Created on first crypto subscription; the
    // grid engine (and logout teardown) may also destroy it via the same ref.
    let _hub = null;
    function getHub() {
        if (!_hub && window.ChartGridCore) {
            _hub = new window.ChartGridCore.BinanceStreamHub();
            window.binanceHub = _hub; // engine banner/staleness wiring
            if (typeof window.onBinanceHubCreated === 'function') {
                try { window.onBinanceHubCreated(_hub); } catch (e) { /* consumer bug */ }
            }
        }
        return _hub;
    }
    window.__disposeBinanceHub = function () {
        if (_hub) { _hub.destroy(); _hub = null; }
    };

    class QuantNeetiDatafeed {
        /**
         * @param {object} [options]
         * @param {function(string): void} [options.onSymbolResolved] — called
         *   with the resolved ticker whenever the chart resolves a symbol
         *   (initial load AND TV-header search picks). The grid engine uses
         *   it to persist the cell's symbol in the grid doc.
         */
        constructor(options) {
            this._subscriptions = new Map(); // listenerGuid -> {release, lastTime}
            this._onSymbolResolved = options && typeof options.onSymbolResolved === 'function'
                ? options.onSymbolResolved : null;
        }

        /**
         * Provide a callback with the datafeed configuration
         */
        onReady(callback) {
            setTimeout(() => callback(configurationData), 0);
        }

        /**
         * Search symbols by user input
         */
        async searchSymbols(userInput, exchange, symbolType, onResult) {
            try {
                const response = await fetch(`/api/tv/search?q=${encodeURIComponent(userInput)}`);
                if (!response.ok) {
                    throw new Error('Search request failed');
                }
                const data = await response.json();
                const symbols = data.map(item => ({
                    symbol: item.symbol,
                    full_name: item.full_name || item.symbol,
                    description: item.description || '',
                    exchange: item.exchange || '',
                    type: item.type || '',
                    ticker: item.ticker || item.symbol
                }));
                onResult(symbols);
            } catch (error) {
                console.warn('[searchSymbols] Error:', error);
                onResult([]);
            }
        }

        /**
         * Resolve a symbol info
         */
        async resolveSymbol(symbolName, onResolve, onError) {
            try {
                const response = await fetch(`/api/tv/symbols?symbol=${encodeURIComponent(symbolName)}`);
                if (!response.ok) {
                    throw new Error('Resolve request failed');
                }
                const symbolInfo = await response.json();
                if (this._onSymbolResolved) {
                    try { this._onSymbolResolved(symbolInfo.ticker || symbolInfo.name || symbolName); } catch (e) { /* consumer bug */ }
                }
                onResolve(symbolInfo);
            } catch (error) {
                console.warn('[resolveSymbol] Error:', error);
                onError('Cannot resolve symbol');
            }
        }

        /**
         * Get historical bars for a symbol
         */
        async getBars(symbolInfo, resolution, periodParams, onResult, onError) {
            const { from, to, countBack, firstDataRequest } = periodParams;
            const mappedTimeframe = mapResolution(resolution);
            const crypto = isCrypto(symbolInfo);

            // Crypto: request exactly the bars TV needs (countBack-aware).
            // The legacy range_days*2 heuristic under-requests 1m and
            // over-requests 1D.
            let body = {
                symbol: symbolInfo.ticker || symbolInfo.name,
                resolution: resolution,
                from: from,
                to: to,
                timeframe: mappedTimeframe
            };

            // Resolution-aware bar seconds calculation for all assets
            let barSecs = 86400;
            if (crypto && window.ChartGridCore) {
                const interval = window.ChartGridCore.mapCryptoInterval(resolution);
                if (interval) {
                    barSecs = window.ChartGridCore.intervalSeconds(interval);
                }
            } else {
                const resStr = String(resolution);
                if (resStr === '1') barSecs = 60;
                else if (resStr === '5') barSecs = 300;
                else if (resStr === '15') barSecs = 900;
                else if (resStr === '30') barSecs = 1800;
                else if (resStr === '60') barSecs = 3600;
                else if (resStr === '120') barSecs = 7200;
                else if (resStr === '180') barSecs = 10800;
                else if (resStr === '240') barSecs = 14400;
                else if (resStr === 'D' || resStr === '1D') barSecs = 86400;
                else if (resStr === 'W' || resStr === '1W') barSecs = 604800;
                else if (resStr === 'M' || resStr === '1M') barSecs = 2592000;
                else barSecs = (parseInt(resStr, 10) || 60) * 60;
            }

            const span = Math.max(0, to - from);
            const spanBars = Math.ceil(span / barSecs);
            const countBackVal = parseInt(countBack, 10) || 0;
            const lookbackInput = typeof document !== 'undefined' ? document.getElementById('lookback') : null;
            const uiLookback = lookbackInput ? (parseInt(lookbackInput.value, 10) || 0) : 0;

            const targetBars = Math.max(countBackVal, spanBars + 10, uiLookback, 100);
            body.lookback = Math.min(5000, targetBars);

            try {
                const response = await fetch('/api/tv/history', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json'
                    },
                    body: JSON.stringify(body)
                });

                if (!response.ok) {
                    throw new Error('History request failed');
                }

                const data = await response.json();

                if (data.s === 'no_data' || !data.t || data.t.length === 0) {
                    onResult([], { noData: true });
                    return;
                }

                const bars = [];
                for (let i = 0; i < data.t.length; i++) {
                    bars.push({
                        time: data.t[i] * 1000,
                        open: data.o[i],
                        high: data.h[i],
                        low: data.l[i],
                        close: data.c[i],
                        volume: data.v ? data.v[i] : 0
                    });
                }

                onResult(bars, { noData: bars.length === 0 });
            } catch (error) {
                console.warn('[getBars] Error:', error);
                onError(error.message || 'Error fetching bars');
            }
        }

        /**
         * Subscribe to real-time updates. Crypto (BINANCE:) streams directly
         * from Binance via the per-tab combined-stream hub; equities keep the
         * legacy registered-subscription stub behavior.
         */
        subscribeBars(symbolInfo, resolution, onTick, listenerGuid, onResetCacheNeededCallback) {
            if (isCrypto(symbolInfo)) {
                this._subscribeCrypto(symbolInfo, resolution, onTick, listenerGuid, onResetCacheNeededCallback);
                return;
            }
            this._subscriptions.set(listenerGuid, {
                symbolInfo,
                resolution,
                onTick,
                onResetCacheNeededCallback
            });
            // Equities: no live source yet (polling/websocket could land here later).
        }

        _subscribeCrypto(symbolInfo, resolution, onTick, listenerGuid, onResetCacheNeededCallback) {
            const core = window.ChartGridCore;
            const hub = getHub();
            if (!core || !hub) return;

            const ticker = String(symbolInfo.ticker || symbolInfo.name || '');
            const bare = ticker.indexOf('BINANCE:') === 0 ? ticker.slice('BINANCE:'.length) : ticker;
            const interval = core.mapCryptoInterval(resolution);
            if (!bare || !interval) return;

            const streamName = `${bare.toLowerCase()}@kline_${interval === '3h' ? '1h' : interval}`;
            const klineToBar = (k) => ({
                time: k.t, open: parseFloat(k.o), high: parseFloat(k.h),
                low: parseFloat(k.l), close: parseFloat(k.c), volume: parseFloat(k.v)
            });

            let aggState = null;                 // forming 3h accumulator
            let lastTime = 0;                    // guard: never tick backwards
            let lastMsgAt = 0;                   // per-subscription staleness
            let disconnectedAt = 0;

            const statusOff = hub.onStatus((status) => {
                if (status === 'open' && disconnectedAt) {
                    const gapMs = Date.now() - disconnectedAt;
                    const staleMs = 2 * core.intervalSeconds(interval) * 1000;
                    if (gapMs > staleMs && typeof onResetCacheNeededCallback === 'function') {
                        // A real gap in closed bars — refetch, don't retro-tick.
                        onResetCacheNeededCallback();
                    }
                    disconnectedAt = 0;
                } else if (status === 'reconnecting' || status === 'closed') {
                    disconnectedAt = disconnectedAt || Date.now();
                }
            });

            const release = hub.subscribe(streamName, (data) => {
                lastMsgAt = Date.now();
                if (!data || !data.k) return;
                const bar = klineToBar(data.k);
                if (interval === '3h') {
                    const folded = core.foldKline(aggState, bar, core.groupStart3h(bar.time));
                    aggState = folded.state;
                    if (folded.bar.time >= lastTime) {
                        lastTime = folded.bar.time;
                        onTick(folded.bar);
                    }
                    return;
                }
                if (bar.time >= lastTime) {
                    lastTime = bar.time;
                    onTick(bar);
                }
            });

            this._subscriptions.set(listenerGuid, {
                symbolInfo, resolution, onTick, onResetCacheNeededCallback,
                release: () => { statusOff(); release(); },
                lastMsgAtRef: () => lastMsgAt
            });
        }

        /**
         * Unsubscribe from real-time updates
         */
        unsubscribeBars(listenerGuid) {
            const sub = this._subscriptions.get(listenerGuid);
            if (!sub) return;
            if (typeof sub.release === 'function') sub.release();
            this._subscriptions.delete(listenerGuid);
        }
    }

    // Export to global scope
    window.QuantNeetiDatafeed = QuantNeetiDatafeed;

})();
