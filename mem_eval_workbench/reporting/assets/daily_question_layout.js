document.addEventListener('DOMContentLoaded', () => {
  const table = document.getElementById('q-detail-table');
  if (!table?.tHead) return;
  const panel = table.parentElement;
  let labelled = false;
  function fitQuestions() {
    const width = panel.clientWidth;
    const hasErrCol = Boolean(table.tHead.querySelector('th.col-err'));
    const minOverviewWidth = hasErrCol ? 1160 : 1020;
    const grouped =
      width < minOverviewWidth ||
      (width < 1440 && table.dataset.view === 'all');
    if (grouped && !labelled) {
      const headings = Array.from(table.tHead.rows[0].cells, th => th.textContent.trim());
      Array.from(table.tBodies[0]?.children || []).forEach(row => {
        if (row.tagName !== 'TR' || !row.classList.contains('q-row')) return;
        Array.from(row.cells).forEach((cell, i) => { cell.dataset.heading = headings[i]; });
      });
      labelled = true;
    }
    table.classList.toggle('q-fields', grouped);
  }
  table.addEventListener("questionsrendered", () => { labelled = false; fitQuestions(); });
  new MutationObserver(fitQuestions).observe(table, {attributes:true, attributeFilter:['data-view']});
  new ResizeObserver(fitQuestions).observe(panel);
  fitQuestions();
});
