// Bench effect matrix, rank distribution, caveat codes, and concurrency-limit tables (pure renderers).
import { escapeHTML } from "../core/format.js";

export const SYSTEM_LABELS = {
  agent_memory: "Agent Memory",
  mem0: "mem0",
  hy_memory: "hy_memory",
  memos: "MemOS",
};

export function systemLabel(system) {
  const key = String(system ?? "");
  return Object.hasOwn(SYSTEM_LABELS, key) ? SYSTEM_LABELS[key] : key;
}

const STATUS_LABELS = {
  idle: "空闲",
  starting: "启动中",
  running: "运行中",
  stopping: "停止中",
  stopped: "已停止",
  succeeded: "已完成",
  failed: "失败",
  stale: "状态过期",
};

export function statusBadge(status) {
  const key = String(status || "");
  return `<span class="badge ${escapeHTML(key)}">${escapeHTML(STATUS_LABELS[key] || key || "—")}</span>`;
}

// Display labels are keyed by the machine-readable caveat code, never by message text.
export const CAVEAT_LABELS = {
  ASYNC_WRITE_SEMANTICS_EQUIVALENT: "异步写入语义等价",
  RERANK_ASSEMBLY_TIME_PER_ARM: "精排为装配期开关（每臂重新装配）",
  NO_HISTORICAL_COMPARABILITY: "与历史结果不可比",
  SINGLE_ROUND: "单轮采样",
  CORPUS_EXTENDED_SESSION_1_6: "语料已扩展至 session 1-6",
  ZERO_LLM_NOT_PRODUCTION: "零 LLM 非生产管线",
  EFFECT_SAMPLE_12_QA: "效果样本仅 12 题",
  GATEWAY_SHARED_BOTTLENECK: "共享网关瓶颈",
  CORPUS_ANSWER_ABSENT: "语料无 answer",
  RETRIEVAL_MODE_ASYMMETRY: "检索模式不对称",
  STORE_GROWS_ACROSS_LEVELS: "库随档位增长风险",
};

export const EFFECT_COLUMNS = [
  { key: "recall@10", label: "recall@10" },
  { key: "precision@10", label: "precision@10" },
  { key: "hit@10", label: "hit@10" },
  { key: "ndcg@10", label: "ndcg@10" },
  { key: "mrr", label: "mrr" },
  { key: "session_recall@10", label: "session_recall@10" },
  { key: "graded_events", label: "graded_events" },
  { key: "graded_sessions", label: "graded_sessions" },
];

const SESSION_RANK_FIELDS = ["avg", "p50", "p95", "max", "count"];
const RANK_BUCKETS = ["1", "2-3", "4-5", "6-10", "11-20", "21-50", ">50", "missing"];
const RANK_COLORS = {
  1: "#1d4ed8",
  "2-3": "#2563eb",
  "4-5": "#3b82f6",
  "6-10": "#60a5fa",
  "11-20": "#f59e0b",
  "21-50": "#f97316",
  ">50": "#dc2626",
  missing: "#cbd5e1",
};

function finite(value) {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n : null;
}

function fmtNumber(value) {
  if (value == null) return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return Number.isInteger(n) ? String(n) : n.toFixed(4);
}

function formatEffectValue(effect, key) {
  const value = effect[key];
  if (value == null) return "—";
  if (key === "rank_distribution" && typeof value === "object") {
    const keys = [
      ...RANK_BUCKETS.filter((bucket) => Object.hasOwn(value, bucket)),
      ...Object.keys(value).filter((bucket) => !RANK_BUCKETS.includes(bucket)),
    ];
    return keys.length ? keys.map((bucket) => `${bucket}:${fmtNumber(value[bucket])}`).join(" · ") : "—";
  }
  if (typeof value === "object") return JSON.stringify(value);
  return typeof value === "number" ? fmtNumber(value) : String(value);
}

function unwrapEffect(raw) {
  if (!raw || typeof raw !== "object") return {};
  return raw.effect && typeof raw.effect === "object" ? raw.effect : raw;
}

function effectOrder(doc, targets) {
  const systems = doc && typeof doc.systems === "object" && doc.systems ? doc.systems : {};
  const order = [];
  for (const sys of Array.isArray(targets) ? targets : []) {
    const key = String(sys);
    if (!order.includes(key)) order.push(key);
  }
  for (const sys of Object.keys(systems)) if (!order.includes(sys)) order.push(sys);
  const effects = new Map();
  for (const sys of order) {
    const raw = systems[sys];
    effects.set(sys, raw ? unwrapEffect(raw) : { effect_unavailable: true, reason: "summary.json 尚未生成" });
  }
  return { order, effects };
}

