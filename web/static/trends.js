const COLORS = {pass:'#2e7d4f', warn:'#c27c0e', fail:'#b8322a', info:'#0f6f6a', missing:'#9aa3b5'};
document.querySelectorAll('canvas[data-metric]').forEach(async (cv) => {
  const q = new URLSearchParams({scanner: cv.dataset.scanner, protocol: cv.dataset.protocol,
                                 metric: cv.dataset.metric, days: document.getElementById('trend-days').dataset.days});
  const r = await fetch('/api/trend?' + q); if (!r.ok) return;
  const d = await r.json();
  const labels = d.points.map(p => p.t);
  const ds = [{label: d.label, data: d.points.map(p => p.v), borderColor:'#0f6f6a', borderWidth:1.5,
               pointBackgroundColor: d.points.map(p => COLORS[p.status] || '#0f6f6a'),
               pointBorderColor: d.points.map(p => COLORS[p.status] || '#0f6f6a'), pointRadius:4, tension:0}];
  const line = (v, color, dash, label) => ({label, data: labels.map(() => v), borderColor: color,
               borderDash: dash, borderWidth: 1, pointRadius: 0, pointHoverRadius: 0, pointHitRadius: 0, fill: false});
  for (const [k, color] of [['warn', '#c27c0e'], ['fail', '#b8322a']]) {
    const lim = d.limits[k]; if (!lim) continue;
    if (lim[0] !== null) ds.push(line(lim[0], color, [5, 4], k + ' low'));
    if (lim[1] !== null) ds.push(line(lim[1], color, [5, 4], k + ' high'));
  }
  if (d.control) {
    ds.push(line(d.control.ucl, '#6d3fa8', [1, 3], 'UCL (+3 SD)'));
    ds.push(line(d.control.lcl, '#6d3fa8', [1, 3], 'LCL (-3 SD)'));
    ds.push(line(d.control.mean, '#c5b3ea', [], 'mean'));
    const note = cv.parentElement.querySelector('.spc');
    if (note) note.textContent = `Control limits ${d.control.lcl.toPrecision(4)} – ${d.control.ucl.toPrecision(4)} ` +
      `(mean ± 3 SD of ${d.control.n} results, ${d.control.from} to ${d.control.to})`;
  }
  ds[0].pointStyle = d.points.map(p => p.signal.length ? 'triangle' : 'circle');
  ds[0].pointRadius = d.points.map(p => p.signal.length ? 7 : 4);
  if (d.reference !== null && d.reference !== undefined) ds.push(line(d.reference, '#9aa3b5', [2, 3], 'reference'));
  const yTitle = d.units ? `${d.label} (${d.units})` : d.label;
  const fmt = v => (v === null || v === undefined) ? '—' : (Math.abs(v) >= 1000 ? v.toFixed(0) : +v.toPrecision(4));
  const chart = new Chart(cv, {type: 'line', data: {labels, datasets: ds},
    options: {animation: false, interaction: {mode: 'index', intersect: false},
              plugins: {legend: {display: false},
                        tooltip: {filter: item => item.datasetIndex === 0, displayColors: false,
                                  callbacks: {title: items => items.length ? d.points[items[0].dataIndex].t : '',
                                              label: item => {
                                                const p = d.points[item.dataIndex];
                                                const out = [`${d.label}: ${fmt(p.v)}${d.units ? ' ' + d.units : ''}`, `Result: ${p.status}`];
                                                if (p.signal.length) out.push('Unusual: ' + p.signal.join(', '));
                                                return out;
                                              },
                                              footer: () => 'Click to open this result'}}},
              scales: {x: {title: {display: true, text: 'Date acquired'},
                           ticks: {maxTicksLimit: 6, maxRotation: 0, callback: function(v){ return this.getLabelForValue(v).slice(5, 10); }}},
                       y: {title: {display: true, text: yTitle}}},
              onHover: (e, els) => { e.native.target.style.cursor = els.some(x => x.datasetIndex === 0) ? 'pointer' : 'default'; },
              onClick: (e, els) => { const el = els.find(x => x.datasetIndex === 0); if (el) location = '/sessions/' + d.points[el.index].session; }}});
  if (!d.points.length) { const ctx = cv.getContext('2d'); ctx.fillStyle = '#9aa3b5'; ctx.fillText('No data yet', 10, 20); }
});
