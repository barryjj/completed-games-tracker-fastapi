// Cover image fallback: when a cover image fails to load (Steam's CDN often
// 404s DLC header/cover URLs), try the parent game's URL if one was provided
// via data-fallback. If THAT also fails, remove the cover element entirely
// (so a sibling placeholder div can take over its space — see library_card.html).
// Exposed as a global because inline onerror handlers (templated) call it.
//
// The element removed on terminal failure depends on context:
//   - If [data-cover-fallback-container] is set (e.g. ".cgt-library-card__cover"),
//     we remove the closest matching ancestor. Lets grid cards collapse to
//     their placeholder.
//   - Otherwise we hide the immediate parent (detail-pane behavior).
//   - List rows swap in an empty picture (cgtRowThumbGone).
// Collapse the .cgt-detail-hero block only when every img inside it has been
// hidden. Called after either the hero or the logo fails — each one hides
// itself first, then calls this to decide whether the whole block goes away.
// This lets the logo remain visible over a dark background when the hero
// fails, and vice-versa. Both failing → nothing left to show → collapse.
window.cgtHeroBlockCheck = function(img) {
  var block = img.closest('.cgt-detail-hero');
  if (!block) return;
  var hasVisible = false;
  block.querySelectorAll('img').forEach(function(i) {
    if (i.style.display !== 'none') hasVisible = true;
  });
  if (!hasVisible) block.style.display = 'none';
};

// Detail-pane hero image failure handler. Mirrors cgtCoverFallback's fallback
// logic (try data-fallback URL first), but on terminal failure hides only the
// hero img rather than removing the whole block — so a logo overlay can still
// show. Block is collapsed via cgtHeroBlockCheck only when both are gone.
// If data-cgt-entry-id is set and cgtAutoFetchHero is registered (library
// page), fires a background SGDB hero fetch just like logos do.
window.cgtHeroFailed = function(img) {
  var fb = img.dataset.fallback;
  if (fb && img.src !== fb) {
    img.src = fb;
    img.dataset.fallback = '';
    return;
  }
  img.style.display = 'none';
  window.cgtHeroBlockCheck(img);
  if (typeof window.cgtAutoFetchHero === 'function') {
    var entryId = img.dataset.cgtEntryId;
    if (entryId && img.dataset.cgtFreshOpen) window.cgtAutoFetchHero(img, parseInt(entryId, 10));
  }
};

// Auto-fetch hero: called from cgtHeroFailed when the hero img 404s on a
// fresh pane open. POSTs to SGDB, stores the result, updates img.src in-place.
window.cgtAutoFetchHero = function(img, entryId) {
  img.onerror = null;
  fetch('/library/entries/' + entryId + '/auto-fetch-hero', {method: 'POST'})
    .then(function(r) {
      if (r.ok && r.status === 200) {
        return r.json().then(function(data) {
          if (data.url) {
            img.style.display = '';
            var block = img.closest('.cgt-detail-hero');
            if (block) block.style.display = '';
            img.src = data.url;
          }
        });
      }
    })
    .catch(function() { /* silent */ });
};

// Auto-fetch logo: called from onerror on the hero logo img when it 404s.
// If the img has data-cgt-logo-reload-url/target set, reloads the pane after
// storing the logo so it renders cleanly. Otherwise updates img.src in-place.
window.cgtAutoFetchLogo = function(img, entryId) {
  img.onerror = null;
  var reloadUrl = img.dataset.cgtLogoReloadUrl;
  var reloadTarget = img.dataset.cgtLogoReloadTarget;
  fetch('/library/entries/' + entryId + '/auto-fetch-logo', {method: 'POST'})
    .then(function(r) {
      if (r.ok && r.status === 200) {
        return r.json().then(function(data) {
          if (data.url) {
            if (reloadUrl && reloadTarget) {
              htmx.ajax('GET', reloadUrl, {target: reloadTarget, swap: 'innerHTML'});
            } else {
              img.style.display = '';
              var block = img.closest('.cgt-detail-hero');
              if (block) block.style.display = '';
              img.src = data.url;
            }
          }
        });
      }
      // 204 = nothing found; leave img hidden
    })
    .catch(function() { /* silent — best-effort */ });
};

// List rows: an empty picture holds the place of one that's missing or won't
// load, so every row stays the same height. The image's first class names it.
window.cgtRowThumbGone = function(img) {
  var empty = document.createElement('span');
  empty.className = img.classList[0] + ' ' + img.classList[0] + '--empty';
  img.replaceWith(empty);
};
window.cgtRowThumbFound = function(empty, url) {
  var img = document.createElement('img');
  img.className = 'cgt-list-row-thumb';
  img.alt = '';
  img.onerror = function() { window.cgtRowThumbGone(img); };
  img.src = url;
  empty.replaceWith(img);
};

window.cgtCoverFallback = function(img) {
  var fb = img.dataset.fallback;
  if (fb && img.src !== fb) {
    img.src = fb;
    img.dataset.fallback = '';  // prevent loop if the parent also 404s
    return;
  }
  var containerSel = img.dataset.coverFallbackContainer;
  if (containerSel) {
    var container = img.closest(containerSel);
    if (container) { container.remove(); return; }
  }
  if (img.classList.contains('cgt-list-row-thumb')) {
    window.cgtRowThumbGone(img);
    return;
  }
  if (img.parentElement) img.parentElement.style.display = 'none';
};

// Toolbar drawer helpers (cgtToggleDrawer / cgtInitDrawer) live inline in
// base.html so they're defined before per-page inline scripts run — app.js
// is `defer`red and wouldn't be ready in time otherwise.

// Local-time helper: render any element with [data-utc] in the browser's
// locale. Re-run on HTMX swaps so refetched fragments (e.g. the Steam page's
// #steam-sync-status block after a sync finishes) don't show the raw UTC
// fallback text.
function cgtRenderLocalTimes(root) {
  (root || document).querySelectorAll('.local-time[data-utc]').forEach(function(el) {
    var d = new Date(el.dataset.utc + 'Z');
    // .local-time--short: "Sep 14, 6:35 PM" for the card meta lines, where
    // the year is noise. Still computed in the viewer's zone.
    el.textContent = el.classList.contains('local-time--short')
      ? d.toLocaleString(undefined, {month:'short', day:'numeric', hour:'numeric', minute:'2-digit'})
      : d.toLocaleString(undefined, {month:'long', day:'numeric', year:'numeric', hour:'numeric', minute:'2-digit'});
  });
}
cgtRenderLocalTimes();
document.addEventListener('htmx:afterSettle', function(e) {
  if (e.target instanceof Element) cgtRenderLocalTimes(e.target);
});

// Placeholder title fit: shrink font until the title fits within the
// placeholder box. Runs after page load and after library content swaps.
// Binary-searches between 8px and the CSS default size in ~8 iterations.
window.cgtFitPlaceholderTitles = function(root) {
  (root || document).querySelectorAll('.cgt-library-card__placeholder-title').forEach(function(title) {
    // Fitting is measured per element and never changes afterwards, so doing it
    // twice is pure cost -- and the cost is forced reflows, ~10 per title. The
    // scoping below cannot be relied on alone: htmx fires afterSettle on the
    // PARENT for an outerHTML swap, so "just the swapped node" can still resolve
    // to the whole container. This makes a full-container pass O(new) instead of
    // O(everything), whichever element the event hands us.
    if (title.dataset.cgtFitted) return;
    title.style.fontSize = '';
    var ph = title.closest('.cgt-library-card__placeholder');
    // Not measurable yet (never laid out, or in a hidden container). Leave it
    // UNMARKED so a later pass still gets it -- marking here would permanently
    // skip every card that happened not to be visible on its first pass.
    if (!ph || !ph.clientHeight) return;
    title.dataset.cgtFitted = '1';
    var cs = getComputedStyle(ph);
    var available = ph.clientHeight
      - parseFloat(cs.paddingTop)
      - parseFloat(cs.paddingBottom);
    // Subtract the platform line height if present
    var platform = ph.querySelector('.cgt-library-card__placeholder-platform');
    if (platform) available -= platform.offsetHeight + 4;
    if (title.scrollHeight <= available) return;
    var hi = parseFloat(getComputedStyle(title).fontSize);
    var lo = 8;
    for (var i = 0; i < 8; i++) {
      var mid = (hi + lo) / 2;
      title.style.fontSize = mid + 'px';
      if (title.scrollHeight > available) hi = mid; else lo = mid;
    }
    title.style.fontSize = lo + 'px';
  });
};
document.addEventListener('DOMContentLoaded', function() { window.cgtFitPlaceholderTitles(); });
// Fit ONLY what was swapped. This used to walk up to #library-content and refit
// the whole container on every swap inside it, which on a 15k-entry library is
// ~15,000 placeholders x ~10 forced reflows on the main thread -- the loop above
// interleaves a style write with a scrollHeight read on purpose, so each pass is
// a synchronous layout. One card redraw froze the UI outright.
//
// It stayed hidden because the card-redraw endpoint was returning 500, so htmx
// never swapped and this never fired on a detail-pane open; infinite scroll hit
// it on every appended page, which is why scrolling got heavier the further down
// you went. Newly swapped content is the only content whose titles can need
// refitting -- everything else was already fitted when it arrived.
document.addEventListener('htmx:afterSettle', function(e) {
  if (e.target.id === 'library-content' || e.target.closest('#library-content')) {
    window.cgtFitPlaceholderTitles(e.target);
  }
});

