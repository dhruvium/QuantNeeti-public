/**
 * Time Series Diagnostics Lab — Interaction Engine & Workbench Manager
 * File: static/timeseries.js
 */

(function () {
  'use strict';

  // Toast Notification Guard
  function notify(msg, type = 'info') {
    if (typeof window.showToast === 'function') {
      window.showToast(msg, type);
    } else {
      console.log(`[${type.toUpperCase()}] ${msg}`);
    }
  }

  // Theme-aware Plotly Layout Tokens
  function getPlotlyLayout(titleText, xTitle, yTitle) {
    const textColor = '#e4e4e7';
    const gridColor = '#3f3f46';
    
    return {
      paper_bgcolor: 'rgba(0,0,0,0)',
      plot_bgcolor: 'rgba(0,0,0,0)',
      font: { color: textColor, family: 'Inter, sans-serif' },
      margin: { l: 46, r: 16, t: 24, b: 36 },
      title: { text: titleText, font: { size: 11, color: textColor, family: 'Inter, sans-serif' } },
      xaxis: {
        title: { text: xTitle, font: { size: 10, color: textColor } },
        gridcolor: gridColor,
        linecolor: gridColor,
        tickcolor: gridColor,
        zerolinecolor: gridColor
      },
      yaxis: {
        title: { text: yTitle, font: { size: 10, color: textColor } },
        gridcolor: gridColor,
        linecolor: gridColor,
        tickcolor: gridColor,
        zerolinecolor: gridColor
      },
      legend: { font: { size: 9, color: textColor }, orientation: 'h', y: 1.15 }
    };
  }

  // Main State Store Object
  const QuantTimeSeries = {
    state: {
      universe: ['AAPL', 'MSFT', 'QQQ', 'SPY'],
      primarySymbol: 'AAPL',
      ohlcCache: {},
      alignment: {
        alignedDates: [],
        alignedSeries: {},
        startDate: null,
        endDate: null,
        totalCount: 0,
        discardedCounts: {}
      },
      preprocessing: {
        differencing: 'diff1',
        scaling: 'none',
        window: 252,
        strength: 0.60
      },
      activeTab: 'arima',
      executionMode: 'frequentist',
      models: {
        arima: { p: 1, d: 1, q: 1, forecastSteps: 30 },
        garch: { p: 1, q: 1, modelType: 'GARCH', dist: 'normal' },
        cointegration: { dependent: 'AAPL', regressors: ['MSFT'], method: 'engle_granger' },
        meanReversion: { source: 'primary', entryZ: 2.0, exitZ: 0.0, maxHalfLife: 30 },
        regression: { dependent: 'AAPL', regressors: ['MSFT', 'SPY'], covType: 'HAC', hacLags: 4 },
        pca: { componentsCount: 3, standardize: true }
      },
      bayesian: {
        arima: { dist: 'normal', mean: 0.0, std: 1.0, iter: 2000, warmup: 1000, chains: 4 },
        garch: { dist: 'normal', iter: 2000, warmup: 1000, chains: 4 },
        regression: { dist: 'normal', iter: 2000, warmup: 1000, chains: 4 }
      },
      workflowExports: {
        exportedSpread: null,
        pcaComponents: null
      },
      isCalculating: false,
      lastResult: null
    },

    // Multi-Symbol Universe Management
    async addUniverseSymbol(ticker) {
      if (!ticker) return;
      const symbol = ticker.toUpperCase().trim();
      if (!symbol) return;
      if (this.state.universe.includes(symbol)) {
        notify(`${symbol} is already in the universe.`, 'info');
        return;
      }
      this.state.universe.push(symbol);
      if (!this.state.primarySymbol) this.state.primarySymbol = symbol;
      
      this.renderUniverseUI();
      try {
        await this.loadSymbolOHLCV(symbol);
      } catch (err) {
        console.warn(`Could not fetch data for ${symbol}, fallback active:`, err);
      }
      this.alignUniverseData();
    },

    removeUniverseSymbol(symbol) {
      if (this.state.universe.length <= 1) {
        notify('Universe must retain at least one symbol.', 'warning');
        return;
      }
      this.state.universe = this.state.universe.filter(s => s !== symbol);
      if (this.state.primarySymbol === symbol) {
        this.state.primarySymbol = this.state.universe[0];
      }
      this.renderUniverseUI();
      this.alignUniverseData();
    },

    setPrimarySymbol(symbol) {
      if (!this.state.universe.includes(symbol)) return;
      this.state.primarySymbol = symbol;
      this.renderUniverseUI();
    },

    async loadSymbolOHLCV(symbol, timeframe = '1d', lookback = 500) {
      if (this.state.ohlcCache[symbol]) {
        return this.state.ohlcCache[symbol];
      }
      try {
        let payload;
        if (typeof window.postJson === 'function') {
          payload = await window.postJson('/api/ohlc', { symbol, timeframe, lookback });
        } else {
          const resp = await fetch('/api/ohlc', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ symbol, timeframe, lookback })
          });
          if (resp.status === 402) {
            const errJson = await resp.json();
            const err = new Error(errJson.message || 'Credit limit exceeded.');
            err.status = 402;
            err.creditError = errJson;
            throw err;
          }
          payload = await resp.json();
        }

        const dataObj = {
          dates: payload.dates || [],
          close: payload.close || [],
          open: payload.open || [],
          high: payload.high || [],
          low: payload.low || [],
          volume: payload.volume || [],
          count: (payload.close || []).length
        };
        this.state.ohlcCache[symbol] = dataObj;
        return dataObj;
      } catch (err) {
        if (err.status === 402 || err.creditError) {
          notify(`Credit Limit Reached (402): ${err.message}`, 'error');
        }
        throw err;
      }
    },

    renderUniverseUI() {
      // Populate Primary Symbol Dropdown
      const primarySelect = document.getElementById('ts-primary-select');
      if (primarySelect) {
        const currentVal = primarySelect.value;
        primarySelect.innerHTML = '';
        this.state.universe.forEach(sym => {
          const opt = document.createElement('option');
          opt.value = sym;
          opt.textContent = sym;
          if (sym === this.state.primarySymbol) opt.selected = true;
          primarySelect.appendChild(opt);
        });
        // Restore selection if still valid
        if (currentVal && this.state.universe.includes(currentVal) && currentVal !== this.state.primarySymbol) {
          primarySelect.value = this.state.primarySymbol;
        }
      }

      // Render Universe Chips
      const chipsContainer = document.getElementById('ts-universe-chips');
      if (chipsContainer) {
        chipsContainer.innerHTML = '';
        this.state.universe.forEach(sym => {
          const chip = document.createElement('span');
          chip.className = 'ts-chip' + (sym === this.state.primarySymbol ? ' ts-chip-primary' : '');
          chip.innerHTML = `${sym}<button class="ts-chip-remove" data-symbol="${sym}" title="Remove ${sym}">&times;</button>`;
          chipsContainer.appendChild(chip);
        });
        // Bind chip remove buttons
        chipsContainer.querySelectorAll('.ts-chip-remove').forEach(btn => {
          btn.addEventListener('click', (e) => {
            e.stopPropagation();
            this.removeUniverseSymbol(btn.dataset.symbol);
          });
        });
      }

      // Update Y/X Select Dropdowns in Cointegration and Regression Tabs
      const cointY = document.getElementById('coint-y-select');
      const cointX = document.getElementById('coint-x-select');
      const regY = document.getElementById('reg-y-select');
      const regX = document.getElementById('reg-x-select');

      const populateSelect = (selectEl, selectedVal, isMulti = false, excludePrimary = false) => {
        if (!selectEl) return;
        const currentVals = isMulti 
          ? Array.from(selectEl.selectedOptions).map(o => o.value)
          : [selectEl.value];
        
        selectEl.innerHTML = '';
        const symbolsToRender = excludePrimary 
          ? this.state.universe.filter(s => s !== this.state.primarySymbol)
          : this.state.universe;

        symbolsToRender.forEach(sym => {
          const opt = document.createElement('option');
          opt.value = sym;
          opt.textContent = sym;
          if (isMulti) {
            if (currentVals.includes(sym) || currentVals.length === 0) {
              opt.selected = true;
            }
          } else {
            if (sym === (selectedVal || this.state.primarySymbol)) opt.selected = true;
          }
          selectEl.appendChild(opt);
        });
      };

      populateSelect(cointY, this.state.primarySymbol);
      populateSelect(cointX, null, true, true);
      populateSelect(regY, this.state.primarySymbol);

      // Populate PCA components into regX if available
      if (regX) {
        populateSelect(regX, null, true);
        if (this.state.workflowExports.pcaComponents) {
          const pcs = Object.keys(this.state.workflowExports.pcaComponents.components || {});
          pcs.forEach(pcName => {
            const opt = document.createElement('option');
            opt.value = pcName;
            opt.textContent = `${pcName} (PCA Factor)`;
            opt.selected = true;
            regX.appendChild(opt);
          });
        }
      }

      this.updateRequirementsBanners();
    },

    updateRequirementsBanners() {
      const isMultiAssetNeeded = this.state.universe.length < 2;
      const cointBanner = document.getElementById('coint-universe-req-card');
      const pcaBanner = document.getElementById('pca-universe-req-card');

      if (cointBanner) cointBanner.classList.toggle('hidden', !isMultiAssetNeeded);
      if (pcaBanner) pcaBanner.classList.toggle('hidden', !isMultiAssetNeeded);
    },

    // Common Date Index Alignment Engine (Inner Join)
    alignUniverseData() {
      const universe = this.state.universe;
      const cache = this.state.ohlcCache;
      const validSymbols = universe.filter(s => cache[s] && cache[s].dates && cache[s].dates.length > 0);

      if (validSymbols.length === 0) {
        this.state.alignment = { alignedDates: [], alignedSeries: {}, startDate: null, endDate: null, totalCount: 0, discardedCounts: {} };
        this.renderAlignmentBadges();
        return;
      }

      // Compute Date Set Intersection
      let commonDates = new Set(cache[validSymbols[0]].dates);
      for (let i = 1; i < validSymbols.length; i++) {
        const symbolDates = new Set(cache[validSymbols[i]].dates);
        commonDates = new Set([...commonDates].filter(d => symbolDates.has(d)));
      }

      const sortedDates = Array.from(commonDates).sort();
      if (sortedDates.length === 0) {
        this.state.alignment = { alignedDates: [], alignedSeries: {}, startDate: null, endDate: null, totalCount: 0, discardedCounts: {} };
        this.renderAlignmentBadges();
        return;
      }

      // Set Min/Max and Initial Values for Start Date & End Date Pickers
      const minAvailDate = (sortedDates[0] || '').split(' ')[0];
      const maxAvailDate = (sortedDates[sortedDates.length - 1] || '').split(' ')[0];

      const startInp = document.getElementById('ts-start-date');
      const endInp = document.getElementById('ts-end-date');

      if (startInp) {
        startInp.min = minAvailDate;
        startInp.max = maxAvailDate;
        if (!startInp.value || startInp.value < minAvailDate || startInp.value > maxAvailDate) {
          startInp.value = minAvailDate;
        }
      }

      if (endInp) {
        endInp.min = minAvailDate;
        endInp.max = maxAvailDate;
        if (!endInp.value || endInp.value > maxAvailDate || endInp.value < minAvailDate) {
          endInp.value = maxAvailDate;
        }
      }

      // Filter dates by user-selected Start Date and End Date
      let activeDates = sortedDates;
      if (startInp && startInp.value) {
        activeDates = activeDates.filter(d => d.split(' ')[0] >= startInp.value);
      }
      if (endInp && endInp.value) {
        activeDates = activeDates.filter(d => d.split(' ')[0] <= endInp.value);
      }

      const alignedSeries = {};
      const discardedCounts = {};

      validSymbols.forEach(sym => {
        const data = cache[sym];
        const dateMap = new Map();
        data.dates.forEach((d, idx) => dateMap.set(d, data.close[idx]));
        alignedSeries[sym] = activeDates.map(d => dateMap.get(d));
        discardedCounts[sym] = data.dates.length - activeDates.length;
      });

      this.state.alignment = {
        alignedDates: activeDates,
        alignedSeries: alignedSeries,
        startDate: activeDates[0] || null,
        endDate: activeDates[activeDates.length - 1] || null,
        totalCount: activeDates.length,
        discardedCounts: discardedCounts
      };

      this.renderAlignmentBadges();
    },

    renderAlignmentBadges() {
      const rowBadge = document.getElementById('ts-row-count-badge');
      const overlapBadge = document.getElementById('ts-date-overlap-badge');
      const align = this.state.alignment;

      if (rowBadge) {
        rowBadge.innerHTML = `<span class="ts-badge-text">Rows: ${fmt(align.totalCount, 0)} Aligned</span>`;
      }
      if (overlapBadge) {
        if (align.totalCount > 0) {
          overlapBadge.innerHTML = `<span class="ts-badge-text">Status: Aligned</span>`;
          overlapBadge.className = 'ts-badge ts-badge-pass';
        } else {
          overlapBadge.innerHTML = `<span class="ts-badge-text">Status: No Overlap</span>`;
          overlapBadge.className = 'ts-badge ts-badge-warn';
        }
      }
    },

    // Transformation ↔ ARIMA d Auto-Sync
    syncDiffOrderHint() {
      const transformSel = document.getElementById('ts-transform-select');
      const arimaD = document.getElementById('arima-d');
      const hint = document.getElementById('arima-d-hint');
      if (!transformSel || !arimaD) return;

      const transform = transformSel.value;
      const isPreDifferenced = (transform === 'diff1' || transform === 'log_return');

      if (isPreDifferenced) {
        arimaD.value = '0';
        if (hint) hint.textContent = 'Series pre-differenced by top bar';
      } else {
        arimaD.value = '1';
        if (hint) hint.textContent = '';
      }
    },

    // Preprocessing & Transformation Handler
    applyPreprocessing(rawValues, differencing, scaling) {
      let vals = [...rawValues];
      const n = vals.length;

      if (differencing === 'diff1' || differencing === 'diff_1') {
        const res = new Array(n - 1);
        for (let i = 1; i < n; i++) res[i - 1] = vals[i] - vals[i - 1];
        vals = res;
      } else if (differencing === 'log_return' || differencing === 'log_returns') {
        const res = new Array(n - 1);
        for (let i = 1; i < n; i++) res[i - 1] = Math.log(Math.max(1e-8, vals[i]) / Math.max(1e-8, vals[i - 1]));
        vals = res;
      }

      if (scaling === 'zscore' || scaling === 'standardize') {
        const mean = vals.reduce((a, b) => a + b, 0) / vals.length;
        const std = Math.sqrt(vals.reduce((a, b) => a + Math.pow(b - mean, 2), 0) / vals.length) || 1.0;
        vals = vals.map(v => (v - mean) / std);
      } else if (scaling === 'minmax' || scaling === 'normalize') {
        const min = Math.min(...vals);
        const max = Math.max(...vals);
        const range = (max - min) || 1.0;
        vals = vals.map(v => (v - min) / range);
      }

      return vals;
    },

    triggerActiveTabRecalculation: debounce(function () {
      if (QuantTimeSeries.state.isCalculating) return;
      QuantTimeSeries.runActiveTabDiagnostics();
    }, 250),

    // Execution Mode & Parameter Synchronization
    syncParametersFromDOM() {
      // Preprocessing
      const diffSel = document.getElementById('ts-transform-select');
      const scaleSel = document.getElementById('ts-scaling-select');
      const winInp = document.getElementById('ts-window');

      if (diffSel) this.state.preprocessing.differencing = diffSel.value;
      if (scaleSel) this.state.preprocessing.scaling = scaleSel.value;
      if (winInp) this.state.preprocessing.window = Number(winInp.value) || 252;

      // ARIMA
      const arimaP = document.getElementById('arima-p');
      const arimaD = document.getElementById('arima-d');
      const arimaQ = document.getElementById('arima-q');
      const arimaSteps = document.getElementById('arima-forecast-steps');
      if (arimaP) this.state.models.arima.p = Number(arimaP.value) || 1;
      if (arimaD) this.state.models.arima.d = Number(arimaD.value) || 1;
      if (arimaQ) this.state.models.arima.q = Number(arimaQ.value) || 1;
      if (arimaSteps) this.state.models.arima.forecastSteps = Number(arimaSteps.value) || 30;

      // GARCH
      const garchP = document.getElementById('garch-p');
      const garchQ = document.getElementById('garch-q');
      const garchType = document.getElementById('garch-model-type');
      const garchDist = document.getElementById('garch-dist');
      if (garchP) this.state.models.garch.p = Number(garchP.value) || 1;
      if (garchQ) this.state.models.garch.q = Number(garchQ.value) || 1;
      if (garchType) this.state.models.garch.modelType = garchType.value;
      if (garchDist) this.state.models.garch.dist = garchDist.value;

      // Cointegration
      const cointY = document.getElementById('coint-y-select');
      const cointX = document.getElementById('coint-x-select');
      const cointMethod = document.getElementById('coint-method');
      if (cointY) this.state.models.cointegration.dependent = cointY.value;
      if (cointX) {
        this.state.models.cointegration.regressors = Array.from(cointX.selectedOptions).map(o => o.value);
      }
      if (cointMethod) this.state.models.cointegration.method = cointMethod.value;

      // Mean Reversion
      const mrSource = document.getElementById('mr-source-select');
      const mrEntryZ = document.getElementById('mr-entry-z');
      const mrExitZ = document.getElementById('mr-exit-z');
      const mrMaxHL = document.getElementById('mr-max-halflife');
      if (mrSource) this.state.models.meanReversion.source = mrSource.value;
      if (mrEntryZ) this.state.models.meanReversion.entryZ = Number(mrEntryZ.value) || 2.0;
      if (mrExitZ) this.state.models.meanReversion.exitZ = Number(mrExitZ.value) || 0.0;
      if (mrMaxHL) this.state.models.meanReversion.maxHalfLife = Number(mrMaxHL.value) || 30;

      // Regression
      const regY = document.getElementById('reg-y-select');
      const regX = document.getElementById('reg-x-select');
      const regCov = document.getElementById('reg-cov-type');
      const regHac = document.getElementById('reg-hac-lags');
      if (regY) this.state.models.regression.dependent = regY.value;
      if (regX) {
        this.state.models.regression.regressors = Array.from(regX.selectedOptions).map(o => o.value);
      }
      if (regCov) this.state.models.regression.covType = regCov.value;
      if (regHac) this.state.models.regression.hacLags = Number(regHac.value) || 4;

      // PCA
      const pcaComp = document.getElementById('pca-components-count');
      const pcaStd = document.getElementById('pca-standardize-check');
      if (pcaComp) this.state.models.pca.componentsCount = Number(pcaComp.value) || 3;
      if (pcaStd) this.state.models.pca.standardize = pcaStd.checked;
    },

    // Main Diagnostic Calculation Runner
    async runActiveTabDiagnostics() {
      this.syncParametersFromDOM();
      const activeTab = this.state.activeTab;

      // Check multi-asset requirements silently via UI banners
      if ((activeTab === 'cointegration' || activeTab === 'coint' || activeTab === 'pca') && this.state.universe.length < 2) {
        this.updateRequirementsBanners();
        return;
      }

      const runBtns = document.querySelectorAll('.btn-run-model, #run-ts-diagnostics, #run-ts');
      runBtns.forEach(btn => btn.classList.add('loading'));

      this.state.isCalculating = true;

      try {
        const payload = {
          model: activeTab,
          mode: this.state.executionMode,
          primary_symbol: this.state.primarySymbol,
          universe: this.state.universe,
          preprocessing: this.state.preprocessing,
          model_params: this.state.models[activeTab] || {},
          bayesian_params: this.state.executionMode === 'bayesian' ? (this.state.bayesian[activeTab] || {}) : null,
          workflow_data: this.state.workflowExports
        };

        let result;
        if (typeof window.postJson === 'function') {
          result = await window.postJson('/api/time-series', payload);
        } else {
          const resp = await fetch('/api/time-series', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
          });
          if (resp.status === 402) {
            const errJson = await resp.json();
            const err = new Error(errJson.message || 'Time Series Diagnostics credit limit exceeded.');
            err.status = 402;
            err.creditError = errJson;
            throw err;
          }
          result = await resp.json();
        }

        this.state.lastResult = result;
        this.renderKPIs(result);
        this.renderStatsTable(result);
        this.renderDoublePlotlyCharts(activeTab, result);

      } catch (err) {
        if (err.status === 402 || err.creditError) {
          if (typeof window.postJson !== 'function') {
            notify(err.message || 'Daily limit reached and insufficient credits.', 'error');
          }
        } else {
          notify(`Diagnostic Error: ${err.message}`, 'error');
        }
        console.error('Time series diagnostics failure:', err);
      } finally {
        const runBtns = document.querySelectorAll('.btn-run-model, #run-ts-diagnostics, #run-ts');
        runBtns.forEach(btn => btn.classList.remove('loading'));
        this.state.isCalculating = false;
      }
    },

    // Render Dynamic Top KPIs
    renderKPIs(data) {
      if (!data) return;
      const res = data.result || data;
      const tab = this.state.activeTab;

      if (tab === 'arima') {
        const fcEl = document.getElementById('arima-kpi-forecast');
        const ciEl = document.getElementById('arima-kpi-ci');
        const aicEl = document.getElementById('arima-kpi-aic');
        const bicEl = document.getElementById('arima-kpi-bic');
        const loglikEl = document.getElementById('arima-kpi-loglik');

        const fcMean = res.forecast?.mean;
        if (fcEl && fcMean) fcEl.textContent = fmt(fcMean[0], 3);
        if (ciEl && res.forecast?.lower_95 && res.forecast?.upper_95) {
          ciEl.textContent = `[${fmt(res.forecast.lower_95[0], 2)}, ${fmt(res.forecast.upper_95[0], 2)}]`;
        }
        if (aicEl) aicEl.textContent = fmt(res.aic, 1);
        if (bicEl) bicEl.textContent = fmt(res.bic, 1);
        if (loglikEl) loglikEl.textContent = fmt(res.log_likelihood || res.loglik, 1);

      } else if (tab === 'garch') {
        const volEl = document.getElementById('garch-kpi-vol');
        const annVolEl = document.getElementById('garch-kpi-annvol');
        const persEl = document.getElementById('garch-kpi-persistence');
        const uncondEl = document.getElementById('garch-kpi-uncondvol');
        const hlEl = document.getElementById('garch-kpi-halflife');

        const condVol = res.series?.conditional_volatility;
        const curVol = condVol ? condVol[condVol.length - 1] : (data.vol || 0);
        if (volEl) volEl.textContent = fmt(curVol, 4);
        if (annVolEl) annVolEl.textContent = `${fmt((curVol * Math.sqrt(252)) * 100, 1)}%`;
        if (persEl) persEl.textContent = fmt(res.persistence, 3);
        if (uncondEl) uncondEl.textContent = fmt(res.unconditional_volatility, 4);
        if (hlEl) hlEl.textContent = res.half_life !== undefined ? `${fmt(res.half_life, 1)} d` : '-';

      } else if (tab === 'cointegration' || tab === 'coint') {
        const betaEl = document.getElementById('coint-kpi-beta');
        const egStatEl = document.getElementById('coint-kpi-egstat');
        const egPvalEl = document.getElementById('coint-kpi-egpval');
        const johEl = document.getElementById('coint-kpi-johansen');
        const zEl = document.getElementById('coint-kpi-zscore');

        const eg = res.engle_granger || {};
        const joh = res.johansen || {};
        const hRatios = eg.hedge_ratios || {};
        const firstHRKey = Object.keys(hRatios)[0];
        const betaVal = firstHRKey ? hRatios[firstHRKey] : null;

        if (betaEl) betaEl.textContent = betaVal !== null ? fmt(betaVal, 3) : '-';
        if (egStatEl) egStatEl.textContent = fmt(eg.statistic, 2);
        if (egPvalEl) egPvalEl.textContent = fmt(eg.p_value, 4);
        if (johEl) johEl.textContent = fmt(joh.trace_stat, 2);
        const zArr = res.series?.z_score;
        if (zEl && zArr && zArr.length) zEl.textContent = fmt(zArr[zArr.length - 1], 2);

      } else if (tab === 'mean_reversion' || tab === 'mean_rev') {
        const hlEl = document.getElementById('mr-kpi-halflife');
        const hEl = document.getElementById('mr-kpi-hurst');
        const thetaEl = document.getElementById('mr-kpi-theta');
        const muEl = document.getElementById('mr-kpi-mu');

        const ou = res.ornstein_uhlenbeck || {};
        const hExp = res.hurst_exponent || {};

        if (hlEl) hlEl.textContent = ou.half_life_days ? `${fmt(ou.half_life_days, 1)} d` : '-';
        if (hEl) hEl.textContent = fmt(hExp.hurst, 3);
        if (thetaEl) thetaEl.textContent = fmt(ou.theta, 3);
        if (muEl) muEl.textContent = fmt(ou.mu, 3);

      } else if (tab === 'regression') {
        const r2El = document.getElementById('reg-kpi-r2');
        const adjr2El = document.getElementById('reg-kpi-adjr2');
        const fstatEl = document.getElementById('reg-kpi-fstat');
        const dwEl = document.getElementById('reg-kpi-dw');
        const bpEl = document.getElementById('reg-kpi-bp');

        if (r2El) r2El.textContent = fmt(res.r_squared, 3);
        if (adjr2El) adjr2El.textContent = fmt(res.adj_r_squared, 3);
        if (fstatEl) fstatEl.textContent = fmt(res.f_statistic, 1);
        if (dwEl) dwEl.textContent = fmt(res.durbin_watson, 2);
        const bp = res.hypothesis_tests?.breusch_pagan;
        if (bpEl && bp) bpEl.textContent = fmt(bp.statistic, 2);

      } else if (tab === 'pca') {
        const cumvarEl = document.getElementById('pca-kpi-cumvar');
        const pc1varEl = document.getElementById('pca-kpi-pc1var');
        const condnumEl = document.getElementById('pca-kpi-condnum');
        const effrankEl = document.getElementById('pca-kpi-effrank');

        const cumVar = res.cumulative_variance_ratio;
        const expVar = res.explained_variance_ratio;
        if (cumvarEl && cumVar) cumvarEl.textContent = `${fmt((cumVar[cumVar.length - 1] || 0) * 100, 1)}%`;
        if (pc1varEl && expVar) pc1varEl.textContent = `${fmt((expVar[0] || 0) * 100, 1)}%`;
        if (condnumEl) condnumEl.textContent = fmt(res.condition_number, 2);
        if (effrankEl) effrankEl.textContent = fmt(res.effective_rank, 2);
      }
    },

    // Render Statistical Tables (Frequentist vs Bayesian)
    renderStatsTable(data) {
      if (!data) return;
      const res = data.result || data;
      const isBayesian = this.state.executionMode === 'bayesian';
      const tests = res.hypothesis_tests || {};

      const activePane = document.querySelector(`.ts-tab-pane.active`);
      if (!activePane) return;

      const tbody = activePane.querySelector('.diagnostics-table tbody');

      if (isBayesian && res.posterior_summary) {
        if (activePane) {
          const thead = activePane.querySelector('.diagnostics-table thead');
          if (thead) {
            thead.innerHTML = `
              <tr>
                <th>Parameter</th>
                <th class="text-right">Posterior Mean</th>
                <th class="text-right">Std Dev (σ)</th>
                <th class="text-right">95% HDI / Credible Interval</th>
                <th class="text-right">R-hat (Convergence)</th>
              </tr>
            `;
          }
          if (tbody) {
            const rowsList = Array.isArray(res.posterior_summary)
              ? res.posterior_summary
              : Object.entries(res.posterior_summary).map(([paramName, stats]) => ({
                  parameter: paramName,
                  mean: stats.mean ?? 0,
                  sd: stats.sd ?? stats.std ?? 0,
                  hdi_2_5: stats.hdi_2_5 ?? stats['2.5%'] ?? 0,
                  hdi_97_5: stats.hdi_97_5 ?? stats['97.5%'] ?? 0,
                  r_hat: stats.r_hat ?? 1.00
                }));

            tbody.innerHTML = rowsList.map(row => `
              <tr>
                <td class="mono font-semibold">${row.parameter}</td>
                <td class="mono text-right">${fmt(row.mean, 4)}</td>
                <td class="mono text-right">${fmt(row.sd, 4)}</td>
                <td class="mono text-right">[${fmt(row.hdi_2_5, 4)}, ${fmt(row.hdi_97_5, 4)}]</td>
                <td class="mono text-right ${(row.r_hat || 1.0) > 1.05 ? 'text-warning' : 'text-success'}">${fmt(row.r_hat || 1.0, 3)}</td>
              </tr>
            `).join('');
          }
        }
        return;
      }

      // Populate targeted test table cells by ID
      const updateRow = (prefix, testObj) => {
        if (!testObj) return;
        const statEl = document.getElementById(`${prefix}-stat`);
        const pvalEl = document.getElementById(`${prefix}-pval`);
        const verdictEl = document.getElementById(`${prefix}-verdict`);

        if (statEl) statEl.textContent = fmt(testObj.statistic, 3);
        if (pvalEl) pvalEl.textContent = testObj.p_value !== null && testObj.p_value !== undefined ? fmt(testObj.p_value, 4) : 'N/A';
        if (verdictEl && testObj.verdict) verdictEl.textContent = testObj.verdict;
      };

      updateRow('arima-adf', tests.adf);
      updateRow('arima-kpss', tests.kpss);
      updateRow('arima-lb', tests.ljung_box);
      updateRow('arima-jb', tests.jarque_bera);

      updateRow('garch-archlm', tests.arch_lm);
      updateRow('garch-jb', tests.jarque_bera);

      if (res.engle_granger) {
        updateRow('coint-eg', res.engle_granger);
      }
      if (res.johansen) {
        const johStatEl = document.getElementById('coint-joh-stat');
        const johCritEl = document.getElementById('coint-joh-crit');
        const johVerdictEl = document.getElementById('coint-joh-verdict');
        if (johStatEl) johStatEl.textContent = fmt(res.johansen.trace_stat, 2);
        if (johCritEl) johCritEl.textContent = fmt(res.johansen.critical_value_5pct, 2);
        if (johVerdictEl && res.johansen.verdict) johVerdictEl.textContent = res.johansen.verdict;
      }

      updateRow('mr-adf', tests.adf || res.adf_test);
      if (tests.variance_ratio) updateRow('mr-vr', tests.variance_ratio);

      updateRow('reg-dw', tests.durbin_watson);
      updateRow('reg-bp', tests.breusch_pagan);

      if (res.scree_data && res.scree_data.components) {
        const pcaTbody = document.getElementById('pca-summary-tbody');
        if (pcaTbody) {
          pcaTbody.innerHTML = res.scree_data.components.map((comp, idx) => `
            <tr>
              <td class="mono">${comp}</td>
              <td class="mono">${fmt(res.eigenvalues ? res.eigenvalues[idx] : 0, 3)}</td>
              <td class="mono">${fmt((res.explained_variance_ratio ? res.explained_variance_ratio[idx] : 0) * 100, 1)}%</td>
              <td class="mono">${fmt((res.cumulative_variance_ratio ? res.cumulative_variance_ratio[idx] : 0) * 100, 1)}%</td>
            </tr>
          `).join('');
        }
      }
    },

    // Double Plotly Chart Renderer
    renderDoublePlotlyCharts(tab, data) {
      if (typeof window.Plotly === 'undefined' || !data) return;

      const res = data.result || data;
      const dates = res.in_sample?.dates || res.series?.dates || data.x || [];

      let pId, sId;
      if (tab === 'arima') {
        pId = 'ts-chart-arima-primary'; sId = 'ts-chart-arima-secondary';
      } else if (tab === 'garch') {
        pId = 'ts-chart-garch-primary'; sId = 'ts-chart-garch-secondary';
      } else if (tab === 'cointegration' || tab === 'coint') {
        pId = 'ts-chart-coint-primary'; sId = 'ts-chart-coint-secondary';
      } else if (tab === 'mean_reversion' || tab === 'mean_rev') {
        pId = 'ts-chart-mr-primary'; sId = 'ts-chart-mr-secondary';
      } else if (tab === 'regression') {
        pId = 'ts-chart-reg-primary'; sId = 'ts-chart-reg-secondary';
      } else if (tab === 'pca') {
        pId = 'ts-chart-pca-primary'; sId = 'ts-chart-pca-secondary';
      }

      if (!document.getElementById(pId)) pId = 'ts-primary-chart';
      if (!document.getElementById(sId)) sId = 'ts-secondary-chart';

      switch (tab) {
        case 'arima': {
          const inSample = res.in_sample || {};
          const forecast = res.forecast || {};

          const pTraces = [
            { x: inSample.dates || dates, y: inSample.actual || data.y || [], mode: 'lines', name: 'Actual Series', line: { color: '#2563eb', width: 2 } },
            { x: inSample.dates || dates, y: inSample.fitted || data.fitted || [], mode: 'lines', name: 'In-Sample Fit', line: { color: '#d5a345', width: 1.5, dash: 'dot' } }
          ];

          if (forecast.dates && forecast.mean) {
            pTraces.push(
              { x: forecast.dates, y: forecast.upper_95, mode: 'lines', name: '95% Upper', line: { width: 0 }, showlegend: false },
              { x: forecast.dates, y: forecast.lower_95, mode: 'lines', name: '95% CI', fill: 'tonexty', fillcolor: 'rgba(37, 99, 235, 0.15)', line: { width: 0 } },
              { x: forecast.dates, y: forecast.mean, mode: 'lines', name: 'Forecast', line: { color: '#ef4444', width: 2 } }
            );
          }
          Plotly.newPlot(pId, pTraces, getPlotlyLayout('ARIMA Forecast & Fit', 'Date', 'Price / Level'), { responsive: true, displayModeBar: false });

          const acfObj = res.acf_pacf;
          if (acfObj && acfObj.lags) {
            const sTraces = [
              { x: acfObj.lags, y: acfObj.acf, type: 'bar', name: 'ACF', marker: { color: '#3b82f6' } },
              { x: acfObj.lags, y: acfObj.pacf, type: 'bar', name: 'PACF', marker: { color: '#10b981' } },
              { x: [0, Math.max(...acfObj.lags)], y: [acfObj.confidence_bound, acfObj.confidence_bound], mode: 'lines', line: { color: '#ef4444', dash: 'dash' }, name: '95% Sig' },
              { x: [0, Math.max(...acfObj.lags)], y: [-acfObj.confidence_bound, -acfObj.confidence_bound], mode: 'lines', line: { color: '#ef4444', dash: 'dash' }, showlegend: false }
            ];
            Plotly.newPlot(sId, sTraces, getPlotlyLayout('Residual Autocorrelation (ACF / PACF)', 'Lag', 'Autocorrelation'), { responsive: true, displayModeBar: false });
          }
          break;
        }

        case 'garch': {
          const series = res.series || {};
          if (series.conditional_volatility) {
            const pTraces = [
              { x: dates, y: series.conditional_volatility, mode: 'lines', name: 'Conditional Vol (σ)', line: { color: '#f59e0b', width: 2 } },
              { x: dates, y: series.annualized_volatility, mode: 'lines', name: 'Annualized Vol', line: { color: '#38bdf8', width: 1.5, dash: 'dot' } }
            ];
            Plotly.newPlot(pId, pTraces, getPlotlyLayout('GARCH Conditional & Annualized Volatility', 'Date', 'Volatility'), { responsive: true, displayModeBar: false });
          }

          const qq = res.qq_points;
          if (qq && qq.theoretical) {
            const sTraces = [
              { x: qq.theoretical, y: qq.sample, mode: 'markers', name: 'Std Residuals', marker: { color: '#8b5cf6', size: 5 } },
              { x: [-3, 3], y: [-3, 3], mode: 'lines', name: 'Normal Ref (45°)', line: { color: '#ef4444', dash: 'dash' } }
            ];
            Plotly.newPlot(sId, sTraces, getPlotlyLayout('Standardized Residuals Q-Q Plot', 'Theoretical Quantiles', 'Empirical Quantiles'), { responsive: true, displayModeBar: false });
          }
          break;
        }

        case 'cointegration':
        case 'coint': {
          const series = res.series || {};
          if (series.spread) {
            const meanVal = res.trading_bands?.mean || 0;
            const upper2 = res.trading_bands?.upper_2s || 2.0;
            const lower2 = res.trading_bands?.lower_2s || -2.0;

            const pTraces = [
              { x: series.dates || dates, y: series.spread, mode: 'lines', name: 'Cointegration Spread', line: { color: '#2563eb', width: 2 } },
              { x: series.dates || dates, y: (series.spread || []).map(() => meanVal), mode: 'lines', name: 'Mean (μ)', line: { color: '#d5a345', dash: 'dash' } }
            ];
            Plotly.newPlot(pId, pTraces, getPlotlyLayout('Cointegration Residual Spread (Y - β·X)', 'Date', 'Spread Level'), { responsive: true, displayModeBar: false });

            const sTraces = [
              { x: series.dates || dates, y: series.z_score || [], mode: 'lines', name: 'Z-Score Signal', line: { color: '#38bdf8', width: 1.5 } },
              { x: series.dates || dates, y: (series.z_score || []).map(() => upper2), mode: 'lines', name: '+2.0σ Upper', line: { color: '#ef4444', dash: 'dash' } },
              { x: series.dates || dates, y: (series.z_score || []).map(() => lower2), mode: 'lines', name: '-2.0σ Lower', line: { color: '#ef4444', dash: 'dash' }, showlegend: false },
              { x: series.dates || dates, y: (series.z_score || []).map(() => 0), mode: 'lines', name: 'Zero Line', line: { color: 'rgba(255,255,255,0.3)', dash: 'dot' }, showlegend: false }
            ];
            Plotly.newPlot(sId, sTraces, getPlotlyLayout('Spread Z-Score & Trading Bands (±2σ)', 'Date', 'Z-Score'), { responsive: true, displayModeBar: false });
          }
          break;
        }

        case 'mean_reversion':
        case 'mean_rev': {
          const series = res.series || {};
          const ou = res.ornstein_uhlenbeck || {};
          if (series.spread || series.dates) {
            const spr = series.spread || [];
            const muVal = ou.mu || 0;
            const pTraces = [
              { x: series.dates || dates, y: spr, mode: 'lines', name: 'Spread / Series', line: { color: '#10b981', width: 2 } },
              { x: series.dates || dates, y: spr.map(() => muVal), mode: 'lines', name: 'OU Mean (μ)', line: { color: '#d5a345', dash: 'dash' } }
            ];
            Plotly.newPlot(pId, pTraces, getPlotlyLayout('Price / Spread vs Ornstein-Uhlenbeck Equilibrium', 'Date', 'Level'), { responsive: true, displayModeBar: false });

            const zArr = series.z_score || [];
            const entryZ = 2.0;
            const sTraces = [
              { x: series.dates || dates, y: zArr, mode: 'lines', name: 'Z-Score Signal', line: { color: '#38bdf8', width: 1.5 } },
              { x: series.dates || dates, y: zArr.map(() => entryZ), mode: 'lines', name: 'Entry (+2σ)', line: { color: '#ef4444', dash: 'dash' } },
              { x: series.dates || dates, y: zArr.map(() => -entryZ), mode: 'lines', name: 'Entry (-2σ)', line: { color: '#ef4444', dash: 'dash' }, showlegend: false },
              { x: series.dates || dates, y: zArr.map(() => 0), mode: 'lines', name: 'Mean (0)', line: { color: '#10b981', dash: 'dot' } }
            ];
            Plotly.newPlot(sId, sTraces, getPlotlyLayout('Rolling Z-Score & Reversion Thresholds', 'Date', 'Z-Score'), { responsive: true, displayModeBar: false });
          }
          break;
        }

        case 'regression': {
          const inSample = res.in_sample || {};
          if (inSample.actual && inSample.fitted) {
            const pTraces = [
              { x: inSample.dates || dates, y: inSample.actual, mode: 'lines', name: 'Actual Y', line: { color: '#38bdf8', width: 2 } },
              { x: inSample.dates || dates, y: inSample.fitted, mode: 'lines', name: 'Fitted Ŷ', line: { color: '#f59e0b', width: 2, dash: 'dot' } }
            ];
            Plotly.newPlot(pId, pTraces, getPlotlyLayout('Actual Y vs Model Fitted Ŷ Overlay', 'Date', 'Value'), { responsive: true, displayModeBar: false });

            const sTraces = [
              { x: inSample.fitted, y: inSample.residuals, mode: 'markers', name: 'Residuals', marker: { color: '#6366f1', size: 6 } },
              { x: [Math.min(...inSample.fitted), Math.max(...inSample.fitted)], y: [0, 0], mode: 'lines', name: 'Zero Line', line: { color: '#ef4444', dash: 'dash' } }
            ];
            Plotly.newPlot(sId, sTraces, getPlotlyLayout('Residuals vs Fitted Values', 'Fitted Ŷ', 'Residuals e'), { responsive: true, displayModeBar: false });
          }
          break;
        }

        case 'pca': {
          const scree = res.scree_data || {};
          if (scree.components && scree.variance_explained) {
            const pTraces = [
              { x: scree.components, y: scree.variance_explained.map(v => v * 100), type: 'bar', name: 'Variance (%)', marker: { color: '#0ea5e9' } },
              { x: scree.components, y: (scree.cumulative_variance || []).map(v => v * 100), mode: 'lines+markers', name: 'Cumulative (%)', line: { color: '#10b981', width: 2 } }
            ];
            Plotly.newPlot(pId, pTraces, getPlotlyLayout('PCA Scree Plot & Cumulative Variance', 'Component', 'Variance (%)'), { responsive: true, displayModeBar: false });
          }

          const loadings = res.loadings_matrix || {};
          const pc1 = loadings['PC1'] || loadings['0'] || {};
          const tickers = Object.keys(pc1);
          const vals = Object.values(pc1);
          if (tickers.length > 0) {
            const sTraces = [{
              x: tickers,
              y: vals,
              type: 'bar',
              name: 'PC1 Factor Loadings',
              marker: { color: '#8b5cf6' }
            }];
            Plotly.newPlot(sId, sTraces, getPlotlyLayout('PC1 Factor Loadings Across Universe', 'Ticker', 'Loading Weight'), { responsive: true, displayModeBar: false });
          }
          break;
        }
      }
    },

    // Inter-Tab Linked Workflows
    exportSpreadToMeanReversion() {
      const result = this.state.lastResult;
      if (!result || !result.spread || result.spread.length === 0) {
        notify('No active cointegration spread available to export. Run Cointegration analysis first.', 'warning');
        return;
      }

      this.state.workflowExports.exportedSpread = {
        dates: result.x,
        values: result.spread,
        z_score: result.z_score,
        hedge_ratios: result.hedge_ratios
      };

      const mrSourceSelect = document.getElementById('mr-source-select');
      if (mrSourceSelect) {
        let opt = mrSourceSelect.querySelector('option[value="coint_spread"]');
        if (!opt) {
          opt = document.createElement('option');
          opt.value = 'coint_spread';
          opt.textContent = `Exported Spread (${result.dependent} vs ${(result.regressors || []).join(',')})`;
          mrSourceSelect.appendChild(opt);
        }
        mrSourceSelect.value = 'coint_spread';
        this.state.models.meanReversion.source = 'coint_spread';
      }

      // Switch tab focus to Mean Reversion
      const mrTab = document.querySelector('#ts-tabs .tab[data-ts="mean_reversion"]') || document.querySelector('#ts-tabs .tab[data-ts-tab="mean_rev"]');
      if (mrTab) mrTab.click();

      notify('Cointegration spread successfully exported to Mean Reversion tab.', 'success');
    },

    useComponentsAsRegressors() {
      const result = this.state.lastResult;
      if (!result || !result.component_scores || Object.keys(result.component_scores).length === 0) {
        notify('No PCA factor component series available to export. Run PCA analysis first.', 'warning');
        return;
      }

      this.state.workflowExports.pcaComponents = {
        dates: result.x,
        components: result.component_scores
      };

      const regXSelect = document.getElementById('reg-x-select');
      if (regXSelect) {
        Object.keys(result.component_scores).forEach(pcName => {
          let opt = regXSelect.querySelector(`option[value="${pcName}"]`);
          if (!opt) {
            opt = document.createElement('option');
            opt.value = pcName;
            opt.textContent = `${pcName} (PCA Factor)`;
            regXSelect.appendChild(opt);
          }
          opt.selected = true;
        });
      }

      // Switch tab focus to Regression
      const regTab = document.querySelector('#ts-tabs .tab[data-ts="regression"]') || document.querySelector('#ts-tabs .tab[data-ts-tab="regression"]');
      if (regTab) regTab.click();

      notify('PCA principal components loaded into Regression tab as regressors.', 'success');
    },

    // Debounced ResizeObserver Listener
    initResizeListeners() {
      const chartSelectors = [
        '#ts-chart-arima-primary', '#ts-chart-arima-secondary',
        '#ts-chart-garch-primary', '#ts-chart-garch-secondary',
        '#ts-chart-coint-primary', '#ts-chart-coint-secondary',
        '#ts-chart-mr-primary', '#ts-chart-mr-secondary',
        '#ts-chart-reg-primary', '#ts-chart-reg-secondary',
        '#ts-chart-pca-primary', '#ts-chart-pca-secondary',
        '#ts-primary-chart', '#ts-secondary-chart', '#ts-chart'
      ];

      const resizeCharts = debounce(() => {
        if (typeof window.Plotly === 'undefined') return;
        chartSelectors.forEach(sel => {
          const el = document.querySelector(sel);
          if (el && el.classList.contains('js-plotly-plot')) {
            window.Plotly.Plots.resize(el);
          }
        });
      }, 150);

      window.addEventListener('resize', resizeCharts);

      if (window.ResizeObserver) {
        const ro = new ResizeObserver(resizeCharts);
        chartSelectors.forEach(sel => {
          const el = document.querySelector(sel);
          if (el) ro.observe(el);
        });
      }
    },

    // DOM Event Binding & Initialization
    init() {
      // 1. Tab Switcher Listener
      const tabs = document.querySelectorAll('#ts-tabs .tab');
      tabs.forEach(tab => {
        tab.addEventListener('click', (e) => {
          tabs.forEach(t => t.classList.remove('active'));
          tab.classList.add('active');

          const rawTab = tab.dataset.tsTab || tab.dataset.ts;
          let modelKey = rawTab;
          if (rawTab === 'coint' || rawTab === 'cointegration') modelKey = 'cointegration';
          else if (rawTab === 'mean_rev' || rawTab === 'mean_reversion') modelKey = 'mean_reversion';
          this.state.activeTab = modelKey;

          // Toggle pane visibility
          document.querySelectorAll('.ts-tab-pane').forEach(pane => pane.classList.remove('active'));
          const targetPane = document.getElementById(`pane-ts-${rawTab}`) ||
                             document.getElementById(`pane-ts-${modelKey}`) ||
                             document.getElementById(`pane-ts-${modelKey === 'cointegration' ? 'coint' : modelKey === 'mean_reversion' ? 'mean_rev' : modelKey}`);
          if (targetPane) targetPane.classList.add('active');

          this.updateRequirementsBanners();
        });
      });

      // 2. Multi-Symbol Add Listener
      const addBtn = document.getElementById('ts-add-symbol-btn');
      const addInput = document.getElementById('ts-universe-input');
      if (addBtn && addInput) {
        addBtn.addEventListener('click', () => {
          const raw = addInput.value;
          if (raw) {
            raw.split(',').forEach(sym => this.addUniverseSymbol(sym.trim()));
            addInput.value = '';
          }
        });
      }

      // Primary select change listener
      const primarySelect = document.getElementById('ts-primary-select');
      if (primarySelect) {
        primarySelect.addEventListener('change', () => {
          this.setPrimarySymbol(primarySelect.value);
        });
      }

      // 3. Date Range Change Listeners
      const startDateEl = document.getElementById('ts-start-date');
      const endDateEl = document.getElementById('ts-end-date');

      [startDateEl, endDateEl].forEach(el => {
        if (el) {
          el.addEventListener('change', () => {
            this.alignUniverseData();
          });
        }
      });

      const transformSel = document.getElementById('ts-transform-select');

      // Transformation <-> ARIMA d auto-sync to prevent over-differencing
      if (transformSel) {
        transformSel.addEventListener('change', () => this.syncDiffOrderHint());
      }

      // 4. Mode Toggle Switches (Frequentist vs Bayesian)
      const modeButtons = document.querySelectorAll('.toggle-btn[data-mode]');
      modeButtons.forEach(btn => {
        btn.addEventListener('click', (e) => {
          const parentGroup = btn.closest('.toggle-switch-group');
          if (parentGroup) {
            parentGroup.querySelectorAll('.toggle-btn').forEach(b => b.classList.remove('active'));
          }
          btn.classList.add('active');
          this.state.executionMode = btn.dataset.mode || 'frequentist';

          // Show/Hide Bayesian MCMC Config Panels
          const isBayesian = this.state.executionMode === 'bayesian';
          document.querySelectorAll('.mcmc-config-panel').forEach(p => {
            p.classList.toggle('hidden', !isBayesian);
          });
        });
      });

      // 5. Model-Specific Action Buttons & Global Fallbacks
      document.querySelectorAll('.btn-run-model').forEach(btn => {
        btn.addEventListener('click', () => this.runActiveTabDiagnostics());
      });

      const runBtn = document.getElementById('run-ts-diagnostics') || document.getElementById('run-ts');
      if (runBtn) {
        runBtn.addEventListener('click', () => this.runActiveTabDiagnostics());
      }

      const exportSpreadBtn = document.getElementById('btn-export-spread-mr') || document.getElementById('ts-btn-export-spread');
      if (exportSpreadBtn) {
        exportSpreadBtn.addEventListener('click', () => this.exportSpreadToMeanReversion());
      }

      const usePcaBtn = document.getElementById('btn-use-pca-regressors') || document.getElementById('ts-btn-use-pca-regressors');
      if (usePcaBtn) {
        usePcaBtn.addEventListener('click', () => this.useComponentsAsRegressors());
      }

      // Initial Setup & First Diagnostics Pass
      this.renderUniverseUI();
      this.syncDiffOrderHint();
      this.initResizeListeners();

      // Auto-load initial universe OHLCV (diagnostics run only on user action)
      Promise.all(this.state.universe.map(sym => this.loadSymbolOHLCV(sym)))
        .then(() => {
          this.alignUniverseData();
        })
        .catch(err => {
          console.warn('Initial universe load partial warning:', err);
          this.alignUniverseData();
        });
    }
  };

  // Expose QuantTimeSeries to Global Scope
  window.QuantTimeSeries = QuantTimeSeries;

  // Initialize on DOM Ready
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => QuantTimeSeries.init());
  } else {
    QuantTimeSeries.init();
  }

})();
