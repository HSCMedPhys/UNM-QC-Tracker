const PALETTE = ['#0f6f6a', '#b8322a', '#2e7d4f', '#c27c0e', '#6d3fa8', '#0f9aa8', '#c2410c', '#64748b'];
const cv = document.getElementById('cmp');
let chart = null;
async function draw() {
  if (!cv) return;
  const norm = document.getElementById('norm').checked ? 1 : 0;
  const q = new URLSearchParams({metric: cv.dataset.metric, days: cv.dataset.days, site: cv.dataset.site, normalise: norm});
  const r = await fetch('/api/compare?' + q); if (!r.ok) return;
  const d = await r.json();
  document.getElementById('cmp-title').textContent = d.label + (d.normalised ? ' — difference from each machine\'s normal' : '');
  document.getElementById('cmp-tol').textContent = 'Tolerance: ' + d.tolerance;
  const ds = d.series.map((s, i) => ({label: s.name, data: s.points.map(p => ({x: p.t, y: p.v, s: p.session})),
    borderColor: PALETTE[i % PALETTE.length], backgroundColor: PALETTE[i % PALETTE.length], borderWidth: 1.5, pointRadius: 3, tension: 0}));
  if (chart) chart.destroy();
  const units = d.units ? ' ' + d.units : '';
  chart = new Chart(cv, {type: 'line', data: {datasets: ds}, options: {animation: false, parsing: true,
    interaction: {mode: 'nearest', intersect: false},
    scales: {x: {type: 'linear', title: {display: true, text: 'Date acquired'},
                 ticks: {maxTicksLimit: 8, callback: v => new Date(v).toISOString().slice(5, 10)}},
             y: {title: {display: true, text: d.label + (d.normalised ? ' — difference from own normal' : '')}}},
    plugins: {tooltip: {callbacks: {title: items => new Date(items[0].parsed.x).toISOString().slice(0, 16).replace('T', ' '),
                                    label: item => `${item.dataset.label}: ${+item.parsed.y.toPrecision(4)}${units}`,
                                    footer: () => 'Click to open this result'}}},
    onHover: (e, els) => { e.native.target.style.cursor = els.length ? 'pointer' : 'default'; },
    onClick: (e, els) => { if (els.length) { const p = ds[els[0].datasetIndex].data[els[0].index]; location = '/sessions/' + p.s; } }}});
  const t = document.getElementById('cmp-table');
  t.querySelectorAll('tr.row').forEach(x => x.remove());
  for (const s of d.series) {
    const tr = document.createElement('tr');
    for (const v of [s.name, s.site, s.protocol, s.n, s.mean === null ? '—' : s.mean.toPrecision(4), s.sd === null ? '—' : s.sd.toPrecision(3)]) {
      const td = document.createElement('td'); td.textContent = v; tr.appendChild(td);
    }
    t.appendChild(tr);
  }
}
if (cv) { document.getElementById('norm').addEventListener('change', draw); draw(); }
