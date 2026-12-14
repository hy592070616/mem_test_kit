// Grouped sample quota selector and targeted query_id picker.
import { api } from "../core/api.js";
import { escapeHTML } from "../core/format.js";
import { state } from "../core/state.js";

export function sampleLabel(sample) {
  if (typeof sample === "string") return "历史题集";
  if (sample && typeof sample === "object") {
    if (sample.kind === "targeted") {
      const cnt = Array.isArray(sample.query_ids) ? sample.query_ids.length : 0;
      return cnt ? `定向复测题单（${cnt} 题）` : "定向复测题单";
    }
    return sample.view === "dimension" ? "自选样本 · 按测试维度" : "自选样本 · 按数据集";
  }
  return "默认样本";
}

export function parseTargetedIds(text) {
  return [...new Set(String(text || "").split(/[\s,，;；、|]+/u).filter(Boolean))];
}

export function mountTargetedPicker(panel, settings, initialIds, onChange, signal = state.routeAbort?.signal) {
  panel.innerHTML = `<div class="target-picker">
    <button type="button" class="target-trigger" aria-expanded="false">选择题目 <span></span><i aria-hidden="true">▾</i></button>
    <div class="target-menu" hidden>
      <input type="search" aria-label="搜索题目" placeholder="搜索题干、ID、数据集或维度，也可粘贴 ID 列表" autocomplete="off">
      <div class="target-results" role="group" aria-label="匹配题目"></div>
      <button type="button" class="target-add-list" hidden></button>
    </div>
  </div>
  <div class="target-picked" aria-label="已选题目"></div>
  <details class="target-bulk"><summary>编辑 ID 列表</summary>
    <label>题目 ID 列表<textarea class="wb-textarea" rows="3" spellcheck="false" placeholder="用换行、空格、逗号、分号或竖线分隔"></textarea></label>
  </details>`;
  const picker = panel.querySelector(".target-picker");
  const trigger = picker.querySelector("button");
  const menu = picker.querySelector(".target-menu");
  const search = menu.querySelector("input");
  const addList = menu.querySelector(".target-add-list");
  const results = menu.querySelector(".target-results");
  const picked = panel.querySelector(".target-picked");
  const bulk = panel.querySelector("textarea");
  let selected = new Set(initialIds);
  let catalog;
  let loading = false;
  let catalogMessage = "";

  function syncSelection(fromText = false) {
    if (!fromText) bulk.value = [...selected].join("\n");
    trigger.querySelector("span").textContent = `已选 ${selected.size} 题`;
    picked.innerHTML = Array.from(
      selected,
      (id) => `<button type="button" data-remove="${escapeHTML(id)}" aria-label="移除 ${escapeHTML(id)}">${escapeHTML(id)} <span aria-hidden="true">×</span></button>`,
    ).join("");
    for (const item of results.querySelectorAll("input")) item.checked = selected.has(item.value);
  }
  function setIds(ids, fromText = false) {
    selected = new Set(ids);
    syncSelection(fromText);
    onChange?.();
  }
  function renderResults() {
    const terms = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const matches = (catalog || []).filter((q) => terms.every((term) => q.searchText.includes(term)));
    const inputIds = parseTargetedIds(search.value);
    addList.hidden = inputIds.length < 2 || !inputIds.every((id) => /^[A-Za-z0-9][A-Za-z0-9._:/#-]*$/.test(id));
    addList.textContent = `将输入的 ${inputIds.length} 个 ID 加入题单`;
    results.innerHTML = matches
      .map(
        (q) => `<label class="target-option">
      <input type="checkbox" value="${escapeHTML(q.query_id)}" ${selected.has(q.query_id) ? "checked" : ""}>
      <span><strong>${escapeHTML(q.question || q.query_id)}</strong>
        <small>${escapeHTML([q.query_id, q.source, q.family].filter(Boolean).join(" · "))}</small></span></label>`,
      )
      .join("");
    if (!matches.length) results.textContent = loading ? "正在读取题库…" : catalogMessage || "没有匹配的题目";
    results.scrollTop = 0;
  }
  async function openMenu() {
    menu.hidden = false;
    trigger.setAttribute("aria-expanded", "true");
    search.focus();
    if (catalog || loading) {
      picker.scrollIntoView({ block: "nearest" });
      return;
    }
    loading = true;
    renderResults();
    try {
      const data = await api("/api/eval-sets/questions");
      if (data.catalog_available) {
        catalog = data.questions.map((q) => {
          const source = settings.dataset_labels[q.source_id] || q.source_id;
          const family = settings.family_labels[q.canonical_family] || q.canonical_family;
          const searchText = [q.query_id, q.question, q.source_id, source, q.canonical_family, family].join(" ").toLowerCase();
          return { ...q, source, family, searchText };
        });
        catalogMessage = catalog.length ? "" : "题库为空，可在 ID 列表中输入题目";
      } else {
        catalogMessage = "题库不可用，可在 ID 列表中输入题目";
      }
    } catch {
      catalogMessage = "读取题库失败，可重新展开重试或输入 ID";
    } finally {
      loading = false;
      renderResults();
      if (document.activeElement === search) picker.scrollIntoView({ block: "nearest" });
    }
  }
  function closeMenu() {
    menu.hidden = true;
    trigger.setAttribute("aria-expanded", "false");
  }
  trigger.onclick = () => (menu.hidden ? openMenu() : closeMenu());
  search.oninput = renderResults;
  search.onpaste = (event) => {
    const pasted = event.clipboardData?.getData("text/plain");
    if (!pasted || !/[\r\n]/.test(pasted)) return;
    event.preventDefault();
    search.setRangeText(pasted.replace(/[\r\n]+/g, " "), search.selectionStart, search.selectionEnd, "end");
    renderResults();
  };
  addList.onclick = () => {
    setIds([...selected, ...parseTargetedIds(search.value)]);
    search.focus();
    search.value = "";
    renderResults();
  };
  picker.onkeydown = (event) => {
    if (event.isComposing) return;
    if (event.key === "Escape" && !menu.hidden) {
      event.preventDefault();
      closeMenu();
      trigger.focus();
    } else if (event.target === search && (event.key === "ArrowDown" || event.key === "Enter")) {
      event.preventDefault();
      (results.querySelector("input") || menu.querySelector(".target-add-list:not([hidden])"))?.focus();
    } else if (event.key === "Enter" && event.target.matches('input[type="checkbox"]')) {
      event.preventDefault();
      event.target.click();
    }
  };
  picker.onfocusout = (event) => {
    if (!picker.contains(event.relatedTarget)) closeMenu();
  };
  document.addEventListener(
    "pointerdown",
    (event) => {
      if (!menu.hidden && !picker.contains(event.target)) closeMenu();
    },
    { signal },
  );
  results.onchange = (event) => {
    const id = event.target.value;
    if (event.target.checked) selected.add(id);
    else selected.delete(id);
    syncSelection();
    onChange?.();
  };
  picked.onclick = (event) => {
    const chip = event.target.closest("[data-remove]");
    if (chip) {
      selected.delete(chip.dataset.remove);
      syncSelection();
      onChange?.();
      trigger.focus();
    }
  };
  bulk.oninput = () => setIds(parseTargetedIds(bulk.value), true);
  bulk.onblur = () => { bulk.value = [...selected].join("\n"); };
  syncSelection();
  return { ids: () => [...selected], setIds };
}

export function mountSampleEditor(
  panel,
  settings,
  initial,
  { output, targetedPanel, startTargeted = false, onChange, readOnly = false } = {},
) {
  const { capacity: daily, native_locomo: native } = settings.sampling;
  let quotas = structuredClone(initial.quotas || {});
  let pinned = structuredClone(initial.pinned || {});
  let sourceKeys = structuredClone(initial.source_keys || {});
  let view = startTargeted ? "targeted" : initial.view || "dataset";
  // Saved quotas also identify the active range for a partial selection by dimension.
  let fullLocomo = readOnly || Object.entries(quotas.locomo_refined || {}).some(
    ([family, n]) => n > (daily.locomo_refined[family] || 0),
  );
  const capacity = () => readOnly ? native : fullLocomo ? { ...daily, ...native } : daily;
  const selected = ({ dataset, dimension }) => quotas[dataset]?.[dimension] ?? 0;
  const sum = matrix => Object.values(matrix).flatMap(Object.values).reduce((a, b) => a + b, 0);
  const dailyCount = sum({ locomo_refined: daily.locomo_refined });
  const fullCount = sum(native);
  panel.innerHTML = `${output ? "" : '<div class="rowhead"><h2>评测样本配置</h2><output aria-live="polite"></output></div>'}
    <div class="sample-toolbar">
      <div class="sample-views" role="group" aria-label="样本选择方式">
        <button type="button" data-view="dataset">按数据集</button>
        <button type="button" data-view="dimension">按测试维度</button>
        ${targetedPanel ? '<button type="button" data-view="targeted">定向题单</button>' : ""}
      </div>
      <div class="sample-actions"><span></span>
        <button type="button" data-all="true">全选</button><button type="button" data-all="false">清空</button></div>
    </div>
    <div class="sample-list"></div>`;
  const list = panel.querySelector(".sample-list");
  const actions = panel.querySelector(".sample-actions");
  const counter = output || panel.querySelector("output");
  const groups = new Map();
  function groupCells() {
    groups.clear();
    for (const [dataset, row] of Object.entries(capacity())) {
      for (const [dimension, count] of Object.entries(row)) {
        const key = view === "dataset" ? dataset : dimension;
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push({ dataset, dimension, count });
      }
    }
  }

  function renderGroup(key) {
    const datasets = view === "dataset";
    const labels = datasets ? settings.dataset_labels : settings.family_labels;
    const name = escapeHTML(labels[key] || key);
    const id = escapeHTML(`${panel.id}-${key}`);
    const toggle = `<input type="checkbox" id="${id}" role="switch" ${readOnly ? "disabled" : ""}
      data-group="${escapeHTML(key)}" aria-label="${name}"><span aria-hidden="true"></span>`;
    if (datasets && key === "locomo_refined") {
      return `<div class="sample-row sample-locomo">
        <label for="${id}"><strong>${name}</strong></label>
        <select aria-label="${name} 题量" data-locomo-size>
          <option value="partial" hidden disabled></option>
          <option value="${dailyCount}">${dailyCount.toLocaleString("zh-CN")} 题</option>
          <option value="${fullCount}">全量 ${fullCount.toLocaleString("zh-CN")} 题</option>
        </select>
        <label class="memory-switch">${toggle}</label>
      </div>`;
    }
    return `<label class="sample-row"><strong>${name}</strong><small></small>
      <span class="memory-switch">${toggle}</span></label>`;
  }

  function buildList() {
    if (view === "targeted") { sync(); return; }
    groupCells();
    actions.querySelector("span").textContent =
      view === "dataset" ? `${groups.size} 个数据集` : `${groups.size} 个测试维度`;
    list.innerHTML = Array.from(groups.keys(), renderGroup).join("");
    sync();
  }

  function sync() {
    for (const input of list.querySelectorAll("input")) {
      const row = groups.get(input.dataset.group);
      const total = row.reduce((sum, c) => sum + c.count, 0);
      const n = row.reduce((sum, c) => sum + selected(c), 0);
      const partial = n > 0 && n < total;
      input.checked = n === total;
      input.indeterminate = partial;
      const item = input.closest(".sample-row");
      item.classList.toggle("is-partial", partial);
      input.setAttribute("aria-description", `已选 ${n} 题，共 ${total} 题`);
      const size = item.querySelector("[data-locomo-size]");
      if (size) {
        size.disabled = readOnly || !n;
        size.options[0].textContent = partial ? `已选 ${n} 题` : "";
        size.value = partial ? "partial" : String(total);
        size.title = partial ? `已选 ${n} / ${total} 题，选择题量可重新选满` : size.getAttribute("aria-label");
      } else {
        item.title = partial ? "点击选满本组，再次点击清空" : "";
        item.querySelector("small").textContent = partial ? `${n} / ${total} 题（部分）` : `${n} / ${total} 题`;
      }
    }
    const total = sum(quotas);
    const limit = sum(capacity());
    const targeted = view === "targeted";
    counter.hidden = targeted;
    list.hidden = targeted;
    actions.hidden = list.hidden || readOnly;
    if (targetedPanel) targetedPanel.hidden = !targeted;
    counter.textContent = `已选 ${total} / ${limit} 题`;
    panel.querySelectorAll("[data-view]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.view === view)));
    panel.querySelector('[data-all="false"]').disabled = total === 0;
    panel.querySelector('[data-all="true"]').disabled = total === limit;
    onChange?.({ view, count: total });
  }
  list.onchange = (ev) => {
    const input = ev.target;
    if (readOnly) return;
    if (input.matches("[data-locomo-size]")) {
      fullLocomo = Number(input.value) === fullCount;
      quotas.locomo_refined = structuredClone(capacity().locomo_refined);
      delete pinned.locomo_refined;
      delete sourceKeys.locomo_refined;
      groupCells();
      sync();
      return;
    }
    const key = input.dataset.group;
    for (const cell of groups.get(key)) {
      delete pinned[cell.dataset];
      delete sourceKeys[cell.dataset];
      if (input.checked) {
        (quotas[cell.dataset] ??= {})[cell.dimension] = cell.count;
      } else if (quotas[cell.dataset]) {
        delete quotas[cell.dataset][cell.dimension];
        if (!Object.keys(quotas[cell.dataset]).length) delete quotas[cell.dataset];
      }
    }
    sync();
  };
  panel.querySelectorAll("[data-view]").forEach(b => {
    b.onclick = () => {
      if (view === b.dataset.view) return;
      view = b.dataset.view;
      buildList();
      if (!readOnly) panel.dispatchEvent(new Event("change", { bubbles: true }));
    };
  });
  panel.querySelectorAll("[data-all]").forEach((b) => {
    b.onclick = () => {
      pinned = {};
      sourceKeys = {};
      quotas = b.dataset.all === "true" ? structuredClone(capacity()) : {};
      sync();
      panel.dispatchEvent(new Event("change", { bubbles: true }));
    };
  });
  buildList();
  return () => {
    if (!Object.keys(quotas).length) {
      list.querySelector("input")?.focus();
      throw Error("请至少选择一组评测样本");
    }
    const sample = { view, quotas };
    if (Object.keys(pinned).length) sample.pinned = pinned;
    if (Object.keys(sourceKeys).length) sample.source_keys = sourceKeys;
    return structuredClone(sample);
  };
}
