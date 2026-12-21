// Pick-list reason chips and keyboard shortcuts (no inline script: CSP is script-src 'self').
(function () {
  document.addEventListener('click', function (e) {
    var b = e.target.closest ? e.target.closest('.chip-btn') : null;
    if (!b) return;
    var box = b.closest('.chips');
    var input = box && document.getElementById(box.getAttribute('data-for'));
    if (!input) return;
    input.value = b.textContent.trim();
    input.focus();
  });
  document.addEventListener('click', function (e) {
    if (e.target.closest && e.target.closest('[data-print]')) { window.print(); }
  });
  document.addEventListener('click', function (e) {
    var tr = e.target.closest ? e.target.closest('tr[data-href]') : null;
    if (!tr || e.target.closest('a, button, input, label, select, textarea')) return;
    go(tr.getAttribute('data-href'));
  });

  function go(url) {
    if (!url) return;
    if (window.__PAGES && url.charAt(0) === '/') {   // static demo: map app URLs to the saved pages
      var f = url.split(/[?#]/)[0].replace(/^\/+|\/+$/g, '').replace(/[^A-Za-z0-9]+/g, '_').slice(0, 80) || 'index';
      url = window.__PAGES.indexOf(f + '.html') >= 0 ? f + '.html' : 'missing.html';
    }
    window.location.href = url;
  }
  var pending = null, idx = -1;
  var jumps = { d: '/', r: '/results', s: '/reviews', n: '/notifications', u: '/inbox', w: '/wall' };
  function rows() { return Array.prototype.slice.call(document.querySelectorAll('tr[data-href]')); }
  function mark(i) {
    var r = rows();
    if (!r.length) return;
    idx = Math.max(0, Math.min(r.length - 1, i));
    r.forEach(function (x) { x.classList.remove('kb-on'); });
    r[idx].classList.add('kb-on');
    r[idx].scrollIntoView({ block: 'nearest' });
  }
  document.addEventListener('keydown', function (e) {
    var t = e.target, tag = (t.tagName || '').toLowerCase();
    if (e.ctrlKey || e.metaKey || e.altKey || tag === 'input' || tag === 'textarea' || tag === 'select' || t.isContentEditable) return;
    var k = e.key, help = document.getElementById('keyhelp');
    if (pending === 'g') {
      pending = null;
      if (jumps[k]) { e.preventDefault(); go(jumps[k]); }
      return;
    }
    if (k === 'g') { pending = 'g'; setTimeout(function () { pending = null; }, 1200); return; }
    if (k === '?') { e.preventDefault(); if (help) help.classList.toggle('on'); return; }
    if (k === 'Escape' && help) { help.classList.remove('on'); return; }
    if (k === '/') {
      var s = document.querySelector('[data-search]');
      e.preventDefault();
      if (s) { s.focus(); } else { go('/results'); }
      return;
    }
    if (k === 'j') { mark(idx + 1); return; }
    if (k === 'k') { mark(idx - 1); return; }
    if (k === 'Enter' && idx >= 0) { var r = rows()[idx]; if (r) go(r.getAttribute('data-href')); return; }
    if (k === 'n' || k === 'p') {
      var a = document.querySelector('a[data-key="' + k + '"]');
      if (a) { e.preventDefault(); a.click(); }
      return;
    }
    if (k === 'c') {
      var c = document.getElementById('comment-box');
      if (c) { e.preventDefault(); c.focus(); c.scrollIntoView({ block: 'center' }); }
    }
  });
  var help = document.getElementById('keyhelp');
  if (help) help.addEventListener('click', function (e) { if (e.target === help) help.classList.remove('on'); });
})();
