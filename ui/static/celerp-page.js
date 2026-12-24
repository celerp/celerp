// Copyright (c) 2026 Noah Severs
// SPDX-License-Identifier: LicenseRef-Proprietary
//
// Page handlers. A handler or short script the server renders is one call of a function here
// with JSON arguments (call() in ui/components/encode.py), so no value is ever written into
// script source. Each function does one job a page asks for in several places.

(function () {
  // htmx wires up swapped-in content (triggers, autofocus) when it settles, 20 ms after the
  // swap by default. In that gap an inline editor is on screen but deaf: a pick or a keystroke
  // is dropped and the editor never saves. The app animates nothing on settle, so settle at once
  // and every swapped element listens from the moment it appears.
  htmx.config.defaultSettleDelay = 0;

  function byId(id) { return document.getElementById(id); }

  // ---------------------------------------------------------------- click-to-edit cells
  // o.url: the cell's display address; o.target: the selector of the element it replaces,
  // looked up from the editor (default 'td'); o.swap: htmx swap (default outerHTML).
  function restoreCell(el, o) {
    htmx.ajax('GET', o.url, {target: el.closest(o.target || 'td'), swap: o.swap || 'outerHTML'});
  }

  // Keydown on an editor: Escape puts the display cell back without saving; with o.enter,
  // Enter saves by leaving the field ('blur') or by firing its htmx blur trigger ('trigger').
  function celerpCellKey(el, ev, o) {
    if (ev.key === 'Escape') {
      el._escaping = true;
      restoreCell(el, o);
      ev.preventDefault();
      if (o.stop) ev.stopPropagation();
    } else if (ev.key === 'Enter' && o.enter) {
      ev.preventDefault();
      if (o.enter === 'trigger') htmx.trigger(el, 'blur'); else el.blur();
    }
  }

  // Blur on an editor that saves some other way: put the display cell back unless Escape already
  // did. o.when 'unchanged': only when the value is the one it opened with (el._v); 'empty': only
  // when it is blank and was never typed in.
  function celerpCellBlur(el, o) {
    if (el._escaping) return;
    if (o.when === 'unchanged' && el.value !== el._v) return;
    if (o.when === 'empty' && (el.value.trim() || el.dataset.dirty)) return;
    restoreCell(el, o);
  }

  // An editor that saves on blur once it has settled: focus it after the cell's own swap and
  // send its value with PATCH to url on the first blur, unless Escape put the cell back.
  function celerpCellSaveOnBlur(id, url) {
    requestAnimationFrame(function () {
      var el = byId(id);
      if (!el) return;
      el._ready = false;
      setTimeout(function () { el._ready = true; el.focus(); }, 350);
      el.addEventListener('blur', function () {
        if (!el._ready || el._escaping) return;
        htmx.ajax('PATCH', url, {target: el.closest('td'), swap: 'outerHTML', values: {value: el.value}});
      }, {once: true});
    });
  }

  // A select whose `sentinel` option adds a new entry elsewhere: open url (in a new tab when
  // newTab) and put the select back on `restore`.
  function celerpAddNew(el, sentinel, url, newTab, restore) {
    if (el.value !== sentinel) return;
    if (newTab) { celerpOpen(url, '_blank'); el.value = restore || ''; } else celerpGo(url);
  }

  // Call the page function named fn with the remaining arguments after ms milliseconds.
  function celerpLater(ms, fn) {
    var args = Array.prototype.slice.call(arguments, 2);
    setTimeout(function () { window[fn].apply(null, args); }, ms);
  }

  // ---------------------------------------------------------------- elements by id
  function celerpClick(id) { var el = byId(id); if (el) el.click(); }
  function celerpClear(id) { var el = byId(id); if (el) el.replaceChildren(); }
  function celerpToggleOpen(id) { var el = byId(id); if (el) el.classList.toggle('open'); }
  function celerpShowModal(id) { var el = byId(id); if (el) el.showModal(); }

  // Open the dialog id once when sessionStorage holds key (a page reload asked for it).
  function celerpShowModalOnce(key, id) {
    if (!sessionStorage.getItem(key)) return;
    sessionStorage.removeItem(key);
    celerpShowModal(id);
  }

  // Set each element named by id in `values` to its value.
  function celerpSetValues(values) {
    Object.keys(values).forEach(function (id) { var el = byId(id); if (el) el.value = values[id]; });
  }

  // ---------------------------------------------------------------- navigation
  // Go to prefix + the field's value (URL-encoded) + suffix.
  function celerpGoWith(el, prefix, suffix) {
    celerpGo(prefix + encodeURIComponent(el.value) + (suffix || ''));
  }

  // Escape on a form leaves it for url.
  function celerpGoOnEscape(ev, url) {
    if (ev.key === 'Escape') celerpGo(url);
  }

  // Open url in the system browser on the desktop app, else in a new tab.
  function celerpOpenExternal(url) {
    if (window.celerp && window.celerp.openExternal) window.celerp.openExternal(url);
    else celerpOpen(url, '_blank');
  }

  // A pager link: hand its address to the page's own navigation function `fn`.
  function celerpPageLink(el, ev, fn) {
    ev.preventDefault();
    window[fn](el.getAttribute('href'));
  }

  // The page-size select: its value is the address to load, through the page's function `fn`,
  // into `target` (htmx), or as a plain navigation.
  function celerpPageSize(el, fn, target) {
    if (fn) window[fn](el.value);
    else if (target) htmx.ajax('GET', el.value, {target: target, select: target, swap: 'outerHTML'});
    else celerpGo(el.value);
  }

  // ---------------------------------------------------------------- sign-in continuation
  // The action a sign-in was started for, fired once after the signed-in panel settles.
  var RESUME_STEPS = {
    // Reload with a one-shot sessionStorage marker the reloaded page reads.
    reloadWith: function (key) { sessionStorage.setItem(key, '1'); location.reload(); },
    go: function (url) { celerpGo(url); },
    submit: function (id) { var f = byId(id); if (f) f.requestSubmit(); },
    // Close the account modal (its trigger element must stay in the DOM) and fire the
    // staged request on #account-resume.
    fire: function () {
      var d = byId('account-gate-modal');
      if (d) d.close();
      var el = byId('account-resume');
      if (el) htmx.trigger(el, 'celerp-resume');
    }
  };

  // Run RESUME_STEPS[step](arg) on the next htmx:afterSettle (htmx runs the script that calls
  // this before it wires the resume element's listeners), at most once per key in 30 seconds.
  function celerpResume(key, step, arg) {
    var last = parseInt(sessionStorage.getItem(key) || '0', 10);
    if (Date.now() - last < 30000) return;
    sessionStorage.setItem(key, String(Date.now()));
    document.body.addEventListener('htmx:afterSettle', function h() {
      document.body.removeEventListener('htmx:afterSettle', h);
      RESUME_STEPS[step](arg);
    });
  }

  // ---------------------------------------------------------------- requests
  // GET url into target (htmx, outerHTML).
  function celerpLoad(url, target) {
    htmx.ajax('GET', url, {target: target, swap: 'outerHTML'});
  }

  // Ask `question`; on yes, DELETE url and swap the answer over target.
  function celerpConfirmDelete(question, url, target) {
    celerpConfirm(question).then(function (yes) {
      if (yes) htmx.ajax('DELETE', url, {target: target, swap: 'outerHTML'});
    });
  }

  // POST url and swap the answer over target, instead of following the link.
  function celerpPost(ev, url, target) {
    ev.preventDefault();
    htmx.ajax('POST', url, {target: target, swap: 'outerHTML'});
  }

  // After a request: open the dialog id when it answered with something to show, else toast
  // `failed`.
  // Submit the element's form without the fields matching selector (they are disabled first), so
  // filters the change makes stale are not sent.
  function celerpSubmitWithout(el, selector) {
    var f = el.form;
    f.querySelectorAll(selector).forEach(function (i) { i.disabled = true; });
    f.submit();
  }

  // Close a hint for good in this browser (ui/components/cards.py dismissible).
  function celerpDismissHint(key) {
    localStorage.setItem(key, '1');
    document.getElementById(key).remove();
  }

  function celerpShowModalOnAnswer(ev, id, failed) {
    if (!ev.detail.successful) { if (window.celerpToast) celerpToast(failed, 'error'); return; }
    if (ev.detail.xhr.getResponseHeader('HX-Reswap') !== 'none') celerpShowModal(id);
  }

  // A toast once the page has loaded: `action` is an optional {href, label} link.
  function celerpToastWhenReady(message, kind, sticky, action) {
    function show() { if (window.celerpToast) celerpToast(message, kind, sticky, action || undefined); }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', show);
    else show();
  }

  // Copy the text of input id, then mark the button done for a moment. execCommand on the
  // selected input covers plain-HTTP (LAN) origins, where navigator.clipboard does not exist.
  function celerpCopyField(btn, id) {
    var i = byId(id);
    i.select();
    try { document.execCommand('copy'); } catch (e) { /* the clipboard API below covers it */ }
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(i.value);
    btn.classList.add('share-url__copy--done');
    setTimeout(function () { btn.classList.remove('share-url__copy--done'); }, 1500);
  }

  // ---------------------------------------------------------------- column setup
  // A user's column setup for each table lives on the server, so every device shows the same
  // columns. The page carries a table's saved layout ({vis, order, widths}); the first script
  // to name a table seeds it, later scripts and re-rendered fragments read the copy this page
  // holds, and each change is saved back.
  var columnLayouts = {};
  function celerpColumns(table, saved) {
    if (!(table in columnLayouts)) {
      columnLayouts[table] = saved || {};
      importBrowserColumns(table);
    }
    function put(part, value) {
      var entry = {}; entry[part] = value;
      columnLayouts[table] = Object.assign({}, columnLayouts[table], entry);
      return entry;
    }
    return {
      get: function (part) { return columnLayouts[table][part] || null; },
      // What the page shows until the user changes it: held for the other scripts, not saved.
      hold: put,
      // The page shows the whole change; the save leaves out what a setup cannot hold, so one
      // column with an overlong key does not lose the others their setup (GEN-084).
      set: function (part, value) {
        put(part, value);
        var change = {}, kept = {}; kept[part] = columnParts[part](value); change[table] = kept;
        saveColumns(change);
      }
    };
  }
  // Every column setup write of this page (a change, a reset, the move of a browser copy) goes
  // through one queue: each is sent once the one before it has answered or failed, so the
  // server applies them in the order the user made them and the newest always lands last.
  var columnWrites = Promise.resolve();
  function postColumns(change, keepSaved) {
    var sent = columnWrites.then(function () {
      return celerpFetch(keepSaved ? '/column-prefs/keep-saved' : '/column-prefs', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                           body: JSON.stringify(change)});
    });
    columnWrites = sent.catch(function () {});
    return sent;
  }
  function saveColumns(change) {
    return postColumns(change).then(function (r) {
      if (r.ok) return true;
      return r.text().then(function (body) {
        showGlobalUiError(serverErrorText(r.headers.get('Content-Type'), body) || window.__shellI18n.requestFailed);
        return false;
      });
    }).catch(function () { showGlobalUiError(window.__shellI18n.networkError); return false; });
  }

  // Before the setup lived on the server each browser kept its own copy. The first page that
  // names a table moves this browser's copy into the user's setup, filling only the parts the
  // user has not saved: the server judges that under its lock, so a part saved since (on this
  // device or another) is never replaced by the older copy. Each part is first cut down to the
  // values a setup can hold (a part with none left is not a setup and is cleared), then sent on
  // its own, and its copy is cleared once the server has answered it. A part the server refuses,
  // or that got no answer, stays for the next load.
  // The keys a setup holds (celerp/routers/companies.py _ColumnKey): 1 to 100 characters, none
  // of them a control character. Counted in characters, as the server counts them.
  var columnKey = function (k) { var n = Array.from(k).length; return n > 0 && n <= 100 && !/[\u0000-\u001f\u007f-\u009f]/.test(k); };
  var columnParts = {
    vis: function (v) {
      var out = {};
      Object.keys(v).slice(0, 200).forEach(function (k) { if (columnKey(k) && typeof v[k] === 'boolean') out[k] = v[k]; });
      return out;
    },
    order: function (v) {
      return Array.isArray(v) ? v.filter(function (k) { return typeof k === 'string' && columnKey(k); }).slice(0, 200) : [];
    },
    widths: function (v) {
      var out = {};
      Object.keys(v).slice(0, 200).forEach(function (k) {
        var w = v[k];
        if (columnKey(k) && ((typeof w === 'string' && w.length <= 20) || (typeof w === 'number' && isFinite(w)))) out[k] = w;
      });
      return out;
    }
  };
  function browserColumnKeys(table) {
    return table.indexOf('doc_lines_') === 0 ? {widths: 'celerp_dline_wpct_' + table.slice(10) + '_v2'}
      : {vis: 'celerp_cols_' + table, order: 'celerp_col_order_' + table, widths: 'celerp_col_widths_' + table};
  }
  function importBrowserColumns(table) {
    var keys = browserColumnKeys(table);
    var found = {};
    try {
      Object.keys(keys).forEach(function (part) {
        var raw = localStorage.getItem(keys[part]), value = null;
        if (raw === null) return;
        try { value = JSON.parse(raw); } catch (e) { /* not a setup */ }
        value = value && typeof value === 'object' ? columnParts[part](value) : null;
        if (value && Object.keys(value).length) found[part] = value;
        else localStorage.removeItem(keys[part]);
      });
    } catch (e) { return; }  // this browser keeps no storage
    if (!Object.keys(found).length) return;
    columnLayouts[table] = Object.assign({}, found, columnLayouts[table]);
    Object.keys(found).forEach(function (part) {
      var entry = {}, change = {}; entry[part] = found[part]; change[table] = entry;
      postColumns(change, true).then(function (r) { if (r.ok) localStorage.removeItem(keys[part]); }).catch(function () {});
    });
  }

  // Forget the saved column setup of the given tables, then reload to show the defaults. A
  // reset the server kept also clears this browser's old copy of those tables, which a move
  // that failed or got no answer left behind and the next load would otherwise bring back.
  // A save that failed changed nothing, so the page stays and keeps its error on screen.
  function celerpResetColumns(tables) {
    var change = {};
    tables.forEach(function (t) { change[t] = null; });
    saveColumns(change).then(function (saved) {
      if (!saved) return;
      try {
        tables.forEach(function (t) {
          var keys = browserColumnKeys(t);
          Object.keys(keys).forEach(function (part) { localStorage.removeItem(keys[part]); });
        });
      } catch (e) { /* this browser keeps no storage */ }
      location.reload();
    });
  }

  // An inline panel's Cancel, or Escape on it (given ev), removes the element it sits in.
  function celerpRemoveClosest(el, selector, ev) {
    if (ev && ev.key !== 'Escape') return;
    var box = el.closest(selector);
    if (box) box.remove();
  }

  window.celerpCellKey = celerpCellKey;
  window.celerpCellBlur = celerpCellBlur;
  window.celerpCellSaveOnBlur = celerpCellSaveOnBlur;
  window.celerpAddNew = celerpAddNew;
  window.celerpLater = celerpLater;
  window.celerpClick = celerpClick;
  window.celerpClear = celerpClear;
  window.celerpToggleOpen = celerpToggleOpen;
  window.celerpShowModal = celerpShowModal;
  window.celerpShowModalOnce = celerpShowModalOnce;
  window.celerpSetValues = celerpSetValues;
  window.celerpGoWith = celerpGoWith;
  window.celerpGoOnEscape = celerpGoOnEscape;
  window.celerpOpenExternal = celerpOpenExternal;
  window.celerpResume = celerpResume;
  window.celerpPageLink = celerpPageLink;
  window.celerpPageSize = celerpPageSize;
  window.celerpLoad = celerpLoad;
  window.celerpConfirmDelete = celerpConfirmDelete;
  window.celerpPost = celerpPost;
  window.celerpSubmitWithout = celerpSubmitWithout;
  window.celerpDismissHint = celerpDismissHint;
  window.celerpShowModalOnAnswer = celerpShowModalOnAnswer;
  window.celerpToastWhenReady = celerpToastWhenReady;
  window.celerpCopyField = celerpCopyField;
  window.celerpColumns = celerpColumns;
  window.celerpResetColumns = celerpResetColumns;
  window.celerpRemoveClosest = celerpRemoveClosest;
})();

