/**
 * News terminal controller (filters, feed rendering, scroll sentinel).
 */
let _newsAssetFilter = localStorage.getItem('newsAssetFilter') || 'all';
let _newsRegionFilter = localStorage.getItem('newsRegionFilter') || 'all';
let _newsSentimentFilter = localStorage.getItem('newsSentimentFilter') || 'all';
let _newsCache = [];
let _newsOffset = 0;
const _NEWS_PAGE_SIZE = 50;
let _newsHasMore = true;
let _newsLoadingMore = false;
let _newsObserver = null;
let _newsRefreshTimer = null;
let _newsConfig = {
  enabled: true,
  display_limit: 250,
  ticker_limit: 50,
  ticker_display_count: 15,
  client_refresh_seconds: 60,
};

async function ensureNewsConfig() {
  try {
    const res = await fetch('/api/news/config');
    if (!res.ok) return _newsConfig;
    const data = await res.json();
    _newsConfig = {
      enabled: data.enabled !== false,
      global_enabled: data.global_enabled !== false,
      plan_enabled: data.plan_enabled !== false,
      plan: data.plan || 'free',
      display_limit: Number(data.display_limit) || 250,
      ticker_limit: Number(data.ticker_limit) || 50,
      ticker_display_count: Number(data.ticker_display_count) || 15,
      client_refresh_seconds: Number(data.client_refresh_seconds) || 60,
    };
    _restartNewsRefreshTimer();
  } catch (_) { /* keep defaults */ }
  return _newsConfig;
}

function _restartNewsRefreshTimer() {
  if (_newsRefreshTimer) {
    clearInterval(_newsRefreshTimer);
    _newsRefreshTimer = null;
  }
  const seconds = Math.max(30, Number(_newsConfig.client_refresh_seconds) || 60);
  _newsRefreshTimer = setInterval(() => {
    const activeBtn = document.querySelector('.nav-btn.active');
    if (activeBtn && activeBtn.dataset.screen === 'news') {
      loadNews(true); // Smooth background update without skeleton/flicker
    }
  }, seconds * 1000);
}

function _createNewsRow(a, isNew = false) {
  const cls = (a.asset_class || 'other').toLowerCase();
  const time = _newsRelativeTime(a.extracted_at);
  const isRecent = time === 'Just now' || time.endsWith('m ago');
  const liveDot = isRecent ? '<span class="news-live-dot"></span>' : '';

  const row = document.createElement('div');
  row.className = `news-row asset-${cls}${isNew ? ' new-article' : ''}`;
  row.dataset.link = a.link;
  row.innerHTML = `
    <div class="news-row-content">
      <h3 class="news-title">
        <a href="${_escHtml(a.link)}" target="_blank" rel="noopener noreferrer">${_escHtml(a.title)}</a>
      </h3>
    </div>
    <div class="news-row-meta">
      <span class="news-tag tag-${cls}">${_escHtml(a.asset_class || 'OTHER')}</span>
      <span class="news-region">${_escHtml(a.region || 'GLOBAL')}</span>
      <span class="news-time">${liveDot}${time}</span>
    </div>`;
  return row;
}

function _attachNewsSentinel(grid) {
  _detachNewsSentinel();
  if (!_newsHasMore) return;

  let sentinel = document.getElementById('news-scroll-sentinel');
  if (!sentinel) {
    sentinel = document.createElement('div');
    sentinel.id = 'news-scroll-sentinel';
    sentinel.className = 'news-loading-sentinel';
    sentinel.innerHTML = '<span class="stat-dot dot-equities"></span><span>Loading more news...</span>';
  }
  grid.appendChild(sentinel);

  if ('IntersectionObserver' in window) {
    _newsObserver = new IntersectionObserver((entries) => {
      if (entries[0] && entries[0].isIntersecting && _newsHasMore && !_newsLoadingMore) {
        loadMoreNews();
      }
    }, { rootMargin: '300px' });
    _newsObserver.observe(sentinel);
  }
}

function _detachNewsSentinel() {
  if (_newsObserver) {
    _newsObserver.disconnect();
    _newsObserver = null;
  }
  const sentinel = document.getElementById('news-scroll-sentinel');
  if (sentinel) sentinel.remove();
}

