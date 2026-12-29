// Bench three-layer resource metrics panel (pure renderer): process / container / system + shared gateway.
import { escapeHTML } from "../core/format.js";
import { systemLabel } from "./bench-effect-table.js";

export const HOST_CONTEXT_LABEL = "主机上下文（非按系统归因）";
export const GATEWAY_LABEL = "共享网关（不计入任何系统）";

const LAYER_LABELS = {
  process: "process · 被测进程组",
  container: "container · store 容器组件",
  system: `system · ${HOST_CONTEXT_LABEL}`,
};
const LAYER_NOTES = {
  process: "被测系统进程组（bench 进程 + SUT 服务进程及其子进程），不含共享网关。",
  container: "被测系统的 store 容器组件（cgroup v2 采集）。",
  system: "主机全局 CPU / 内存，仅作主机上下文参考，不归因于任何单个被测系统。",
};
const LAYER_ORDER = ["process", "container", "system"];
const STAGE_ORDER = ["warmup", "sequential_write", "sequential_search", "concurrency", "maintenance"];
const STAT_KEYS = ["n", "mean", "p50", "p95", "max"];
const METRIC_ORDER = {
  process: ["cpu_pct", "cpu_cores", "rss_bytes", "pss_bytes", "vsz_bytes", "num_threads"],
  container: ["cpu_pct", "cpu_cores", "mem_current_bytes", "mem_anon_bytes", "mem_file_bytes"],
  system: [
    "cpu_pct", "cpu_cores", "mem_used_bytes", "mem_available_bytes",
    "mem_total_bytes", "mem_cached_bytes", "mem_free_bytes", "swap_used_bytes",
  ],
};

function isObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function orderedKeys(obj, preferred) {
  const keys = Object.keys(obj);
  return [
    ...preferred.filter((key) => Object.hasOwn(obj, key)),
    ...keys.filter((key) => !preferred.includes(key)),
  ];
}

function trimNumber(value) {
  if (!Number.isFinite(value)) return "—";
  if (Number.isInteger(value)) return String(value);
  return value.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
}

function formatBytes(value) {
  const abs = Math.abs(value);
  if (abs < 1024) return `${trimNumber(value)} B`;
  if (abs < 1024 ** 2) return `${(value / 1024).toFixed(2)} KiB`;
  if (abs < 1024 ** 3) return `${(value / 1024 ** 2).toFixed(2)} MiB`;
  if (abs < 1024 ** 4) return `${(value / 1024 ** 3).toFixed(2)} GiB`;
  return `${(value / 1024 ** 4).toFixed(2)} TiB`;
}

function formatMetricValue(metric, value) {
  if (metric.endsWith("_bytes") || metric === "bytes") return formatBytes(value);
  if (metric.endsWith("_pct") || metric === "pct") return `${value.toFixed(2)}%`;
  if (metric === "cpu_cores") return `${value.toFixed(2)} 核`;
  if (metric === "num_threads") return `${value.toFixed(2)} 线程`;
  return trimNumber(value);
}

function renderStatCell(metric, statName, raw) {
  if (raw == null || !Number.isFinite(Number(raw))) {
    return `<td class="num" data-resource-stat="${escapeHTML(statName)}">—</td>`;
  }
  const value = Number(raw);
  const titleAttr = ` title="${escapeHTML(String(raw))}"`;
  const text = statName === "n" ? trimNumber(value) : formatMetricValue(metric, value);
  return `<td class="num" data-resource-stat="${escapeHTML(statName)}"${titleAttr}>${escapeHTML(text)}</td>`;
}

function renderStageTable(layer, stage, metrics) {
  const metricKeys = orderedKeys(metrics, METRIC_ORDER[layer] || []).filter((metric) => isObject(metrics[metric]));
  if (!metricKeys.length) return "";
  const rows = metricKeys
    .map((metric) => {
      const stats = metrics[metric];
      const cells = STAT_KEYS.map((stat) => renderStatCell(metric, stat, stats[stat])).join("");
      return `<tr data-resource-metric="${escapeHTML(metric)}"><th scope="row" class="col-fit"><code>${escapeHTML(metric)}</code></th>${cells}</tr>`;
    })
    .join("");
  const headers = STAT_KEYS.map((stat) => `<th scope="col" class="num">${escapeHTML(stat)}</th>`).join("");
  return `<div data-resource-stage="${escapeHTML(stage)}" style="margin:6px 0 10px">
    <h4 style="margin:4px 0">阶段 <code>${escapeHTML(stage)}</code></h4>
    <div class="tablewrap"><table>
      <thead><tr><th scope="col" class="col-fit">指标</th>${headers}</tr></thead>
      <tbody>${rows}</tbody>
    </table></div>
  </div>`;
}