// ---------------------------------------------------------------- detail views (GEN-065)
// A record's sections as tabs: the server renders the tab bar and every pane; this only shows
// one pane, moves between tabs by arrow keys, remembers the tab for the page across a reload,
// and opens the pane an in-page link points into. Hidden panes stay in the page, so their
// unsaved input and lazy parts are kept.
(function () {
  var KEY = 'celerp_detail_tab:';
  function store(get, k, v) {
    try { return get ? sessionStorage.getItem(k) : sessionStorage.setItem(k, v); } catch (e) { return null; }
  }
  function show(root, key, focus) {
    var tab = root.querySelector('.detail-tab[data-pane="' + key + '"]');
    if (!tab) return false;
    root.querySelectorAll('.detail-tab').forEach(function (b) {
      var on = b === tab;
      b.setAttribute('aria-selected', on ? 'true' : 'false');
      b.tabIndex = on ? 0 : -1;
    });
    // The tab row stays where the reader clicked it (SAL-024): when a shorter pane would end the
    // page above the window's bottom, pulling the row down, the views keep the height the window
    // needs and the page keeps its scroll.
    var bar = root.querySelector('.detail-tabs'), y = window.scrollY, top = bar.getBoundingClientRect().top;
    root.style.minHeight = '';
    root.querySelectorAll(':scope > .detail-pane').forEach(function (p) {
      p.hidden = p.dataset.pane !== key && !root.classList.contains('detail-views--list');
    });
    for (var i = 0, shift; i < 3 && (shift = bar.getBoundingClientRect().top - top) > 0.5; i++) {
      root.style.minHeight = (root.getBoundingClientRect().height + shift) + 'px';
      window.scrollTo(window.scrollX, y);
    }
    if (focus) tab.focus();
    store(false, KEY + location.pathname, key);
    return true;
  }
  function openTarget(id) {
    var el = id && document.getElementById(id);
    var pane = el && el.closest('.detail-pane');
    if (!pane) return;
    var root = pane.closest('.detail-views');
    show(root, pane.dataset.pane);
    if (root.classList.contains('detail-views--list')) pane.classList.remove('detail-pane--closed');
    el.scrollIntoView({block: 'start'});
  }
  // List view (GEN-066): every pane shows as a card that its own header opens and closes. The
  // choice is kept for every record in localStorage; a blocked storage just keeps tabs.
  var VIEW = 'celerp_detail_view';
  function viewPref() { try { return localStorage.getItem(VIEW) || 'tabs'; } catch (e) { return 'tabs'; } }
  function setPane(p, open) {
    p.classList.toggle('detail-pane--closed', !open);
    var h = p.querySelector(':scope > .detail-pane-head');
    if (h) h.setAttribute('aria-expanded', open ? 'true' : 'false');
  }
  function current(root) {
    var tab = root.querySelector('.detail-tab[aria-selected="true"]');
    return tab ? tab.dataset.pane : null;
  }
  function setView(root, view, keepPlace) {
    var list = view === 'list';
    var key = current(root);
    if (keepPlace && !list) {
      // Open the tab of the section nearest the top of the window.
      var top = null;
      root.querySelectorAll(':scope > .detail-pane').forEach(function (p) {
        if (top === null && p.getBoundingClientRect().bottom > 80) top = p.dataset.pane;
      });
      key = top || key;
    }
    root.classList.toggle('detail-views--list', list);
    root.style.minHeight = '';
    root.querySelectorAll(':scope > .detail-pane').forEach(function (p) {
      p.hidden = !list && p.dataset.pane !== key;
    });
    if (!list && key) show(root, key);
    document.querySelectorAll('.detail-view-toggle').forEach(function (b) {
      var t = list ? b.dataset.titleTabs : b.dataset.titleList;
      b.dataset.tip = t; b.setAttribute('aria-label', t); b.setAttribute('aria-pressed', list ? 'true' : 'false');
    });
    // The reader's tab stays open as a card; the page does not scroll, so the header and this
    // switch stay where they were (INV-033).
    if (keepPlace && list && key) setPane(root.querySelector('#dv-pane-' + key), true);
  }
  // In list view a card's head names its section, so the section's own header saying the same
  // (History, Files, Related records, Payments, GL impact, in any case) is marked and shows only in tab view (INV-033). A
  // header that opens its own card (a summary) stays. Lazy sections are marked as they arrive.
  function markRepeats(root) {
    root.querySelectorAll(':scope > .detail-pane').forEach(function (p) {
      var head = p.querySelector(':scope > .detail-pane-head');
      var title = head && head.firstChild ? head.firstChild.textContent.trim().toLowerCase() : '';
      p.querySelectorAll('.section-title').forEach(function (el) {
        var h = el.closest('.section-header');
        if (title && h && h.tagName !== 'SUMMARY' && el.textContent.trim().toLowerCase() === title) h.classList.add('section-header--pane-title');
      });
    });
  }
  document.addEventListener('click', function (ev) {
    var tog = ev.target.closest && ev.target.closest('.detail-view-toggle');
    var root = document.querySelector('[data-detail-views]');
    if (tog && root) {
      var next = root.classList.contains('detail-views--list') ? 'tabs' : 'list';
      try { localStorage.setItem(VIEW, next); } catch (e) {}
      setView(root, next, true);
      return;
    }
    var head = ev.target.closest && ev.target.closest('.detail-pane-head');
    if (head) { var p = head.parentElement; setPane(p, p.classList.contains('detail-pane--closed')); return; }
    var all = ev.target.closest && ev.target.closest('[data-dv-all]');
    if (all) {
      all.closest('.detail-views').querySelectorAll(':scope > .detail-pane').forEach(function (p) {
        setPane(p, all.dataset.dvAll === 'open');
      });
    }
  });
  function init(root) {
    if (root._dv) return;
    root._dv = true;
    // A link that names its tab (?tab=) wins over the tab remembered for the page.
    var saved = root.dataset.dvInitial || store(true, KEY + location.pathname);
    if (saved) show(root, saved);
    setView(root, viewPref(), false);
    root.querySelector('.detail-tabs').addEventListener('click', function (ev) {
      var b = ev.target.closest('.detail-tab');
      if (b) show(root, b.dataset.pane);
    });
    root.querySelector('.detail-tabs').addEventListener('keydown', function (ev) {
      var tabs = Array.prototype.slice.call(root.querySelectorAll('.detail-tab'));
      var i = tabs.indexOf(document.activeElement);
      if (i < 0) return;
      var n = {ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1}[ev.key];
      if (n === undefined) return;
      ev.preventDefault();
      n = (n + tabs.length) % tabs.length;
      show(root, tabs[n].dataset.pane, true);
    });
  }
  function initAll() {
    document.querySelectorAll('[data-detail-views]').forEach(function (root) { init(root); markRepeats(root); });
  }
  // The address's target opens once, as the page loads: a later swap leaves the reader where they are.
  document.addEventListener('DOMContentLoaded', function () {
    initAll();
    if (location.hash) openTarget(location.hash.slice(1));
  });
  document.addEventListener('htmx:afterSettle', function (ev) {
    initAll();
    // A lazy pane fills its tab's count once its content arrives.
    var pane = ev.target.closest && ev.target.closest('.detail-pane');
    var c = pane && pane.querySelector('[data-pane-count]');
    if (!c) return;
    document.querySelectorAll('.tab-count[data-count-for="' + pane.dataset.pane + '"]').forEach(function (pill) {
      pill.textContent = c.dataset.paneCount; pill.hidden = false;
    });
  });
  document.addEventListener('click', function (ev) {
    var a = ev.target.closest && ev.target.closest('a[href^="#"]');
    if (a && a.getAttribute('href').length > 1) openTarget(a.getAttribute('href').slice(1));
  });
})();