async function loadNews(isBackground = false) {
  const grid = document.getElementById('news-list');
  const empty = document.getElementById('news-empty-state');
  if (!grid) return;

  await ensureNewsConfig();
  if (!_newsConfig.enabled) {
    grid.innerHTML = '';
    empty.hidden = false;
    const msg = _newsConfig.global_enabled === false
      ? 'News is currently disabled by the administrator.'
      : 'News is not included in your current plan. Upgrade to unlock access.';
    empty.querySelector('p').textContent = msg;
    _detachNewsSentinel();
    return;
  }

  const displayLimit = Math.max(1, Number(_newsConfig.display_limit) || 250);
  const tickerLimit = Math.max(1, Number(_newsConfig.ticker_limit) || 50);

  let url = `/api/news?limit=${_NEWS_PAGE_SIZE}&offset=0`;
  if (_newsAssetFilter !== 'all') url += `&asset_class=${encodeURIComponent(_newsAssetFilter.toUpperCase())}`;
  if (_newsRegionFilter !== 'all') url += `&region=${encodeURIComponent(_newsRegionFilter.toUpperCase())}`;
  if (_newsSentimentFilter !== 'all') url += `&sentiment=${encodeURIComponent(_newsSentimentFilter.toUpperCase())}`;

  if (!isBackground) {
    _newsOffset = 0;
    _newsHasMore = true;
    _newsLoadingMore = false;
    _detachNewsSentinel();

    // Restore persisted filter UI state
    document.querySelectorAll('.asset-filters .filter-btn').forEach(b => {
      b.classList.toggle('active', b.dataset.asset === _newsAssetFilter);
    });
    const regionSel = document.getElementById('news-region-select');
    if (regionSel) regionSel.value = _newsRegionFilter;
    const sentimentSel = document.getElementById('news-sentiment-select');
    if (sentimentSel) sentimentSel.value = _newsSentimentFilter;

    // Show skeleton loading on first load / filter switch
    grid.innerHTML = Array.from({ length: 8 }, () => `
      <div class="news-row skeleton-row">
        <div style="flex:1;display:flex;flex-direction:column;gap:6px;min-width:0;">
          <div class="skeleton-bar" style="height:11px;width:60%;"></div>
          <div class="skeleton-bar" style="height:22px;width:95%;"></div>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-shrink:0;">
          <div class="skeleton-bar" style="height:13px;width:55px;border-radius:4px;"></div>
          <div class="skeleton-bar" style="height:13px;width:55px;border-radius:4px;"></div>
          <div class="skeleton-bar" style="height:13px;width:30px;border-radius:3px;"></div>
          <div class="skeleton-bar" style="height:11px;width:38px;border-radius:4px;"></div>
        </div>
      </div>`).join('');
    empty.hidden = true;
  }

  try {
    const res = await fetch(url);
    if (res.status === 403) {
      grid.innerHTML = '';
      empty.hidden = false;
      let msg = 'News is not available.';
      try {
        const errBody = await res.json();
        if (errBody && errBody.key === 'news_enabled') {
          msg = 'News is not included in your current plan. Upgrade to unlock access.';
        } else if (errBody && errBody.error) {
          msg = errBody.error;
        }
      } catch (_) {}
      empty.querySelector('p').textContent = msg;
      _detachNewsSentinel();
      return;
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const freshArticles = await res.json();

    if (!isBackground) {
      _newsCache = freshArticles;
      _newsOffset = freshArticles.length;
      if (freshArticles.length < _NEWS_PAGE_SIZE || _newsOffset >= displayLimit) {
        _newsHasMore = false;
      }
      _renderNewsGrid(_newsCache, false);
    } else {
      // Smooth background merge
      const existingLinks = new Set(_newsCache.map(a => a.link));
      const newArticles = freshArticles.filter(a => !existingLinks.has(a.link));

      if (newArticles.length > 0) {
        _newsCache = [...newArticles, ..._newsCache];
        _newsOffset += newArticles.length;

        const firstChild = grid.firstElementChild;
        newArticles.slice().reverse().forEach(a => {
          const row = _createNewsRow(a, true);
          if (firstChild) {
            grid.insertBefore(row, firstChild);
          } else {
            grid.appendChild(row);
          }
        });
      }

      // Refresh relative timestamps of existing DOM items
      grid.querySelectorAll('.news-row:not(.skeleton-row)').forEach(row => {
        const link = row.dataset.link;
        if (link) {
          const article = _newsCache.find(a => a.link === link);
          if (article) {
            const timeEl = row.querySelector('.news-time');
            if (timeEl) {
              const time = _newsRelativeTime(article.extracted_at);
              const isRecent = time === 'Just now' || time.endsWith('m ago');
              timeEl.innerHTML = (isRecent ? '<span class="news-live-dot"></span>' : '') + time;
            }
          }
        }
      });
    }

    // Refresh ticker tape
    try {
      const tickerRes = await fetch(`/api/news?limit=${tickerLimit}`);
      if (tickerRes.ok) {
        const tickerArticles = await tickerRes.json();
        _renderNewsTicker(tickerArticles);
      }
    } catch (tickerErr) {
      console.error('Ticker fetch error:', tickerErr);
    }
  } catch (err) {
    console.error('News fetch error:', err);
    if (!isBackground) {
      grid.innerHTML = '';
      empty.hidden = false;
      empty.querySelector('p').textContent = 'Error loading news. Please try again.';
      _detachNewsSentinel();
    }
  }
}

async function loadMoreNews() {
  if (!_newsHasMore || _newsLoadingMore || !_newsConfig.enabled) return;
  const grid = document.getElementById('news-list');
  if (!grid) return;

  const displayLimit = Math.max(1, Number(_newsConfig.display_limit) || 250);
  const remaining = displayLimit - _newsOffset;
  if (remaining <= 0) {
    _newsHasMore = false;
    _detachNewsSentinel();
    return;
  }

  _newsLoadingMore = true;
  const fetchLimit = Math.min(_NEWS_PAGE_SIZE, remaining);

  let url = `/api/news?limit=${fetchLimit}&offset=${_newsOffset}`;
  if (_newsAssetFilter !== 'all') url += `&asset_class=${encodeURIComponent(_newsAssetFilter.toUpperCase())}`;
  if (_newsRegionFilter !== 'all') url += `&region=${encodeURIComponent(_newsRegionFilter.toUpperCase())}`;
  if (_newsSentimentFilter !== 'all') url += `&sentiment=${encodeURIComponent(_newsSentimentFilter.toUpperCase())}`;

  try {
    const res = await fetch(url);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const moreArticles = await res.json();

    if (moreArticles.length === 0) {
      _newsHasMore = false;
      _detachNewsSentinel();
    } else {
      const existingLinks = new Set(_newsCache.map(a => a.link));
      const uniqueMore = moreArticles.filter(a => !existingLinks.has(a.link));

      _newsCache.push(...uniqueMore);
      _newsOffset += moreArticles.length;

      const sentinel = document.getElementById('news-scroll-sentinel');
      uniqueMore.forEach(a => {
        const row = _createNewsRow(a, false);
        if (sentinel) {
          grid.insertBefore(row, sentinel);
        } else {
          grid.appendChild(row);
        }
      });

      if (moreArticles.length < fetchLimit || _newsOffset >= displayLimit) {
        _newsHasMore = false;
        _detachNewsSentinel();
      }
    }
  } catch (err) {
    console.error('Load more news error:', err);
  } finally {
    _newsLoadingMore = false;
  }
}

function _renderNewsGrid(articles, append = false) {
  const grid = document.getElementById('news-list');
  const empty = document.getElementById('news-empty-state');
  if (!grid) return;

  if (!append) {
    grid.innerHTML = '';
  }

  if (!articles || articles.length === 0) {
    if (!append) {
      empty.hidden = false;
      empty.querySelector('p').textContent = 'No recent news found matching the selected filters.';
      _detachNewsSentinel();
    }
    return;
  }
  empty.hidden = true;

  const fragment = document.createDocumentFragment();
  articles.forEach(a => {
    fragment.appendChild(_createNewsRow(a, false));
  });
  grid.appendChild(fragment);

  _attachNewsSentinel(grid);
}

// News ticker tape populator
function _renderNewsTicker(articles) {
  const track = document.getElementById('news-ticker-track');
  if (!track) return;

  if (!articles || articles.length === 0) {
    track.innerHTML = '<span class="ticker-item" style="border-right:none;">No active breaking headlines</span>';
    return;
  }

  const tickerCount = Math.max(1, Number(_newsConfig.ticker_display_count) || 15);
  const items = articles.slice(0, tickerCount);
  const contentHtml = items.map(a => {
    const cls = (a.asset_class || 'other').toLowerCase();
    const time = _newsRelativeTime(a.extracted_at);
    return `
      <a class="ticker-item" href="${_escHtml(a.link)}" target="_blank" rel="noopener noreferrer">
        <span class="stat-dot dot-${cls}"></span>
        <span class="ticker-text">${_escHtml(a.title)}</span>
        <span class="ticker-time">(${time})</span>
      </a>
    `;
  }).join('');

  track.innerHTML = contentHtml + contentHtml;
}

function _newsRelativeTime(utcStr) {
  if (!utcStr) return '';
  const p = utcStr.split(/[- :]/);
  const d = new Date(Date.UTC(+p[0], p[1] - 1, +p[2], +p[3], +p[4], +p[5]));
  const ms = Date.now() - d.getTime();
  const mins = Math.floor(ms / 60000);
  if (mins < 1) return 'Just now';
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  if (hrs < 24) return `${hrs}h ago`;
  return `${Math.floor(hrs / 24)}d ago`;
}

function _escHtml(s) {
  if (!s) return '';
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;').replace(/'/g, '&#039;');
}

