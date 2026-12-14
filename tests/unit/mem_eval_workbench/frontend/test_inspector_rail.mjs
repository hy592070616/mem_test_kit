import assert from "node:assert/strict";
import test from "node:test";
import {
  filterRailItems,
  findSelectionRailIndex,
  isSelectionInRailItems,
  pickBestRailTarget,
  renderContextStrip,
} from "../../../../mem_eval_workbench/frontend/js/pages/inspector-rail.js";

function makeFakeElement(tag) {
  const attrs = new Map();
  const children = [];
  const node = {
    tagName: tag.toUpperCase(),
    className: "",
    textContent: "",
    title: "",
    value: "",
    hidden: false,
    open: false,
    disabled: false,
    type: "",
    dataset: {},
    children,
    onchange: null,
    onclick: null,
    setAttribute(k, v) {
      attrs.set(k, String(v));
    },
    getAttribute(k) {
      return attrs.has(k) ? attrs.get(k) : null;
    },
    append(...items) {
      children.push(...items);
    },
    replaceChildren(...items) {
      children.length = 0;
      children.push(...items);
    },
    querySelector(sel) {
      const want = sel.toUpperCase();
      for (const child of children) {
        if (child?.tagName === want) return child;
        const hit = child?.querySelector?.(sel);
        if (hit) return hit;
      }
      return null;
    },
  };
  return node;
}

const sampleState = () => ({
  railMode: "questions",
  activeStoreId: "store-beam",
  activeQueryId: "q-beam-1",
  allDatasets: [
    { dataset: "beam", dataset_label: "BEAM", question_count: 2, failed_count: 1, store_count: 1, failed_store_count: 1 },
    { dataset: "locomo", dataset_label: "LoCoMo", question_count: 2, failed_count: 1, store_count: 1, failed_store_count: 1 },
  ],
  allStores: [
    { id: "store-beam", name: "beam_h50", sample: 50, dataset: "beam", dataset_label: "BEAM", unit_count: 1206, question_count: 2, failed_count: 1, failed_indices: [2], report_indices: [1, 2] },
    { id: "store-locomo", name: "locomo_h1", sample: 1, dataset: "locomo", dataset_label: "LoCoMo", unit_count: 340, question_count: 2, failed_count: 1, failed_indices: [4], report_indices: [3, 4] },
  ],
  allQuestionsIndex: [
    { index: 1, query_id: "q-beam-1", store_id: "store-beam", sample: 50, has_snapshot: true, dataset: "beam", dataset_label: "BEAM", question: "Beam pass?", passed: true, failed: false, diagnosis_label: "" },
    { index: 2, query_id: "q-beam-2", store_id: "store-beam", sample: 50, has_snapshot: true, dataset: "beam", dataset_label: "BEAM", question: "Beam fail?", passed: false, failed: true, diagnosis_label: "证据召回不全" },
    { index: 3, query_id: "q-locomo-1", store_id: "store-locomo", sample: 1, has_snapshot: true, dataset: "locomo", dataset_label: "LoCoMo", question: "LoCoMo pass?", passed: true, failed: false, diagnosis_label: "" },
    { index: 4, query_id: "q-locomo-2", store_id: "store-locomo", sample: 1, has_snapshot: true, dataset: "locomo", dataset_label: "LoCoMo", question: "LoCoMo fail?", passed: false, failed: true, diagnosis_label: "作答出错" },
  ],
  storeQuestionsBlob: new Map(),
});

test("filterRailItems and pickBestRailTarget switch cleanly across datasets and failed-only filters", () => {
  const st = sampleState();
  const locomoRes = filterRailItems(st, { railMode: "questions", dataset: "locomo", onlyFailed: false, rawKw: "" });
  assert.equal(locomoRes.isQ, true);
  assert.deepEqual(locomoRes.items.map((x) => x.query_id), ["q-locomo-1", "q-locomo-2"]);
  assert.equal(isSelectionInRailItems(st, locomoRes.items, true), false);
  assert.equal(pickBestRailTarget(locomoRes.items, true)?.query_id, "q-locomo-2");

  const failedBeam = filterRailItems(st, { railMode: "questions", dataset: "beam", onlyFailed: true, rawKw: "" });
  assert.equal(isSelectionInRailItems(st, failedBeam.items, true), false);
  assert.equal(pickBestRailTarget(failedBeam.items, true)?.query_id, "q-beam-2");

  const allBeam = filterRailItems(st, { railMode: "questions", dataset: "beam", onlyFailed: false, rawKw: "" });
  assert.equal(isSelectionInRailItems(st, allBeam.items, true), true);
  assert.equal(findSelectionRailIndex(st, allBeam.items, true), 0);

  const locomoStores = filterRailItems(st, { railMode: "stores", dataset: "locomo", onlyFailed: false, rawKw: "" });
  assert.equal(locomoStores.isQ, false);
  assert.equal(isSelectionInRailItems(st, locomoStores.items, false), false);
  assert.equal(pickBestRailTarget(locomoStores.items, false)?.id, "store-locomo");
});

test("pickBestRailTarget falls back to snapshot-less question when a dataset has no snapshots", () => {
  const missingOnly = [
    { index: 10, query_id: "q-miss-1", store_id: "", has_snapshot: false, failed: true },
  ];
  assert.equal(pickBestRailTarget(missingOnly, true)?.query_id, "q-miss-1");
  const st = { activeStoreId: "", activeQueryId: "q-miss-1" };
  assert.equal(isSelectionInRailItems(st, missingOnly, true), true);
});

test("renderContextStrip renders an interactive dataset switcher for multi-dataset tasks and a badge for single-dataset tasks", () => {
  const prevDoc = globalThis.document;
  globalThis.document = { createElement: (tag) => makeFakeElement(tag) };
  try {
    const selected = [];
    const st = sampleState();
    const strip = makeFakeElement("div");
    renderContextStrip({
      dom: { contextStrip: strip, railDataset: { value: "beam" } },
      st,
      focusQuestionInCurrentStore: () => {},
      onSelectDataset: (val) => selected.push(val),
    });
    const sel = strip.querySelector("select");
    assert.ok(sel, "multi-dataset task should render a context dataset select");
    assert.equal(sel.value, "beam");
    assert.deepEqual(sel.children.map((o) => o.value), ["beam", "locomo", ""]);
    sel.value = "locomo";
    sel.onchange();
    assert.deepEqual(selected, ["locomo"]);

    st.allDatasets = [st.allDatasets[0]];
    renderContextStrip({
      dom: { contextStrip: strip, railDataset: { value: "" } },
      st,
      focusQuestionInCurrentStore: () => {},
      onSelectDataset: (val) => selected.push(val),
    });
    assert.equal(strip.querySelector("select"), null, "single-dataset task should keep static badge");
  } finally {
    if (prevDoc === undefined) delete globalThis.document;
    else globalThis.document = prevDoc;
  }
});