// ---------------------------------------------------------------- list pages (GEN-069)
// On a tall, wide window a list page fills it: its table box ([data-list-fill] .table-scroll-wrap)
// is sized so the page ends at the window's bottom and only the rows scroll, under a header
// that sticks to the top of the box (app.css .rows-scroll). A short or narrow window keeps the
// normal page scroll and its pinned header. The footer's first row shows the totals of every
// match, or "N selected" with the selection's own totals while rows are selected.
(function () {
  var MIN_ROWS_H = 240;
  var roomy = window.matchMedia ? window.matchMedia('(min-width: 900px) and (min-height: 760px)') : null;
  // A short page leaves the main area taller than its content (the shell keeps the page footer at
  // the window's bottom): that empty space is the room the box grows into.
  function slack(root) {
    var main = root.closest('.main-content');
    if (!main) return 0;
    // A range over the content measures through wrappers that draw no box (display: contents).
    var range = document.createRange();
    range.selectNodeContents(main);
    var end = range.getBoundingClientRect().bottom;
    var pad = parseFloat(getComputedStyle(main).paddingBottom) || 0;
    return Math.max(0, Math.floor(main.getBoundingClientRect().bottom - pad - end));
  }
  function fit() {
    document.querySelectorAll('[data-list-fill]').forEach(function (root) {
      var wrap = root.querySelector('.table-scroll-wrap');
      if (!wrap) return;
      // Measuring uncaps the box, which drops its scroll; a refit (a resize, a banner opening
      // above, a swap) puts it back, so the reader stays on the rows they were looking at.
      var scrolled = wrap.scrollTop;
      wrap.classList.remove('rows-scroll');
      wrap.style.removeProperty('--rows-h');
      if (!roomy || !roomy.matches) return;
      var box = wrap.getBoundingClientRect();
      var top = box.top + window.scrollY;
      // Everything after the box (footer, pager, the page's own bottom space) stays as it is.
      var after = document.documentElement.scrollHeight - (box.bottom + window.scrollY);
      var h = Math.floor(window.innerHeight - top - after + slack(root));
      // The box takes all of that height, with few rows too, so the card ends at the same place
      // on every list and its footer is pinned at the card's foot (GEN-094).
      if (h < MIN_ROWS_H) return;
      wrap.style.setProperty('--rows-h', h + 'px');
      wrap.classList.add('rows-scroll');
      wrap.scrollTop = scrolled;
    });
  }
  // The journal entry just posted (ACC-013) can sit deep in its page, or be its very last row when
  // a back-dated entry widened the range. Its fragment scrolls the window before the box is
  // capped, and never the box itself. Keeping the box's scroll keeps its top edge, not the row:
  // a shrink can cut the row off, and a window too short for the box hands the scrolling back to
  // the page. So after every refit, bring the row into view in whichever of them scrolls now,
  // until the reader scrolls themselves. Only their own input lets it go: a scroll event cannot
  // tell theirs from one the resize or the refit caused.
  var anchored = true;
  ['wheel', 'touchmove', 'keydown', 'pointerdown'].forEach(function (type) {
    window.addEventListener(type, function () { anchored = false; }, {capture: true, passive: true});
  });
  function showPosted() {
    if (!anchored) return;
    var row = document.getElementById('journal-posted-entry');
    if (row) row.scrollIntoView({block: 'center'});
  }
  var queued = false;
  function later() {
    if (queued) return;
    queued = true;
    requestAnimationFrame(function () { queued = false; fit(); showPosted(); });
  }
  document.addEventListener('DOMContentLoaded', later);
  window.addEventListener('resize', later);
  // A search's results start at their first row, also where the box outlives the swap (the
  // planning board and the work orders swap the table inside it).
  document.addEventListener('htmx:afterSwap', function (ev) {
    var by = ev.detail.requestConfig && ev.detail.requestConfig.elt;
    if (!by || !by.matches('.search-input')) return;
    document.querySelectorAll('[data-list-fill] .table-scroll-wrap').forEach(function (w) { w.scrollTop = 0; });
  });
  document.addEventListener('htmx:afterSettle', later);
  if (roomy && roomy.addEventListener) roomy.addEventListener('change', later);

  // "N selected": the selected rows' own totals in place of the totals of every match.
  // As fmt_money: sign, the currency's symbol, then the amount at its decimal places.
  function money(n, sel) {
    var dp = parseInt(sel.dataset.dp || '2', 10);
    var s = Math.abs(n).toLocaleString('en-US', {minimumFractionDigits: dp, maximumFractionDigits: dp});
    return (n < 0 ? '-' : '') + (sel.dataset.symbol || '') + s;
  }
  function amount(n) { return (Math.round(n * 1000) / 1000).toLocaleString('en-US'); }
  function entries(root) {
    // The inventory keeps its selection across pages (CelerpSelection); other lists select
    // the rows on the page, ticked by their own box or by a bulk toolbar's (.bulk-select).
    if (root.querySelector('.row-select') && window.CelerpSelection) {
      var all = window.CelerpSelection.all();
      return Object.keys(all).map(function (k) { return all[k] || {}; });
    }
    return Array.prototype.map.call(root.querySelectorAll('[data-list-row]:checked, tr:not(.dp-row-hidden) .bulk-select:checked'), function (cb) {
      return cb.dataset;
    });
  }
  function showSelection(root) {
    var sel = root.querySelector('.list-footer-selected');
    var totals = root.querySelector('.list-footer-totals');
    if (!sel) return;
    var rows = entries(root);
    var sums = JSON.parse(sel.dataset.sums || '[]');
    if (!rows.length) { sel.hidden = true; if (totals) totals.hidden = false; return; }
    var parts = [sel.dataset.n.replace('{n}', rows.length)];
    sums.forEach(function (s) {
      var by = {};
      rows.forEach(function (r) {
        var v = parseFloat(r[s.field]);
        if (!isFinite(v) || !v) return;
        var unit = s.unit ? (r[s.unit] || '') : '';
        by[unit] = (by[unit] || 0) + v;
      });
      Object.keys(by).forEach(function (unit) {
        var label = unit ? s.label + ' (' + ((s.units || {})[unit] || unit) + ')' : s.label;
        parts.push(label + ': ' + (s.money ? money(by[unit], sel) : amount(by[unit])));
      });
    });
    var unvalued = rows.filter(function (r) { return r.unvalued; }).length;
    if (unvalued && sel.dataset.unvalued) parts.push(sel.dataset.unvalued.replace('{n}', unvalued));
    sel.replaceChildren.apply(sel, parts.map(function (p) {
      var s = document.createElement('span'); s.className = 'doc-summary-item'; s.textContent = p; return s;
    }));
    sel.hidden = false;
    if (totals) totals.hidden = true;
  }
  function refresh() { document.querySelectorAll('[data-list-fill]').forEach(showSelection); }
  document.addEventListener('change', function (ev) {
    var root = ev.target.closest && ev.target.closest('[data-list-fill]');
    if (root && ev.target.type === 'checkbox') setTimeout(function () { showSelection(root); }, 0);
  });
  document.addEventListener('DOMContentLoaded', refresh);
  document.addEventListener('htmx:afterSettle', refresh);
  // A cleared selection (the inventory's Clear, or a bulk action's HX-Trigger) unticks rows
  // without a change event.
  document.addEventListener('celerpSelectionClear', function () { setTimeout(refresh, 0); });
  document.addEventListener('click', function (ev) {
    if (ev.target.closest && ev.target.closest('#bulk-clear-btn, .bulk-clear')) setTimeout(refresh, 0);
  });
})();