function renderStages(layer, stageMap) {
  if (!isObject(stageMap)) return "";
  return orderedKeys(stageMap, STAGE_ORDER)
    .filter((stage) => isObject(stageMap[stage]))
    .map((stage) => renderStageTable(layer, stage, stageMap[stage]))
    .filter(Boolean)
    .join("");
}

function renderLayer(layer, layerData) {
  const stages = renderStages(layer, layerData);
  if (!stages) return "";
  const label = LAYER_LABELS[layer] || layer;
  const note = LAYER_NOTES[layer]
    ? `<p class="help" style="margin:2px 0 6px">${escapeHTML(LAYER_NOTES[layer])}</p>`
    : "";
  return `<details data-resource-layer="${escapeHTML(layer)}" style="margin:8px 0 12px">
    <summary style="cursor:pointer"><strong>${escapeHTML(label)}</strong></summary>
    ${note}${stages}
  </details>`;
}

function collectGateway(summary, systems, order) {
  const blocks = [];
  if (isObject(summary.resources_gateway) && Object.keys(summary.resources_gateway).length) {
    blocks.push({ source: "summary", label: "", data: summary.resources_gateway });
  }
  for (const sys of order) {
    const gateway = systems[sys]?.resources_gateway;
    if (isObject(gateway) && Object.keys(gateway).length) {
      blocks.push({ source: sys, label: systemLabel(sys), data: gateway });
    }
  }
  return blocks;
}

function renderGateway(blocks) {
  const inner = blocks
    .map(({ source, label, data }) => {
      const stages = renderStages("process", data);
      if (!stages) return "";
      return `<details data-resource-gateway-source="${escapeHTML(source)}" style="margin:6px 0 10px">
        <summary style="cursor:pointer">${escapeHTML(label || source)} · 共享网关分阶段资源</summary>
        <div style="margin-top:6px">${stages}</div>
      </details>`;
    })
    .filter(Boolean)
    .join("");
  if (!inner) return { html: "", hasData: false };
  return {
    hasData: true,
    html: `<section data-resource-gateway style="margin:12px 0 8px">
      <h3 style="margin:6px 0">${escapeHTML(GATEWAY_LABEL)}</h3>
      <p class="help" style="margin:2px 0 6px">共享网关进程单独统计，不计入任何被测系统，也不摊分到各系统。</p>
      ${inner}
    </section>`,
  };
}

// Render `summary.systems[<sys>].resources` ({layer: {stage: {metric: stats}}}) and
// `.resources_gateway` ({stage: {metric: stats}}); unknown keys/empty data degrade gracefully.
export function renderResources(summary, targets) {
  const doc = isObject(summary) ? summary : {};
  const systems = isObject(doc.systems) ? doc.systems : {};
  const order = [];
  for (const sys of Array.isArray(targets) ? targets : []) {
    const key = String(sys);
    if (!order.includes(key)) order.push(key);
  }
  for (const sys of Object.keys(systems)) if (!order.includes(sys)) order.push(sys);

  const blocks = [];
  for (const sys of order) {
    const raw = systems[sys];
    const resources = isObject(raw) && isObject(raw.resources) ? raw.resources : null;
    if (!resources) continue;
    const layers = LAYER_ORDER.filter((layer) => Object.hasOwn(resources, layer))
      .concat(Object.keys(resources).filter((layer) => !LAYER_ORDER.includes(layer)));
    const layerHtml = layers
      .filter((layer) => isObject(resources[layer]))
      .map((layer) => renderLayer(layer, resources[layer]))
      .filter(Boolean)
      .join("");
    if (!layerHtml) continue;
    blocks.push(`<details data-resource-system="${escapeHTML(sys)}" style="margin:8px 0 10px">
      <summary style="cursor:pointer"><strong>${escapeHTML(systemLabel(sys))}</strong> · 三层资源详情（process / container / system）</summary>
      <div style="margin-top:6px">${layerHtml}</div>
    </details>`);
  }

  const gateway = renderGateway(collectGateway(doc, systems, order));
  const hasData = blocks.length > 0 || gateway.hasData;
  return `<div data-bench-resources>
    <div class="rowhead"><h2>资源占用（三层采集）</h2><span class="muted">process 1s · container 5s · system 1s</span></div>
    ${hasData ? `${blocks.join("")}${gateway.html}` : '<p class="muted" data-bench-resources-empty>暂无资源指标数据。</p>'}
  </div>`;
}
