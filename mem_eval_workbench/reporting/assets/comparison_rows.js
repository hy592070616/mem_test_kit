// Each HTML fragment has been escaped by the same renderer as the static first page.
function comparisonRows(table) {
  const tbody = table.tBodies[0];
  const direct = tbody
    ? Array.from(tbody.children).filter(el => el.tagName === 'TR' && el.hasAttribute('data-target'))
    : [];
  const rows = direct.map(row => {
    const detail = document.getElementById(row.dataset.target);
    return { ...row.dataset, html: row.outerHTML + (detail?.outerHTML || '') };
  });
  const extra = document.getElementById(table.id + '-index');
  if (!extra) return rows;
  return rows.concat(deferredRows(extra));
}
