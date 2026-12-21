// Show only the fields that the chosen tile type uses.
(function () {
  const kind = document.getElementById('tb-kind'); if (!kind) return;
  function sync() {
    document.querySelectorAll('.tilebuilder [data-for]').forEach(el => {
      const on = el.dataset.for.split(' ').includes(kind.value);
      el.style.display = on ? '' : 'none';
      el.querySelectorAll('select').forEach(x => { x.required = on && x.name === 'metric'; });
    });
  }
  kind.addEventListener('change', sync); sync();
})();