function bestEffects(order, effects) {
  const best = new Map();
  for (const column of EFFECT_COLUMNS) {
    const values = order.map((sys) => {
      const effect = effects.get(sys);
      if (!effect || effect.effect_unavailable) return null;
      return finite(effect[column.key]);
    });
    const valid = values.filter((value) => value != null);
    if (!valid.length) {
      best.set(column.key, new Set());
      continue;
    }
    const target = Math.max(...valid);
    const hits = [];
    values.forEach((value, index) => {
      if (value === target) hits.push(index);
    });
    best.set(column.key, new Set(hits.length === 1 ? [order[hits[0]]] : []));
  }
  return best;
}

function renderSessionRank(order, effects) {
  const rows = [];
  for (const sys of order) {
    const effect = effects.get(sys) || {};
    const rank = effect.first_relevant_session_rank;
    if (effect.effect_unavailable || !rank || typeof rank !== "object") continue;
    const cells = SESSION_RANK_FIELDS.map(
      (field) =>
        `<td class="num" data-session-rank="${escapeHTML(field)}">${escapeHTML(formatEffectValue(rank, field))}</td>`,
    ).join("");
    rows.push(
      `<tr data-effect-session-rank-row data-system="${escapeHTML(sys)}"><th scope="row" class="col-fit">${escapeHTML(systemLabel(sys))}</th>${cells}</tr>`,
    );
  }
  if (!rows.length) return "";
  return `<div data-bench-session-rank style="margin-top:10px">
    <div class="rowhead"><h3>首相关会话排名（first_relevant_session_rank）</h3><span class="muted">越小越好</span></div>
    <div class="tablewrap"><table>
      <thead><tr><th scope="col" class="col-fit">对象</th>${SESSION_RANK_FIELDS.map((field) => `<th scope="col" class="num">${escapeHTML(field)}</th>`).join("")}</tr></thead>
      <tbody>${rows.join("")}</tbody>
    </table></div>
  </div>`;
}

function renderRankChart(order, effects) {
  const rows = [];
  for (const sys of order) {
    const effect = effects.get(sys) || {};
    const dist = effect.rank_distribution;
    if (effect.effect_unavailable || !dist || typeof dist !== "object") continue;
    const keys = [
      ...RANK_BUCKETS.filter((bucket) => Object.hasOwn(dist, bucket)),
      ...Object.keys(dist).filter((bucket) => !RANK_BUCKETS.includes(bucket)),
    ];
    const total = keys.reduce((sum, bucket) => sum + (finite(dist[bucket]) || 0), 0);
    if (!(total > 0)) continue;
    const segments = keys
      .map((bucket) => {
        const count = finite(dist[bucket]) || 0;
        if (!count) return "";
        const pct = (count / total) * 100;
        return `<span data-rank-bucket="${escapeHTML(bucket)}" data-count="${escapeHTML(String(count))}" title="${escapeHTML(bucket)}: ${escapeHTML(String(count))}（${pct.toFixed(1)}%）" style="display:block;height:16px;flex:0 0 ${pct.toFixed(2)}%;background:${RANK_COLORS[bucket] || "#94a3b8"}"></span>`;
      })
      .join("");
    const legend = keys
      .filter((bucket) => (finite(dist[bucket]) || 0) > 0)
      .map((bucket) => `${bucket}:${finite(dist[bucket])}`)
      .join(" · ");
    rows.push(`<div data-rank-row data-system="${escapeHTML(sys)}" style="display:flex;align-items:center;gap:10px;margin:4px 0">
      <span class="col-fit" style="min-width:110px">${escapeHTML(systemLabel(sys))}</span>
      <div style="display:flex;flex:1;min-width:160px;height:16px;border-radius:4px;overflow:hidden;border:1px solid var(--line,#d9dee8);background:var(--surface-2,#f6f8fb)">${segments}</div>
      <span class="muted" style="font-size:0.78rem">${escapeHTML(legend)}</span>
    </div>`);
  }
  if (!rows.length) return "";
  return `<div data-bench-rank-chart style="margin-top:10px">
    <div class="rowhead"><h3>首相关事件排名分布（rank_distribution）</h3><span class="muted">1 / 2-3 / 4-5 / 6-10 / 11-20 / 21-50 / &gt;50 / missing</span></div>
    ${rows.join("")}
  </div>`;
}

