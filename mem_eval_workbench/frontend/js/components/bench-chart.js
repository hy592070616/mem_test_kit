// Independent SVG line chart for bench concurrency ladders (zero chart libraries).
import { escapeHTML } from "../core/format.js";
import { systemLabel } from "./bench-effect-table.js";

export const DEFAULT_METRIC_KEY = "search_p95";

const SERIES_COLORS = ["#2563eb", "#d97706", "#16a34a", "#9333ea", "#dc2626", "#0891b2"];
const SYSTEM_COLORS = {
  agent_memory: "#2563eb",
  mem0: "#d97706",
  hy_memory: "#16a34a",
  memos: "#9333ea",
};

function finite(value) {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n : null;
}

function meanOf(values) {
  const list = values.filter((value) => value != null);
  return list.length ? list.reduce((sum, value) => sum + value, 0) / list.length : null;
}

function sumOf(values) {
  const list = values.filter((value) => value != null);
  return list.length ? list.reduce((sum, value) => sum + value, 0) : null;
}

function requestsOf(entry) {
  if (!entry) return 0;
  const requests = finite(entry.requests);
  if (requests != null) return requests;
  return (finite(entry.ok) || 0) + (finite(entry.failed) || 0);
}

function failRate(search, add) {
  const entries = [search, add].filter(Boolean);
  if (!entries.length) return null;
  const total = entries.reduce((sum, entry) => sum + requestsOf(entry), 0);
  if (total <= 0) return null;
  const failed = entries.reduce(
    (sum, entry) => sum + (finite(entry.failed) || 0) + (finite(entry.failed_timeout) || 0),
    0,
  );
  return (failed / total) * 100;
}

export const BENCH_METRICS = [
  { key: "search_p95", label: "search p95", unit: "ms", pick: (search) => finite(search?.latency?.p95) },
  { key: "add_p95", label: "add p95", unit: "ms", pick: (_search, add) => finite(add?.latency?.p95) },
  {
    key: "search_add_mean",
    label: "search·add mean",
    unit: "ms",
    pick: (search, add) => meanOf([finite(search?.latency?.mean), finite(add?.latency?.mean)]),
  },
  {
    key: "qps_tps",
    label: "qps·tps",
    unit: "req/s",
    pick: (search, add) => sumOf([finite(search?.qps ?? search?.throughput), finite(add?.tps ?? add?.throughput)]),
  },
  { key: "fail_rate", label: "失败率", unit: "%", pick: failRate },
];

export function resolveBenchMetric(key) {
  return BENCH_METRICS.find((metric) => metric.key === key) || BENCH_METRICS[0];
}

function colorFor(system, index) {
  return Object.hasOwn(SYSTEM_COLORS, system) ? SYSTEM_COLORS[system] : SERIES_COLORS[index % SERIES_COLORS.length];
}

export function buildChartModel(summary, metricKey) {
  const metric = resolveBenchMetric(metricKey);
  const systems = summary && typeof summary.systems === "object" && summary.systems ? summary.systems : {};
  const order = [];
  for (const sys of Array.isArray(summary?.targets) ? summary.targets : []) {
    const key = String(sys);
    if (!order.includes(key)) order.push(key);
  }
  for (const sys of Object.keys(systems)) if (!order.includes(sys)) order.push(sys);
  const levelSet = new Set();
  const bySystem = new Map();
  for (const sys of order) {
    const entries = Array.isArray(systems[sys]?.concurrency) ? systems[sys].concurrency : [];
    const search = new Map();
    const add = new Map();
    for (const entry of entries) {
      if (!entry || typeof entry !== "object") continue;
      const level = finite(entry.level);
      if (level == null) continue;
      levelSet.add(level);
      const key = String(level);
      if (entry.kind === "search" && !search.has(key)) search.set(key, entry);
      else if (entry.kind === "add" && !add.has(key)) add.set(key, entry);
    }
    bySystem.set(sys, { search, add });
  }
  const levels = [...levelSet].sort((a, b) => a - b);
  const series = [];
  for (const sys of order) {
    const maps = bySystem.get(sys);
    const points = [];
    for (const level of levels) {
      const key = String(level);
      const search = maps.search.get(key) || null;
      const add = maps.add.get(key) || null;
      const value = metric.pick(search, add);
      if (value == null || !Number.isFinite(value)) continue;
      points.push({ level, value: Number(value), search, add });
    }
    if (points.length) series.push({ system: sys, color: colorFor(sys, series.length), points });
  }
  return { metric, levels, series };
}

const WIDTH = 760;
const HEIGHT = 300;
const PAD = { left: 62, right: 18, top: 22, bottom: 40 };