// Toast initialisation.
//
// Background: the server emits toasts via HTMX out-of-band swap into
// #toast-container. Bootstrap's .toast CSS hides any toast that doesn't have
// the .show class, so a toast inserted via HTMX won't appear until something
// calls Bootstrap.Toast.show() on it.
//
// We use a MutationObserver on #toast-container instead of listening for HTMX
// events (htmx:afterSettle etc.) because the observer fires regardless of
// which event HTMX dispatches for the swap — more robust to HTMX version
// quirks and OOB swap edge cases.
//
// Each toast also gets:
// - A 6s autohide via Bootstrap.Toast options
// - A 'hidden.bs.toast' listener that removes the element from the DOM so
//   the container doesn't accumulate stale toasts over a long session.
// Must produce the SAME markup as partials/_toast.html. All the styling —
// background, border, the 4px left accent — hangs off .toast-success /
// .toast-danger, so a toast built without those classes renders with no
// background at all: the transparent green one that didn't match anything.
// htmx drops non-2xx responses on the floor by default, including their OOB
// content. Sync kickoff answers 409 ("already running") and 422 (missing
// credentials) as OOB toasts, so without this the Tools cards' Sync buttons —
// which post with hx-swap="none" and no target — silently did nothing when
// rejected. Allow these two to swap so the toast is delivered; everything else
// keeps htmx's default error behaviour.
document.addEventListener('htmx:beforeSwap', function(evt) {
  var status = evt.detail.xhr && evt.detail.xhr.status;
  if (status === 409 || status === 422) {
    evt.detail.shouldSwap = true;
    evt.detail.isError = false;
  }
});

// ─── Rows leave on the click ───────────────────────────────────────────
// A review action (confirm, dismiss, delete, bulk ...) that takes a row out of
// the list marks its button data-cgt-hides="<selector for those rows>". The
// rows hide the moment the request goes out -- after any hx-confirm -- rather
// than when the answer comes back, and what happened is said in a toast.
// Waiting for the server and then swapping in a "done" line that retired
// itself two seconds later moved the table twice per click, with a pause
// between: a stutter, on every row.
//
// Success: the rows go for good (the server's own swap usually got there
// first). Failure: they come back and a toast says why -- except a 404, which
// means the row was already dealt with elsewhere, so it stays gone.
document.addEventListener('htmx:beforeRequest', function(evt) {
  var elt = evt.detail.elt;
  var sel = elt && elt.getAttribute && elt.getAttribute('data-cgt-hides');
  if (!sel) return;
  var rows = Array.prototype.slice.call(document.querySelectorAll(sel));
  rows.forEach(function(r) { r.hidden = true; });
  elt._cgtHidden = rows;
});

// An error body is a plain sentence for the toast, never markup for the row.
// Registered after the 409/422 listener above so it has the last word.
document.addEventListener('htmx:beforeSwap', function(evt) {
  var elt = evt.detail.requestConfig && evt.detail.requestConfig.elt;
  if (elt && elt._cgtHidden && evt.detail.xhr && evt.detail.xhr.status >= 400) {
    evt.detail.shouldSwap = false;
  }
});

document.addEventListener('htmx:afterRequest', function(evt) {
  var elt = evt.detail.elt;
  var rows = elt && elt._cgtHidden;
  if (!rows) return;
  elt._cgtHidden = null;
  var xhr = evt.detail.xhr;
  var status = xhr ? xhr.status : 0;
  if (status >= 200 && status < 400) {
    rows.forEach(function(r) { r.remove(); });
    return;
  }
  // The row endpoints answer errors with a bare sentence (a plain Response,
  // which sends no Content-Type), so anything that looks like markup is not one.
  // FastAPI's own errors are {"detail": "..."}; a 5xx body is never worth showing.
  var text = xhr && status < 500 ? (xhr.responseText || '').trim() : '';
  if (text.charAt(0) === '{') {
    try { text = JSON.parse(text).detail; } catch (e) { text = ''; }
    if (typeof text !== 'string') text = '';
  }
  if (text.charAt(0) === '<' || text.length > 200) text = '';
  if (status === 404) {
    rows.forEach(function(r) { r.remove(); });
    cgtToast(text || 'That row was already dealt with.', 'warning');
    return;
  }
  rows.forEach(function(r) { r.hidden = false; });
  cgtToast(text || (status ? 'That didn’t go through — the row is back.' : 'Couldn’t reach the app — the row is back.'), 'error');
});

// ─── Card-stack image windowing ────────────────────────────────────────
// Every card in a stack sits in the DOM at once and hidden ones use opacity: 0,
// not display: none — so the browser fetches and decodes EVERY image up front.
// loading="lazy" is no help either: the cards are absolutely positioned at the
// same spot, so all of them count as in-viewport. A PSN queue of 54 cards meant
// 102 SGDB heroes (~1920x620) decoded before the first one appeared.
//
// So images ship as data-src and are materialized only near the active card.
// Paging by one extends the window by one on that side, which is the "+1 in the
// direction of travel" behaviour for free.
// ── Card stacks ─────────────────────────────────────────────────────────────
//
// One implementation for every stack in the app: PSN review, import review and
// match review. Written for PSN first (#180) and moved here so the other two
// stop each having their own idea of what a stack is (#195).
//
// CARDS ARE DEALT, NOT SWAPPED. Everything you have not reached waits off to
// the RIGHT, invisible, ABOVE the pile; advancing slides the next one in over
// the top of the current card and lands it there. Going back slides the top
// card off to the right again and reveals what was underneath. The pile you
// have worked through stays on the LEFT, under the active card, two deep.
//
// The earlier design kept a visible pile on both sides, which meant the card at
// +1 sat UNDER the active card and then had to become the card ON TOP of it.
// Nothing physical changes depth like that, and no easing hides it -- it read
// as two cards trading places rather than as one arriving.
//
//   off < 0   x = -(18 + (mag-1)*10)   the done pile, under, two deep
//   off = 0   x = 0                    on top of the done pile
//   off > 0   x = 60                   waiting just off the edge, above
//
// z is 100 + offset, so what is coming is always above what is here and what is
// done is always below; the order never inverts mid-animation.
//
// Kept identical to the server-rendered first frame -- see the geometry note in
// _psn_review_cards.html. The two have to agree or the stack jumps the moment a
// server render lands on top of a client one.
window.cgtCardPlace = function(el, off) {
  var mag = Math.abs(off);
  var ahead = off > 0;
  var x = ahead ? 60 : (off === 0 ? 0 : -(18 + (mag - 1) * 10));
  el.style.transform = 'translateX(' + x + 'px) scale(' + (ahead ? 1 : 1 - mag * 0.012) + ')';
  el.style.filter = 'brightness(' + (ahead ? 1 : 1 - mag * 0.06) + ')';
  el.style.zIndex = 100 + off;
  el.classList.toggle('cgt-match-card--active', off === 0);
  el.classList.toggle('cgt-match-card--peek', off < 0 && mag < 3);
  el.classList.toggle('cgt-match-card--hidden', ahead || mag >= 3);
};

// Put a stack at a position. Every card knows its own row via data-pos, so this
// is just re-deriving each offset and writing the transform -- the ELEMENTS are
// not replaced, which is the whole point. A browser can only animate something
// that exists either side of the change, and the design this replaces asked the
// server for a fresh set of cards on every click, so there was never anything
// to move. CSS carries it from there.
//
// Returns the index of the active card within `cards`, or -1.
window.cgtPlaceCards = function(cards, pos) {
  var at = -1;
  for (var i = 0; i < cards.length; i++) {
    var el = cards[i];
    // A card with no data-pos is not part of a stack this understands.
    // Defaulting it to 0 made EVERY such card read as row 0, so a whole queue
    // was marked active at once and its box-shadows compounded into a black
    // halo -- skipping is the honest answer, the markup is what needs fixing.
    if (el.dataset.pos === undefined) continue;
    var off = parseInt(el.dataset.pos, 10) - pos;
    window.cgtCardPlace(el, off);
    if (off === 0) at = i;
  }
  return at;
};

window.cgtHydrateCards = function(cards, activeIdx, radius) {
  if (!cards || !cards.length) return;
  // Anything still deferred when this first ran gets picked up here.
  window.__cgtHydrateReady = true;
  radius = (radius === undefined) ? 2 : radius;
  var lo = Math.max(0, activeIdx - radius);
  var hi = Math.min(cards.length - 1, activeIdx + radius);
  for (var i = lo; i <= hi; i++) {
    // video too: animated heroes render as <video> so WKWebView plays them
    // through the media pipeline instead of decoding WebP frames by hand.
    var pending = cards[i].querySelectorAll('img[data-src], video[data-src]');
    for (var j = 0; j < pending.length; j++) {
      pending[j].src = pending[j].getAttribute('data-src');
      pending[j].removeAttribute('data-src');
    }
  }
};

function cgtToast(message, type) {
  var container = document.getElementById('toast-container');
  if (!container) return;
  var KINDS = {error: 'danger', danger: 'danger', warning: 'warning', warn: 'warning', info: 'info'};
  var kind = KINDS[type] || 'success';
  var el = document.createElement('div');
  el.className = 'toast toast-' + kind + ' align-items-center show';
  var urgent = kind === 'danger' || kind === 'warning';
  el.setAttribute('role', urgent ? 'alert' : 'status');
  el.setAttribute('aria-live', urgent ? 'assertive' : 'polite');
  el.setAttribute('aria-atomic', 'true');
  el.innerHTML =
    '<div class="d-flex">' +
    '<div class="toast-body"></div>' +
    '<button type="button" class="btn-close me-2 m-auto" data-bs-dismiss="toast" aria-label="Close"></button>' +
    '</div>';
  // textContent, not innerHTML: messages interpolate error strings from the
  // shell, which must never be parsed as markup.
  el.querySelector('.toast-body').textContent = message;
  container.appendChild(el);
  _initToast(el);
}

