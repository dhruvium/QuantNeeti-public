'use strict';

/**
 * Chart engine (optional TradingView adapter with built-in Plotly candlestick fallback).
 */

(function() {
  let _widget = null;
  let _adapter = null;
  let _containerId = null;
  let _currentTheme = 'dark';
  let _activeSymbol = null;
  let _activeInterval = null;

  // CSP nonce bridge for the charting library's iframe
  // The TradingView library builds its chart page as a blob: document whose
  // HTML embeds INLINE <script> tags (widget options, bootstrap globals).
  // This app's CSP has no 'unsafe-inline' — and because script-src carries a
  // per-request nonce, 'unsafe-inline' could never re-enable them anyway
  // (a nonce's presence makes browsers ignore 'unsafe-inline'). A blob
  // document inherits its creator's policy INCLUDING the nonce value, so the
  // fix is to stamp the page's nonce onto those inline scripts as the Blob is
  // created. Without this, the blob iframe's scripts stay blocked, the chart
  // never boots, and the container renders an eternal blank loader.
  function _installChartBlobNoncePatch() {
    if (window.__tvChartBlobNoncePatch) return;
    window.__tvChartBlobNoncePatch = true;

    function _pageNonce() {
      try {
        const meta = document.querySelector('meta[name="csp-nonce"]');
        return meta && meta.content ? meta.content : null;
      } catch (e) { return null; }
    }
    if (!_pageNonce()) return; // no nonce in play — nothing to stamp

    const OrigBlob = window.Blob;
    const PatchedBlob = function(parts, options) {
      try {
        if (options && options.type === 'text/html' && parts && parts.length) {
          const nonce = _pageNonce();
          if (nonce) {
            parts = Array.prototype.map.call(parts, function(part) {
              if (typeof part === 'string' && part.indexOf('<script>') !== -1) {
                return part.replace(/<script>/g, '<script nonce="' + nonce + '">');
              }
              return part;
            });
          }
        }
      } catch (e) { /* fall through: create the Blob unmodified */ }
      return new OrigBlob(parts, options);
    };
    PatchedBlob.prototype = OrigBlob.prototype;
    window.Blob = PatchedBlob;
  }
  _installChartBlobNoncePatch();

  // Layout persistence
  const LAYOUT_ENDPOINT = '/api/chart/layout';
  const DEFAULT_MA_LENGTH = 9;               // default indicator for new accounts
  const PERSIST_DEBOUNCE_MS = 500;           // coalesce bursty autosaves
  const KEEPALIVE_BODY_LIMIT = 32 * 1024;    // fetch keepalive is capped at 64KB

  // Server caps (mirror core/chart_layout.py) — the client trims to these so
  // a save can never be rejected by the count caps.
  const CAP_CHARTS = 25;
  const CAP_STUDY_TEMPLATES = 50;
  const CAP_DRAWING_TOOLS = 20;
  const CAP_DRAWINGS_PER_TOOL = 25;
  const CAP_RAW_CHARS = 500000;
  const CAP_CONTENT_CHARS = 400000;

  // Fallback localStorage keys (user-scoped via getUserStorageKey)
  const LS_CHARTS = 'tv_saved_charts';
  const LS_STUDIES = 'tv_study_templates';
  const LS_DRAWINGS = 'tv_saved_drawings';

  function _storageKey(key) {
    if (window.getUserStorageKey) {
      return window.getUserStorageKey(key);
    }
    return key;
  }

  function _lsRead(key, fallback) {
    try {
      return JSON.parse(localStorage.getItem(_storageKey(key)) || '[]');
    } catch (e) { return fallback; }
  }

  function _lsWrite(key, value) {
    try {
      localStorage.setItem(_storageKey(key), JSON.stringify(value));
    } catch (e) { console.warn('TV chart layout localStorage write failed:', e); }
  }

  function _docHasLayout(doc) {
    return !!((doc.charts && doc.charts.length) ||
              (doc.studyTemplates && doc.studyTemplates.length) ||
              (doc.drawingTemplates && Object.keys(doc.drawingTemplates).length));
  }

  /**
   * Server-backed save/load adapter for the TradingView widget.
   *
   * The adapter keeps ONE in-memory copy of the layout document, serves all
   * library callbacks from it, and persists the whole document debounced.
   * If the server is unreachable it degrades to localStorage (same keys the
   * old adapter used), and any pre-existing localStorage layouts are migrated
   * up to the server on first load.
   */
  function _createServerAdapter() {
    let _doc = { charts: [], studyTemplates: [], drawingTemplates: {} };
    let _loadPromise = null;
    let _persistTimer = null;
    let _persisting = false;
    let _dirty = false;
    let _loadedFromServer = false;   // false until a GET succeeded — gate for PUTs
    let _serverUpdatedAt = null;     // last-seen updated_at (concurrency base)

    function _emptyDoc() {
      return { charts: [], studyTemplates: [], drawingTemplates: {} };
    }

    function _readLocalFallback() {
      const charts = _lsRead(LS_CHARTS, []);
      const studies = _lsRead(LS_STUDIES, []);
      const drawings = _lsRead(LS_DRAWINGS, {});
      return {
        charts: Array.isArray(charts) ? charts : [],
        studyTemplates: Array.isArray(studies) ? studies : [],
        // Legacy fallback defaulted to an ARRAY; the server requires an object.
        drawingTemplates: (drawings && typeof drawings === 'object' && !Array.isArray(drawings))
          ? drawings : {},
      };
    }

    function _writeLocalFallback() {
      _lsWrite(LS_CHARTS, _doc.charts || []);
      _lsWrite(LS_STUDIES, _doc.studyTemplates || []);
      _lsWrite(LS_DRAWINGS, _doc.drawingTemplates || {});
    }

    function _fetchDoc() {
      return fetch(LAYOUT_ENDPOINT, { credentials: 'same-origin' })
        .then(function(resp) {
          if (!resp.ok) throw new Error('HTTP ' + resp.status);
          return resp.json();
        })
        .then(function(data) {
          const layout = data && data.layout;
          return {
            layout: (layout && typeof layout === 'object') ? layout : _emptyDoc(),
            updated_at: (data && data.updated_at) || null,
          };
        });
    }

    /** Trim the doc to the server's COUNT caps (never touches content). */
    function _trimToCountCaps(doc) {
      return {
        charts: (doc.charts || []).slice(0, CAP_CHARTS),
        studyTemplates: (doc.studyTemplates || []).slice(0, CAP_STUDY_TEMPLATES),
        drawingTemplates: (function() {
          const tools = {};
          Object.keys(doc.drawingTemplates || {}).slice(0, CAP_DRAWING_TOOLS)
            .forEach(function(tool) {
              tools[tool] = (doc.drawingTemplates[tool] || []).slice(0, CAP_DRAWINGS_PER_TOOL);
            });
          return tools;
        })(),
      };
    }

    /** Drop the largest-content items until the doc fits the raw-size cap. */
    function _reduceForSize(doc) {
      const out = {
        charts: (doc.charts || []).slice(),
        studyTemplates: (doc.studyTemplates || []).slice(),
        drawingTemplates: (function() {
          const tools = {};
          Object.keys(doc.drawingTemplates || {}).forEach(function(tool) {
            tools[tool] = (doc.drawingTemplates[tool] || []).slice();
          });
          return tools;
        })(),
      };
      const rawLen = function(d) { return JSON.stringify(d).length; };
      let guard = 0;
      while (rawLen(out) > CAP_RAW_CHARS && guard++ < 100) {
        let heaviest = null;
        const consider = function(kind, list) {
          for (let i = 0; i < list.length; i++) {
            const size = (list[i].content || '').length;
            if (!heaviest || size > heaviest.size) {
              heaviest = { kind: kind, index: i, size: size };
            }
          }
        };
        consider('chart', out.charts);
        consider('study', out.studyTemplates);
        Object.keys(out.drawingTemplates).forEach(function(tool) {
          consider('drawing:' + tool, out.drawingTemplates[tool]);
        });
        if (!heaviest) break;
        if (heaviest.kind === 'chart') out.charts.splice(heaviest.index, 1);
        else if (heaviest.kind === 'study') out.studyTemplates.splice(heaviest.index, 1);
        else out.drawingTemplates[heaviest.kind.slice(8)].splice(heaviest.index, 1);
      }
      return out;
    }

    /** Load once (shared by the library and the first-run indicator logic). */
    function load() {
      if (_loadPromise) return _loadPromise;
      _loadPromise = _fetchDoc().then(function(resp) {
        _doc = resp.layout;
        _loadedFromServer = true;
        _serverUpdatedAt = resp.updated_at;
        // One-time migration: existing localStorage layouts move to the server.
        if (!_docHasLayout(_doc)) {
          const legacy = _readLocalFallback();
          if (_docHasLayout(legacy)) {
            _doc = _trimToCountCaps(legacy);
            persist(); // fire-and-forget; failures fall back to localStorage
          }
        }
        return _doc;
      }).catch(function(err) {
        console.warn('TV chart layout server load failed, using localStorage:', err);
        _doc = _readLocalFallback();
        _loadedFromServer = false; // NEVER PUT with unknown server state
        return _doc;
      });
      return _loadPromise;
    }

    /** The actual PUT with the concurrency precondition. */
    function _doPut() {
      return fetch(LAYOUT_ENDPOINT, {
        method: 'PUT',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ layout: _doc, base_updated_at: _serverUpdatedAt }),
      }).then(function(resp) {
        if (resp.status === 409) throw { conflict: true, status: 409 };
        if (!resp.ok) throw { status: resp.status };
        return resp.json();
      }).then(function(result) {
        _serverUpdatedAt = result.updated_at || _serverUpdatedAt;
        return result;
      });
    }

    /** PUT the whole document; fall back to localStorage when offline. */
    function persist() {
      _dirty = false;
      _persisting = true;
      if (!_loadedFromServer) {
        // Server state unknown — a blind PUT would clobber the real layout
        // once connectivity returns. Keep everything in localStorage only.
        _writeLocalFallback();
        _persisting = false;
        if (_dirty) _schedulePersist();
        return Promise.resolve(null);
      }
      _doc = _trimToCountCaps(_doc);
      return _doPut().catch(function(err) {
        if (err && err.conflict) {
          // Another tab saved first — their layout wins; adopt it.
          console.warn('TV chart layout conflict — another tab saved; adopting its layout.');
          return _fetchDoc().then(function(resp) {
            _doc = resp.layout;
            _serverUpdatedAt = resp.updated_at;
            return null;
          }).catch(function() {
            _writeLocalFallback();
            return null;
          });
        }
        if (err && err.status === 413) {
          // Raw-size cap exceeded: drop the heaviest items and retry once.
          console.warn('TV chart layout rejected (413) — dropping heaviest items and retrying.');
          _doc = _reduceForSize(_doc);
          return _doPut().catch(function(err2) {
            console.warn('TV chart layout still rejected:', err2);
            _writeLocalFallback();
            return null;
          });
        }
        console.warn('TV chart layout server save failed, using localStorage:', err);
        _writeLocalFallback();
        return null;
      }).then(function(result) {
        _persisting = false;
        if (_dirty) _schedulePersist();
        return result;
      });
    }

    function _schedulePersist() {
      _dirty = true;
      if (_persisting) return; // persist() re-fires when it finishes
      if (_persistTimer) clearTimeout(_persistTimer);
      _persistTimer = setTimeout(function() {
        _persistTimer = null;
        persist();
      }, PERSIST_DEBOUNCE_MS);
    }

    function _mutate(fn) {
      fn();
      _schedulePersist();
    }

    // Best-effort flush on tab close. keepalive fetches cap out at 64KB, so
    // larger docs go to localStorage instead of being silently lost.
    function _flushOnPageHide() {
      if (!_dirty || _persisting || !_loadedFromServer) return;
      const body = JSON.stringify({ layout: _doc, base_updated_at: _serverUpdatedAt });
      if (body.length > KEEPALIVE_BODY_LIMIT) {
        _writeLocalFallback();
        return;
      }
      try {
        fetch(LAYOUT_ENDPOINT, {
          method: 'PUT',
          credentials: 'same-origin',
          keepalive: true,
          headers: { 'Content-Type': 'application/json' },
          body: body,
        });
      } catch (e) {
        _writeLocalFallback();
      }
    }
    if (typeof window !== 'undefined' && window.addEventListener) {
      window.addEventListener('pagehide', _flushOnPageHide);
    }

    /** Tear down listeners/timers (called when the widget is destroyed). */
    function dispose() {
      if (_persistTimer) clearTimeout(_persistTimer);
      _persistTimer = null;
      if (typeof window !== 'undefined' && window.removeEventListener) {
        window.removeEventListener('pagehide', _flushOnPageHide);
      }
    }

    // Helper: ensure restored chart content binds directly to the active dashboard symbol & interval
    function _patchChartContent(contentStr, targetSymbol, targetInterval) {
      if (!contentStr || !targetSymbol) return contentStr;
      try {
        const doc = JSON.parse(contentStr);
        let patched = false;
        if (doc && typeof doc === 'object') {
          if (doc.symbol && doc.symbol !== targetSymbol) {
            doc.symbol = targetSymbol;
            patched = true;
          }
          if (targetInterval && (doc.interval || doc.resolution)) {
            if (doc.interval) doc.interval = targetInterval;
            if (doc.resolution) doc.resolution = targetInterval;
            patched = true;
          }
          if (Array.isArray(doc.panes)) {
            doc.panes.forEach(function(pane) {
              if (Array.isArray(pane.sources)) {
                pane.sources.forEach(function(src) {
                  if (src && src.type === 'MainSeries' && src.state) {
                    src.state.symbol = targetSymbol;
                    if (targetInterval) {
                      src.state.interval = targetInterval;
                      src.state.resolution = targetInterval;
                    }
                    patched = true;
                  }
                });
              }
            });
          }
        }
        if (patched) {
          return JSON.stringify(doc);
        }
      } catch (e) {
        // Fall back to raw content if parsing fails
      }
      return contentStr;
    }

    // ── Chart templates ──
    function getAllCharts() {
      return load().then(function() {
        return (_doc.charts || []).map(function(c) {
          return {
            id: c.id,
            name: c.name,
            symbol: _activeSymbol || c.symbol,
            resolution: _activeInterval || c.resolution,
            timestamp: c.timestamp || 0,
          };
        });
      });
    }

    function removeChart(id) {
      return load().then(function() {
        _mutate(function() {
          _doc.charts = (_doc.charts || []).filter(function(c) {
            return String(c.id) !== String(id);
          });
        });
      });
    }

    function saveChart(chartData) {
      return load().then(function() {
        let id = chartData.id;
        if (id === undefined || id === null || id === '') {
          id = 'chart_' + Date.now();
        }
        const entry = {
          id: id,
          name: chartData.name || '',
          symbol: chartData.symbol || '',
          resolution: chartData.resolution || '',
          content: chartData.content || '',
          timestamp: Date.now(),
        };
        _mutate(function() {
          const charts = _doc.charts || (_doc.charts = []);
          const idx = charts.findIndex(function(c) { return String(c.id) === String(id); });
          if (idx >= 0) { charts[idx] = entry; } else { charts.push(entry); }
        });
        return id;
      });
    }

    function getChartContent(id) {
      return load().then(function() {
        const chart = (_doc.charts || []).find(function(c) {
          return String(c.id) === String(id);
        });
        if (!chart || !chart.content) return '';
        return _patchChartContent(chart.content, _activeSymbol, _activeInterval);
      });
    }

    // ── Study templates ──
    function getAllStudyTemplates() {
      return load().then(function() {
        return (_doc.studyTemplates || []).map(function(t) { return { name: t.name }; });
      });
    }

    function removeStudyTemplate(template) {
      return load().then(function() {
        _mutate(function() {
          _doc.studyTemplates = (_doc.studyTemplates || []).filter(function(t) {
            return t.name !== template.name;
          });
        });
      });
    }

    function saveStudyTemplate(template) {
      return load().then(function() {
        _mutate(function() {
          const list = _doc.studyTemplates || (_doc.studyTemplates = []);
          const idx = list.findIndex(function(t) { return t.name === template.name; });
          const entry = { name: template.name, content: template.content || '' };
          if (idx >= 0) { list[idx] = entry; } else { list.push(entry); }
        });
      });
    }

    function getStudyTemplateContent(template) {
      return load().then(function() {
        const t = (_doc.studyTemplates || []).find(function(x) { return x.name === template.name; });
        return t ? t.content : '';
      });
    }

    // ── Drawing templates ──
    function getDrawingTemplates(toolName) {
      return load().then(function() {
        return ((_doc.drawingTemplates || {})[toolName] || []).map(function(t) { return t.name; });
      });
    }

    function loadDrawingTemplate(toolName, templateName) {
      return load().then(function() {
        const t = ((_doc.drawingTemplates || {})[toolName] || []).find(function(x) {
          return x.name === templateName;
        });
        return t ? t.content : '';
      });
    }

    function removeDrawingTemplate(toolName, templateName) {
      return load().then(function() {
        _mutate(function() {
          const bucket = (_doc.drawingTemplates || {})[toolName];
          if (Array.isArray(bucket)) {
            _doc.drawingTemplates[toolName] = bucket.filter(function(t) {
              return t.name !== templateName;
            });
          }
        });
      });
    }

    function saveDrawingTemplate(toolName, templateName, content) {
      return load().then(function() {
        _mutate(function() {
          if (!_doc.drawingTemplates) _doc.drawingTemplates = {};
          if (!Array.isArray(_doc.drawingTemplates[toolName])) {
            _doc.drawingTemplates[toolName] = [];
          }
          const bucket = _doc.drawingTemplates[toolName];
          const idx = bucket.findIndex(function(t) { return t.name === templateName; });
          const entry = { name: templateName, content: content || '' };
          if (idx >= 0) { bucket[idx] = entry; } else { bucket.push(entry); }
        });
      });
    }

    return {
      load: load,
      dispose: dispose,
      getAllCharts: getAllCharts,
      removeChart: removeChart,
      saveChart: saveChart,
      getChartContent: getChartContent,
      getAllStudyTemplates: getAllStudyTemplates,
      removeStudyTemplate: removeStudyTemplate,
      saveStudyTemplate: saveStudyTemplate,
      getStudyTemplateContent: getStudyTemplateContent,
      getDrawingTemplates: getDrawingTemplates,
      loadDrawingTemplate: loadDrawingTemplate,
      removeDrawingTemplate: removeDrawingTemplate,
      saveDrawingTemplate: saveDrawingTemplate,
    };
  }

  // First-run default indicator: Moving Average (9)
  /**
   * Adds the default MA(9) study when the user has no saved layout yet.
   * Returns the study entity (or null if a layout already existed).
   */
  function _applyDefaultIndicator(widget, adapter) {
    return adapter.load().then(function(doc) {
      if (_docHasLayout(doc)) return null;
      const chart = widget.chart();
      if (!chart || typeof chart.createStudy !== 'function') return null;
      return chart.createStudy('MASimple', false, false, { length: DEFAULT_MA_LENGTH })
        .then(function(entityId) {
          // Persist right away so the default survives reloads and shows up in
          // the library's saved-layout list.
          try { widget.save(function() {}); } catch (e) { /* autosave will retry */ }
          return entityId;
        })
        .catch(function(err) {
          console.warn('Failed to apply default MA indicator:', err);
          return null;
        });
    });
  }

  // Dashboard symbol re-assertion after layout restore
  /**
   * `load_last_chart` restores the last saved chart — including its symbol,
   * which can differ from what the dashboard selector asked for. The dashboard
   * selector is the app's source of truth, so once the restore has settled we
   * re-assert the requested symbol/interval — but ONLY if the current chart
   * symbol is still the restored one (never undo an explicit user action).
   */
  function _reassertDashboardSymbol(widget, adapter, requestedSymbol, requestedInterval, requestedLookback, initialOhlc) {
    adapter.load().then(function(doc) {
      try {
        const current = typeof widget.symbol === 'function' ? widget.symbol() : '';
        if (current && String(current).toUpperCase() === String(requestedSymbol).toUpperCase()) {
          if (requestedLookback && window.TVChartEngine) {
            window.TVChartEngine.setVisibleBars(requestedLookback, initialOhlc);
          }
          return;
        }
        widget.setSymbol(requestedSymbol, requestedInterval || '1D', function() {
          if (requestedLookback && window.TVChartEngine) {
            window.TVChartEngine.setVisibleBars(requestedLookback, initialOhlc);
          }
        });
      } catch (e) {
        console.warn('Error re-asserting dashboard symbol:', e);
        if (requestedLookback && window.TVChartEngine) {
          window.TVChartEngine.setVisibleBars(requestedLookback, initialOhlc);
        }
      }
    });
  }

  // Active OHLC dataset reference for exact visible range alignment
  let _lastOhlc = null;

  function _setOhlc(ohlc) {
    if (Array.isArray(ohlc) && ohlc.length > 0) {
      _lastOhlc = ohlc;
    }
  }

  function _parseToUnix(dtStr) {
    if (!dtStr) return 0;
    const str = String(dtStr).trim();
    const iso = str.replace(' ', 'T') + (str.includes('Z') || str.includes('+') ? '' : 'Z');
    const ms = Date.parse(iso);
    return isNaN(ms) ? 0 : Math.floor(ms / 1000);
  }

  function _getTimeRangeFromOhlc(ohlc, targetBars) {
    if (!Array.isArray(ohlc) || ohlc.length === 0) return null;
    const count = Math.max(10, Math.min(Number(targetBars) || 500, ohlc.length));
    const startIndex = Math.max(0, ohlc.length - count);
    const startBar = ohlc[startIndex];
    const endBar = ohlc[ohlc.length - 1];
    if (!startBar || !endBar) return null;

    const from = _parseToUnix(startBar.datetime);
    const to = _parseToUnix(endBar.datetime);
    if (from > 0 && to > from) {
      return { from, to };
    }
    return null;
  }

  function _estimateTimeRange(chart, targetBars) {
    const target = Math.max(10, Math.min(Number(targetBars) || 500, 5000));
    let to = Math.floor(Date.now() / 1000);
    try {
      const vr = typeof chart.getVisibleRange === 'function' ? chart.getVisibleRange() : null;
      if (vr && vr.to) to = vr.to;
    } catch (e) { /* ignore */ }

    let res = '1D';
    try {
      if (typeof chart.resolution === 'function') res = chart.resolution();
    } catch (e) { /* ignore */ }

    let sym = '';
    try {
      if (typeof chart.symbol === 'function') sym = chart.symbol();
    } catch (e) { /* ignore */ }

    const isCrypto = sym.startsWith('BINANCE:') || sym.includes('BTC') || sym.includes('ETH');

    let barSecs = 86400;
    const resStr = String(res);
    if (resStr === '1') barSecs = 60;
    else if (resStr === '5') barSecs = 300;
    else if (resStr === '15') barSecs = 900;
    else if (resStr === '30') barSecs = 1800;
    else if (resStr === '60') barSecs = 3600;
    else if (resStr === '120') barSecs = 7200;
    else if (resStr === '180') barSecs = 10800;
    else if (resStr === '240') barSecs = 14400;
    else if (resStr === '1D' || resStr === 'D') barSecs = 86400;
    else if (resStr === '1W' || resStr === 'W') barSecs = 604800;
    else if (resStr === '1M' || resStr === 'M') barSecs = 2592000;
    else barSecs = (parseInt(resStr, 10) || 60) * 60;

    let calendarFactor = 1.0;
    if (!isCrypto) {
      if (barSecs < 86400) {
        calendarFactor = 5.2;
      } else if (barSecs === 86400) {
        calendarFactor = 1.45;
      }
    }

    const from = Math.max(0, Math.floor(to - (target * barSecs * calendarFactor)));
    return { from, to };
  }

  /**
   * Scales and positions the active chart so targetBars candles are framed and visible.
   * Leverages setVisibleRange({ from, to }) for precise viewport framing and
   * getTimeScale().setBarSpacing() for complementary pixel density.
   */
  function _applyVisibleBars(chart, targetBars, ohlc) {
    if (!chart) return;
    const target = Math.max(10, Math.min(Number(targetBars) || 500, 5000));
    const dataset = (Array.isArray(ohlc) && ohlc.length > 0) ? ohlc : _lastOhlc;

    let range = _getTimeRangeFromOhlc(dataset, target);
    if (!range) {
      range = _estimateTimeRange(chart, target);
    }

    if (range && typeof chart.setVisibleRange === 'function') {
      try {
        chart.setVisibleRange(
          { from: range.from, to: range.to },
          { applyDefaultRightMargin: true }
        ).catch(function(err) {
          console.warn('setVisibleRange rejected:', err);
        });
      } catch (e) {
        console.warn('Error calling setVisibleRange:', e);
      }
    }

    if (typeof chart.getTimeScale === 'function') {
      try {
        const timeScale = chart.getTimeScale();
        if (timeScale) {
          const width = typeof timeScale.width === 'function' ? timeScale.width() : 0;
          if (width > 0 && target > 0) {
            const spacing = Math.max(0.05, Math.min(50, width / target));
            timeScale.setBarSpacing(spacing);
            timeScale.setRightOffset(5);
          }
        }
      } catch (e) {
        console.warn('Error adjusting bar spacing:', e);
      }
    }
  }

  // ── Plotly candlestick + volume fallback (used when TradingView library is omitted) ──
  let _plotlyActive = false;
  let _plotlyBars = null;
  let _plotlyLookback = 500;

  function _plotlyColors(theme) {
    const isLight = theme === 'light';
    return {
      bg: isLight ? '#ffffff' : '#18181b',
      grid: isLight ? 'rgba(0,0,0,0.06)' : 'rgba(255,255,255,0.06)',
      text: isLight ? '#1e293b' : '#cbd5e1',
      up: '#39b976',
      down: '#d6697b',
    };
  }

  function _normalizeOhlcBars(ohlc) {
    if (!Array.isArray(ohlc) || !ohlc.length) return [];
    return ohlc.map(function(b) {
      return {
        x: b.datetime || b.date || b.time || '',
        o: Number(b.open),
        h: Number(b.high),
        l: Number(b.low),
        c: Number(b.close),
        v: Number(b.volume || 0),
      };
    }).filter(function(b) { return b.x && Number.isFinite(b.c); });
  }

  async function _fetchHistoryBars(symbol, interval, lookback) {
    try {
      const tfMap = { '1': '1m', '5': '5m', '15': '15m', '30': '30m', '60': '1h', '120': '2h', '240': '4h', '1D': '1d', 'D': '1d', '1W': '1wk', 'W': '1wk', '1M': '1mo', 'M': '1mo' };
      const nowSec = Math.floor(Date.now() / 1000);
      const fromSec = nowSec - Math.max(30, Number(lookback) || 500) * 86400 * 2;
      const res = await fetch('/api/tv/history', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          symbol: symbol,
          resolution: interval || '1D',
          timeframe: tfMap[String(interval || '1D')] || '1d',
          from: fromSec,
          to: nowSec,
          lookback: Number(lookback) || 500,
        }),
      });
      if (!res.ok) return [];
      const d = await res.json();
      if (!d || d.s !== 'ok' || !Array.isArray(d.t)) return [];
      return d.t.map(function(ts, i) {
        return {
          x: new Date(ts * 1000).toISOString().slice(0, 19).replace('T', ' '),
          o: Number(d.o[i]),
          h: Number(d.h[i]),
          l: Number(d.l[i]),
          c: Number(d.c[i]),
          v: Number((d.v && d.v[i]) || 0),
        };
      });
    } catch (e) {
      return [];
    }
  }

  function _renderPlotlyChart(containerId, symbol, interval, theme, lookback, ohlc) {
    const el = document.getElementById(containerId);
    if (!el || typeof window.Plotly === 'undefined') return;
    _plotlyActive = true;
    _plotlyLookback = Math.max(10, Number(lookback) || 500);

    const draw = function(bars) {
      _plotlyBars = bars;
      const slice = bars.length > _plotlyLookback ? bars.slice(bars.length - _plotlyLookback) : bars;
      const pal = _plotlyColors(theme);
      if (!slice.length) {
        el.innerHTML = '<div style="display:flex;align-items:center;justify-content:center;height:100%;color:var(--muted);font-size:13px;">No OHLC data available for ' + (symbol || '') + '</div>';
        return;
      }
      const x = slice.map(function(b) { return b.x; });
      const volColors = slice.map(function(b) { return b.c >= b.o ? 'rgba(57,185,118,0.45)' : 'rgba(214,105,123,0.45)'; });
      const traces = [
        {
          type: 'candlestick',
          x: x,
          open: slice.map(function(b) { return b.o; }),
          high: slice.map(function(b) { return b.h; }),
          low: slice.map(function(b) { return b.l; }),
          close: slice.map(function(b) { return b.c; }),
          name: symbol || 'Price',
          increasing: { line: { color: pal.up }, fillcolor: pal.up },
          decreasing: { line: { color: pal.down }, fillcolor: pal.down },
          yaxis: 'y2',
        },
        {
          type: 'bar',
          x: x,
          y: slice.map(function(b) { return b.v; }),
          name: 'Volume',
          marker: { color: volColors },
          yaxis: 'y',
        },
      ];
      const layout = {
        paper_bgcolor: pal.bg,
        plot_bgcolor: pal.bg,
        font: { color: pal.text, size: 11, family: 'Inter, sans-serif' },
        margin: { l: 54, r: 18, t: 28, b: 28 },
        showlegend: false,
        title: { text: (symbol || '') + ' · ' + (interval || '1D'), x: 0.01, font: { size: 12, color: pal.text } },
        xaxis: {
          rangeslider: { visible: false },
          gridcolor: pal.grid,
          type: 'category',
          nticks: 8,
        },
        yaxis: {
          domain: [0, 0.2],
          gridcolor: pal.grid,
          showticklabels: false,
        },
        yaxis2: {
          domain: [0.24, 1],
          gridcolor: pal.grid,
          side: 'right',
        },
      };
      window.Plotly.react(el, traces, layout, { responsive: true, displaylogo: false });
    };

    const normalized = _normalizeOhlcBars(ohlc);
    if (normalized.length) {
      draw(normalized);
    } else {
      _fetchHistoryBars(symbol, interval, _plotlyLookback).then(draw);
    }
  }

  window.TVChartEngine = {
    /**
     * Updates the cached OHLC dataset for precise visible range calculations.
     * @param {Array<Object>} ohlc
     */
    setOhlcData: function(ohlc) {
      _setOhlc(ohlc);
    },

    /**
     * Initializes the chart widget (TradingView if available, else Plotly candlestick fallback).
     */
    init: function(containerId, symbol, interval, theme, lookback, ohlc) {
      try {
        _containerId = containerId;
        _currentTheme = theme;
        _activeSymbol = symbol;
        _activeInterval = interval || '1D';
        if (ohlc) _setOhlc(ohlc);

        if (typeof window.TradingView === 'undefined') {
          _renderPlotlyChart(containerId, symbol, _activeInterval, theme || 'dark', lookback, ohlc || _lastOhlc);
          _widget = {
            __plotly: true,
            remove: function() {
              const el = _containerId ? document.getElementById(_containerId) : null;
              if (el && typeof window.Plotly !== 'undefined') {
                try { window.Plotly.purge(el); } catch (e) { /* */ }
              }
              _plotlyActive = false;
            },
          };
          return _widget;
        }

        if (_widget) {
          _widget.remove();
          _widget = null;
        }
        if (_adapter) {
          _adapter.dispose();
          _adapter = null;
        }

        const adapter = _createServerAdapter();
        _adapter = adapter;
        let firstRunHandled = false;

        _widget = new TradingView.widget({
          container: containerId,
          library_path: '/static/vendor/charting_library/',
          custom_css_url: '/static/css/tv-chart-theme.css?chartgrid1',
          datafeed: new window.QuantNeetiDatafeed(),
          symbol: symbol,
          interval: interval || '1D',
          autosize: true,
          theme: theme === 'dark' ? 'Dark' : 'Light',
          locale: 'en',
          timezone: 'Etc/UTC',
          fullscreen: false,
          disabled_features: [
            'use_localstorage_for_settings',
            'widget_logo',
            'header_symbol_search',
            'header_compare',
            // Resolution is driven only by the dashboard timeframe selector
            'header_resolutions',
            'timeframes_toolbar',
            // No real-time market-status source — hide the open/closed dot
            'display_market_status',
          ],
          enabled_features: [
            'study_templates',
            'side_toolbar_in_fullscreen_mode',
          ],
          overrides: {
            'mainSeriesProperties.candleStyle.upColor': '#39b976',
            'mainSeriesProperties.candleStyle.downColor': '#d6697b',
            'mainSeriesProperties.candleStyle.borderUpColor': '#39b976',
            'mainSeriesProperties.candleStyle.borderDownColor': '#d6697b',
            'mainSeriesProperties.candleStyle.wickUpColor': '#39b976',
            'mainSeriesProperties.candleStyle.wickDownColor': '#d6697b',
            'paneProperties.background': theme === 'dark' ? '#18181b' : '#ffffff',
            'paneProperties.backgroundType': 'solid',
          },
          loading_screen: {
            backgroundColor: theme === 'dark' ? '#18181b' : '#ffffff',
            foregroundColor: theme === 'dark' ? '#39b976' : '#2563eb',
          },
          auto_save_delay: 5,
          load_last_chart: true,           // restore the user's last saved layout
          save_load_adapter: adapter,      // server-persisted (compressed) layouts
        });

        _widget.onChartReady(function() {
          if (firstRunHandled) return;
          firstRunHandled = true;

          // Default MA(9) for brand-new accounts (no saved layout anywhere).
          _applyDefaultIndicator(_widget, adapter).then(function(entityId) {
            if (entityId !== null) {
              // Fresh chart → nothing to re-assert; default indicator applied.
              if (lookback) window.TVChartEngine.setVisibleBars(lookback, ohlc);
              return;
            }
            // Existing layout restored by load_last_chart → make sure the
            // dashboard's requested symbol/interval stays in charge.
            _reassertDashboardSymbol(_widget, adapter, symbol, interval, lookback, ohlc);
          });
        });

        return _widget;
      } catch (e) {
        console.warn('Error initializing TVChartEngine:', e);
      }
    },

    /**
     * Refreshes chart data from the server. Called when 'Refresh dashboard' is clicked.
     * Forces TradingView to discard cached bars and re-query the datafeed.
     * @param {number} [lookback] - Lookback bars to fit
     * @param {Array<Object>} [ohlc] - Fresh OHLC bars from calculation response
     */
    refresh: function(lookback, ohlc) {
      if (ohlc) _setOhlc(ohlc);
      if (_plotlyActive && _containerId) {
        _renderPlotlyChart(_containerId, _activeSymbol, _activeInterval, _currentTheme || 'dark', lookback || _plotlyLookback, ohlc || _lastOhlc);
        return;
      }
      try {
        if (_widget) {
          const doRefresh = () => {
            try {
              const chart = typeof _widget.activeChart === 'function' ? _widget.activeChart() : (typeof _widget.chart === 'function' ? _widget.chart() : null);
              if (chart && typeof chart.resetData === 'function') {
                chart.resetData();
              } else if (chart && typeof chart.setSymbol === 'function') {
                chart.setSymbol(_activeSymbol || _widget.symbol(), _activeInterval || _widget.resolution());
              }
              if (lookback) {
                this.setVisibleBars(lookback, ohlc);
              }
            } catch (e) {
              console.warn('Error refreshing TradingView chart data:', e);
            }
          };

          if (_widget._ready) {
            doRefresh();
          } else {
            _widget.onChartReady(doRefresh);
          }
        }
      } catch (e) {
        console.warn('Error in TVChartEngine.refresh:', e);
      }
    },

    /**
     * Sets a new symbol and interval on the chart.
     * @param {string} symbol - The new symbol
     * @param {string} interval - The new interval
     * @param {number} [lookback] - Optional lookback bars to fit
     * @param {Array<Object>} [ohlc] - Optional OHLC bars
     */
    setSymbol: function(symbol, interval, lookback, ohlc) {
      _activeSymbol = symbol;
      if (interval) _activeInterval = interval;
      if (ohlc) _setOhlc(ohlc);
      if (_plotlyActive && _containerId) {
        _renderPlotlyChart(_containerId, _activeSymbol, _activeInterval, _currentTheme || 'dark', lookback || _plotlyLookback, ohlc || _lastOhlc);
        return;
      }
      try {
        if (_widget) {
          const setSym = () => {
            try {
              _widget.setSymbol(symbol, interval || '1D', () => {
                if (lookback) {
                  this.setVisibleBars(lookback, ohlc);
                }
              });
              if (lookback) {
                this.setVisibleBars(lookback, ohlc);
              }
            } catch (e) {
              console.warn('Error setting symbol:', e);
            }
          };

          // Check if the widget is fully loaded, otherwise use onChartReady
          if (_widget._ready) {
            setSym();
          } else {
            _widget.onChartReady(() => {
              setSym();
            });
          }
        }
      } catch (e) {
        console.warn('Error in setSymbol:', e);
      }
    },

    /**
     * Sets the number of visible bars on the active chart.
     * @param {number} numBars - The target number of visible candles
     * @param {Array<Object>} [ohlc] - Optional OHLC dataset for exact timestamp bounds
     */
    setVisibleBars: function(numBars, ohlc) {
      if (ohlc) _setOhlc(ohlc);
      if (_plotlyActive && _containerId) {
        _renderPlotlyChart(_containerId, _activeSymbol, _activeInterval, _currentTheme || 'dark', numBars, ohlc || _lastOhlc);
        return;
      }
      if (!_widget) return;
      const target = Math.max(10, Math.min(Number(numBars) || 500, 5000));

      const run = () => {
        try {
          const chart = _widget.activeChart();
          if (!chart) return;
          _applyVisibleBars(chart, target, ohlc);

          if (chart.onDataLoaded) {
            chart.onDataLoaded().subscribe(null, function onLoaded() {
              _applyVisibleBars(chart, target, ohlc);
            }, true);
          }
        } catch (e) {
          console.warn('Error setting visible bars:', e);
        }
      };

      if (_widget._ready) {
        run();
      } else {
        _widget.onChartReady(run);
      }
    },

    /**
     * Gets the active TradingView widget instance.
     * @returns {Object|null} The widget instance
     */
    getWidget: function() {
      return _widget;
    },

    /**
     * Applies a new theme to the chart.
     * @param {string} theme - The theme to apply ('dark' or 'light')
     */
    applyTheme: function(theme) {
      try {
        _currentTheme = theme;
        if (_plotlyActive && _containerId) {
          _renderPlotlyChart(_containerId, _activeSymbol, _activeInterval, theme, _plotlyLookback, _plotlyBars || _lastOhlc);
          return;
        }
        if (_widget && typeof _widget.changeTheme === 'function') {
          _widget.changeTheme(theme === 'dark' ? 'Dark' : 'Light', { disableUndo: true });
        }
      } catch (e) {
        console.warn('Error applying theme:', e);
      }
    },

    /**
     * Toggles fullscreen mode for the chart container.
     * @param {HTMLElement} containerEl - The element to make fullscreen
     */
    toggleFullscreen: function(containerEl) {
      try {
        if (!document.fullscreenElement) {
          if (containerEl.requestFullscreen) {
            containerEl.requestFullscreen().catch(err => {
              console.warn('Error attempting to enable full-screen mode:', err);
            });
          }
        } else {
          if (document.exitFullscreen) {
            document.exitFullscreen();
          }
        }
      } catch (e) {
        console.warn('Error toggling fullscreen:', e);
      }
    },

    /**
     * Saves the current chart state manually.
     */
    saveChart: function() {
      try {
        if (_plotlyActive) return;
        if (_widget && typeof _widget.save === 'function') {
          _widget.save(function(state) {
            // The save_load_adapter handles the actual persistence.
          });
        }
      } catch (e) {
        console.warn('Error saving chart:', e);
      }
    },

    /**
     * Destroys the active widget and cleans up.
     */
    destroy: function() {
      try {
        if (_widget) {
          _widget.remove();
          _widget = null;
        }
        if (_adapter) {
          _adapter.dispose();
          _adapter = null;
        }
      } catch (e) {
        console.warn('Error destroying TVChartEngine:', e);
      }
    }
  };
})();
