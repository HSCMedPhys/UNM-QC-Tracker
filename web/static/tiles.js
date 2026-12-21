// Charts for "My tiles". Each canvas carries its own data (computed on the server) in data-tile.
// Every point or bar has a link; hovering shows the value and clicking opens it.
(function () {
  function go(url) {
    if (!url) return;
    if (window.__PAGES) {                       // static demo: map app URLs to the saved pages
      const m = url.match(/^\/sessions\/(\d+)/);
      if (m && window.__go) { window.__go(m[1]); return; }
      const f = url.split(/[?#]/)[0].replace(/^\/+|\/+$/g, '').replace(/[^A-Za-z0-9]+/g, '_').slice(0, 80) || 'index';
      location = window.__PAGES.includes(f + '.html') ? f + '.html' : 'missing.html';
      return;
    }
    location = url;
  }
  const fmt = v => (v === null || v === undefined) ? '—' : +(+v).toPrecision(4);
  document.querySelectorAll('canvas[data-tile]').forEach(cv => {
    const c = JSON.parse(cv.dataset.tile);
    let cfg;
    const link = (els) => { if (!els.length) return null; const e = els[0]; return (c.datasets[e.datasetIndex].links || [])[e.index]; };
    const common = {animation: false, maintainAspectRatio: false, responsive: true,
      onHover: (e, els) => { e.native.target.style.cursor = link(els) ? 'pointer' : 'default'; },
      onClick: (e, els) => go(link(els))};
    const axes = (stacked, xtype) => ({
      x: {stacked: !!stacked, type: xtype || 'category', title: {display: !!c.x, text: c.x || ''},
          ticks: xtype === 'linear' ? {maxTicksLimit: 6, callback: v => new Date(v).toISOString().slice(5, 10)} : {maxRotation: 40, autoSkip: true}},
      y: {stacked: !!stacked, beginAtZero: c.type === 'bar', min: c.ymin, max: c.ymax, title: {display: !!c.y, text: c.y || ''}}});
    const foot = () => 'Click to open';
    if (c.type === 'doughnut') {
      const d = c.datasets[0], total = d.data.reduce((a, b) => a + b, 0);
      cfg = {type: 'doughnut', data: {labels: c.labels, datasets: [{data: d.data, backgroundColor: d.colors}]},
        options: {...common, plugins: {legend: {position: 'right'},
          tooltip: {callbacks: {label: i => `${i.label}: ${i.raw} (${total ? (100 * i.raw / total).toFixed(0) : 0}%)`, footer: foot}}}}};
    } else if (c.type === 'scatter_line') {
      cfg = {type: 'line', data: {datasets: c.datasets.map(d => ({label: d.label, data: d.points, borderColor: d.color,
          backgroundColor: d.color, borderWidth: 1.5, pointRadius: 3, tension: 0}))},
        options: {...common, interaction: {mode: 'nearest', intersect: false}, scales: axes(false, 'linear'),
          plugins: {legend: {labels: {boxWidth: 10, font: {size: 11}}},
            tooltip: {callbacks: {title: i => i.length ? new Date(i[0].parsed.x).toISOString().slice(0, 16).replace('T', ' ') : '',
                                  label: i => `${i.dataset.label}: ${fmt(i.parsed.y)}`, footer: foot}}}}};
    } else {
      cfg = {type: c.type, data: {labels: c.labels, datasets: c.datasets.map(d => ({label: d.label, data: d.data,
          backgroundColor: d.color, borderColor: d.color, borderWidth: c.type === 'line' ? 1.5 : 0, pointRadius: 3,
          spanGaps: true, tension: 0}))},
        options: {...common, interaction: {mode: c.type === 'line' ? 'nearest' : 'index', intersect: false},
          scales: axes(c.stacked),
          plugins: {legend: {display: c.datasets.length > 1, labels: {boxWidth: 10, font: {size: 11}}},
            tooltip: {callbacks: {label: i => `${i.dataset.label}: ${fmt(i.raw)}${c.y && c.y.includes('%') ? '%' : ''}`, footer: foot}}}}};
    }
    new Chart(cv, cfg);
  });
})();
