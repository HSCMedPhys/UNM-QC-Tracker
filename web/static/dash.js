// Pinned "compare across machines" charts on the dashboard (trend charts are drawn by trends.js).
const DASH_PALETTE = ['#0f6f6a', '#b8322a', '#2e7d4f', '#c27c0e', '#6d3fa8', '#0f9aa8', '#c2410c', '#64748b'];
document.querySelectorAll('canvas[data-compare]').forEach(async (cv) => {
  const q = new URLSearchParams({metric: cv.dataset.compare, days: cv.dataset.days, scanners: cv.dataset.scanners});
  const r = await fetch('/api/compare?' + q); if (!r.ok) return;
  const d = await r.json();
  const tol = cv.parentElement.querySelector('.cmp-tol');
  if (tol) tol.textContent = 'Tolerance: ' + d.tolerance;
  const ds = d.series.map((s, i) => ({label: s.name, data: s.points.map(p => ({x: p.t, y: p.v, s: p.session})),
    borderColor: DASH_PALETTE[i % DASH_PALETTE.length], backgroundColor: DASH_PALETTE[i % DASH_PALETTE.length],
    borderWidth: 1.5, pointRadius: 3, tension: 0}));
  const units = d.units ? ' ' + d.units : '';
  new Chart(cv, {type: 'line', data: {datasets: ds}, options: {animation: false,
    interaction: {mode: 'nearest', intersect: false},
    plugins: {legend: {labels: {boxWidth: 10, font: {size: 11}}},
              tooltip: {callbacks: {title: items => new Date(items[0].parsed.x).toISOString().slice(0, 16).replace('T', ' '),
                                    label: item => `${item.dataset.label}: ${+item.parsed.y.toPrecision(4)}${units}`,
                                    footer: () => 'Click to open this result'}}},
    scales: {x: {type: 'linear', title: {display: true, text: 'Date acquired'},
                 ticks: {maxTicksLimit: 6, callback: v => new Date(v).toISOString().slice(5, 10)}},
             y: {title: {display: true, text: d.label}}},
    onHover: (e, els) => { e.native.target.style.cursor = els.length ? 'pointer' : 'default'; },
    onClick: (e, els) => { if (els.length) location = '/sessions/' + ds[els[0].datasetIndex].data[els[0].index].s; }}});
});