function niceMax(value) {
  if (!(value > 0)) return 1;
  const exp = 10 ** Math.floor(Math.log10(value));
  const frac = value / exp;
  const nice = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 5 ? 5 : 10;
  return nice * exp;
}

function formatTick(value, unit) {
  if (unit === "%") return `${Number(value).toFixed(0)}%`;
  if (Math.abs(value) >= 1000) return `${(value / 1000).toFixed(1)}k`;
  return Math.abs(value) >= 100 ? value.toFixed(0) : value.toFixed(1);
}

function formatLatency(value) {
  if (value == null) return "—";
  const n = Number(value);
  return Number.isFinite(n) ? n.toFixed(2) : "—";
}

function latencyLine(entry) {
  const latency = entry?.latency || {};
  return [
    `n=${latency.n ?? "—"}`,
    `mean=${formatLatency(latency.mean)}`,
    `min=${formatLatency(latency.min)}`,
    `p50=${formatLatency(latency.p50)}`,
    `p90=${formatLatency(latency.p90)}`,
    `p95=${formatLatency(latency.p95)}`,
    `p99=${formatLatency(latency.p99)}`,
    `max=${formatLatency(latency.max)}`,
  ].join(" ");
}

function tooltipText(system, point, metric) {
  const lines = [`${systemLabel(system)} · level ${point.level} · ${metric.label}`];
  if (point.search) lines.push(`search: ${latencyLine(point.search)}`);
  if (point.add) lines.push(`add: ${latencyLine(point.add)}`);
  return lines.join("\n");
}

function renderSvg(model) {
  const { metric, levels, series } = model;
  const maxValue = Math.max(1e-9, ...series.flatMap((item) => item.points.map((point) => point.value)));
  const top = niceMax(maxValue);
  const plotW = WIDTH - PAD.left - PAD.right;
  const plotH = HEIGHT - PAD.top - PAD.bottom;
  const xOf = (index) =>
    levels.length <= 1 ? PAD.left + plotW / 2 : PAD.left + (index / (levels.length - 1)) * plotW;
  const yOf = (value) =>
    PAD.top + plotH - (Math.max(0, Math.min(top, value)) / top) * plotH;

  const grid = [0, 0.25, 0.5, 0.75, 1]
    .map((fraction) => {
      const value = top * fraction;
      const y = yOf(value);
      return `<line x1="${PAD.left}" y1="${y.toFixed(2)}" x2="${WIDTH - PAD.right}" y2="${y.toFixed(2)}" stroke="var(--line,#d9dee8)" stroke-width="1"${fraction === 0 ? "" : ' stroke-dasharray="3 4"'} /><text x="${PAD.left - 8}" y="${(y + 4).toFixed(2)}" text-anchor="end" font-size="11" fill="var(--muted,#667085)">${escapeHTML(formatTick(value, metric.unit))}</text>`;
    })
    .join("");

  const xTicks = levels
    .map(
      (level, index) =>
        `<text x="${xOf(index).toFixed(2)}" y="${HEIGHT - PAD.bottom + 20}" text-anchor="middle" font-size="11" fill="var(--muted,#667085)">${escapeHTML(level)}</text>`,
    )
    .join("");

  const groups = series
    .map((item) => {
      const coords = item.points.map((point) => {
        const index = Math.max(0, levels.indexOf(point.level));
        return { x: xOf(index), y: yOf(point.value), point };
      });
      const d = coords
        .map((coord, index) => `${index === 0 ? "M" : "L"}${coord.x.toFixed(2)} ${coord.y.toFixed(2)}`)
        .join(" ");
      const circles = coords
        .map((coord) => {
          const title = tooltipText(item.system, coord.point, metric);
          return `<circle cx="${coord.x.toFixed(2)}" cy="${coord.y.toFixed(2)}" r="4" fill="${item.color}" stroke="var(--paper,#fff)" stroke-width="1.5" tabindex="0" role="button" aria-label="${escapeHTML(title)}" data-tip-system="${escapeHTML(item.system)}" data-tip-level="${escapeHTML(coord.point.level)}" data-point-value="${escapeHTML(coord.point.value.toFixed(2))}"><title>${escapeHTML(title)}</title></circle>`;
        })
        .join("");
      return `<g data-series="${escapeHTML(item.system)}" data-color="${item.color}"><path d="${d}" fill="none" stroke="${item.color}" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" />${circles}</g>`;
    })
    .join("");

  return `<svg viewBox="0 0 ${WIDTH} ${HEIGHT}" width="100%" height="${HEIGHT}" role="img" aria-label="${escapeHTML(metric.label)} 并发梯度折线图" style="display:block;width:100%;height:auto">
    <text x="${PAD.left}" y="14" font-size="12" fill="var(--muted,#667085)">${escapeHTML(metric.label)}（${escapeHTML(metric.unit)}）</text>
    ${grid}${xTicks}${groups}
    <text x="${(PAD.left + plotW / 2).toFixed(2)}" y="${HEIGHT - 6}" text-anchor="middle" font-size="12" fill="var(--muted,#667085)">并发梯度（level）</text>
  </svg>`;
}

