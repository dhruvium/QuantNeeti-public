/**
 * Quant Neeti — shared front-end utilities.
 *
 * Loaded first on every page that needs them (index.html, a plain `defer` tag —
 * deferred scripts execute in document order, so everything here exists before
 * the first consumer's code runs).
 *
 * These helpers used to be declared in several files at once. Two of those were
 * genuinely harmful: app.js and strategies.js each declared a *global*
 * `escapeHtml`, so on index.html the later script silently overwrote the
 * earlier one and app.js's own DOM-based version never ran. One definition,
 * in one place, is the fix — `tests/test_js_globals.py` fails the build if a
 * second one comes back.
 *
 * The pages that load exactly one application script (admin.html → admin.js,
 * kb.html → kb.js) keep a module-local copy of the one helper they need.
 * Sharing it would cost those pages an extra request to save five lines, and a
 * copy on a page with no other script cannot collide with anything.
 *
 * The IIFE is load-bearing, not decoration: it is what stops these names from
 * becoming globals a third time. The export block at the bottom is the whole
 * contract.
 */
(function () {
  'use strict';

  // Format a number with a fixed number of decimal places.
  // Returns '-' for null / undefined / NaN so callers never render "NaN".
  function fmt(x, d = 2) {
    if (x === null || x === undefined || isNaN(x)) return '-';
    return Number(x).toLocaleString(undefined, {
      minimumFractionDigits: d,
      maximumFractionDigits: d
    });
  }

  // Debounce a function call (leading calls are cancelled until wait ms of quiet).
  function debounce(fn, wait = 350) {
    let timeoutId;
    return (...args) => {
      clearTimeout(timeoutId);
      timeoutId = setTimeout(() => fn(...args), wait);
    };
  }

  // Escape a value for interpolation into HTML — text content or attribute
  // value. Quotes are escaped as well as the tag characters because the
  // attribute callers (data-*, title, aria-label) need them; in text content an
  // escaped quote renders identically to a literal one, so one function serves
  // both contexts. Null/undefined become '' rather than the string "null".
  function escapeHtml(value) {
    if (value === null || value === undefined) return '';
    return String(value)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#039;');
  }

  // public surface
  // The complete set of names other scripts on the page may use. Assigned to
  // window because they are called both as bare identifiers and as `window.fmt`.
  Object.assign(window, { fmt, debounce, escapeHtml });
})();