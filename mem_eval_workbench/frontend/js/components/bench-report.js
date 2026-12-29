// Bench report composition: high-value cross-system comparison first, caveats last.
import { escapeHTML } from "../core/format.js";
import { renderBenchCaveats, renderEffectTable, statusBadge, systemLabel } from "./bench-effect-table.js";
import { renderBenchLadder, renderBenchOverview, renderBenchWarnings } from "./bench-overview.js";
import { renderResources } from "./bench-resources.js";

function isObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function finite(value) {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n : null;
}

function fmt(value, digits = 2) {
  const n = finite(value);
  return n == null ? "—" : n.toFixed(digits);
}

function fmtInt(value) {
  const n = finite(value);
  return n == null ? "—" : String(Math.round(n));
}

function pctText(value) {
  const n = finite(value);
  return n == null ? "—" : `${(n * 100).toFixed(2)}%`;
}

function fmtMiB(value) {
  const n = finite(value);
  return n == null ? "—" : `${n.toFixed(n >= 100 ? 1 : 2)} MiB`;
}

function rssMbFromResources(resources) {
  const process = isObject(resources?.process) ? resources.process : null;
  if (!process) return null;
  let best = null;
  for (const stage of Object.values(process)) {
    if (!isObject(stage) || !isObject(stage.rss_bytes)) continue;
    const value = finite(stage.rss_bytes.max) ?? finite(stage.rss_bytes.p95) ?? finite(stage.rss_bytes.mean);
    if (value != null && (best == null || value > best)) best = value;
  }
  return best == null ? null : best / (1024 * 1024);
}

function orderedSystems(summary) {
  const systems = isObject(summary?.systems) ? summary.systems : {};
  const order = [];
  for (const sys of Array.isArray(summary?.targets) ? summary.targets : []) {
    const key = String(sys);
    if (!order.includes(key)) order.push(key);
  }
  for (const sys of Object.keys(systems)) if (!order.includes(sys)) order.push(sys);
  return order;
}

function stageStatsRow(label, stats, note) {
  const data = isObject(stats) ? stats : {};
  return `<tr data-sequence-stage="${escapeHTML(label)}">
    <td class="col-fit">${escapeHTML(label)}</td>
    <td class="num">${escapeHTML(fmtInt(data.n))}</td>
    <td class="num">${escapeHTML(fmt(data.mean))}</td>
    <td class="num">${escapeHTML(fmt(data.p50))}</td>
    <td class="num">${escapeHTML(fmt(data.p95))}</td>
    <td class="num">${escapeHTML(fmt(data.p99))}</td>
    <td class="num">${escapeHTML(fmt(data.max))}</td>
    <td class="num">${escapeHTML(fmtInt(data.failed))}</td>
    <td>${escapeHTML(note)}</td>
  </tr>`;
}