export function renderBenchChart(summary, options = {}) {
  const model = buildChartModel(summary, options.metricKey);
  const { metric, series } = model;
  const selectOptions = BENCH_METRICS.map(
    (item) => `<option value="${escapeHTML(item.key)}"${item.key === metric.key ? " selected" : ""}>${escapeHTML(item.label)}</option>`,
  ).join("");
  const legend = series
    .map(
      (item) =>
        `<span data-legend-system="${escapeHTML(item.system)}"><i style="display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:4px;background:${item.color}"></i>${escapeHTML(systemLabel(item.system))}</span>`,
    )
    .join("");
  const body = series.length
    ? renderSvg(model)
    : '<div class="empty" data-bench-chart-empty style="margin:12px 0"><strong>暂无并发档位数据</strong><p class="muted">summary 中各对象的 concurrency 为空；运行完成后会自动展示折线图。</p></div>';
  return `<div class="bench-chart" data-bench-chart data-series-count="${series.length}" data-metric-key="${escapeHTML(metric.key)}">
    <div class="rowhead"><h2>并发梯度折线图</h2><label class="muted">指标 <select data-metric-select aria-label="折线图指标">${selectOptions}</select></label></div>
    ${series.length ? `<div class="muted" style="display:flex;flex-wrap:wrap;gap:12px;margin:4px 0 8px">${legend}</div>` : ""}
    <div data-bench-chart-body>${body}</div>
    <div class="bench-tooltip" data-bench-tooltip hidden style="white-space:pre-line;margin-top:8px;padding:8px 10px;border:1px solid var(--line,#d9dee8);border-radius:6px;font-family:var(--mono,monospace);font-size:12px;background:var(--surface-2,#f6f8fb)"></div>
    <p class="help">横轴为并发梯度 level；悬停或聚焦数据点查看该档 search / add 完整 latency_block（n/mean/min/p50/p90/p95/p99/max）。</p>
  </div>`;
}

export function mountBenchChart(container, summary, options = {}) {
  let currentSummary = summary || {};
  let metricKey = resolveBenchMetric(options.metricKey).key;
  let tips = new Map();
  let tooltip = null;

  function render() {
    container.innerHTML = renderBenchChart(currentSummary, { metricKey });
    tooltip = container.querySelector("[data-bench-tooltip]");
    const model = buildChartModel(currentSummary, metricKey);
    tips = new Map();
    for (const item of model.series) {
      for (const point of item.points) tips.set(`${item.system}|${point.level}`, { system: item.system, point });
    }
  }

  function showTip(target) {
    const hit = tips.get(`${target.dataset.tipSystem}|${target.dataset.tipLevel}`);
    if (!hit || !tooltip) return;
    tooltip.textContent = tooltipText(hit.system, hit.point, resolveBenchMetric(metricKey));
    tooltip.hidden = false;
  }

  function hideTip() {
    if (tooltip) tooltip.hidden = true;
  }

  container.addEventListener("change", (event) => {
    const select = event.target?.closest?.("[data-metric-select]");
    if (!select) return;
    const next = resolveBenchMetric(select.value).key;
    if (next === metricKey) return;
    metricKey = next;
    render();
  });
  container.addEventListener("mouseover", (event) => {
    const target = event.target?.closest?.("[data-tip-system]");
    if (target) showTip(target);
  });
  container.addEventListener("mouseout", (event) => {
    if (event.target?.closest?.("[data-tip-system]")) hideTip();
  });
  container.addEventListener("focusin", (event) => {
    const target = event.target?.closest?.("[data-tip-system]");
    if (target) showTip(target);
  });
  container.addEventListener("focusout", (event) => {
    if (event.target?.closest?.("[data-tip-system]")) hideTip();
  });

  render();
  return {
    getMetricKey: () => metricKey,
    setMetric(nextKey) {
      metricKey = resolveBenchMetric(nextKey).key;
      render();
    },
    setSummary(nextSummary) {
      currentSummary = nextSummary || {};
      render();
    },
  };
}