// News filter bindings & auto refresh
(function _initNewsFilters() {
  document.querySelectorAll('.asset-filters .filter-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      document.querySelectorAll('.asset-filters .filter-btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      _newsAssetFilter = btn.dataset.asset;
      localStorage.setItem('newsAssetFilter', _newsAssetFilter);
      loadNews(false);
    });
  });

  const regionSel = document.getElementById('news-region-select');
  if (regionSel) {
    regionSel.addEventListener('change', e => {
      _newsRegionFilter = e.target.value;
      localStorage.setItem('newsRegionFilter', _newsRegionFilter);
      loadNews(false);
    });
  }

  const sentimentSel = document.getElementById('news-sentiment-select');
  if (sentimentSel) {
    sentimentSel.addEventListener('change', e => {
      _newsSentimentFilter = e.target.value;
      localStorage.setItem('newsSentimentFilter', _newsSentimentFilter);
      loadNews(false);
    });
  }

  ensureNewsConfig().then(() => _restartNewsRefreshTimer());
})();

// Namespace facade (imperative API for other modules/tests).
window.QN = window.QN || {};
QN.news = {
  load: loadNews,
  loadMore: loadMoreNews,
  ensureConfig: ensureNewsConfig,
  refreshTimer: _restartNewsRefreshTimer,
  config: () => _newsConfig,
};