function renderBenchSequence(summary) {
  const order = orderedSystems(summary);
  const blocks = order
    .map((system) => {
      const data = isObject(summary?.systems?.[system]) ? summary.systems[system] : null;
      if (!data) return "";
      const write = isObject(data.write) ? data.write : null;
      const search = isObject(data.search) ? data.search : null;
      if (!write && !search) return "";
      const visibility = isObject(data.visibility) ? data.visibility : {};
      const reset = isObject(data.reset) ? data.reset : {};
      const cleanup = isObject(data.cleanup) ? data.cleanup : {};
      const duration = isObject(data.duration_estimate) ? data.duration_estimate : {};
      const rssMb = finite(data.rss_mb_peak) ?? rssMbFromResources(data.resources);
      const writeNote = write?.bimodal === true ? "bimodal=是" : write?.bimodal === false ? "bimodal=否" : "bimodal=—";
      const searchNote = `empty_rate=${pctText(search?.empty_rate)} · degraded_rate=${pctText(search?.degraded_rate)}`;
      const rows = [
        write ? stageStatsRow("顺序写入", write, writeNote) : "",
        search ? stageStatsRow("顺序检索", search, searchNote) : "",
      ].join("");
      const notes = [
        `可见性闸门 ${fmt(visibility.visible_after_ms, 1)} ms（hit=${visibility.hit === true ? "是" : visibility.hit === false ? "否" : "—"}，上限 ${visibility.cap_s ?? "—"} s）`,
        `重置全量扫描=${reset.full_scan_count ?? "—"}`,
        `清理=${cleanup.final_delete_ok === true ? "成功" : cleanup.final_delete_ok === false ? "失败" : "—"}`,
        `耗时估算=${fmt(duration.estimated_total_s, 0)} s / 预算 ${fmt(duration.budget_s, 0)} s（${duration.within_budget === true ? "预算内" : duration.within_budget === false ? "超预算" : "—"}）`,
        `RSS 峰值 ${fmtMiB(rssMb)}`,
      ].join(" · ");
      return `<details data-bench-sequence-system="${escapeHTML(system)}" style="margin:6px 0">
        <summary style="cursor:pointer">${escapeHTML(systemLabel(system))} · 顺序写入 / 检索 / 可见性</summary>
        <div class="tablewrap" style="margin-top:6px"><table>
          <thead><tr>
            <th scope="col" class="col-fit">阶段</th>
            <th scope="col" class="num">n</th>
            <th scope="col" class="num">mean</th>
            <th scope="col" class="num">p50</th>
            <th scope="col" class="num">p95</th>
            <th scope="col" class="num">p99</th>
            <th scope="col" class="num">max</th>
            <th scope="col" class="num">失败</th>
            <th scope="col">备注</th>
          </tr></thead>
          <tbody>${rows}</tbody>
        </table></div>
        <p class="help" data-bench-sequence-notes>${escapeHTML(notes)}</p>
      </details>`;
    })
    .filter(Boolean);
  return `<div data-bench-sequence>
    <div class="rowhead"><h2>顺序阶段与可见性明细</h2><span class="muted">写入 / 检索 / 可见性闸门 / 清理 / 耗时估算</span></div>
    ${blocks.length ? blocks.join("") : '<p class="muted" data-bench-sequence-empty>暂无顺序阶段数据。</p>'}
  </div>`;
}

function renderBenchComparability(summary) {
  const order = orderedSystems(summary);
  const present = order.filter((system) => {
    const comparability = summary?.systems?.[system]?.comparability;
    return isObject(comparability) && Object.keys(comparability).length > 0;
  });
  if (!present.length) {
    return `<div data-bench-comparability>
      <div class="rowhead"><h2>配置与口径对比（comparability）</h2></div>
      <p class="muted" data-bench-comparability-empty>暂无配置口径数据。</p>
    </div>`;
  }
  const baseFields = [
    "embedding",
    "llm",
    "rerank",
    "process_model",
    "async_index",
    "vector_store",
    "retrieval_api",
    "write_api",
  ];
  const extraFields = [];
  for (const system of present) {
    for (const key of Object.keys(summary.systems[system].comparability)) {
      if (!baseFields.includes(key) && !extraFields.includes(key)) extraFields.push(key);
    }
  }
  const fields = [...baseFields, ...extraFields];
  const body = fields
    .map((field) => {
      const cells = present
        .map((system) => {
          const raw = summary.systems[system].comparability[field];
          const text = raw === true ? "是" : raw === false ? "否" : raw == null ? "—" : typeof raw === "string" ? raw : JSON.stringify(raw);
          return `<td data-comparability-system="${escapeHTML(system)}" data-comparability-field="${escapeHTML(field)}" style="white-space:normal;word-break:break-word;min-width:150px;font-size:0.78rem">${escapeHTML(text)}</td>`;
        })
        .join("");
      return `<tr data-comparability-row="${escapeHTML(field)}"><th scope="row" class="col-fit"><code>${escapeHTML(field)}</code></th>${cells}</tr>`;
    })
    .join("");
  return `<div data-bench-comparability>
    <div class="rowhead"><h2>配置与口径对比（comparability）</h2><span class="muted">${present.length} 个对象 × ${fields.length} 项</span></div>
    <div class="tablewrap"><table>
      <thead><tr><th scope="col" class="col-fit">字段</th>${present.map((system) => `<th scope="col">${escapeHTML(systemLabel(system))}</th>`).join("")}</tr></thead>
      <tbody>${body}</tbody>
    </table></div>
    <p class="help">逐项记录各对象实际生效的配置与写入/检索 API，用于判断跨对象对比的公平性。</p>
  </div>`;
}

