// Cross-system bench report sections derived from summary.json (pure renderers).
import { escapeHTML } from "../core/format.js";
import { systemLabel } from "./bench-effect-table.js";

const KNEE_NOTE =
  "饱和档=吞吐相对上一档增益 <5% 的首档；崖点=峰值后失败或吞吐跌破峰值 80% 的首档；不可归因档=该档窗口触及网关容量，不能归因于被测系统。";

const OVERVIEW_COLUMNS = [
  {
    key: "search_peak_throughput",
    label: "search 峰值吞吐 (req/s)",
    dir: "high",
    render: (row) =>
      row.peakSearch.value == null
        ? "—"
        : `${escapeHTML(fmt(row.peakSearch.value))}${row.peakSearch.level == null ? "" : ` <small class="muted">@ L${escapeHTML(String(row.peakSearch.level))}</small>`}`,
  },
  { key: "search_p95", label: "最高档 search p95 (ms)", dir: "low", render: (row) => escapeHTML(fmt(row.values.search_p95)) },
  { key: "add_p95", label: "最高档 add p95 (ms)", dir: "low", render: (row) => escapeHTML(fmt(row.values.add_p95)) },
  { key: "seq_search_p95", label: "顺序检索 p95 (ms)", dir: "low", render: (row) => escapeHTML(fmt(row.values.seq_search_p95)) },
  { key: "seq_write_p95", label: "顺序写入 p95 (ms)", dir: "low", render: (row) => escapeHTML(fmt(row.values.seq_write_p95)) },
  { key: "visibility_ms", label: "可见性延迟 (ms)", dir: "low", render: (row) => escapeHTML(fmt(row.values.visibility_ms, 1)) },
  { key: "fail_rate", label: "失败率 (%)", dir: "low", render: (row) => escapeHTML(fmt(row.values.fail_rate)) },
  {
    key: "recall@10",
    label: "recall@10",
    dir: "high",
    render: (row) => (row.effectUnavailable ? "不可用" : escapeHTML(fmt(row.values["recall@10"], 4))),
  },
  {
    key: "ndcg@10",
    label: "ndcg@10",
    dir: "high",
    render: (row) => (row.effectUnavailable ? "不可用" : escapeHTML(fmt(row.values["ndcg@10"], 4))),
  },
  { key: "mrr", label: "MRR", dir: "high", render: (row) => (row.effectUnavailable ? "不可用" : escapeHTML(fmt(row.values.mrr, 4))) },
  { key: "rss_peak_mb", label: "峰值 RSS", dir: "low", render: (row) => escapeHTML(fmtMiB(row.values.rss_peak_mb)) },
];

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