function _initToast(el) {
  if (!el || el.dataset.cgtInited) return;
  if (typeof bootstrap === 'undefined') {
    console.warn('[toast] bootstrap not loaded; cannot init toast');
    return;
  }
  el.dataset.cgtInited = '1';
  // Bootstrap's own toast animation is off; theme.css animates instead.
  // Bootstrap's show() starts from "hidden": on markup that arrives already
  // visible (.show, so it appears even if this never runs) it faded the toast
  // OUT and back in -- a flicker. Starting it hidden instead meant ~0.15s of
  // nothing and then a 0.15s fade: slow to appear. With animation off, show()
  // only arms the autohide timer (and the pause on hover); the CSS entrance
  // plays the moment the toast is inserted.
  // Success and info say "it happened" -- a glance is enough. Warnings and
  // errors explain something (a row that came back), so they stay longer.
  var brief = el.classList.contains('toast-success') || el.classList.contains('toast-info');
  var t = new bootstrap.Toast(el, { delay: brief ? 3000 : 6000, animation: false });
  // One success toast at a time: confirming row after row updates the one
  // toast instead of stacking three over the buttons being clicked. Warnings
  // and errors still stack, so none is missed.
  if (el.classList.contains('toast-success') && el.parentNode) {
    el.parentNode.querySelectorAll('.toast.toast-success').forEach(function(old) {
      if (old !== el) old.remove();
    });
  }
  el.addEventListener('hidden.bs.toast', function() { el.remove(); });
  // Leaving -- timed out or closed -- fades instead of vanishing.
  el.addEventListener('hide.bs.toast', function(e) {
    if (el.classList.contains('cgt-toast-out')) return;
    e.preventDefault();
    el.classList.add('cgt-toast-out');
    el.addEventListener('animationend', function() { el.remove(); }, { once: true });
    // Reduced motion turns the animation off, so animationend never comes.
    setTimeout(function() { el.remove(); }, 400);
  });
  t.show();
}

function _initToastContainer() {
  var container = document.getElementById('toast-container');
  if (!container) return;

  // Catch any toasts that happen to be present at page load.
  container.querySelectorAll('.toast').forEach(_initToast);

  // Catch any toast inserted later via HTMX OOB swap, JS, anything.
  var observer = new MutationObserver(function(mutations) {
    mutations.forEach(function(m) {
      m.addedNodes.forEach(function(node) {
        if (node.nodeType !== 1) return;
        if (node.classList && node.classList.contains('toast')) {
          _initToast(node);
        }
      });
    });
  });
  observer.observe(container, { childList: true });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', _initToastContainer);
} else {
  _initToastContainer();
}

// Resizable offcanvas detail pane.
//
// Any .offcanvas[data-cgt-resize-key] gets a left-edge drag handle. Dragging
// updates the offcanvas width via the Bootstrap CSS variable; on mouseup the
// new width is persisted to localStorage under the data-attribute's key.
// On open, the saved width is restored before show() so the pane appears at
// the user's preferred size from the first frame.
//
// Width is clamped to [300px, 80% of viewport] to keep the pane usable on
// small screens and prevent off-screen drags.
function _initOffcanvasResize(offcanvasEl) {
  if (!offcanvasEl || offcanvasEl.dataset.cgtResizeInited) return;
  offcanvasEl.dataset.cgtResizeInited = '1';

  var key = offcanvasEl.dataset.cgtResizeKey;
  var handle = offcanvasEl.querySelector('.offcanvas-resize-handle');
  if (!key || !handle) return;

  function clampWidth(px) {
    var min = 300;
    var max = Math.floor(window.innerWidth * 0.8);
    return Math.max(min, Math.min(max, px));
  }

  function applyWidth(px) {
    offcanvasEl.style.setProperty('--bs-offcanvas-width', clampWidth(px) + 'px');
  }

  // Restore saved width on init AND every time the offcanvas opens (the user
  // might resize one pane while the other is closed).
  var saved = parseInt(localStorage.getItem(key), 10);
  if (saved) applyWidth(saved);
  offcanvasEl.addEventListener('show.bs.offcanvas', function() {
    var s = parseInt(localStorage.getItem(key), 10);
    if (s) applyWidth(s);
  });

  var dragging = false;
  handle.addEventListener('mousedown', function(e) {
    dragging = true;
    handle.classList.add('cgt-resizing');
    // Prevent text selection during drag.
    document.body.style.userSelect = 'none';
    e.preventDefault();
  });
  document.addEventListener('mousemove', function(e) {
    if (!dragging) return;
    // Pane is anchored to the right edge — new width = viewport width minus
    // the mouse X position.
    applyWidth(window.innerWidth - e.clientX);
  });
  document.addEventListener('mouseup', function() {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove('cgt-resizing');
    document.body.style.userSelect = '';
    var currentWidth = parseInt(offcanvasEl.style.getPropertyValue('--bs-offcanvas-width'), 10);
    if (currentWidth) localStorage.setItem(key, String(currentWidth));
  });
}

function _initAllOffcanvasResize() {
  document.querySelectorAll('.offcanvas[data-cgt-resize-key]').forEach(_initOffcanvasResize);
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', _initAllOffcanvasResize);
} else {
  _initAllOffcanvasResize();
}

// ─── Chrome title dynamic sizing ──────────────────────────────────────────
//
// After any detail-pane content swap, shrink .cgt-pane-chrome-title in 0.5px
// steps until it fits on one line (no overflow), down to a 10px floor.
// A ResizeObserver re-runs the fit whenever the user drags the pane wider or
// narrower. Works for both #library-detail-content and
// #completion-detail-content — lives here so it doesn't have to be duplicated
// in every page template that hosts a detail pane.
var _cgtChromeTitleRO = null;
window.cgtFitChromeTitle = function(contentEl) {
  var el = contentEl && contentEl.querySelector('.cgt-pane-chrome-title');
  if (!el) return;
  el.style.fontSize = '';  // reset to CSS-defined max before measuring
  var px = parseFloat(getComputedStyle(el).fontSize);
  var min = 10;
  while (el.scrollWidth > el.clientWidth + 1 && px > min) {
    px -= 0.5;
    el.style.fontSize = px + 'px';
  }
};

document.body.addEventListener('htmx:afterSettle', function(e) {
  var t = e.detail.target;
  if (t.id !== 'library-detail-content' && t.id !== 'completion-detail-content') return;
  window.cgtFitChromeTitle(t);
  // Re-fit whenever the pane is resized by dragging.
  if (_cgtChromeTitleRO) _cgtChromeTitleRO.disconnect();
  var header = t.querySelector('.cgt-pane-chrome');
  if (header && window.ResizeObserver) {
    _cgtChromeTitleRO = new ResizeObserver(function() { window.cgtFitChromeTitle(t); });
    _cgtChromeTitleRO.observe(header);
  }
});

// ─── Detail-pane back navigation ──────────────────────────────────────────
//
// When the library / completion detail pane navigates internally (e.g. user
// clicks a DLC under "Games in this collection" to swap the pane to the
// child's detail), we want a "← Back" button in the new pane's header so
// they can pop back to the parent.
//
// Implementation:
// - Two stacks (one per pane type) hold the entry/completion IDs the user
//   has navigated through during this offcanvas session.
// - The opener functions (openLibraryDetail / openCompletionDetail in the
//   page templates) reset their stack to [initial_id] on a fresh open.
// - HTMX `beforeRequest` listener pushes the new ID onto the stack when a
//   request targets the pane's content div (deduped: skip if it equals the
//   top — covers back-button clicks).
// - HTMX `afterSwap` injects/removes the back button in the rendered pane
//   header based on stack depth.

window._cgtPaneStacks = { library: [], completion: [] };

window.cgtPaneInitLibrary = function(entryId) {
  // Fresh open from a library row click — start the stack over.
  window._cgtPaneStacks.library = [String(entryId)];
};
window.cgtPaneInitCompletion = function(completionId) {
  window._cgtPaneStacks.completion = [String(completionId)];
};

function _cgtPaneTargetKind(target) {
  if (!target || !target.id) return null;
  if (target.id === 'library-detail-content') return 'library';
  if (target.id === 'completion-detail-content') return 'completion';
  return null;
}

function _cgtPaneIdFromPath(kind, path) {
  // /library/entries/123/detail → "123"; /completions/45/detail → "45".
  var re = kind === 'library' ? /\/library\/entries\/(\d+)\/detail/ : /\/completions\/(\d+)\/detail/;
  var m = path && path.match(re);
  return m ? m[1] : null;
}

document.body.addEventListener('htmx:beforeRequest', function(e) {
  var kind = _cgtPaneTargetKind(e.detail.target);
  if (!kind) return;
  var path = e.detail.requestConfig && e.detail.requestConfig.path;
  var id = _cgtPaneIdFromPath(kind, path);
  if (!id) return;
  var stack = window._cgtPaneStacks[kind];
  // Skip dedupe (back-button click is followed by a request that lands on
  // the previous top — we don't want to re-push and double-stack it).
  if (stack[stack.length - 1] === id) return;
  stack.push(id);
});