function firstSystemData(systems, targets) {
  const order = Array.isArray(targets) && targets.length ? targets : Object.keys(systems || {});
  for (const system of order) {
    if (systems?.[system] && typeof systems[system] === "object") return systems[system];
  }
  return null;
}

function reportMetaParts(summary, systems, targets) {
  const first = firstSystemData(systems, targets);
  const params =
    summary?.plan?.params && typeof summary.plan.params === "object" ? summary.plan.params : first?.params || {};
  const corpus = { ...(first?.corpus || {}), ...(summary?.plan?.corpus || {}) };
  const parts = [];
  if (Array.isArray(params.levels) && params.levels.length) parts.push(`并发梯度 ${params.levels.join(",")}`);
  if (params.search_seconds != null) parts.push(`每档 search ${params.search_seconds}s`);
  if (params.add_multiplier != null) parts.push(`add 倍数 ${params.add_multiplier}`);
  if (params.top_k != null) parts.push(`top_k ${params.top_k}`);
  if (params.sla_ms != null) parts.push(`SLA ${params.sla_ms}ms`);
  if (params.rounds != null) parts.push(`rounds ${params.rounds}`);
  if (params.arm && typeof params.arm === "object") {
    parts.push(`arm 精排 ${params.arm.rerank || "—"} · 异步 ${params.arm.async || "—"} · ${params.arm.user || "—"}`);
  }
  if (corpus.turns != null) {
    parts.push(`语料 ${corpus.turns} turns · ${corpus.qa ?? "—"} QA${corpus.sample_id ? ` · ${corpus.sample_id}` : ""}`);
  }
  return parts;
}

export function renderBenchReport({ runId, summary, effectDoc, systems, targets, missing }) {
  const doc = summary && typeof summary === "object" ? summary : {};
  const safeSystems = systems && typeof systems === "object" ? systems : {};
  const safeTargets = Array.isArray(targets) ? targets : [];
  const safeMissing = Array.isArray(missing) ? missing : [];
  const metaParts = reportMetaParts(doc, safeSystems, safeTargets);
  const meta = metaParts.length
    ? `<p class="muted" data-bench-report-meta style="margin:4px 0 8px">${escapeHTML(metaParts.join(" · "))}</p>`
    : "";
  const missingHtml = safeMissing.length
    ? `<p class="formerror" data-bench-missing>缺失 summary：${escapeHTML(safeMissing.map(systemLabel).join(", "))}</p>`
    : "";
  return `<div class="rowhead"><h2>评测报告</h2><span>${statusBadge(doc.status)} <code>${escapeHTML(runId)}</code></span></div>
    ${meta}${missingHtml}
    ${renderBenchWarnings(doc)}
    ${renderBenchOverview(doc, effectDoc)}
    <div data-bench-chart-mount></div>
    <div data-bench-effect-mount>
      <div class="rowhead"><h2>效果指标对比</h2><span class="muted">${safeTargets.length} 个对象</span></div>
      ${renderEffectTable(effectDoc || doc, safeTargets)}
    </div>
    ${renderBenchLadder(doc)}
    ${renderBenchSequence(doc)}
    ${renderBenchComparability(doc)}
    <div data-bench-resources-mount>${renderResources(doc, safeTargets)}</div>
    <div data-bench-caveats-mount>${renderBenchCaveats(doc)}</div>`;
}