// Accepts either GET /effect ({systems: {sys: effect}}) or the summary payload
// ({systems: {sys: {effect: {...}}}}); targets keep the four-object row order.
export function renderEffectTable(doc, targets) {
  const { order, effects } = effectOrder(doc, targets);
  const best = bestEffects(order, effects);
  const rows = order
    .map((sys) => {
      const effect = effects.get(sys) || {};
      if (effect.effect_unavailable) {
        const reason = typeof effect.reason === "string" && effect.reason.trim() ? effect.reason : "未提供原因";
        return `<tr data-effect-row data-system="${escapeHTML(sys)}" data-effect-unavailable="true"><th scope="row" class="col-fit">${escapeHTML(systemLabel(sys))}</th><td colspan="${EFFECT_COLUMNS.length}">效果不可用：${escapeHTML(reason)}</td></tr>`;
      }
      const cells = EFFECT_COLUMNS.map((column) => {
        const text = escapeHTML(formatEffectValue(effect, column.key));
        const marked = Boolean(best.get(column.key)?.has(sys));
        return `<td data-effect-metric="${escapeHTML(column.key)}" class="num">${marked ? `<strong data-best="true">${text}</strong>` : text}</td>`;
      }).join("");
      return `<tr data-effect-row data-system="${escapeHTML(sys)}"><th scope="row" class="col-fit">${escapeHTML(systemLabel(sys))}</th>${cells}</tr>`;
    })
    .join("");
  const headers = EFFECT_COLUMNS.map((column) => `<th scope="col" class="num">${escapeHTML(column.label)}</th>`).join("");
  return `<div data-bench-effect-table>
    <div class="tablewrap"><table>
      <thead><tr><th scope="col" class="col-fit">对象</th>${headers}</tr></thead>
      <tbody>${rows || `<tr data-effect-empty><td colspan="${EFFECT_COLUMNS.length + 1}" class="muted">暂无效果指标数据。</td></tr>`}</tbody>
    </table></div>
    <p class="help">precision@10 的分母为 cutoff（10），不是实际返回条数；每行对应一个被测对象；唯一最优值以粗体标记。</p>
    ${renderSessionRank(order, effects)}
    ${renderRankChart(order, effects)}
  </div>`;
}

function renderCaveatList(caveats) {
  if (!caveats.length) return '<p class="muted" data-bench-caveats-empty>暂无 caveats 说明。</p>';
  const items = caveats.map((item) => {
    if (!item || typeof item !== "object") {
      return `<li data-caveat-code=""><code>${escapeHTML(String(item))}</code></li>`;
    }
    const code = typeof item.code === "string" && item.code.trim() ? item.code.trim() : "UNKNOWN_CODE";
    const known = Object.hasOwn(CAVEAT_LABELS, code);
    const label = known ? `<strong>${escapeHTML(CAVEAT_LABELS[code])}</strong> ` : "";
    const message =
      typeof item.message === "string" && item.message ? ` <span class="muted">— ${escapeHTML(item.message)}</span>` : "";
    return `<li data-caveat-code="${escapeHTML(code)}" data-caveat-known="${known ? "true" : "false"}" style="margin:3px 0"><code>${escapeHTML(code)}</code> ${label}${message}</li>`;
  }).join("");
  return `<ul class="bench-caveat-list" data-bench-caveat-list style="margin:6px 0 12px;padding-left:20px">${items}</ul>`;
}

function renderLimitTable(limits) {
  if (!limits.length) return '<p class="muted" data-bench-limits-empty>暂无并发限制条目。</p>';
  const rows = limits.map((item) => {
    const row = item && typeof item === "object" ? item : {};
    const system = typeof row.system === "string" ? row.system : "";
    const source = typeof row.source === "string" ? row.source : "";
    const evidence = typeof row.evidence === "string" ? row.evidence : "";
    const evidenceText = source === "未验证" ? "未验证" : evidence || "—";
    return `<tr data-limit-system="${escapeHTML(system)}"><td class="col-fit">${escapeHTML(systemLabel(system))}</td><td class="col-fit"><code>${escapeHTML(source || "—")}</code></td><td>${escapeHTML(evidenceText)}</td></tr>`;
  }).join("");
  return `<div class="tablewrap" data-bench-limits-table><table>
    <thead><tr><th scope="col" class="col-fit">系统</th><th scope="col" class="col-fit">来源</th><th scope="col">证据</th></tr></thead>
    <tbody>${rows}</tbody>
  </table></div>`;
}

export function renderBenchCaveats(summary) {
  const caveats = Array.isArray(summary?.caveats) ? summary.caveats : [];
  const limits = Array.isArray(summary?.concurrency_limits) ? summary.concurrency_limits : [];
  return `<div data-bench-caveats>
    <div class="rowhead"><h2>口径与限制（caveats）</h2><span class="muted">${caveats.length} 条</span></div>
    ${renderCaveatList(caveats)}
    <div class="rowhead"><h3>并发限制（concurrency_limits）</h3><span class="muted">${limits.length} 条</span></div>
    ${renderLimitTable(limits)}
  </div>`;
}