// ---------------------------------------------------------------- document More menu (GEN-064)
// The header's More (<details class="doc-more">): one open at a time, closed by a click outside it
// or by Escape (which hands focus back to its button). On open, a menu that would run past the
// window's right edge lines up with the button's right edge instead. A list's Columns menu
// (.column-manager: a button and its menu) closes on the same Escape (INV-037).
(function () {
  function closeColumns(m) {
    m.style.display = 'none';
    var b = m.parentNode.querySelector(':scope > button');
    if (b) b.focus();
  }
  function close(d, focus) {
    d.open = false;
    // A step opened inside the menu (Void, Delete) folds with it: reopened, More lists its actions.
    d.querySelectorAll('details[open]').forEach(function (n) { n.open = false; });
    var s = focus && d.querySelector(':scope > summary');
    if (s) s.focus();
  }
  // toggle does not bubble: listen in the capture phase.
  document.addEventListener('toggle', function (ev) {
    var d = ev.target;
    if (!d.classList || !d.classList.contains('doc-more') || !d.open) return;
    document.querySelectorAll('.doc-more[open]').forEach(function (o) { if (o !== d) close(o); });
    var menu = d.querySelector(':scope > .doc-more-menu');
    if (!menu) return;
    menu.classList.remove('doc-more-menu--end');
    if (menu.getBoundingClientRect().right > document.documentElement.clientWidth) menu.classList.add('doc-more-menu--end');
  }, true);
  document.addEventListener('click', function (ev) {
    // The path as it was when clicked: the click may have redrawn its own button. Answering a
    // dialog the menu opened leaves the menu as it is.
    if (ev.target.closest && ev.target.closest('dialog')) return;
    var path = ev.composedPath();
    document.querySelectorAll('.doc-more[open]').forEach(function (d) { if (!path.includes(d)) close(d); });
  });
  document.addEventListener('keydown', function (ev) {
    // A dialog opened from the menu takes Escape first, and so does a field that handles it
    // itself (a reason field backs out of its own step only).
    if (ev.key !== 'Escape' || ev.defaultPrevented || document.querySelector('dialog[open]')) return;
    document.querySelectorAll('.doc-more[open]').forEach(function (d) { close(d, true); });
    document.querySelectorAll('.column-manager > .column-menu').forEach(function (m) { if (m.style.display !== 'none') closeColumns(m); });
  });
})();

// A list's Columns menu, as it opens: its height is held to the room left below it in the window,
// so a long one scrolls inside instead of running past the bottom edge (INV-037).
function celerpFitMenu(menu) {
  menu.style.maxHeight = Math.max(160, document.documentElement.clientHeight - menu.getBoundingClientRect().top - 8) + 'px';
}