document.body.addEventListener('htmx:afterSwap', function(e) {
  var kind = _cgtPaneTargetKind(e.detail.target);
  if (!kind) return;
  var stack = window._cgtPaneStacks[kind];
  // Target the dedicated nav bar (collapses via CSS :empty when no button).
  var nav = e.detail.target.querySelector('.cgt-pane-nav');
  if (!nav) return;
  // Clear any prior injection so depth is always reflected correctly.
  nav.innerHTML = '';
  if (stack.length <= 1) return;
  var btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'btn btn-sm btn-outline-secondary cgt-pane-back';
  btn.setAttribute('aria-label', 'Back to previous detail');
  btn.textContent = '← Back';
  btn.addEventListener('click', function() {
    stack.pop();  // remove current
    var prev = stack[stack.length - 1];
    var path = kind === 'library'
      ? '/library/entries/' + prev + '/detail'
      : '/completions/' + prev + '/detail';
    var targetId = kind === 'library' ? '#library-detail-content' : '#completion-detail-content';
    htmx.ajax('GET', path, { target: targetId, swap: 'innerHTML' });
  });
  nav.appendChild(btn);
});

// ─── Modals over an open detail pane ───────────────────────────────────────
//
// Edit and the art picker open their modal over the pane, which stays open.
// Bootstrap gives both a focus trap, and they don't stack: the modal's trap
// arms while the pane's is still listening, so the pane pulled focus back
// into itself (Escape then closed the pane, not the modal), and closing the
// modal tore down both traps. Hand over explicitly: the pane's trap stands
// down while a modal is up and comes back when the last modal closes.
function _cgtOpenPaneTraps() {
  var traps = [];
  document.querySelectorAll('.offcanvas.show').forEach(function(el) {
    var oc = bootstrap.Offcanvas.getInstance(el);
    if (oc && oc._focustrap) traps.push(oc._focustrap);  // private, stable since 5.2
  });
  return traps;
}
document.addEventListener('show.bs.modal', function() {
  _cgtOpenPaneTraps().forEach(function(t) { t.deactivate(); });
});
document.addEventListener('hidden.bs.modal', function() {
  if (document.querySelector('.modal.show')) return;
  _cgtOpenPaneTraps().forEach(function(t) { t.activate(); });
});

// ─── SteamGridDB art picker ────────────────────────────────────────────────
//
// Shared between library.html and completions.html. The modal HTML lives in
// partials/sgdb_picker_modal.html, included in both pages.
//
// openSgdbPicker(entryId, imageType, detailTarget)
//   detailTarget — CSS selector for the pane content div to reload after
//   applying ('library-detail-content' or '#completion-detail-content').
//   Defaults to '#library-detail-content' for backward compat.
//
// applySgdbCover — POSTs the chosen URL, then:
//   hero/logo → reloads whichever detail pane opened the picker
//   v/h       → refreshes #library-content if it exists (library page only)

var _sgdbModal = null;
var _sgdbCurrentEntryId = null;
var _sgdbCurrentImageType = null;
var _sgdbCurrentDetailTarget = '#library-detail-content';
var _sgdbCurrentDetailId = null;
var _SGDB_LABELS = {v: 'vertical cover', h: 'horizontal cover', hero: 'hero image', logo: 'logo'};

// detailId: the id to reload the pane with once a cover is applied —
// entry.id for the library pane, but completion.id for the completion pane
// (a different primary key from the entry.id also passed in as entryId).
// Defaults to entryId for backward compat when omitted (library pane callers).
window.openSgdbPicker = function(entryId, imageType, detailTarget, detailId) {
  if (!_sgdbModal) {
    _sgdbModal = new bootstrap.Modal(document.getElementById('sgdbPickerModal'));
  }
  _sgdbCurrentEntryId = entryId;
  _sgdbCurrentImageType = imageType;
  _sgdbCurrentDetailTarget = detailTarget || '#library-detail-content';
  _sgdbCurrentDetailId = detailId || entryId;
  var label = _SGDB_LABELS[imageType] || imageType;
  document.getElementById('sgdbPickerModalLabel').textContent = 'Find ' + label;
  var grid = document.getElementById('sgdb-picker-grid');
  grid.innerHTML = '<p class="text-secondary"><small>Searching SteamGridDB&hellip;</small></p>';
  _sgdbModal.show();
  htmx.ajax('GET', '/integrations/steamgriddb/search?entry_id=' + entryId + '&image_type=' + imageType + '&page=0', {
    target: '#sgdb-picker-grid',
    swap: 'innerHTML',
  });
};

window.rerunSgdbSearch = function(entryId, imageType) {
  var term = (document.getElementById('sgdb-search-term') || {}).value || '';
  var url = '/integrations/steamgriddb/search?entry_id=' + entryId
    + '&image_type=' + imageType + '&page=0'
    + (term ? '&query=' + encodeURIComponent(term) : '');
  htmx.ajax('GET', url, {target: '#sgdb-picker-grid', swap: 'innerHTML'});
};

// cgtAfterArtReset — called from hx-on::after-request on the Reset art buttons.
// Reloads the detail pane (so the More menu and header visual update) and for
// v/h types also refreshes the library grid card (so the cover reverts too).
//
// detailId: the id to reload the pane with — entry.id for the library pane,
// but completion.id for the completion pane (a different primary key from
// the entry.id also passed in for the cover-override POST). Defaults to
// entryId for backward compat when omitted (library pane callers).
window.cgtAfterArtReset = function(entryId, imageType, detailTarget, detailId) {
  var target = detailTarget || '#library-detail-content';
  var isCompletionPane = target === '#completion-detail-content';
  var reloadId = detailId || entryId;
  var detailUrl = isCompletionPane ? '/completions/' + reloadId + '/detail' : '/library/entries/' + reloadId + '/detail';
  htmx.ajax('GET', detailUrl, {
    target: target,
    swap: 'innerHTML',
  });
  if (imageType === 'v' || imageType === 'h') {
    // v/h covers also appear in whichever list/grid is on the current page
    // — #library-content on the Library page, #completions-content on the
    // Completions page. Refresh whichever one actually exists.
    var gridId = document.getElementById('library-content') ? 'library-content' : (document.getElementById('completions-content') ? 'completions-content' : null);
    if (gridId) {
      htmx.ajax('GET', window.location.pathname + window.location.search, {
        target: '#' + gridId,
        swap: 'innerHTML',
        select: '#' + gridId,
      });
    }
  }
};

window.applySgdbCover = function(entryId, imageType, url) {
  var body = new URLSearchParams();
  body.append('image_type', imageType);
  body.append('url', url);
  fetch('/library/entries/' + entryId + '/cover-override', {
    method: 'POST',
    headers: {'Content-Type': 'application/x-www-form-urlencoded'},
    body: body.toString(),
  }).then(function(r) {
    if (!r.ok) return;
    if (_sgdbModal) _sgdbModal.hide();
    // Reload whichever detail pane opened the picker.
    // completion pane uses #completion-detail-content and its own endpoint,
    // keyed by completion.id (_sgdbCurrentDetailId), not entryId.
    var isCompletionPane = _sgdbCurrentDetailTarget === '#completion-detail-content';
    var detailUrl = isCompletionPane
      ? '/completions/' + _sgdbCurrentDetailId + '/detail'
      : '/library/entries/' + _sgdbCurrentDetailId + '/detail';
    htmx.ajax('GET', detailUrl, {
      target: _sgdbCurrentDetailTarget,
      swap: 'innerHTML',
    });
    if (imageType !== 'hero' && imageType !== 'logo') {
      // v/h covers also appear in whichever list/grid is on the current page
      // — #library-content on the Library page, #completions-content on the
      // Completions page. Refresh whichever one actually exists.
      var gridId = document.getElementById('library-content') ? 'library-content' : (document.getElementById('completions-content') ? 'completions-content' : null);
      if (gridId) {
        htmx.ajax('GET', window.location.pathname + window.location.search, {
          target: '#' + gridId,
          swap: 'innerHTML',
          select: '#' + gridId,
        });
      }
    }
  });
};

// ─── Dropdown fly-out submenu: flip up when there's no room below ─────────
// The Logo position submenu anchors to its trigger's top and grows downward;
// with the More menu living in the pane's pinned footer, the trigger is
// usually near the viewport bottom and the fly-out would clip. On hover,
// measure and flip to bottom-anchored when the space below can't fit it.
// Delegated on document so it survives HTMX pane swaps.
document.addEventListener('pointerover', function (e) {
  var li = e.target.closest ? e.target.closest('.cgt-dropdown-submenu') : null;
  if (!li) return;
  var menu = li.querySelector(':scope > .dropdown-menu');
  if (!menu) return;
  menu.classList.remove('cgt-submenu-up');
  var rect = li.getBoundingClientRect();
  var prev = menu.style.display;
  menu.style.display = 'block';
  var h = menu.offsetHeight;
  menu.style.display = prev;
  var spaceBelow = window.innerHeight - rect.top;
  var spaceAbove = rect.bottom;
  if (h + 8 > spaceBelow && spaceAbove > spaceBelow) {
    menu.classList.add('cgt-submenu-up');
  }
});

