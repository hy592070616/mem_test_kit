// Bench effect matrix, caveat codes, and concurrency-limit tables (pure renderers).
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
  { key: "first_relevant_session_rank", label: "first_relevant_session_rank" },
  { key: "rank_distribution", label: "rank_distribution" },
  { key: "graded_events", label: "graded_events" },
  { key: "graded_sessions", label: "graded_sessions" },
];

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
    const preferred = ["1", "2-3", "4-5", "6-10", "11-20", "21-50", ">50", "missing"];
    const keys = [
      ...preferred.filter((bucket) => Object.hasOwn(value, bucket)),
      ...Object.keys(value).filter((bucket) => !preferred.includes(bucket)),
    ];
    return keys.length ? keys.map((bucket) => `${bucket}:${fmtNumber(value[bucket])}`).join(" · ") : "—";
  }
  if (key === "first_relevant_session_rank" && typeof value === "object") {
    const keys = ["avg", "p50", "p95", "count", "min", "max"].filter(
      (field) => value[field] != null && Number.isFinite(Number(value[field])),
    );
    return keys.length ? keys.map((field) => `${field} ${fmtNumber(value[field])}`).join(" · ") : "—";
  }
  if (typeof value === "object") return JSON.stringify(value);
  return typeof value === "number" ? fmtNumber(value) : String(value);
}

function unwrapEffect(raw) {
  if (!raw || typeof raw !== "object") return {};
  return raw.effect && typeof raw.effect === "object" ? raw.effect : raw;
}

// Accepts either GET /effect ({systems: {sys: effect}}) or the summary payload
// ({systems: {sys: {effect: {...}}}}); targets keep the four-object row order.
export function renderEffectTable(doc, targets) {
  const systems = doc && typeof doc.systems === "object" && doc.systems ? doc.systems : {};
  const order = [];
  for (const sys of Array.isArray(targets) ? targets : []) {
    const key = String(sys);
    if (!order.includes(key)) order.push(key);
  }
  for (const sys of Object.keys(systems)) {
    if (!order.includes(sys)) order.push(sys);
  }
  const rows = order.map((sys) => {
    const raw = systems[sys];
    const effect = raw ? unwrapEffect(raw) : { effect_unavailable: true, reason: "summary.json 尚未生成" };
    if (effect.effect_unavailable) {
      const reason = typeof effect.reason === "string" && effect.reason.trim() ? effect.reason : "未提供原因";
      return `<tr data-effect-row data-system="${escapeHTML(sys)}" data-effect-unavailable="true"><th scope="row" class="col-fit">${escapeHTML(systemLabel(sys))}</th><td colspan="${EFFECT_COLUMNS.length}">效果不可用：${escapeHTML(reason)}</td></tr>`;
    }
    const cells = EFFECT_COLUMNS.map(
      (column) => `<td data-effect-metric="${escapeHTML(column.key)}" class="num">${escapeHTML(formatEffectValue(effect, column.key))}</td>`,
    ).join("");
    return `<tr data-effect-row data-system="${escapeHTML(sys)}"><th scope="row" class="col-fit">${escapeHTML(systemLabel(sys))}</th>${cells}</tr>`;
  }).join("");
  const headers = EFFECT_COLUMNS.map((column) => `<th scope="col" class="num">${escapeHTML(column.label)}</th>`).join("");
  return `<div class="tablewrap" data-bench-effect-table><table>
    <thead><tr><th scope="col" class="col-fit">对象</th>${headers}</tr></thead>
    <tbody>${rows || `<tr data-effect-empty><td colspan="${EFFECT_COLUMNS.length + 1}" class="muted">暂无效果指标数据。</td></tr>`}</tbody>
  </table></div>
  <p class="help">precision@10 的分母为 cutoff（10），不是实际返回条数；每行对应一个被测对象。</p>`;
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
    const message = typeof item.message === "string" && item.message ? ` <span class="muted">— ${escapeHTML(item.message)}</span>` : "";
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
