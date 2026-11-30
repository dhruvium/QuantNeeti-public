/*
 * Node unit tests for static/js/chart-grid-core.js — zero dependencies
 * (node:test + node:assert). Run: node scripts/test_chart_grid_core.mjs
 *
 * The module is deliberately UMD-ish (module.exports guard) so node can
 * import the exact file the browser ships — the shipped file IS the tested
 * file.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const core = require('../static/js/chart-grid-core.js');

// ── resolution maps ────────────────────────────────────────────────────────

test('mapResolution full table incl. 180 → 3h', () => {
    assert.equal(core.mapResolution('1'), '1m');
    assert.equal(core.mapResolution('5'), '5m');
    assert.equal(core.mapResolution('15'), '15m');
    assert.equal(core.mapResolution('30'), '30m');
    assert.equal(core.mapResolution('60'), '1h');
    assert.equal(core.mapResolution('120'), '2h');
    assert.equal(core.mapResolution('180'), '3h');   // the new 3h resolution
    assert.equal(core.mapResolution('240'), '4h');
    assert.equal(core.mapResolution('1D'), '1d');
    assert.equal(core.mapResolution('D'), '1d');
    assert.equal(core.mapResolution('1W'), '1wk');   // equity flavor preserved
    assert.equal(core.mapResolution('1M'), '1mo');
    assert.equal(core.mapResolution('nonsense'), '1d');
});

test('mapCryptoInterval uses Binance intervals (1w/1M, 180 → 3h)', () => {
    assert.equal(core.mapCryptoInterval('60'), '1h');
    assert.equal(core.mapCryptoInterval('180'), '3h');
    assert.equal(core.mapCryptoInterval('1W'), '1w');   // NOT '1wk'
    assert.equal(core.mapCryptoInterval('1M'), '1M');   // NOT '1mo'
    assert.equal(core.mapCryptoInterval('bogus'), null);
});

// ── grid doc validation ────────────────────────────────────────────────────

test('validateGridDoc keeps valid cells and drops invalid ones', () => {
    const doc = core.validateGridDoc({
        version: 1, gridSize: 4,
        cells: [
            { symbol: 'BINANCE:BTCUSDT', resolution: '60' },
            { symbol: 'AAPL', resolution: '60' },                    // not prefixed
            { symbol: 'BINANCE:BTCUSDT', resolution: '77' },         // bad resolution
            { symbol: 'binance:ethusdt', resolution: '15' },         // case-normalized
            null
        ]
    });
    assert.equal(doc.gridSize, 4);
    assert.deepEqual(doc.cells.map((c) => c.symbol), ['BINANCE:BTCUSDT', 'BINANCE:ETHUSDT']);
});

test('validateGridDoc caps by grid max only — the tier never truncates config', () => {
    const cells = Array.from({ length: 9 }, (_, i) => ({ symbol: `BINANCE:X${i}USDT`, resolution: '5' }));
    // gridSize limits display, but validateGridDoc keeps every valid cell up
    // to MAX (6): tier gating is display-side (visibleCellCount), so a
    // downgraded plan must never destroy saved configuration.
    assert.equal(core.validateGridDoc({ gridSize: 1, cells }).cells.length, 6);
    assert.equal(core.validateGridDoc({ gridSize: 6, cells }).cells.length, 6);
    // 9 was retired with the 2×3 grid — invalid size falls back to 1×1.
    assert.equal(core.validateGridDoc({ gridSize: 9, cells }).cells.length, 6);
});

test('validateGridDoc passes the opaque TV layout through', () => {
    const doc = core.validateGridDoc({
        gridSize: 4,
        cells: [{ symbol: 'BINANCE:BTCUSDT', resolution: '60', layout: { charts: [{ panes: 2 }] } }]
    });
    assert.deepEqual(doc.cells[0].layout, { charts: [{ panes: 2 }] });
    // non-object layout values are dropped
    const bad = core.validateGridDoc({
        gridSize: 4,
        cells: [{ symbol: 'BINANCE:BTCUSDT', resolution: '60', layout: 'garbage' }]
    });
    assert.equal(bad.cells[0].layout, undefined);
});

test('visibleCellCount: min(cells, gridSize, tier) — hiding, never deleting', () => {
    const six = 6;
    // 2×3 user shrinks to 2×2 / 1×1 → fewer visible, config intact.
    assert.equal(core.visibleCellCount(6, six, 6), 6);
    assert.equal(core.visibleCellCount(4, six, 6), 4);
    assert.equal(core.visibleCellCount(1, six, 6), 1);
    // Unlimited user with a free-tier view (limits not yet loaded): 1 visible.
    assert.equal(core.visibleCellCount(6, six, 1), 1);
    // Empty slots and defensive inputs.
    assert.equal(core.visibleCellCount(6, 0, 6), 0);
    assert.equal(core.visibleCellCount(9, six, 6), 1);   // invalid size → falls back to 1×1
    assert.equal(core.visibleCellCount('bogus', six, 6), 1);
});

test('validateGridDoc falls back to the default grid on garbage', () => {
    const doc = core.validateGridDoc(null);
    assert.equal(doc.gridSize, 1);
    assert.equal(doc.cells.length, 1);
    assert.equal(doc.cells[0].symbol, 'BINANCE:BTCUSDT');
    const alsoBad = core.validateGridDoc({ gridSize: 7, cells: [] }); // invalid size → 1
    assert.equal(alsoBad.gridSize, 1);
});

// ── foldKline (3h live aggregation) ────────────────────────────────────────

const H = 3_600_000;
const G0 = core.groupStart3h(1_800_000_000_000); // a real 3h boundary

function h1(time, o, h, l, c, v) { return { time, open: o, high: h, low: l, close: c, volume: v }; }

test('foldKline aggregates a full 3-bar group with correct OHLCV', () => {
    let state = null;
    ({ state } = core.foldKline(state, h1(G0, 100, 102, 99, 101, 10), 0));
    ({ state } = core.foldKline(state, h1(G0 + H, 101, 105, 100, 104, 20), 0));
    const { bar } = core.foldKline(state, h1(G0 + 2 * H, 104, 106, 103, 105, 30), 0);
    assert.equal(bar.time, G0);
    assert.equal(bar.open, 100);
    assert.equal(bar.high, 106);
    assert.equal(bar.low, 99);
    assert.equal(bar.close, 105);
    assert.equal(bar.volume, 60);
});

test('foldKline REPLACE-not-ACCUMULATE volume on intra-hour updates', () => {
    // The critical rule: every WS kline is a FULL snapshot of the 1h bar.
    // Re-ticking the same hour with a corrected volume must replace the old
    // contribution, or volume double-counts on every update.
    let state = null;
    ({ state } = core.foldKline(state, h1(G0, 100, 102, 99, 101, 10), 0));
    ({ state } = core.foldKline(state, h1(G0 + H, 101, 105, 100, 104, 20), 0));
    let out = core.foldKline(state, h1(G0 + H, 101, 107, 100, 106, 25), 0); // same hour corrected
    assert.equal(out.bar.volume, 10 + 25);  // 35, NOT 10+20+25
    assert.equal(out.bar.high, 107);
    state = out.state;
    out = core.foldKline(state, h1(G0 + H, 101, 107, 100, 106, 31), 0);   // again
    assert.equal(out.bar.volume, 10 + 31);  // 41, NOT 10+25+31
});

test('foldKline opens a new bar exactly on a group rollover', () => {
    let state = null;
    ({ state } = core.foldKline(state, h1(G0 + 2 * H, 1, 2, 0.5, 1.5, 5), 0));
    const { bar } = core.foldKline(state, h1(G0 + 3 * H, 3, 4, 2.5, 3.5, 7), 0); // next group
    assert.equal(bar.time, G0 + 3 * H);
    assert.equal(bar.open, 3);
    assert.equal(bar.volume, 7);
});

test('foldKline ignores out-of-order updates', () => {
    let state = null;
    ({ state } = core.foldKline(state, h1(G0 + H, 1, 2, 0.5, 1.5, 5), 0));
    const before = JSON.stringify(state);
    const { state: after } = core.foldKline(state, h1(G0, 9, 9, 9, 9, 999), 0);
    assert.deepEqual(JSON.parse(JSON.stringify(after)), JSON.parse(before));
});

// ── BinanceStreamHub refcounting (injected fake WebSocket) ─────────────────

class FakeWS {
    constructor(url) {
        this.url = url;
        this.readyState = 1; // OPEN
        this.sent = [];
        FakeWS.instances.push(this);
        setTimeout(() => this.onopen && this.onopen(), 0);
    }
    send(raw) { this.sent.push(JSON.parse(raw)); }
    close() {
        this.readyState = 3;
        if (this.onclose) this.onclose();
    }
    // Test helper: deliver a combined-stream event.
    emit(stream, data) {
        this.onmessage({ data: JSON.stringify({ stream, data }) });
    }
}
FakeWS.instances = [];

function freshHub() {
    FakeWS.instances.length = 0;
    return new core.BinanceStreamHub({ WS: FakeWS, endpoints: ['wss://x/stream'] });
}

test('hub: identical streams share one subscription; refcount releases at zero', async () => {
    const hub = freshHub();
    const seenA = [], seenB = [];
    const unA = hub.subscribe('btcusdt@kline_1m', (d) => seenA.push(d));
    const unB = hub.subscribe('btcusdt@kline_1m', (d) => seenB.push(d));

    await new Promise((r) => setTimeout(r, 5));
    const ws = FakeWS.instances[0];
    assert.ok(ws);
    // Both subscribers registered → exactly ONE SUBSCRIBE frame (batched).
    const subs = ws.sent.filter((m) => m.method === 'SUBSCRIBE');
    assert.equal(subs.length, 1);
    assert.deepEqual(subs[0].params, ['btcusdt@kline_1m']);

    ws.emit('btcusdt@kline_1m', { k: { t: 1 } });
    assert.equal(seenA.length, 1);
    assert.equal(seenB.length, 1); // shared stream fans out to both

    unA();
    const uns = ws.sent.filter((m) => m.method === 'UNSUBSCRIBE');
    assert.equal(uns.length, 0);   // still one subscriber → no UNSUBSCRIBE

    unB();
    const uns2 = ws.sent.filter((m) => m.method === 'UNSUBSCRIBE');
    assert.equal(uns2.length, 1);  // last subscriber → UNSUBSCRIBE
    hub.destroy();
});

test('hub: unknown streams are not dispatched; dispatch updates streamAge', async () => {
    const hub = freshHub();
    const seen = [];
    hub.subscribe('ethusdt@kline_5m', (d) => seen.push(d));
    await new Promise((r) => setTimeout(r, 5));
    const ws = FakeWS.instances[0];
    ws.emit('btcusdt@kline_5m', { k: {} });  // not subscribed
    assert.equal(seen.length, 0);
    ws.emit('ethusdt@kline_5m', { k: {} });
    assert.equal(seen.length, 1);
    assert.ok(hub.streamAgeMs('ethusdt@kline_5m') !== null);
    assert.equal(hub.streamAgeMs('btcusdt@kline_5m'), null);
    hub.destroy();
});

test('hub: stream cap rejects the 19th stream without silent failure', () => {
    const hub = freshHub();
    for (let i = 0; i < 18; i++) {
        hub.subscribe(`s${i}@kline_1m`, () => { });
    }
    // 18 subscribed → the 19th returns a no-op unsubscribe and never registers.
    let count = 0;
    hub._subs.forEach(() => { count += 1; });
    assert.equal(count, 18);
    const noop = hub.subscribe('s99@kline_1m', () => { });
    assert.equal(typeof noop, 'function');
    assert.equal(hub._subs.has('s99@kline_1m'), false);
    hub.destroy();
});

test('hub: status transitions surface through onStatus', async () => {
    const hub = freshHub();
    const statuses = [];
    hub.onStatus((s) => statuses.push(s));
    hub.subscribe('btcusdt@kline_1m', () => { });
    await new Promise((r) => setTimeout(r, 5));
    assert.ok(statuses.includes('open'));
    hub.destroy();
    assert.ok(statuses.includes('closed'));
});