// ─── Global confirm dialog ────────────────────────────────────────────────
// hx-confirm normally calls window.confirm(); WKWebView (the Tauri shell)
// does not implement it, so confirm() returns falsy and htmx silently cancels
// the request — every hx-confirm in the app was dead in the desktop build.
// Intercept htmx:confirm and drive a themed Bootstrap modal instead. Only acts
// when a question is present (htmx:confirm fires on EVERY request); otherwise
// it returns immediately and htmx proceeds untouched.
(function () {
  var pendingIssue = null;
  var modalEl = null;
  var modal = null;

  function ensureModal() {
    if (modal) return modal;
    modalEl = document.getElementById('cgt-confirm-modal');
    if (!modalEl || typeof bootstrap === 'undefined') return null;
    modal = new bootstrap.Modal(modalEl);
    modalEl.querySelector('[data-cgt-confirm-ok]').addEventListener('click', function () {
      var issue = pendingIssue;
      pendingIssue = null;
      modal.hide();
      if (issue) issue(); // re-issue the request with confirmation skipped
    });
    // Cancel / backdrop / Esc leaves the request cancelled.
    modalEl.addEventListener('hidden.bs.modal', function () { pendingIssue = null; });
    return modal;
  }

  document.body.addEventListener('htmx:confirm', function (e) {
    if (!e.detail.question) return; // no hx-confirm on this element — proceed
    var m = ensureModal();
    if (!m) return; // bootstrap unavailable — fall back to htmx default
    e.preventDefault();
    modalEl.querySelector('[data-cgt-confirm-body]').textContent = e.detail.question;
    pendingIssue = function () { e.detail.issueRequest(true); };
    m.show();
  });
})();

// ─── PSN cross-play import review (#163) ──────────────────────────────────
// Serialises each review card into {externalId: [{platform}]}. A game
// can resolve to several platforms (cross-buy), and an empty array is a real
// decision meaning "skip this one". Read at request time via hx-vals js:.
// List is the baseline layout; cards are the roomier option. Same markup —
// only a class on the container changes — and the choice persists like the
// library's view mode. Re-applied on HTMX settle since the report re-renders.
window.cgtPsnReviewView = function (mode) {
  var grid = document.getElementById('cgt-review-grid');
  if (!grid) return;
  if (mode) localStorage.setItem('cgt-psn-review-view', mode);
  var current = mode || localStorage.getItem('cgt-psn-review-view') || 'list';
  grid.classList.toggle('cgt-review-grid--cards', current === 'cards');
  var listBtn = document.getElementById('cgt-review-view-list');
  var cardBtn = document.getElementById('cgt-review-view-cards');
  if (listBtn) listBtn.classList.toggle('active', current === 'list');
  if (cardBtn) cardBtn.classList.toggle('active', current === 'cards');
};
document.addEventListener('DOMContentLoaded', function () { window.cgtPsnReviewView(); });
document.addEventListener('htmx:afterSettle', function () { window.cgtPsnReviewView(); });

// Filter the review to games offering one platform, and bulk-set the format
// of everything currently visible. With hundreds of rows this is the
// difference between usable and not.
window.cgtPsnReviewFilter = function () {
  var want = (document.getElementById('cgt-review-filter') || {}).value || '';
  document.querySelectorAll('.cgt-review-card').forEach(function (card) {
    var has = !want || Array.from(card.querySelectorAll('.cgt-review-platform'))
      .some(function (b) { return b.value === want; });
    card.hidden = !has;
  });
};


window.cgtPsnReviewDecisions = function () {
  var out = {};
  document.querySelectorAll('.cgt-review-card').forEach(function (card) {
    var choices = [];
    card.querySelectorAll('.cgt-review-option').forEach(function (opt) {
      var box = opt.querySelector('.cgt-review-platform');
      if (!box || !box.checked) return;
      choices.push({platform: box.value});
    });
    out[card.dataset.externalId] = choices;
  });
  return JSON.stringify(out);
};

