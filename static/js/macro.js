/* Macro Economics Terminal renderer for #macro (lazy-loaded via window.loadMacroScreen). */
(function () {
  'use strict';

  /* constants */
  var TABS = ['overview', 'calendar', 'bonds', 'ratings'];

  // endpoint key -> URL path (relative to /api/macro/)
  var ENDPOINTS = {
    indicators: 'us-indicators',
    meta: 'series-groups',
    calendar: 'calendar?days=14&impact=all',
    yields: 'sovereign-yields',
    rates: 'central-bank-rates',
    ratings: 'credit-ratings',
    cds: 'cds-risk'
  };

  // which endpoints feed each tab ('group:<id>' keys are added at runtime
  // from the series-groups catalog and resolved by apiUrl())
  var ENDPOINT_KEYS = {
    overview: ['indicators', 'meta'],
    calendar: ['calendar'],
    bonds: ['yields', 'rates', 'cds'],
    ratings: ['ratings']
  };

  var REFRESH_COOLDOWN_MS = 60 * 1000;
  var TAB_STORAGE_KEY = 'macroTab';

  // series key -> kind ('rate' | 'yoy' | 'm2'), built from the catalog meta
  // payload; 'yoy'/'m2' changes render as "▲ x.x% YoY"
  var KIND_BY_KEY = {};
  var GROUPS_META = [];

  // events where a LOW actual beats the forecast (unemployment etc.)
  var INVERTED_BEAT_RE = /unemploy|jobless|claims|layoff/i;

  // currency -> badge class (fallback: neutral)
  var CURRENCY_CLASSES = {
    USD: 'm-cur-usd', EUR: 'm-cur-eur', GBP: 'm-cur-gbp', CAD: 'm-cur-cad',
    AUD: 'm-cur-aud', JPY: 'm-cur-jpy', NZD: 'm-cur-nzd', CHF: 'm-cur-chf',
    CNY: 'm-cur-cny', INR: 'm-cur-inr'
  };

  var LEGEND_PILLS = [
    { tier: 'prime', label: 'AAA Prime', cls: 'm-tier-prime' },
    { tier: 'high', label: 'AA High', cls: 'm-tier-high' },
    { tier: 'upper-med', label: 'A Upper Med', cls: 'm-tier-upper-med' },
    { tier: 'lower-med', label: 'BBB Lower Med', cls: 'm-tier-lower-med' },
    { tier: 'spec', label: 'BB Speculative', cls: 'm-tier-spec' },
    { tier: 'junk', label: 'B- Junk', cls: 'm-tier-junk' }
  ];

  var CONSENSUS_LABELS = {
    prime: 'PRIME', high: 'HIGH', 'upper-med': 'UPPER-MED',
    'lower-med': 'LOWER-MED', spec: 'SPEC', 'high-spec': 'HIGH-SPEC', junk: 'JUNK'
  };
  var CONSENSUS_CLS = {
    prime: 'm-tier-prime', high: 'm-tier-high', 'upper-med': 'm-tier-upper-med',
    'lower-med': 'm-tier-lower-med', spec: 'm-tier-spec',
    'high-spec': 'm-tier-high-spec', junk: 'm-tier-junk'
  };
  // Moody's notational prefixes normalise onto the S&P-style letter scale
  var MOODYS_NORM = { AAA: 'AAA', AA: 'AA', A: 'A', BAA: 'BBB', BA: 'BB', B: 'B', CAA: 'CCC', CA: 'CCC', C: 'C', D: 'D' };
  var RATING_CLS = {
    AAA: 'm-rating-aaa', AA: 'm-rating-aa', A: 'm-rating-a', BBB: 'm-rating-bbb',
    BB: 'm-rating-bb', B: 'm-rating-b', CCC: 'm-rating-ccc', CC: 'm-rating-ccc',
    C: 'm-rating-ccc', D: 'm-rating-ccc'
  };

  /* module state */
  var _initialized = false;
  var _activeTab = 'overview';
  var _cache = {};   // endpoint key -> in-flight Promise
  var _data = {};    // endpoint key -> resolved payload
  var _meta = {};    // endpoint key -> { source, updated_at }
  var _lastRefreshAt = 0;
  var _countdownTimer = null;
  var _ageTimer = null;
  var _searchDebounce = null;

  // UI filter state (persisted only for the active tab)
  var _impact = 'high';                       // 'high' hides medium events
  var _ratingQuery = '';
  var _ratingTier = '';                       // '' | 'prime' | ... | 'junk'
  var _yieldSort = { key: 'yield_10y', dir: 'desc' };

  /* entry point (called by app.js activateScreen) */
  window.loadMacroScreen = function () {
    if (_initialized) {
      showTab(_activeTab);
      return;
    }
    _initialized = true;
    _activeTab = readStoredTab();
    wireEvents();
    showTab(_activeTab);
    _lastRefreshAt = Date.now();
    startAge();
    // lazy-load every pane on first activation; afterwards the cache serves
    TABS.forEach(function (tab) { loadPane(tab, false); });
  };

  /* fetch + module-level cache */
  function apiUrl(key, refresh) {
    var base;
    if (key.indexOf('group:') === 0) {
      base = '/api/macro/series?group=' + encodeURIComponent(key.slice(6));
    } else {
      base = '/api/macro/' + ENDPOINTS[key];
    }
    if (refresh) base += (base.indexOf('?') !== -1 ? '&' : '?') + 'refresh=1';
    return base;
  }

  function getDataset(key, refresh) {
    if (refresh || !_cache[key]) {
      var p = fetch(apiUrl(key, refresh), { headers: { 'Accept': 'application/json' } })
        .then(function (res) {
          if (!res.ok) throw new Error('HTTP ' + res.status);
          return res.json();
        })
        .then(function (json) {
          _data[key] = json;
          _meta[key] = { source: json.source || 'seed', updated_at: json.updated_at || null };
          return json;
        })
        .catch(function (err) {
          delete _cache[key]; // allow a later retry
          throw err;
        });
      _cache[key] = p;
    }
    return _cache[key];
  }

  /* pane loading / rendering */
  function loadPane(tab, force) {
    var pane = paneEl(tab);
    if (!pane) return;
    pane.innerHTML = skeletonHTML(tab);
    var keys = ENDPOINT_KEYS[tab];
    Promise.all(keys.map(function (k) { return getDataset(k, force); }))
      .then(function (results) {
        var dataMap = {};
        keys.forEach(function (k, i) { dataMap[k] = results[i]; });
        RENDERERS[tab](dataMap, pane, force);
      })
      .catch(function () {
        renderEmpty(pane);
      });
  }

  // re-render a pane purely from cached data (sort clicks, tier toggles)
  function renderCached(tab) {
    var pane = paneEl(tab);
    if (!pane) return;
    var keys = ENDPOINT_KEYS[tab];
    var dataMap = {};
    for (var i = 0; i < keys.length; i++) {
      if (!_data[keys[i]]) { loadPane(tab, false); return; }
      dataMap[keys[i]] = _data[keys[i]];
    }
    RENDERERS[tab](dataMap, pane);
  }

  function paneEl(tab) { return document.getElementById('macro-' + tab); }

  /* Overview */
  function renderOverview(dataMap, pane, force) {
    var list = (dataMap.indicators && dataMap.indicators.indicators) || [];
    if (!list.length) { renderEmpty(pane); return; }
    ingestGroupsMeta(dataMap.meta);
    var cards = list.map(function (ind) {
      var key = ind.key || '';
      var change = changeTag(ind.change_pct, KIND_BY_KEY[key]);
      return '' +
        '<div class="m-card">' +
          '<div class="m-card-name">' + esc(ind.name || key) + '</div>' +
          '<div class="m-card-value">' + esc(fmtValue(ind.value, ind.unit)) + '</div>' +
          '<div class="m-card-change ' + change.cls + '">' + change.html + '</div>' +
          '<div class="m-card-period">' + esc(ind.period || '') + '</div>' +
        '</div>';
    }).join('');
    pane.innerHTML =
      '<div class="m-overview-grid">' + cards + '</div>' +
      '<div class="m-overview-groups" id="m-groups"></div>';
    renderOverviewGroups(force);
  }

  // group/series metadata → KIND_BY_KEY lookup + GROUPS_META for sections
  function ingestGroupsMeta(meta) {
    KIND_BY_KEY = {};
    GROUPS_META = [];
    var groups = (meta && meta.groups) || [];
    for (var i = 0; i < groups.length; i++) {
      var g = groups[i];
      GROUPS_META.push({ id: g.id, label: g.label });
      var series = g.series || [];
      for (var j = 0; j < series.length; j++) {
        KIND_BY_KEY[series[j].key] = series[j].kind || 'rate';
      }
    }
  }

  // non-headline groups render as labelled card sections below the 8-card
  // headline grid; each section loads its own dataset and fails separately
  function renderOverviewGroups(force) {
    var host = document.getElementById('m-groups');
    if (!host) return;
    var groups = GROUPS_META.filter(function (g) { return g.id !== 'headline'; });
    if (!groups.length) return;
    host.innerHTML = groups.map(function (g) {
      return '' +
        '<section class="m-group" id="m-group-' + escAttr(g.id) + '">' +
          '<h3 class="m-block-title">' + esc(g.label) + '</h3>' +
          '<div class="m-group-body">' + groupSkeletonHTML() + '</div>' +
        '</section>';
    }).join('');
    groups.forEach(function (g) {
      getDataset('group:' + g.id, force)
        .then(function (payload) {
          var el = document.getElementById('m-group-' + g.id);
          if (!el) return;
          el.querySelector('.m-group-body').innerHTML =
            '<div class="m-overview-grid">' +
              (payload.series || []).map(seriesCard).join('') +
            '</div>';
        })
        .catch(function () {
          var el = document.getElementById('m-group-' + g.id);
          if (!el) return;
          el.querySelector('.m-group-body').innerHTML =
            '<div class="m-empty m-empty-sm">' +
              '<div class="m-empty-sub">' + esc(g.label) + ': data unavailable right now.</div>' +
              '<button type="button" class="m-retry-btn">↻ Retry</button>' +
            '</div>';
        });
    });
  }

  function seriesCard(row) {
    var change = changeTag(row.change_pct, row.kind || KIND_BY_KEY[row.key]);
    return '' +
      '<div class="m-card' + (row.value == null ? ' m-card-na' : '') + '">' +
        '<div class="m-card-name">' + esc(row.name || row.key) + '</div>' +
        '<div class="m-card-value">' + esc(fmtValue(row.value, row.unit)) + '</div>' +
        '<div class="m-card-change ' + change.cls + '">' + change.html + '</div>' +
        '<div class="m-card-period">' + esc(row.period || '') + '</div>' +
      '</div>';
  }

  function groupSkeletonHTML() {
    var bars = '';
    for (var i = 0; i < 4; i++) {
      bars += '<div class="m-skel-card">' +
        '<div class="m-skel-bar" style="width:52%"></div>' +
        '<div class="m-skel-bar m-skel-big" style="width:38%"></div>' +
        '<div class="m-skel-bar" style="width:26%"></div>' +
      '</div>';
    }
    return '<div class="m-overview-grid">' + bars + '</div>';
  }

  // kind comes from the series catalog ('yoy'/'m2' → "YoY" suffix); plain
  // diffs (rates, levels) render as an unlabeled ▲/▼ percentage move
  function changeTag(changePct, kind) {
    if (changePct == null || changePct === '' || isNaN(Number(changePct))) {
      return { cls: 'flat', html: '—' };
    }
    var n = Number(changePct);
    var arrow = n > 0 ? '▲' : (n < 0 ? '▼' : '▬');
    var cls = n > 0 ? 'pos' : (n < 0 ? 'neg' : 'flat');
    var yoy = (kind === 'yoy' || kind === 'm2') ? ' YoY' : '';
    return { cls: cls, html: arrow + ' ' + Math.abs(n).toFixed(1) + '%' + yoy };
  }

  function fmtValue(value, unit) {
    if (value == null || value === '') return '—';
    var u = unit || '';
    var s = typeof value === 'number' ? trimNum(value) : String(value);
    if (u === '%') return s + '%';
    if (u === '$') return '$' + s;
    if (/^\$/.test(u) && u.length <= 2) return '$' + s + u.slice(1); // '$T' → '$21.4T'
    return u ? s + ' ' + u : s;
  }

  /* Calendar */
  function renderCalendar(dataMap, pane) {
    var list = (dataMap.calendar && dataMap.calendar.events) || [];
    pane.innerHTML =
      '<div class="m-cal-toolbar">' +
        '<span class="m-cal-count" id="m-cal-count"></span>' +
        '<div class="m-impact-toggle" role="group" aria-label="Impact filter">' +
          '<button type="button" class="m-impact-btn" data-impact="high">HIGH IMPACT</button>' +
          '<button type="button" class="m-impact-btn" data-impact="medium">HIGH + MEDIUM</button>' +
        '</div>' +
      '</div>' +
      '<div class="m-cal-groups" id="m-cal-groups"></div>';
    renderCalendarBody(list);
  }

  // partial re-render (impact toggle) — keeps the toolbar untouched
  function renderCalendarBody(list) {
    var countEl = document.getElementById('m-cal-count');
    var groupsEl = document.getElementById('m-cal-groups');
    if (!countEl || !groupsEl) return;
    var filtered = _impact === 'high'
      ? list.filter(function (ev) { return String(ev.impact || '').toLowerCase() === 'high'; })
      : list.filter(function (ev) { return String(ev.impact || '').toLowerCase() !== 'low'; });

    var btns = document.querySelectorAll('#macro .m-impact-btn');
    for (var i = 0; i < btns.length; i++) {
      btns[i].classList.toggle('active', btns[i].getAttribute('data-impact') === _impact);
    }
    countEl.textContent = filtered.length + (filtered.length === 1 ? ' EVENT' : ' EVENTS');

    if (!filtered.length) {
      groupsEl.innerHTML = '<div class="m-empty m-empty-sm"><div class="m-empty-sub">No events in this window.</div></div>';
      return;
    }

    var byDate = {};
    filtered.forEach(function (ev) {
      var d = ev.date || 'TBD';
      (byDate[d] = byDate[d] || []).push(ev);
    });
    var dates = Object.keys(byDate).sort(function (a, b) {
      // ISO 'YYYY-MM-DD' strings sort chronologically; 'TBD' goes last
      if (a === 'TBD') return 1;
      if (b === 'TBD') return -1;
      return a < b ? -1 : (a > b ? 1 : 0);
    });

    groupsEl.innerHTML = dates.map(function (d) {
      var evs = byDate[d].slice().sort(function (a, b) { return timeVal(a.time, false) - timeVal(b.time, false); });
      return '' +
        '<div class="m-cal-group">' +
          '<div class="m-cal-date">' + esc(fmtDate(d)) +
            ' <span class="m-cal-date-count">(' + evs.length + ' event' + (evs.length === 1 ? '' : 's') + ')</span>' +
          '</div>' +
          '<div class="m-table-wrap"><table class="m-table">' +
            '<thead><tr>' +
              '<th>Time</th><th>Currency</th><th>Event</th>' +
              '<th class="m-num">Actual</th><th class="m-num">F</th><th class="m-num">P</th>' +
            '</tr></thead>' +
            '<tbody>' + evs.map(calRow).join('') + '</tbody>' +
          '</table></div>' +
        '</div>';
    }).join('');
  }

  function calRow(ev) {
    var cur = ev.currency || ev.region || '—';
    var curCls = CURRENCY_CLASSES[String(cur).toUpperCase()] || 'm-cur-other';
    var st = actualState(ev.actual, ev.forecast, ev.name);
    var actHtml;
    if (st === 'upcoming') {
      actHtml = '<span class="m-act-upcoming">---</span>';
    } else if (st === 'beat') {
      actHtml = '<span class="m-act-beat">' + esc(fmtVal(ev.actual)) + '</span>';
    } else if (st === 'miss') {
      actHtml = '<span class="m-act-miss">' + esc(fmtVal(ev.actual)) + '</span>';
    } else {
      actHtml = '<span class="m-act-neutral">' + esc(fmtVal(ev.actual)) + '</span>';
    }
    return '' +
      '<tr>' +
        '<td class="m-mono m-col-time">' + esc(ev.time || '—') + '</td>' +
        '<td><span class="m-cur-badge ' + curCls + '">' + esc(cur) + '</span></td>' +
        '<td class="m-col-event">' + esc(ev.name || '—') + '</td>' +
        '<td class="m-num">' + actHtml + '</td>' +
        '<td class="m-num m-mono">' + (ev.forecast == null ? '—' : esc(fmtVal(ev.forecast))) + '</td>' +
        '<td class="m-num m-mono">' + (ev.previous == null ? '—' : esc(fmtVal(ev.previous))) + '</td>' +
      '</tr>';
  }

  // beat/miss direction: pro-growth events beat when actual > forecast;
  // unemployment-style events (jobless claims, unemployment rate) beat
  // when actual < forecast. Upcoming events (actual null) render '---'.
  function actualState(actual, forecast, name) {
    if (actual == null || actual === '') return 'upcoming';
    var a = parseNum(actual);
    var f = parseNum(forecast);
    if (a == null || f == null) return 'neutral';
    var inverted = INVERTED_BEAT_RE.test(name || '');
    return (inverted ? a < f : a > f) ? 'beat' : 'miss';
  }

  /* Bonds & Rates */
  function renderBonds(dataMap, pane) {
    var yields = (dataMap.yields && dataMap.yields.yields) || [];
    var rates = (dataMap.rates && dataMap.rates.rates) || [];
    var cds = (dataMap.cds && dataMap.cds.cds) || [];
    var maxYield = 0.001;
    yields.forEach(function (y) {
      var v = Number(y.yield_10y);
      if (isFinite(v) && v > maxYield) maxYield = v;
    });
    var maxCds = 1;
    cds.forEach(function (c) {
      var v = Number(c.cds_bp);
      if (isFinite(v) && v > maxCds) maxCds = v;
    });

    pane.innerHTML =
      '<div class="m-bonds-grid">' +
        '<div class="m-bonds-block">' +
          '<h3 class="m-block-title">Sovereign 10Y Yields</h3>' +
          '<div class="m-table-wrap">' + yieldsTableHTML(yields, maxYield) + '</div>' +
        '</div>' +
        '<div class="m-bonds-block">' +
          '<h3 class="m-block-title">Central Bank Rates</h3>' +
          '<div class="m-table-wrap">' + ratesTableHTML(rates) + '</div>' +
        '</div>' +
        '<div class="m-bonds-block">' +
          '<h3 class="m-block-title">Yield Inversions</h3>' +
          '<div class="m-table-wrap">' + inversionsTableHTML(yields) + '</div>' +
        '</div>' +
        '<div class="m-bonds-block">' +
          '<h3 class="m-block-title">Sovereign CDS</h3>' +
          '<div class="m-table-wrap">' + cdsTableHTML(cds, maxCds) + '</div>' +
        '</div>' +
      '</div>';
  }

  function yieldsTableHTML(yields, maxYield) {
    var rows = sortYields(yields);
    return '' +
      '<table class="m-table">' +
        '<thead><tr>' +
          sortTh('country', 'Country') +
          sortTh('yield_10y', '10Y Yield %') +
          sortTh('vs_us_bp', 'Vs US (bp)') +
          sortTh('vs_ger_bp', 'Vs Ger (bp)') +
          '<th>Heat</th>' +
        '</tr></thead>' +
        '<tbody>' + rows.map(function (y) { return yieldRow(y, maxYield); }).join('') + '</tbody>' +
      '</table>';
  }

  function sortTh(key, label) {
    var arrow = _yieldSort.key === key ? (_yieldSort.dir === 'asc' ? ' ▲' : ' ▼') : '';
    return '<th class="sortable" data-sort="' + key + '">' + label + arrow + '</th>';
  }

  function yieldRow(y, maxYield) {
    var v = Number(y.yield_10y);
    var ratio = isFinite(v) && maxYield > 0 ? Math.min(1, v / maxYield) : 0;
    var width = Math.max(4, Math.round(ratio * 100));
    return '' +
      '<tr>' +
        '<td class="m-col-country">' + esc(y.country || '—') + ' <span class="m-code">' + esc(y.code || '') + '</span></td>' +
        '<td class="m-num m-mono">' + fmtPct(y.yield_10y) + '</td>' +
        '<td class="m-num m-mono">' + fmtSigned(y.vs_us_bp) + '</td>' +
        '<td class="m-num m-mono">' + fmtSigned(y.vs_ger_bp) + '</td>' +
        '<td class="m-heat-cell"><div class="m-heat-track"><div class="m-heat-bar" style="width:' + width + '%;background:' + heatColor(ratio) + '"></div></div></td>' +
      '</tr>';
  }

  // heat color: mint (low yield) → crimson (high yield), no purple in sight
  function heatColor(ratio) {
    var hue = Math.round(160 - 160 * ratio);
    return 'hsl(' + hue + ', 62%, 44%)';
  }

  function sortYields(list) {
    var key = _yieldSort.key;
    var mul = _yieldSort.dir === 'asc' ? 1 : -1;
    return list.slice().sort(function (a, b) {
      if (key === 'country') {
        var ca = String(a.country || '').toLowerCase();
        var cb = String(b.country || '').toLowerCase();
        return ca < cb ? -mul : (ca > cb ? mul : 0);
      }
      var va = numOrNull(key === 'yield_10y' ? a.yield_10y : (key === 'vs_us_bp' ? a.vs_us_bp : a.vs_ger_bp));
      var vb = numOrNull(key === 'yield_10y' ? b.yield_10y : (key === 'vs_us_bp' ? b.vs_us_bp : b.vs_ger_bp));
      if (va == null && vb == null) return 0;
      if (va == null) return 1; // nulls always sort last
      if (vb == null) return -1;
      return (va - vb) * mul;
    });
  }

  function ratesTableHTML(rates) {
    return '' +
      '<table class="m-table">' +
        '<thead><tr><th>Country</th><th class="m-num">Rate %</th><th class="m-num">Chg bp</th><th>Updated</th></tr></thead>' +
        '<tbody>' + rates.map(function (r) {
          var rate = r.rate == null || r.rate === ''
            ? '—'
            : (typeof r.rate === 'number' ? r.rate.toFixed(2) + '%' : esc(String(r.rate)));
          var chg = '—';
          var chgCls = '';
          if (r.chg_bp != null && r.chg_bp !== '') {
            var n = Number(r.chg_bp);
            if (isFinite(n)) {
              chg = (n > 0 ? '+' : '') + trimNum(n);
              // tightening (hike) reads red, easing (cut) reads green
              chgCls = n > 0 ? 'm-neg' : (n < 0 ? 'm-pos' : '');
            }
          }
          return '<tr>' +
            '<td class="m-col-country">' + esc(r.country || '—') + '</td>' +
            '<td class="m-num m-mono">' + rate + '</td>' +
            '<td class="m-num m-mono ' + chgCls + '">' + chg + '</td>' +
            '<td class="m-mono m-col-updated">' + esc(r.updated || '—') + '</td>' +
          '</tr>';
        }).join('') + '</tbody>' +
      '</table>';
  }

  function inversionsTableHTML(yields) {
    // most-inverted first (most negative 10Y-2Y on top)
    var rows = yields
      .filter(function (y) { return y.curve && (y.curve.spread_10_2_bp != null || y.curve.spread_5_2_bp != null || y.curve.spread_2_1_bp != null); })
      .slice()
      .sort(function (a, b) {
        var va = numOrNull(a.curve.spread_10_2_bp);
        var vb = numOrNull(b.curve.spread_10_2_bp);
        if (va == null && vb == null) return 0;
        if (va == null) return 1;
        if (vb == null) return -1;
        return va - vb;
      });
    return '' +
      '<table class="m-table">' +
        '<thead><tr><th>Country</th><th class="m-num">10Y-2Y bp</th><th class="m-num">5Y-2Y bp</th><th class="m-num">2Y-1Y bp</th></tr></thead>' +
        '<tbody>' + rows.map(function (y) {
          return '<tr>' +
            '<td class="m-col-country">' + esc(y.country || y.code || '—') + '</td>' +
            invCell(y.curve.spread_10_2_bp) +
            invCell(y.curve.spread_5_2_bp) +
            invCell(y.curve.spread_2_1_bp) +
          '</tr>';
        }).join('') + '</tbody>' +
      '</table>';
  }

  function invCell(v) {
    if (v == null || v === '') return '<td class="m-num m-mono">—</td>';
    var n = Number(v);
    var cls = n < 0 ? 'm-neg' : 'm-pos'; // inverted = crimson, positive = mint
    return '<td class="m-num m-mono ' + cls + '">' + (n > 0 ? '+' : '') + trimNum(n) + '</td>';
  }

  function cdsTableHTML(cds, maxCds) {
    // riskiest first
    var rows = cds.slice().sort(function (a, b) {
      var va = numOrNull(a.cds_bp);
      var vb = numOrNull(b.cds_bp);
      if (va == null && vb == null) return 0;
      if (va == null) return 1;
      if (vb == null) return -1;
      return vb - va;
    });
    return '' +
      '<table class="m-table">' +
        '<thead><tr><th>Country</th><th class="m-num">CDS bp</th><th>Risk Tier</th><th>Bar</th></tr></thead>' +
        '<tbody>' + rows.map(function (c) {
          var bp = Number(c.cds_bp);
          var w = Math.max(4, Math.min(100, Math.round((bp / maxCds) * 100)));
          var tier = String(c.tier || 'LOW').toUpperCase();
          return '<tr>' +
            '<td class="m-col-country">' + esc(c.country || c.code || '—') + '</td>' +
            '<td class="m-num m-mono">' + (isFinite(bp) ? trimNum(bp) : '—') + '</td>' +
            '<td><span class="m-tier-badge ' + tierCls(tier) + '">' + esc(tier) + '</span></td>' +
            '<td class="m-heat-cell"><div class="m-heat-track"><div class="m-heat-bar" style="width:' + w + '%;background:' + tierColor(tier) + '"></div></div></td>' +
          '</tr>';
        }).join('') + '</tbody>' +
      '</table>';
  }

  function tierCls(tier) {
    if (tier === 'HIGH') return 'm-tier-high';
    if (tier === 'ELEVATED') return 'm-tier-elevated';
    if (tier === 'MED') return 'm-tier-med';
    return 'm-tier-low';
  }

  function tierColor(tier) {
    if (tier === 'HIGH') return 'var(--m-crimson)';
    if (tier === 'ELEVATED') return 'var(--m-amber)';
    if (tier === 'MED') return '#d97706';
    return 'var(--m-mint)';
  }

  /* Credit Ratings */
  function renderRatings(dataMap, pane) {
    var list = (dataMap.ratings && dataMap.ratings.ratings) || [];
    pane.innerHTML =
      '<div class="m-ratings-toolbar">' +
        '<div class="m-legend" role="group" aria-label="Consensus tier legend">' +
          LEGEND_PILLS.map(function (p) {
            return '<button type="button" class="m-legend-pill ' + p.cls + '" data-tier="' + p.tier + '" title="Filter: ' + p.label + '">' + p.label + '</button>';
          }).join('') +
        '</div>' +
        '<input type="text" id="m-ratings-search" class="m-search" placeholder="🔍 Filter countries..." autocomplete="off" spellcheck="false" value="' + escAttr(_ratingQuery) + '">' +
        '<span class="m-ratings-count" id="m-ratings-count"></span>' +
      '</div>' +
      '<div class="m-table-wrap"><table class="m-table">' +
        '<thead><tr><th>Country</th><th>S&amp;P</th><th>Moody&#39;s</th><th>Fitch</th><th>DBRS</th><th>Consensus</th></tr></thead>' +
        '<tbody id="m-ratings-body"></tbody>' +
      '</table></div>';
    renderRatingsBody(list);
  }

  // partial re-render (search / legend) — keeps the search input focused
  function renderRatingsBody(list) {
    var body = document.getElementById('m-ratings-body');
    var countEl = document.getElementById('m-ratings-count');
    if (!body || !countEl) return;
    var q = _ratingQuery.trim().toLowerCase();
    var rows = list.filter(function (r) {
      var countryOk = !q || String(r.country || '').toLowerCase().indexOf(q) !== -1;
      var tierOk = !_ratingTier || matchesTier(r.consensus, _ratingTier);
      return countryOk && tierOk;
    });

    var pills = document.querySelectorAll('#macro .m-legend-pill');
    for (var i = 0; i < pills.length; i++) {
      pills[i].classList.toggle('active', pills[i].getAttribute('data-tier') === _ratingTier);
    }
    countEl.textContent = (q || _ratingTier)
      ? rows.length + ' of ' + list.length + ' countries'
      : list.length + ' countries';

    body.innerHTML = rows.map(function (r) {
      var ag = r.agencies || {};
      return '<tr>' +
        '<td class="m-col-country">' + esc(r.country || '—') + '</td>' +
        ratingCell(ag.sp) + ratingCell(ag.moodys) + ratingCell(ag.fitch) + ratingCell(ag.dbrs) +
        '<td><span class="m-cons-pill ' + consensusCls(r.consensus) + '">' + esc(consensusLabel(r.consensus)) + '</span></td>' +
      '</tr>';
    }).join('');
  }

  // the 'B- Junk' legend pill covers both high-spec and junk consensus tiers
  function matchesTier(consensus, tier) {
    var v = String(consensus || '').toLowerCase();
    if (tier === 'junk') return v === 'junk' || v === 'high-spec';
    return v === tier;
  }

  function consensusLabel(c) {
    var v = String(c || '').toLowerCase();
    return CONSENSUS_LABELS[v] || (c == null || c === '' ? '—' : String(c).toUpperCase());
  }

  function consensusCls(c) {
    return CONSENSUS_CLS[String(c || '').toLowerCase()] || 'm-tier-spec';
  }

  function ratingCell(r) {
    if (r == null || r === '' || r === '—' || /^(n\/?a|nr|w|r)$/i.test(String(r).trim())) {
      return '<td class="m-rating-cell m-rating-nr">—</td>';
    }
    return '<td class="m-rating-cell ' + ratingCls(String(r)) + '">' + esc(String(r)) + '</td>';
  }

  // letter-scale category from 'AA-', 'Aaa1', 'BBB+', 'B1', 'CCC' ...
  function ratingCls(r) {
    var m = String(r).trim().match(/^([A-Za-z]+)/);
    if (!m) return 'm-rating-nr';
    var norm = MOODYS_NORM[m[1].toUpperCase()] || m[1].toUpperCase();
    return RATING_CLS[norm] || 'm-rating-nr';
  }

  /* refresh UX */
  function onRefresh() {
    var now = Date.now();
    if (now - _lastRefreshAt < REFRESH_COOLDOWN_MS) return; // throttled
    _lastRefreshAt = now;
    startAge();
    armCooldown();
    // active pane shows a skeleton while refetching; hidden panes refresh quietly
    TABS.forEach(function (tab) { loadPane(tab, true); });
  }

  function armCooldown() {
    var btn = document.getElementById('macro-refresh');
    if (!btn) return;
    btn.disabled = true;
    btn.classList.add('is-busy');
    btn.innerHTML = '<span class="m-refresh-icon">↻</span> 60s';
    if (_countdownTimer) clearInterval(_countdownTimer);
    _countdownTimer = setInterval(function () {
      var left = Math.ceil((REFRESH_COOLDOWN_MS - (Date.now() - _lastRefreshAt)) / 1000);
      if (left <= 0) {
        clearInterval(_countdownTimer);
        _countdownTimer = null;
        btn.disabled = false;
        btn.classList.remove('is-busy');
        btn.innerHTML = '<span class="m-refresh-icon">↻</span> Refresh';
      } else {
        btn.innerHTML = '<span class="m-refresh-icon">↻</span> ' + left + 's';
      }
    }, 1000);
  }

  // live age readout — mirrors the startRefreshAgeTracker pattern from app.js
  function startAge() {
    if (_ageTimer) clearInterval(_ageTimer);
    function update() {
      var el = document.getElementById('macro-last-refreshed');
      if (!el) return;
      if (!_lastRefreshAt) { el.textContent = ''; return; }
      var mins = Math.floor((Date.now() - _lastRefreshAt) / 60000);
      if (mins < 1) {
        el.textContent = '· Last refreshed: Just now';
      } else if (mins < 60) {
        el.textContent = '· Last refreshed: ' + mins + 'm ago';
      } else {
        var days = Math.floor(mins / 1440);
        var hours = Math.floor((mins % 1440) / 60);
        el.textContent = '· Last refreshed: ' + days + 'd ' + hours + 'h ' + (mins % 60) + 'm ago';
      }
    }
    update();
    _ageTimer = setInterval(update, 60000);
  }

  /* tab switching */
  function showTab(tab) {
    _activeTab = tab;
    try { localStorage.setItem(TAB_STORAGE_KEY, tab); } catch (e) { /* ignore */ }
    var tabBtns = document.querySelectorAll('#macro .macro-tab');
    for (var i = 0; i < tabBtns.length; i++) {
      tabBtns[i].classList.toggle('active', tabBtns[i].getAttribute('data-macro-tab') === tab);
    }
    var panes = document.querySelectorAll('#macro .macro-pane');
    for (var j = 0; j < panes.length; j++) {
      panes[j].hidden = panes[j].getAttribute('data-pane') !== tab;
    }
  }

  function readStoredTab() {
    try {
      var v = localStorage.getItem(TAB_STORAGE_KEY);
      return TABS.indexOf(v) !== -1 ? v : 'overview';
    } catch (e) { return 'overview'; }
  }

  /* event wiring (once) */
  function wireEvents() {
    var tabs = document.querySelector('.macro-tabs');
    if (tabs) tabs.addEventListener('click', onTabClick);
    var refresh = document.getElementById('macro-refresh');
    if (refresh) refresh.addEventListener('click', onRefresh);
    var root = document.getElementById('macro');
    if (root) {
      root.addEventListener('click', onPaneClick);
      root.addEventListener('input', onPaneInput);
    }
  }

  function onTabClick(e) {
    var btn = e.target.closest('.macro-tab');
    if (!btn) return;
    showTab(btn.getAttribute('data-macro-tab'));
  }

  // delegated interactions inside panes: retry, sort headers,
  // calendar impact toggle, ratings legend filter
  function onPaneClick(e) {
    var pane = e.target.closest('.macro-pane');
    if (!pane) return;
    var tab = pane.getAttribute('data-pane');

    var retry = e.target.closest('.m-retry-btn');
    if (retry) { loadPane(tab, true); return; }

    var sortTh = e.target.closest('th[data-sort]');
    if (sortTh) {
      var key = sortTh.getAttribute('data-sort');
      if (_yieldSort.key === key) {
        _yieldSort.dir = _yieldSort.dir === 'asc' ? 'desc' : 'asc';
      } else {
        _yieldSort.key = key;
        _yieldSort.dir = key === 'yield_10y' ? 'desc' : 'asc';
      }
      renderCached('bonds');
      return;
    }

    var impact = e.target.closest('.m-impact-btn');
    if (impact) {
      _impact = impact.getAttribute('data-impact');
      if (_data.calendar && _data.calendar.events) renderCalendarBody(_data.calendar.events);
      return;
    }

    var legend = e.target.closest('.m-legend-pill');
    if (legend) {
      var tier = legend.getAttribute('data-tier');
      _ratingTier = _ratingTier === tier ? '' : tier;
      if (_data.ratings && _data.ratings.ratings) renderRatingsBody(_data.ratings.ratings);
      return;
    }
  }

  function onPaneInput(e) {
    if (e.target.id !== 'm-ratings-search') return;
    var input = e.target;
    if (_searchDebounce) clearTimeout(_searchDebounce);
    _searchDebounce = setTimeout(function () {
      _ratingQuery = input.value;
      if (_data.ratings && _data.ratings.ratings) renderRatingsBody(_data.ratings.ratings);
    }, 200);
  }

  /* shared formatting / helpers */
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function escAttr(s) {
    return esc(s).replace(/`/g, '&#96;');
  }

  function trimNum(n) {
    if (typeof n === 'number') return String(parseFloat(n.toFixed(2)));
    return String(n);
  }

  function fmtVal(v) {
    if (v == null || v === '') return '—';
    return typeof v === 'number' ? trimNum(v) : String(v);
  }

  function fmtPct(v) {
    if (v == null || v === '') return '—';
    var n = Number(v);
    return isFinite(n) ? trimNum(n) + '%' : esc(String(v));
  }

  function fmtSigned(v) {
    if (v == null || v === '') return '—';
    var n = Number(v);
    if (!isFinite(n)) return esc(String(v));
    return (n > 0 ? '+' : '') + trimNum(n);
  }

  function numOrNull(v) {
    if (v == null || v === '') return null;
    var n = Number(v);
    return isFinite(n) ? n : null;
  }

  function parseNum(v) {
    if (typeof v === 'number') return isFinite(v) ? v : null;
    var m = String(v).replace(/,/g, '').trim().match(/^[+-]?\d+(\.\d+)?/);
    return m ? parseFloat(m[0]) : null;
  }

  function timeVal(v, isDate) {
    if (v == null || v === '') return isDate ? 0 : 999999;
    var m = String(v).match(/^(\d{1,2}):(\d{2})/);
    if (m) return parseInt(m[1], 10) * 60 + parseInt(m[2], 10);
    return isDate ? 0 : 999999;
  }

  function fmtDate(d) {
    if (!d || d === 'TBD') return 'TBD';
    var dt = new Date(String(d).slice(0, 10) + 'T00:00:00');
    if (isNaN(dt.getTime())) return esc(String(d));
    return dt.toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
  }

  /* loading skeleton / empty state */
  function skeletonHTML(tab) {
    if (tab === 'overview') {
      var cards = '';
      for (var i = 0; i < 8; i++) {
        cards += '<div class="m-skel-card">' +
          '<div class="m-skel-bar" style="width:52%"></div>' +
          '<div class="m-skel-bar m-skel-big" style="width:38%"></div>' +
          '<div class="m-skel-bar" style="width:26%"></div>' +
        '</div>';
      }
      return '<div class="m-skel-grid">' + cards + '</div>';
    }
    if (tab === 'bonds') {
      var bWidths = [38, 62, 45, 71, 30, 55];
      var bRows = '';
      for (var k = 0; k < bWidths.length; k++) {
        bRows += '<div class="m-skel-row"><div class="m-skel-bar" style="width:' + bWidths[k] + '%"></div></div>';
      }
      var bCard = '<div class="m-skel-block">' + bRows + '</div>';
      return '<div class="m-bonds-grid">' + bCard + bCard + bCard + bCard + '</div>';
    }
    var widths = [38, 62, 45, 71, 30, 55, 66, 42];
    var rows = '';
    for (var j = 0; j < widths.length; j++) {
      rows += '<div class="m-skel-row"><div class="m-skel-bar" style="width:' + widths[j] + '%"></div></div>';
    }
    return '<div class="m-skel-block">' + rows + rows + '</div>';
  }

  function renderEmpty(pane) {
    pane.innerHTML =
      '<div class="m-empty">' +
        '<div class="m-empty-icon">◌</div>' +
        '<div class="m-empty-title">Data unavailable</div>' +
        '<div class="m-empty-sub">Could not reach the macro feed. Seed data should be served automatically — please retry.</div>' +
        '<button type="button" class="m-retry-btn">↻ Retry</button>' +
      '</div>';
  }

  /* renderer registry */
  var RENDERERS = {
    overview: renderOverview,
    calendar: renderCalendar,
    bonds: renderBonds,
    ratings: renderRatings
  };
})();