function fmtMiB(value) {
  const n = finite(value);
  return n == null ? "—" : `${n.toFixed(n >= 100 ? 1 : 2)} MiB`;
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

function entryThroughput(entry) {
  for (const key of ["throughput", "qps", "tps"]) {
    const value = finite(entry?.[key]);
    if (value != null) return value;
  }
  const requests = finite(entry?.requests);
  const wall = finite(entry?.wall_s);
  if (requests != null && wall != null && wall > 0) return requests / wall;
  return null;
}

function rssMbFromResources(resources) {
  const process = isObject(resources?.process) ? resources.process : null;
  if (!process) return null;
  let best = null;
  for (const stage of Object.values(process)) {
    if (!isObject(stage) || !isObject(stage.rss_bytes)) continue;
    const stats = stage.rss_bytes;
    const value = finite(stats.max) ?? finite(stats.p95) ?? finite(stats.mean);
    if (value != null && (best == null || value > best)) best = value;
  }
  return best == null ? null : best / (1024 * 1024);
}

function resolveEffect(summary, effectDoc, system) {
  const fromDoc = effectDoc?.systems?.[system];
  if (isObject(fromDoc)) return fromDoc;
  const fromSummary = summary?.systems?.[system]?.effect;
  return isObject(fromSummary) ? fromSummary : null;
}

function buildRow(system, summary, effectDoc) {
  const systemData = isObject(summary?.systems?.[system]) ? summary.systems[system] : {};
  const entries = Array.isArray(systemData.concurrency) ? systemData.concurrency.filter(isObject) : [];
  const levels = [...new Set(entries.map((entry) => finite(entry.level)).filter((level) => level != null))].sort((a, b) => a - b);
  const searchEntries = entries.filter((entry) => entry.kind === "search");
  const addEntries = entries.filter((entry) => entry.kind === "add");
  const peakOf = (list) => {
    let best = { level: null, value: null };
    for (const entry of list) {
      const value = entryThroughput(entry);
      if (value != null && (best.value == null || value > best.value)) best = { level: finite(entry.level), value };
    }
    return best;
  };
  const levelEntry = (list, level) => (level == null ? null : list.find((entry) => finite(entry.level) === level) || null);
  const maxLevel = levels.length ? levels[levels.length - 1] : null;
  const searchAtMax = levelEntry(searchEntries, maxLevel);
  const addAtMax = levelEntry(addEntries, maxLevel);
  const requests = entries.reduce((sum, entry) => sum + (finite(entry.requests) || 0), 0);
  const failed = entries.reduce((sum, entry) => sum + (finite(entry.failed) || 0) + (finite(entry.failed_timeout) || 0), 0);
  const effect = resolveEffect(summary, effectDoc, system);
  const effectUnavailable = Boolean(effect?.effect_unavailable);
  const usableEffect = effectUnavailable ? {} : effect || {};
  const visibility = isObject(systemData.visibility) ? systemData.visibility : {};
  const write = isObject(systemData.write) ? systemData.write : {};
  const search = isObject(systemData.search) ? systemData.search : {};
  const resources = isObject(systemData.resources) ? systemData.resources : null;
  const rssMb = finite(systemData.rss_mb_peak) ?? rssMbFromResources(resources);
  const peakSearch = peakOf(searchEntries);
  const peakAdd = peakOf(addEntries);
  const values = {
    search_peak_throughput: peakSearch.value,
    search_p95: finite(searchAtMax?.latency?.p95),
    add_p95: finite(addAtMax?.latency?.p95),
    seq_search_p95: finite(search.p95),
    seq_write_p95: finite(write.p95),
    visibility_ms: finite(visibility.visible_after_ms),
    fail_rate: requests > 0 ? (failed / requests) * 100 : null,
    "recall@10": finite(usableEffect["recall@10"]),
    "ndcg@10": finite(usableEffect["ndcg@10"]),
    mrr: finite(usableEffect.mrr),
    rss_peak_mb: rssMb,
  };
  const hasData =
    entries.length > 0 ||
    Object.keys(write).length > 0 ||
    Object.keys(search).length > 0 ||
    effect != null ||
    rssMb != null;
  const version = typeof systemData.version === "string" && systemData.version !== "unknown" ? systemData.version : "";
  return {
    system,
    version,
    values,
    peakSearch,
    peakAdd,
    maxLevel,
    invalidCount: entries.filter((entry) => entry.invalid === true).length,
    gatewaySaturatedCount: entries.filter((entry) => entry.gateway_saturated === true).length,
    effectUnavailable,
    hasData,
  };
}

function bestIndexes(rows, key, direction) {
  const values = rows.map((row) => row.values[key]).filter((value) => value != null);
  if (!values.length) return new Set();
  const target = direction === "high" ? Math.max(...values) : Math.min(...values);
  const hits = [];
  rows.forEach((row, index) => {
    if (row.values[key] === target) hits.push(index);
  });
  return new Set(hits.length === 1 ? hits : []);
}

function renderOverviewRows(rows) {
  const best = new Map(OVERVIEW_COLUMNS.map((column) => [column.key, bestIndexes(rows, column.key, column.dir)]));
  return rows
    .map((row, index) => {
      const flags = [];
      if (row.invalidCount > 0) {
        flags.push(`<small data-overview-flag="invalid" style="display:block">${row.invalidCount} 档无效</small>`);
      }
      if (row.gatewaySaturatedCount > 0) {
        flags.push(`<small data-overview-flag="gateway_saturated" style="display:block">${row.gatewaySaturatedCount} 档网关饱和</small>`);
      }
      if (row.effectUnavailable) {
        flags.push('<small data-overview-flag="effect_unavailable" style="display:block">效果不可用</small>');
      }
      const cells = OVERVIEW_COLUMNS.map((column) => {
        const value = row.values[column.key];
        const valueAttr = value == null ? "" : ` data-value="${escapeHTML(String(value))}"`;
        const html = column.render(row);
        const marked = Boolean(best.get(column.key)?.has(index)) && value != null;
        return `<td class="num" data-overview-metric="${column.key}"${valueAttr}>${marked ? `<strong data-best="true">${html}</strong>` : html}</td>`;
      }).join("");
      return `<tr data-overview-row data-overview-system="${escapeHTML(row.system)}">
        <th scope="row" class="col-fit">${escapeHTML(systemLabel(row.system))}${row.version ? `<small class="muted" style="display:block">${escapeHTML(row.version)}</small>` : ""}${flags.join("")}</th>${cells}
      </tr>`;
    })
    .join("");
}

function renderBenchKnee(summary, order) {
  const rows = order
    .map((system) => ({ system, knee: summary?.systems?.[system]?.overview?.knee }))
    .filter((item) => isObject(item.knee));
  if (!rows.length) return "";
  const peak = (knee) =>
    finite(knee.peak_level) == null
      ? "—"
      : `L${escapeHTML(String(knee.peak_level))} · ${escapeHTML(fmt(knee.peak_throughput))} req/s`;
  const level = (value) => (finite(value) == null ? "—" : `L${escapeHTML(String(value))}`);
  const body = rows
    .map(({ system, knee }) => {
      const search = isObject(knee.search) ? knee.search : {};
      const add = isObject(knee.add) ? knee.add : {};
      const unattr =
        Array.isArray(search.unattributable_levels) && search.unattributable_levels.length
          ? search.unattributable_levels.map((value) => `L${escapeHTML(String(value))}`).join(", ")
          : "—";
      return `<tr data-knee-row data-system="${escapeHTML(system)}">
        <th scope="row" class="col-fit">${escapeHTML(systemLabel(system))}</th>
        <td>${peak(search)}</td>
        <td class="col-fit">${level(search.saturation_level)}</td>
        <td class="col-fit">${level(search.cliff_level)}</td>
        <td class="col-fit">${unattr}</td>
        <td>${peak(add)}</td>
        <td class="col-fit">${level(add.saturation_level)}</td>
        <td class="col-fit">${level(add.cliff_level)}</td>
      </tr>`;
    })
    .join("");
  return `<div data-bench-knee style="margin:10px 0 2px">
    <div class="rowhead"><h3>饱和拐点（knee）</h3><span class="muted">search / add</span></div>
    <div class="tablewrap"><table>
      <thead><tr>
        <th scope="col" class="col-fit">对象</th>
        <th scope="col">search 峰值档 / 吞吐</th>
        <th scope="col" class="col-fit">search 饱和档</th>
        <th scope="col" class="col-fit">search 崖点</th>
        <th scope="col" class="col-fit">search 不可归因档</th>
        <th scope="col">add 峰值档 / 吞吐</th>
        <th scope="col" class="col-fit">add 饱和档</th>
        <th scope="col" class="col-fit">add 崖点</th>
      </tr></thead>
      <tbody>${body}</tbody>
    </table></div>
    <p class="help">${escapeHTML(KNEE_NOTE)}</p>
  </div>`;
}

export function renderBenchOverview(summary, effectDoc) {
  const order = orderedSystems(summary);
  const rows = order.map((system) => buildRow(system, summary, effectDoc));
  const hasData = rows.some((row) => row.hasData);
  const table = hasData
    ? `<div class="tablewrap"><table>
        <thead><tr>
          <th scope="col" class="col-fit">对象</th>
          ${OVERVIEW_COLUMNS.map((column) => `<th scope="col" class="num" style="white-space:normal">${escapeHTML(column.label)}</th>`).join("")}
        </tr></thead>
        <tbody>${renderOverviewRows(rows)}</tbody>
      </table></div>`
    : '<p class="muted" data-bench-overview-empty>暂无核心对比数据。</p>';
  const status = typeof summary?.status === "string" && summary.status ? ` · ${summary.status}` : "";
  return `<div data-bench-overview>
    <div class="rowhead"><h2>核心对比总览</h2><span class="muted">${rows.length} 个对象${escapeHTML(status)}</span></div>
    ${table}
    ${renderBenchKnee(summary, order)}
    <p class="help">跨对象对比：最高档=评测配置的最大并发档位；失败率含超时；效果指标来自顺序检索阶段（零 LLM 口径）；峰值 RSS 优先取 summary.rss_mb_peak，其次取三层资源采集的 process 峰值。唯一最优值以粗体标记。</p>
  </div>`;
}

export function renderBenchWarnings(summary) {
  const order = orderedSystems(summary);
  const grouped = new Map();
  for (const system of order) {
    const warnings = summary?.systems?.[system]?.warnings;
    if (!Array.isArray(warnings)) continue;
    for (const warning of warnings) {
      if (typeof warning !== "string" || !warning.trim()) continue;
      if (!grouped.has(warning)) grouped.set(warning, []);
      const list = grouped.get(warning);
      if (!list.includes(system)) list.push(system);
    }
  }
  if (!grouped.size) return "";
  const items = [...grouped.entries()]
    .map(
      ([warning, systems]) =>
        `<li data-warning-systems="${escapeHTML(systems.join(","))}">${escapeHTML(warning)} <span class="muted">— ${escapeHTML(systems.map(systemLabel).join(" / "))}</span></li>`,
    )
    .join("");
  return `<div data-bench-warnings class="formerror" style="font-weight:400;margin:6px 0 10px">
    <strong>运行警告（${grouped.size} 类）</strong>
    <ul style="margin:4px 0 0;padding-left:20px">${items}</ul>
  </div>`;
}

function renderLadderRow(entry) {
  const level = finite(entry.level);
  const kind = typeof entry.kind === "string" ? entry.kind : "—";
  const latency = isObject(entry.latency) ? entry.latency : {};
  const requests = finite(entry.requests);
  const failed = (finite(entry.failed) || 0) + (finite(entry.failed_timeout) || 0);
  const flags = [];
  if (entry.invalid === true) flags.push('<span class="badge" data-ladder-flag="invalid">无效</span>');
  if (entry.gateway_saturated === true) {
    flags.push('<span class="badge" data-ladder-flag="gateway_saturated">网关饱和</span>');
  }
  if ((finite(entry.stragglers) || 0) > 0) flags.push(`超时滞留 ${escapeHTML(String(entry.stragglers))}`);
  if (finite(entry.visibility_ms) != null) flags.push(`可见性 ${escapeHTML(fmt(entry.visibility_ms, 1))} ms`);
  return `<tr data-ladder-row data-ladder-kind="${escapeHTML(kind)}" data-ladder-level="${level == null ? "" : escapeHTML(String(level))}">
    <td class="num col-fit">${level == null ? "—" : escapeHTML(String(level))}</td>
    <td class="col-fit">${escapeHTML(kind)}</td>
    <td class="num">${escapeHTML(fmt(entryThroughput(entry)))}</td>
    <td class="num">${escapeHTML(fmt(latency.mean))}</td>
    <td class="num">${escapeHTML(fmt(latency.p50))}</td>
    <td class="num">${escapeHTML(fmt(latency.p95))}</td>
    <td class="num">${escapeHTML(fmt(latency.p99))}</td>
    <td class="num">${escapeHTML(fmt(latency.max))}</td>
    <td class="num">${requests == null ? "—" : `${escapeHTML(String(requests))} / ${escapeHTML(String(failed))}`}</td>
    <td>${flags.length ? flags.join(" ") : "—"}</td>
  </tr>`;
}

export function renderBenchLadder(summary) {
  const order = orderedSystems(summary);
  const blocks = order
    .map((system) => {
      const entries = Array.isArray(summary?.systems?.[system]?.concurrency)
        ? summary.systems[system].concurrency.filter(isObject)
        : [];
      if (!entries.length) return "";
      const sorted = [...entries].sort((a, b) => {
        const levelDiff = (finite(a.level) ?? 0) - (finite(b.level) ?? 0);
        if (levelDiff !== 0) return levelDiff;
        return (a.kind === "search" ? 0 : 1) - (b.kind === "search" ? 0 : 1);
      });
      const levelCount = new Set(sorted.map((entry) => finite(entry.level)).filter((level) => level != null)).size;
      const rows = sorted.map(renderLadderRow).join("");
      return `<details data-bench-ladder-system="${escapeHTML(system)}" style="margin:6px 0">
        <summary style="cursor:pointer">${escapeHTML(systemLabel(system))} · ${levelCount} 档并发 · ${sorted.length} 条记录</summary>
        <div class="tablewrap" style="margin-top:6px"><table>
          <thead><tr>
            <th scope="col" class="num col-fit">并发</th>
            <th scope="col" class="col-fit">类型</th>
            <th scope="col" class="num">吞吐 (req/s)</th>
            <th scope="col" class="num">mean</th>
            <th scope="col" class="num">p50</th>
            <th scope="col" class="num">p95</th>
            <th scope="col" class="num">p99</th>
            <th scope="col" class="num">max</th>
            <th scope="col" class="num">请求 / 失败</th>
            <th scope="col">标记</th>
          </tr></thead>
          <tbody>${rows}</tbody>
        </table></div>
      </details>`;
    })
    .filter(Boolean);
  return `<div data-bench-ladder>
    <div class="rowhead"><h2>并发梯度明细</h2><span class="muted">search / add 各档全量统计</span></div>
    ${blocks.length ? blocks.join("") : '<p class="muted" data-bench-ladder-empty>暂无并发梯度数据。</p>'}
  </div>`;
}