// ─── External links in the desktop shell ──────────────────────────────────
// WKWebView has no popup handler, so target="_blank" links (store, IGDB,
// Metacritic, official site) silently do nothing inside the app, and a plain
// off-origin href would navigate the app window away from the UI. Intercept
// those clicks and hand the URL to the shell, which opens the system browser.
// Delegated on document so it covers HTMX-swapped content too. Inert in a
// normal browser — links behave natively there.
(function () {
  // The listener binds ALWAYS and tests for __TAURI__ at CLICK time. It used to
  // bail here if the global was missing, which is evaluated once when this
  // deferred script parses — and the app loads from a remote origin
  // (127.0.0.1:8000), so Tauri injects its API asynchronously. Lose that race
  // and every external link is dead for the life of the page, silently,
  // because target="_blank" does nothing in WKWebView either.
  document.addEventListener('click', function (e) {
    var tauri = window.__TAURI__;
    if (!tauri || !tauri.core) return;  // plain browser — links behave natively
    var link = e.target.closest && e.target.closest('a[href]');
    if (!link) return;
    var href = link.getAttribute('href') || '';
    if (!/^https?:\/\//i.test(href)) return;
    // Same-origin links are in-app navigation — leave them alone.
    if (link.hostname === window.location.hostname) return;
    e.preventDefault();
    tauri.core.invoke('open_external', { url: link.href }).catch(function (err) {
      console.error('open_external failed', err);
    });
  });
})();

// ─── Tauri desktop shell integration ──────────────────────────────────────
// Inside the desktop app, window.__TAURI__ exists (withGlobalTauri + the
// remote-origin capability in desktop/src-tauri). Reveal the [data-tauri-only]
// affordances and wire the cookie-capture buttons; in a plain browser this
// whole block is inert and the manual-paste flow stays the only path.
(function () {
  if (!window.__TAURI__) return;
  document.addEventListener('DOMContentLoaded', function () {
    // Reveal desktop-only affordances; hide bits that only make sense in a
    // browser (the DevTools cookie-paste instructions and manual fields —
    // they stay in the DOM because the capture flow fills + submits them).
    document.querySelectorAll('[data-tauri-only]').forEach(function (el) {
      el.classList.remove('d-none');
    });
    document.querySelectorAll('[data-tauri-hide]').forEach(function (el) {
      el.classList.add('d-none');
    });
    _watchForCookieExpiryToasts();
  });

  // ── Stale-cookie auto-recovery ──
  // The job poller tags cookie-expiry failure toasts with
  // data-error-code="steam_cookies_expired" and a data-retry-url. When one
  // lands: swallow it, re-capture cookies in the WebView (usually silent —
  // the Steam login outlives the captured cookies), save them via the
  // cookies-only endpoint, and re-fire the failed operation. Guarded to one
  // attempt per 10 minutes so a genuinely dead Steam login degrades to the
  // normal failure toast instead of looping.
  // Per-error-code recovery table: capture command, endpoint to save the
  // fresh credential (each deliberately partial so it can't blank sibling
  // fields), and the message vocabulary. Steam cookies and PSN NPSSO ride
  // identical machinery.
  var CREDENTIAL_RECOVERIES = {
    steam_cookies_expired: {
      guardKey: 'cgt-steam-cookie-retry-at',
      startMsg: 'Steam session expired — refreshing cookies…',
      capture: 'capture_steam_login',
      saveUrl: '/integrations/steam/cookies',
      buildForm: function (captured) {
        var body = new FormData();
        body.append('steam_session_id', captured.sessionid);
        body.append('steam_login_secure', captured.steam_login_secure);
        // The long-lived half (#208). Absent if Steam stopped setting it, in
        // which case the session still works, just only for a day.
        if (captured.steam_refresh) body.append('steam_refresh', captured.steam_refresh);
        return body;
      },
      okNoun: 'Cookies',
      failHint: 'use the Steam configure page to re-capture manually.'
    },
    psn_npsso_expired: {
      guardKey: 'cgt-psn-npsso-retry-at',
      startMsg: 'PSN sign-in expired — refreshing the NPSSO token…',
      capture: 'capture_psn_login',
      saveUrl: '/integrations/psn/token',
      buildForm: function (captured) {
        var body = new FormData();
        body.append('psn_npsso', captured.npsso);
        return body;
      },
      okNoun: 'Token',
      failHint: 'use the PSN configure page to re-capture manually.'
    }
  };

  function _retryGuardActive(guardKey) {
    var t = parseInt(sessionStorage.getItem(guardKey) || '0', 10);
    return Date.now() - t < 10 * 60 * 1000;
  }

  async function _recoverCredentials(spec, toastEl) {
    sessionStorage.setItem(spec.guardKey, String(Date.now()));
    var retryUrl = toastEl.getAttribute('data-retry-url');
    var label = toastEl.getAttribute('data-job-label') || 'job';
    toastEl.remove();
    cgtToast(spec.startMsg, 'info');
    try {
      var captured = await window.__TAURI__.core.invoke(spec.capture);
      var save = await fetch(spec.saveUrl, { method: 'POST', body: spec.buildForm(captured) });
      if (!save.ok) throw new Error('saving refreshed credentials failed (HTTP ' + save.status + ')');
      if (retryUrl) {
        var retry = await fetch(retryUrl, { method: 'POST', headers: { 'HX-Request': 'true' } });
        if (!retry.ok) throw new Error('restarting ' + label + ' failed (HTTP ' + retry.status + ')');
        cgtToast(spec.okNoun + ' refreshed — ' + label + ' restarted.', 'info');
      } else {
        cgtToast(spec.okNoun + ' refreshed.', 'info');
      }
    } catch (err) {
      cgtToast('Automatic refresh failed: ' + String(err) + ' — ' + spec.failHint, 'error');
    }
  }

  function _watchForCookieExpiryToasts() {
    var container = document.getElementById('toast-container');
    if (!container) return;
    new MutationObserver(function (mutations) {
      mutations.forEach(function (m) {
        Array.prototype.forEach.call(m.addedNodes, function (node) {
          if (!(node instanceof Element)) return;
          var toast = node.matches('[data-error-code]') ? node : node.querySelector('[data-error-code]');
          if (!toast) return;
          var spec = CREDENTIAL_RECOVERIES[toast.getAttribute('data-error-code')];
          if (!spec) return; // unknown codes fall through to the visible toast
          if (_retryGuardActive(spec.guardKey)) return; // let the failure toast show
          _recoverCredentials(spec, toast);
        });
      });
    }).observe(container, { childList: true });
  }

  // Opens the Steam sign-in window (Rust side), waits for the cookies, then
  // fills and submits the existing credentials form — save + flash + refresh
  // behave exactly as if the values were pasted by hand.
  // PSN mirror of the Steam capture: sign-in window → npsso token → fill
  // and submit the credentials form.
  window.cgtCapturePsnNpsso = async function (btn) {
    var original = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Waiting for PlayStation sign-in…';
    try {
      var token = await window.__TAURI__.core.invoke('capture_psn_login');
      var form = document.getElementById('psn-credentials-form');
      form.querySelector('[name="psn_npsso"]').value = token.npsso;
      htmx.trigger(form, 'submit');
    } catch (err) {
      var flash = document.getElementById('psn-flash');
      if (flash) {
        flash.innerHTML = '';
        var alert = document.createElement('div');
        alert.className = 'alert alert-warning py-2';
        var small = document.createElement('small');
        small.textContent = String(err);
        alert.appendChild(small);
        flash.appendChild(alert);
      }
    } finally {
      btn.disabled = false;
      btn.textContent = original;
    }
  };

  window.cgtCaptureSteamCookies = async function (btn) {
    var original = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Waiting for Steam sign-in…';
    try {
      var cookies = await window.__TAURI__.core.invoke('capture_steam_login');
      var form = document.getElementById('steam-credentials-form');
      form.querySelector('[name="steam_session_id"]').value = cookies.sessionid;
      form.querySelector('[name="steam_login_secure"]').value = cookies.steam_login_secure;
      // Carried in a hidden field rather than shown: it is the credential that
      // actually matters, and there is nothing to hand-edit about it (#208).
      var refresh = form.querySelector('[name="steam_refresh"]');
      if (refresh) refresh.value = cookies.steam_refresh || '';
      htmx.trigger(form, 'submit');
    } catch (err) {
      var flash = document.getElementById('steam-flash');
      if (flash) {
        flash.innerHTML = '';
        var alert = document.createElement('div');
        alert.className = 'alert alert-warning py-2';
        var small = document.createElement('small');
        small.textContent = String(err);
        alert.appendChild(small);
        flash.appendChild(alert);
      }
    } finally {
      btn.disabled = false;
      btn.textContent = original;
    }
  };
})();

// ─── Date fields (#231) ───────────────────────────────────────────────────
// Every date in the app is a partials/_date_field.html field: a text box that
// takes natural input, a calendar popup, and a hidden ISO value that is the
// only part a form sends. Plain JS, no dependency: flatpickr was mocked up and
// rejected (restyling it meant overriding a dozen of its classes, and its year
// control looked bad). Everything is delegated from document, so fields in
// swapped-in HTML need no init.
//
// Typed text is applied on blur or Enter, not per keystroke, so the
// Completions filter doesn't refetch on every character. A bad date gets an
// inline error and setCustomValidity, which blocks the form's submit; the
// stored value is left as it was. The server still validates: this is a
// convenience, not the check.
(function () {
  var MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
                'August', 'September', 'October', 'November', 'December'];
  var DOW = ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'];
  var BAD = "That isn't a date. Try 11/18/2026 or Nov 18 2026.";

  function pad(n) { return (n < 10 ? '0' : '') + n; }
  function toIso(d) { return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()); }
  // "Nov 18, 2026" -- the same shape as the short_date filter's first render.
  function show(d) { return MONTHS[d.getMonth()].slice(0, 3) + ' ' + d.getDate() + ', ' + d.getFullYear(); }
  function today() { var n = new Date(); return new Date(n.getFullYear(), n.getMonth(), n.getDate()); }
  function sameDay(a, b) { return !!a && !!b && a.getTime() === b.getTime(); }
  // A real calendar date or null (m is 1-based). new Date() alone would roll
  // Feb 30 into March, so read the parts back and compare.
  function make(y, m, d) {
    if (!(y >= 1000 && y <= 9999)) return null;
    var dt = new Date(y, m - 1, d);
    return dt.getFullYear() === y && dt.getMonth() === m - 1 && dt.getDate() === d ? dt : null;
  }
  function fromIso(s) {
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(s || '');
    return m ? make(+m[1], +m[2], +m[3]) : null;
  }
  // No year means this year. Two digits: up to next year is this century,
  // anything later the last one ("98" is 1998, "26" is 2026).
  function fullYear(y) {
    if (!y) return today().getFullYear();
    if (y.length === 4) return +y;
    return (+y <= today().getFullYear() % 100 + 1 ? 2000 : 1900) + +y;
  }
  function monthOf(word) {  // "nov", "november", "sept" -> 1-12, or 0
    if (word.length < 3) return 0;
    for (var i = 0; i < 12; i++) if (MONTHS[i].toLowerCase().indexOf(word) === 0) return i + 1;
    return 0;
  }
  // Text -> a Date, null for an empty box, or false when it isn't a date.
  // Numeric dates are month first (11/18/2026); ISO is year first.
  function parse(text) {
    var s = String(text || '').toLowerCase().replace(/,/g, ' ').replace(/([a-z])\./g, '$1')
      .replace(/\s+/g, ' ').trim();
    if (!s) return null;
    if (s === 'today') return today();
    if (s === 'yesterday') { var t = today(); t.setDate(t.getDate() - 1); return t; }
    var m, d = null;
    if ((m = /^(\d{4})[-\/.](\d{1,2})[-\/.](\d{1,2})$/.exec(s))) d = make(+m[1], +m[2], +m[3]);
    else if ((m = /^(\d{1,2})[-\/.](\d{1,2})[-\/.](\d{2}|\d{4})$/.exec(s))) d = make(fullYear(m[3]), +m[1], +m[2]);
    else if ((m = /^([a-z]+) (\d{1,2})(?:st|nd|rd|th)?(?: (\d{2}|\d{4}))?$/.exec(s))) d = monthOf(m[1]) && make(fullYear(m[3]), monthOf(m[1]), +m[2]);
    else if ((m = /^(\d{1,2})(?:st|nd|rd|th)? ([a-z]+)(?: (\d{2}|\d{4}))?$/.exec(s))) d = monthOf(m[2]) && make(fullYear(m[3]), monthOf(m[2]), +m[1]);
    return d || false;
  }

  function isText(el) { return !!(el && el.classList && el.classList.contains('cgt-date__text')); }
  function field(el) {
    var box = el && el.closest && el.closest('.cgt-date');
    if (!box) return null;
    return { box: box, text: box.querySelector('.cgt-date__text'),
             value: box.querySelector('.cgt-date__value'), error: box.querySelector('.cgt-date__error') };
  }
  function setError(f, msg) {
    f.error.textContent = msg;
    f.error.hidden = !msg;
    f.text.classList.toggle('is-invalid', !!msg);
    f.text.setCustomValidity(msg);
  }
  // Show d and store it. change fires on the hidden input (what htmx triggers
  // and page scripts watch) only when the stored value really moved.
  function setDate(f, d) {
    var v = d ? toIso(d) : '';
    f.text.value = d ? show(d) : '';
    setError(f, '');
    if (f.value.value !== v) {
      f.value.value = v;
      f.value.dispatchEvent(new Event('change', { bubbles: true }));
    }
  }
  function commit(f) {
    var d = parse(f.text.value);
    if (d === false) { setError(f, BAD); return false; }
    setDate(f, d);
    return true;
  }

  // ── Calendar popup ── one open at a time; `view` is what it shows:
  // mode days | months | years, the year and month on screen, and the
  // keyboard's day.
  var cur = null, pop = null, view = null;

  function close(refocus) {
    if (!pop) return;
    var f = cur;
    pop.remove();
    pop = cur = null;
    f.text.setAttribute('aria-expanded', 'false');
    if (refocus) f.text.focus();
  }
  function open(f) {
    if (cur && cur.box === f.box) return;
    close(false);
    cur = f;
    var d = parse(f.text.value) || fromIso(f.value.value) || today();
    view = dayView(d);
    pop = document.createElement('div');
    pop.className = 'dropdown-menu show cgt-cal';
    pop.setAttribute('role', 'dialog');
    pop.setAttribute('aria-label', 'Choose a date');
    // Inside the field, not on <body>: a Bootstrap modal's focus trap pulls
    // focus back from anything outside the modal, which breaks the keyboard.
    // position: fixed still lets it hang over the modal's edge.
    f.box.appendChild(pop);
    f.text.setAttribute('aria-expanded', 'true');
    render(false);
  }
  function place() {
    if (!pop) return;
    if (!document.body.contains(cur.box)) { pop = cur = null; return; }  // swapped away
    var r = cur.text.getBoundingClientRect(), h = pop.offsetHeight, w = pop.offsetWidth;
    var top = r.bottom + 4;
    if (top + h > window.innerHeight - 8 && r.top - h - 4 >= 8) top = r.top - h - 4;
    pop.style.top = top + 'px';
    pop.style.left = Math.max(8, Math.min(r.left, window.innerWidth - w - 8)) + 'px';
  }
  function cell(pick, text, label, fl) {
    return '<button type="button" class="cgt-cal__cell' +
      (fl.out ? ' cgt-cal__cell--out' : '') + (fl.today ? ' cgt-cal__cell--today' : '') +
      (fl.selected ? ' cgt-cal__cell--selected' : '') + (fl.between ? ' cgt-cal__cell--between' : '') + '" data-pick="' + pick + '" aria-label="' + label +
      '" tabindex="' + (fl.focus ? 0 : -1) + '"' + (fl.selected ? ' aria-pressed="true"' : '') + '>' + text + '</button>';
  }
  // The header and grid for one view. ends holds what's chosen: one date for a
  // field, the start and end for the range picker (either may be null).
  function calHtml(v, ends) {
    var now = today(), title, cells = '', unit, i;
    function picked(test) { return ends.some(function (d) { return !!d && test(d); }); }
    function between(d) { return ends.length === 2 && !!ends[0] && !!ends[1] && d > ends[0] && d < ends[1]; }
    if (v.mode === 'days') {
      title = MONTHS[v.month] + ' ' + v.year;
      unit = 'month';
      cells = DOW.map(function (w) { return '<span class="cgt-cal__dow" aria-hidden="true">' + w + '</span>'; }).join('');
      var lead = new Date(v.year, v.month, 1).getDay();
      for (i = 0; i < 42; i++) {  // always six weeks, so the popup never changes height
        var d = new Date(v.year, v.month, 1 - lead + i);
        cells += cell(toIso(d), d.getDate(), MONTHS[d.getMonth()] + ' ' + d.getDate() + ', ' + d.getFullYear(), {
          out: d.getMonth() !== v.month, today: sameDay(d, now), between: between(d), focus: sameDay(d, v.focus),
          selected: picked(function (e) { return sameDay(d, e); }) });
      }
    } else if (v.mode === 'months') {
      title = String(v.year);
      unit = 'year';
      for (i = 0; i < 12; i++) {
        cells += cell(i, MONTHS[i].slice(0, 3), MONTHS[i] + ' ' + v.year, {
          today: v.year === now.getFullYear() && i === now.getMonth(), focus: i === v.month,
          selected: picked(function (e) { return e.getFullYear() === v.year && e.getMonth() === i; }) });
      }
    } else {
      var first = Math.floor(v.year / 12) * 12;
      title = first + ' – ' + (first + 11);
      unit = '12 years';
      for (i = first; i < first + 12; i++) {
        cells += cell(i, i, String(i), {
          today: i === now.getFullYear(), focus: i === v.year,
          selected: picked(function (e) { return e.getFullYear() === i; }) });
      }
    }
    return '<div class="cgt-cal__head">' +
        '<button type="button" class="cgt-cal__nav" data-cal="prev" aria-label="Previous ' + unit + '">‹</button>' +
        '<button type="button" class="cgt-cal__title" data-cal="up"' +
          (v.mode === 'years' ? ' disabled' : ' title="Pick a ' + (v.mode === 'days' ? 'month' : 'year') + '"') + '>' + title + '</button>' +
        '<button type="button" class="cgt-cal__nav" data-cal="next" aria-label="Next ' + unit + '">›</button>' +
      '</div>' +
      '<div class="cgt-cal__grid cgt-cal__grid--' + v.mode + '">' + cells + '</div>';
  }
  function focusCell(root) {
    var t = root.querySelector('.cgt-cal__cell[tabindex="0"]');
    if (t) t.focus();
  }
  function render(focusGrid) {
    pop.innerHTML = calHtml(view, [fromIso(cur.value.value)]) +
      '<div class="cgt-cal__foot">' +
        '<button type="button" data-cal="today">Today</button>' +
        '<button type="button" data-cal="clear">Clear</button>' +
      '</div>';
    place();
    if (focusGrid) focusCell(pop);
  }
  // A view is {mode: days | months | years, year, month, focus}: what one
  // calendar is showing. These change it; the caller redraws.
  function dayView(d) { return { mode: 'days', year: d.getFullYear(), month: d.getMonth(), focus: d }; }
  function clampDay(y, m, d) { return new Date(y, m, Math.min(d, new Date(y, m + 1, 0).getDate())); }
  function setFocusDay(v, d) { v.focus = d; v.year = d.getFullYear(); v.month = d.getMonth(); }
  function page(v, n) {  // the arrows in the header, and PageUp / PageDown
    if (v.mode === 'days') setFocusDay(v, clampDay(v.year, v.month + n, v.focus.getDate()));
    else v.year += v.mode === 'months' ? n : 12 * n;
  }
  function zoomOut(v) { v.mode = v.mode === 'days' ? 'months' : 'years'; }
  function zoomIn(v, pick) {  // a month or year was picked
    if (v.mode === 'months') { v.mode = 'days'; setFocusDay(v, clampDay(v.year, pick, v.focus.getDate())); }
    else { v.year = pick; v.mode = 'months'; }
  }
  // Arrow keys and PageUp / PageDown in a grid. True if the key was one.
  function gridKey(v, e) {
    var wide = v.mode === 'days' ? 7 : 3;
    var n = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -wide, ArrowDown: wide }[e.key];
    if (n && e.target.classList.contains('cgt-cal__cell')) {
      if (v.mode === 'days') setFocusDay(v, new Date(v.focus.getFullYear(), v.focus.getMonth(), v.focus.getDate() + n));
      else if (v.mode === 'months') { var m = v.year * 12 + v.month + n; v.year = Math.floor(m / 12); v.month = m - v.year * 12; }
      else v.year += n;
    } else if (e.key === 'PageUp' || e.key === 'PageDown') page(v, e.key === 'PageUp' ? -1 : 1);
    else return false;
    e.preventDefault();
    return true;
  }
  // A click in the popup. After a mouse click focus is still in the text box
  // (mousedown is cancelled below); after Enter on a cell it's in the grid,
  // and the redraw has to put it back there.
  function act(target) {
    var b = target.closest && target.closest('button');
    if (!b || !pop.contains(b)) return false;
    var v = view, a = b.getAttribute('data-cal'), pick = b.getAttribute('data-pick');
    var kb = document.activeElement !== cur.text;
    if (a === 'prev' || a === 'next') { page(v, a === 'prev' ? -1 : 1); render(kb); }
    else if (a === 'up') { zoomOut(v); render(kb); }
    else if (a === 'today') { setDate(cur, today()); close(true); }
    else if (a === 'clear') { setDate(cur, null); close(true); }
    else if (pick !== null) {
      if (v.mode === 'days') { setDate(cur, fromIso(pick)); close(true); }
      else { zoomIn(v, +pick); render(kb); }
    }
    return true;
  }

  document.addEventListener('mousedown', function (e) {
    if (pop && pop.contains(e.target)) { e.preventDefault(); return; }  // keep focus in the text box
    if (cur && !cur.box.contains(e.target)) close(false);
  }, true);
  document.addEventListener('click', function (e) {
    if (pop && act(e.target)) return;
    if (isText(e.target)) open(field(e.target));
  });
  document.addEventListener('input', function (e) {
    if (!isText(e.target)) return;
    var f = field(e.target);
    setError(f, '');
    // Typing a whole date moves the open calendar to it.
    var d = cur && cur.box === f.box ? parse(f.text.value) : null;
    if (d) { view = dayView(d); render(false); }
  });
  document.addEventListener('focusout', function (e) {
    if (isText(e.target)) commit(field(e.target));
    // Tabbing out of the field (text box or popup) closes the popup.
    if (cur && e.relatedTarget && !cur.box.contains(e.relatedTarget)) close(false);
  });
  // Capture phase, so Escape closes the popup without also closing a modal.
  document.addEventListener('keydown', function (e) {
    var t = e.target;
    if (pop && pop.contains(t)) {
      if (gridKey(view, e)) render(true);
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(true); }
      return;  // Enter / Space click the focused button natively
    }
    if (!isText(t)) return;
    var f = field(t);
    if (e.key === 'ArrowDown') {
      e.preventDefault();
      if (!cur || cur.box !== f.box) open(f);
      render(true);
    } else if (e.key === 'Escape' && cur && cur.box === f.box) {
      e.preventDefault(); e.stopPropagation(); close(false);
    } else if (e.key === 'Enter') {
      e.preventDefault();  // apply the date; don't submit the form under it
      if (commit(f)) close(false);
    }
  }, true);
  window.addEventListener('resize', place);
  document.addEventListener('scroll', place, true);

  // ── Range picker ── Completions' date range (partials/_completions_range.html).
  // It works on a draft (rp.ends) while open; the hidden inputs change, and
  // cgt-range fires for htmx, only when a preset or Apply is clicked. Closing
  // any other way drops the draft. Typed dates follow the same rules as a date
  // field. rp.side is the end the next calendar click sets.
  var rp = null;

  function closeRange(refocus) {
    if (!rp) return;
    var r = rp;
    rp = null;  // first, so the focusout this causes doesn't commit anything
    r.pop.classList.remove('show');
    r.btn.setAttribute('aria-expanded', 'false');
    r.texts.forEach(function (t) { t.classList.remove('is-invalid'); });
    if (refocus) r.btn.focus();
  }
  function openRange(box, side) {
    closeRange(false);
    function q(s) { return box.querySelector(s); }
    var values = [q('[data-value="0"]'), q('[data-value="1"]')];
    var ends = values.map(function (i) { return fromIso(i.value); });
    rp = { box: box, btn: q('.cgt-rangepick__btn'), pop: q('.cgt-rangepick__pop'), custom: q('.cgt-rangepick__custom'),
           cal: q('.cgt-rangepick__cal'), error: q('.cgt-date__error'), range: q('[data-value="range"]'), values: values,
           texts: Array.prototype.slice.call(box.querySelectorAll('.cgt-rangepick__text')),
           ends: ends, side: side || 0, view: dayView(ends[side || 0] || ends[0] || ends[1] || today()), note: '' };
    rp.pop.classList.add('show');
    rp.btn.setAttribute('aria-expanded', 'true');
    drawRange();
    rangeMode(rp.range.value);
    if (side !== null) focusEnd(side);
  }
  function rangeMode(name) {  // which segment is lit; only Custom has the calendar
    rp.pop.querySelectorAll('[data-range]').forEach(function (b) {
      b.setAttribute('aria-pressed', b.getAttribute('data-range') === name ? 'true' : 'false');
    });
    rp.custom.hidden = name !== 'custom';
    placeRange();
  }
  function placeRange() {  // right edges lined up, kept on screen
    if (!rp) return;
    if (!document.body.contains(rp.box)) { rp = null; return; }  // swapped away
    var r = rp.btn.getBoundingClientRect(), h = rp.pop.offsetHeight, w = rp.pop.offsetWidth;
    var top = r.bottom + 4;
    if (top + h > window.innerHeight - 8 && r.top - h - 4 >= 8) top = r.top - h - 4;
    rp.pop.style.top = top + 'px';
    rp.pop.style.left = Math.max(8, Math.min(r.right - w, window.innerWidth - w - 8)) + 'px';
  }
  function backwards() { return !!rp.ends[0] && !!rp.ends[1] && rp.ends[0] > rp.ends[1]; }
  function isBad(k) { return rp.texts[k].classList.contains('is-invalid'); }
  function drawCal(focusGrid) {
    rp.cal.innerHTML = calHtml(rp.view, rp.ends);
    if (focusGrid) focusCell(rp.cal);
  }
  function drawRange(focusGrid) {
    drawBar();
    drawCal(focusGrid);
  }
  function drawBar() {
    rp.texts.forEach(function (t, k) {
      if (!isBad(k)) t.value = rp.ends[k] ? show(rp.ends[k]) : '';  // a bad one stays as typed
      t.closest('.cgt-rangepick__end').classList.toggle('is-active', rp.side === k);
    });
    var msg = isBad(0) || isBad(1) ? BAD : backwards() ? 'The start is after the end.' : rp.note;
    rp.error.textContent = msg;
    rp.error.hidden = !msg;
  }
  function commitEnd(k) {
    var d = parse(rp.texts[k].value);
    rp.texts[k].classList.toggle('is-invalid', d === false);
    if (d !== false) rp.ends[k] = d;
    return d !== false;
  }
  function focusEnd(k) { rp.texts[k].focus(); rp.texts[k].select(); }
  // A day was clicked: it becomes the active end, and the other end is next.
  // An end it has jumped past is cleared rather than left backwards.
  function pickDay(d) {
    var k = rp.side, other = 1 - k;
    var typing = rp.texts.indexOf(document.activeElement) >= 0, grid = rp.cal.contains(document.activeElement);
    rp.note = '';
    rp.ends[k] = d;
    rp.texts[k].classList.remove('is-invalid');
    if (backwards()) rp.ends[other] = null;
    rp.side = other;
    setFocusDay(rp.view, d);
    drawRange(grid);
    if (typing) { rp.stay = true; focusEnd(other); }  // stay: keep the month on screen
  }
  function applyRange(name) {
    if (name === 'custom') {
      var ok = [0, 1].map(commitEnd), none = !rp.ends[0] && !rp.ends[1];
      rp.note = none ? 'Pick a start or end date first.' : '';
      if (!ok[0] || !ok[1] || none || backwards()) {
        drawRange();
        placeRange();
        if (!ok[0] || !ok[1]) focusEnd(ok[0] ? 1 : 0);
        return;
      }
    }
    var r = rp;
    r.range.value = name;
    r.values.forEach(function (i, k) {
      i.disabled = name !== 'custom';
      if (name === 'custom') i.value = r.ends[k] ? toIso(r.ends[k]) : '';
    });
    // Built from nodes, never an HTML string, so no text is parsed as markup.
    function span(text, attrs) {
      var s = document.createElement('span');
      s.textContent = text;
      Object.keys(attrs).forEach(function (a) { s.setAttribute(a, attrs[a]); });
      return s;
    }
    function half(k, word) {
      return span(r.ends[k] ? show(r.ends[k]) : 'Any',
        { 'class': 'cgt-rangepick__half', 'data-end': String(k), title: 'Change the ' + word + ' date' });
    }
    var label = r.box.querySelector('.cgt-rangepick__label');
    if (name === 'custom') {
      label.replaceChildren(half(0, 'start'), ' ', span('→', { 'aria-hidden': 'true' }), ' ', half(1, 'end'));
    } else {
      label.textContent = r.pop.querySelector('[data-range="' + name + '"]').textContent;
    }
    closeRange(true);
    r.range.dispatchEvent(new Event('change', { bubbles: true }));  // Remember filters
    r.range.dispatchEvent(new CustomEvent('cgt-range', { bubbles: true }));  // refetch
  }

  document.addEventListener('mousedown', function (e) {
    if (!rp) return;
    if (!rp.box.contains(e.target)) closeRange(false);
    else if (rp.pop.contains(e.target) && !e.target.closest('.cgt-rangepick__end')) e.preventDefault();  // keep focus in the box being typed in
  }, true);
  document.addEventListener('click', function (e) {
    var btn = e.target.closest && e.target.closest('.cgt-rangepick__btn');
    if (btn) {
      var half = e.target.closest('[data-end]');
      if (half) openRange(btn.parentNode, +half.getAttribute('data-end'));
      else if (rp && rp.btn === btn) closeRange(true);
      else openRange(btn.parentNode, null);
      return;
    }
    if (!rp || !rp.pop.contains(e.target)) return;
    if (rp.fresh && e.target === rp.fresh) { rp.fresh.select(); rp.fresh = null; return; }
    var b = e.target.closest('button');
    if (!b) return;
    var v = rp.view, name = b.getAttribute('data-range'), a = b.getAttribute('data-cal') || b.getAttribute('data-rp');
    var pick = b.getAttribute('data-pick'), grid = rp.cal.contains(document.activeElement);
    if (name === 'custom') { rangeMode(name); focusEnd(0); }
    else if (name) applyRange(name);
    else if (a === 'prev' || a === 'next') { page(v, a === 'prev' ? -1 : 1); drawCal(grid); }
    else if (a === 'up') { zoomOut(v); drawCal(grid); }
    else if (a === 'apply') applyRange('custom');
    else if (a === 'clear') {
      rp.ends = [null, null];
      rp.texts.forEach(function (t) { t.classList.remove('is-invalid'); });
      rp.side = 0;
      rp.note = '';
      drawRange();
      focusEnd(0);
    }
    else if (pick !== null && v.mode === 'days') pickDay(fromIso(pick));
    else if (pick !== null) { zoomIn(v, +pick); drawCal(grid); }
  });
  document.addEventListener('focusin', function (e) {
    var k = rp ? rp.texts.indexOf(e.target) : -1;
    if (k < 0) return;
    rp.side = k;
    if (rp.ends[k] && !rp.stay) rp.view = dayView(rp.ends[k]);
    rp.stay = false;
    drawRange();
    e.target.select();
    rp.fresh = e.target;  // a mouse click drops that selection on mouseup; the click puts it back
  });
  document.addEventListener('focusout', function (e) {
    if (!rp) return;
    var k = rp.texts.indexOf(e.target);
    // Only redraw the calendar if the date moved: focus may be going into it
    // (ArrowDown), and a redraw would remove the day being focused.
    if (k >= 0) {
      var was = rp.ends[k];
      commitEnd(k);
      if (sameDay(rp.ends[k], was) || (!rp.ends[k] && !was)) drawBar();
      else drawRange(rp.cal.contains(e.relatedTarget));
    }
    if (e.relatedTarget && !rp.box.contains(e.relatedTarget)) closeRange(false);
  });
  document.addEventListener('input', function (e) {
    var k = rp ? rp.texts.indexOf(e.target) : -1;
    if (k < 0) return;
    rp.fresh = null;
    rp.note = '';
    e.target.classList.remove('is-invalid');
    rp.error.hidden = true;
    var d = parse(e.target.value);
    if (d) { rp.view = dayView(d); drawCal(false); }
  });
  document.addEventListener('keydown', function (e) {
    if (!rp || !rp.box.contains(e.target)) return;
    var k = rp.texts.indexOf(e.target);
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeRange(true); }
    else if (k >= 0 && e.key === 'ArrowDown') {  // into the grid, on the typed date if there is one
      e.preventDefault();
      if (commitEnd(k) && rp.ends[k]) setFocusDay(rp.view, rp.ends[k]);
      drawRange(true);
    }
    else if (k >= 0 && e.key === 'Enter') {  // From, then To, then Apply; never submits the form
      e.preventDefault();
      if (!commitEnd(k)) drawRange();
      else if (k === 0) focusEnd(1);
      else rp.pop.querySelector('[data-rp="apply"]').focus();
    }
    else if (rp.cal.contains(e.target) && gridKey(rp.view, e)) drawCal(true);
  }, true);
  window.addEventListener('resize', placeRange);
  document.addEventListener('scroll', placeRange, true);

  window.cgtDate = {
    // Fill a field from script by its id (the hidden input's), e.g. when the
    // Log completion modal is opened to edit an existing record.
    set: function (id, iso) { var f = field(document.getElementById(id)); if (f) setDate(f, fromIso(iso)); },
    // Today on this machine's clock, as ISO. Pages stay open for days in the
    // desktop app, so a default "today" is read when it's used, never baked
    // into the page when it was rendered.
    todayIso: function () { return toIso(today()); },
  };
})();
