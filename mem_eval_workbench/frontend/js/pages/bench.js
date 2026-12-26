// Bench page (#/bench): per-run params form, live progress, run list, chart, effect & caveats.
import { api } from "../core/api.js";
import { header, notify } from "../core/dom.js";
import { escapeHTML, formatElapsedSeconds, time } from "../core/format.js";
import { getMain, scheduleVisiblePoll, state } from "../core/state.js";
import { mountBenchChart } from "../components/bench-chart.js";
import { renderBenchCaveats, renderEffectTable, systemLabel } from "../components/bench-effect-table.js";
import { renderResources } from "../components/bench-resources.js";

const SAVED_DEFAULTS_KEY = "mem_eval.bench.defaults";
const POLL_MS = 4000;
const FALLBACK_TARGETS = ["agent_memory", "mem0", "hy_memory", "memos"];
const FALLBACK_LEVELS = [1, 4, 8, 16, 32, 64];
const FALLBACK_CHOICES = {
  rerank: ["rerank_off", "rerank_on"],
  async: ["sync_add", "async_add"],
  user: ["same_user", "per_worker_user"],
};
const ARM_LABELS = {
  rerank_off: "精排关（rerank_off）",
  rerank_on: "精排开（rerank_on）",
  sync_add: "异步写入关（sync_add）",
  async_add: "异步写入开（async_add）",
  same_user: "同 user（same_user）",
  per_worker_user: "按 worker 分 user（per_worker_user）",
};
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

function statusBadge(status) {
  const key = String(status || "");
  return `<span class="badge ${escapeHTML(key)}">${escapeHTML(STATUS_LABELS[key] || key || "—")}</span>`;
}

function armSummary(arm) {
  if (!arm || typeof arm !== "object") return "—";
  return `精排 ${arm.rerank || "—"} · 异步 ${arm.async || "—"} · user ${arm.user || "—"}`;
}

function readSavedDefaults() {
  try {
    const raw = globalThis.localStorage?.getItem(SAVED_DEFAULTS_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

function armChoicesFrom(defaults) {
  const raw = defaults?.arm_choices && typeof defaults.arm_choices === "object" ? defaults.arm_choices : {};
  const pick = (key) => (Array.isArray(raw[key]) && raw[key].length >= 2 ? raw[key].map(String) : FALLBACK_CHOICES[key]);
  return { rerank: pick("rerank"), async: pick("async"), user: pick("user") };
}

function resolveInitialForm(defaults, saved) {
  const allTargets = Array.isArray(defaults?.targets) && defaults.targets.length ? defaults.targets.map(String) : [...FALLBACK_TARGETS];
  const savedTargets = Array.isArray(saved?.targets)
    ? saved.targets.map(String).filter((item) => allTargets.includes(item))
    : [];
  const levelsRaw = saved?.levels ?? (Array.isArray(defaults?.levels) && defaults.levels.length ? defaults.levels.join(",") : FALLBACK_LEVELS.join(","));
  const arm = { ...(defaults?.arm && typeof defaults.arm === "object" ? defaults.arm : {}) };
  if (saved?.arm && typeof saved.arm === "object") Object.assign(arm, saved.arm);
  return {
    targets: savedTargets.length ? savedTargets : allTargets,
    levels: String(levelsRaw),
    search_seconds: saved?.search_seconds ?? defaults?.search_seconds ?? 60,
    add_multiplier: saved?.add_multiplier ?? defaults?.add_multiplier ?? 10,
    arm,
  };
}

function switchHtml(attrs, checked, label) {
  return `<span class="memory-switch"><input type="checkbox" role="switch" ${attrs}${checked ? " checked" : ""} aria-label="${escapeHTML(label)}"><span aria-hidden="true"></span></span>`;
}

function renderFormHtml(stateForm, choices, allTargets) {
  const checkedTargets = new Set(stateForm.targets);
  const targetBoxes = allTargets
    .map(
      (sys) =>
        `<label style="display:inline-flex;align-items:center;gap:4px;margin-right:14px"><input type="checkbox" name="targets" value="${escapeHTML(sys)}"${checkedTargets.has(sys) ? " checked" : ""}> ${escapeHTML(systemLabel(sys))}</label>`,
    )
    .join("");
  const rerankOn = stateForm.arm?.rerank === choices.rerank[1];
  const asyncOn = stateForm.arm?.async === choices.async[1];
  const armRows = allTargets
    .map((sys) => {
      const competitor = sys !== "agent_memory";
      const note = competitor ? ' <small class="muted">不适用</small>' : "";
      const rerankAttrs = competitor
        ? `disabled data-arm-competitor="rerank" data-target="${escapeHTML(sys)}"`
        : `data-arm="rerank" name="arm_rerank" data-off="${escapeHTML(choices.rerank[0])}" data-on="${escapeHTML(choices.rerank[1])}"`;
      const asyncAttrs = competitor
        ? `disabled data-arm-competitor="async" data-target="${escapeHTML(sys)}"`
        : `data-arm="async" name="arm_async" data-off="${escapeHTML(choices.async[0])}" data-on="${escapeHTML(choices.async[1])}"`;
      return `<tr data-arm-row="${escapeHTML(sys)}" data-arm-applicable="${competitor ? "false" : "true"}">
        <th scope="row" class="col-fit">${escapeHTML(systemLabel(sys))}</th>
        <td class="col-fit">${switchHtml(rerankAttrs, !competitor && rerankOn, "精排")}${note}</td>
        <td class="col-fit">${switchHtml(asyncAttrs, !competitor && asyncOn, "异步写入")}${note}</td>
      </tr>`;
    })
    .join("");
  const userOptions = choices.user
    .map(
      (value) =>
        `<option value="${escapeHTML(value)}"${value === stateForm.arm?.user ? " selected" : ""}>${escapeHTML(ARM_LABELS[value] || value)}</option>`,
    )
    .join("");
  return `<form id="bench-form" data-bench-form autocomplete="off">
    <fieldset style="border:1px solid var(--line,#d9dee8);border-radius:6px;padding:8px 12px;margin:0 0 12px">
      <legend>被测对象子集</legend>
      <div style="display:flex;flex-wrap:wrap;gap:6px 4px">${targetBoxes}</div>
    </fieldset>
    <div class="form-row">
      <label>并发梯度 levels（逗号分隔）<input type="text" data-field="levels" name="levels" value="${escapeHTML(stateForm.levels)}" placeholder="1,4,8,16,32,64" autocomplete="off"></label>
      <label>每档 search 秒数<input type="number" data-field="search_seconds" name="search_seconds" min="1" step="1" value="${escapeHTML(stateForm.search_seconds)}"></label>
      <label>add 倍数<input type="number" data-field="add_multiplier" name="add_multiplier" min="1" step="1" value="${escapeHTML(stateForm.add_multiplier)}"></label>
    </div>
    <div class="tablewrap" style="margin-bottom:10px">
      <table>
        <thead><tr><th scope="col" class="col-fit">arm 对象</th><th scope="col" class="col-fit">精排（开/关）</th><th scope="col" class="col-fit">异步写入（开/关）</th></tr></thead>
        <tbody>${armRows}</tbody>
      </table>
    </div>
    <label style="display:block;margin-bottom:12px">user 写锁对照臂
      <select data-arm="user" name="arm_user" aria-label="user 模式">${userOptions}</select>
    </label>
    <div class="actions">
      <button type="submit" class="primary" data-bench-submit>开始评测</button>
      <button type="button" data-bench-save-default>设为默认</button>
    </div>
    <p class="help">精排 / 异步写入仅作用于 Agent Memory；竞品（mem0 / hy_memory / memos）不适用，已置灰。精排是装配期开关，每臂启动时重新装配后端；异步写入开/关（add / add_async）语义等价。</p>
    <p class="formerror" data-bench-form-error role="alert"></p>
    <p class="help" data-bench-submit-status role="status"></p>
  </form>`;
}

function parseLevels(text) {
  const parts = String(text || "").split(/[\s,]+/).filter(Boolean);
  if (!parts.length) return null;
  const levels = [];
  for (const part of parts) {
    if (!/^\d+$/.test(part)) return null;
    const value = Number(part);
    if (!Number.isInteger(value) || value < 1) return null;
    levels.push(value);
  }
  return levels;
}

function pickNumber(value, fallback, minimum) {
  const n = Number(value);
  return Number.isFinite(n) && n >= minimum ? n : fallback;
}

function collectForm(form, defaults) {
  const targets = [...form.querySelectorAll('input[name="targets"]:checked')].map((input) => input.value);
  if (!targets.length) throw Error("请至少选择一个被测对象");
  const levels = parseLevels(form.querySelector('[data-field="levels"]')?.value || "");
  if (!levels) throw Error("并发梯度 levels 必须是逗号分隔的正整数，例如 1,4,8,16,32,64");
  const searchSeconds = Number(form.querySelector('[data-field="search_seconds"]')?.value);
  if (!Number.isFinite(searchSeconds) || searchSeconds <= 0) throw Error("每档 search 秒数必须大于 0");
  const addMultiplier = Number(form.querySelector('[data-field="add_multiplier"]')?.value);
  if (!Number.isInteger(addMultiplier) || addMultiplier < 1) throw Error("add 倍数必须是不小于 1 的整数");
  const rerank = form.querySelector('[data-arm="rerank"]');
  const asyncInput = form.querySelector('[data-arm="async"]');
  const user = form.querySelector('[data-arm="user"]');
  const arm = {
    rerank: rerank?.checked ? rerank.dataset.on : rerank?.dataset.off || defaults?.arm?.rerank || "rerank_off",
    async: asyncInput?.checked ? asyncInput.dataset.on : asyncInput?.dataset.off || defaults?.arm?.async || "sync_add",
    user: user?.value || defaults?.arm?.user || "same_user",
  };
  return {
    targets,
    levels,
    search_seconds: searchSeconds,
    add_multiplier: addMultiplier,
    sla_ms: pickNumber(defaults?.sla_ms, 60000, 1),
    warmup_turns: Math.trunc(pickNumber(defaults?.warmup_turns, 2, 0)),
    top_k: Math.trunc(pickNumber(defaults?.top_k, 10, 1)),
    rounds: Math.trunc(pickNumber(defaults?.rounds, 1, 1)),
    arm,
  };
}

export async function benchPage(gen, query, defaultsP, opts = {}) {
  const main = getMain();
  const params = new URLSearchParams(query || "");
  let defaults;
  let runsDoc;
  let activeDoc;
  try {
    [defaults, runsDoc, activeDoc] = await Promise.all([
      api("/api/bench/defaults"),
      api("/api/bench/runs"),
      api("/api/bench/runs/active"),
    ]);
  } catch (err) {
    if (err?.name === "AbortError" || gen !== state.generation) return;
    main.innerHTML = header("并发评测") + `<div class="empty"><strong>加载失败</strong><p class="muted">${escapeHTML(err.message)}</p></div>`;
    return;
  }
  if (gen !== state.generation) return;

  const choices = armChoicesFrom(defaults);
  const allTargets = Array.isArray(defaults?.targets) && defaults.targets.length ? defaults.targets.map(String) : [...FALLBACK_TARGETS];
  const initialState = resolveInitialForm(defaults, readSavedDefaults());
  let currentActive = activeDoc && typeof activeDoc === "object" ? activeDoc : {};
  let currentRuns = Array.isArray(runsDoc?.runs) ? runsDoc.runs : [];
  let selectedRunId = params.get("run") || currentActive.run_id || currentRuns[0]?.run_id || "";

  main.innerHTML = header("并发评测", "4 对象 × 并发梯度：延迟 / 吞吐 / 效果矩阵与口径限制") + `
    <section class="panel" data-bench-active-panel></section>
    <section class="panel" data-bench-form-panel>
      <div class="rowhead"><h2>运行参数（per-run）</h2><span class="muted">精排 / 异步写入仅作用于 Agent Memory</span></div>
      ${renderFormHtml(initialState, choices, allTargets)}
    </section>
    <section class="panel" data-bench-runs-panel></section>
    <section class="panel" data-bench-detail-panel></section>`;

  function renderActive(payload) {
    const host = main.querySelector("[data-bench-active-panel]");
    if (!host) return;
    if (!payload || !payload.active) {
      host.innerHTML = `<div class="rowhead"><h2>运行进度</h2>${payload?.stale ? statusBadge("stale") : ""}</div><p class="muted" data-bench-active-idle>当前没有运行中的并发评测。</p>`;
      return;
    }
    const totalObj = Number(payload.object_total) || 0;
    const objIdx = Number(payload.object_index) || 0;
    const totalLvl = Number(payload.level_total) || 0;
    const lvlIdx = Number(payload.level_index) || 0;
    const elapsed = payload.elapsed_seconds != null ? formatElapsedSeconds(Number(payload.elapsed_seconds)) : "—";
    const log = typeof payload.log_tail === "string" && payload.log_tail.trim()
      ? `<details style="margin-top:8px"><summary>查看最近运行日志</summary><pre style="max-height:220px;overflow:auto;white-space:pre-wrap">${escapeHTML(payload.log_tail)}</pre></details>`
      : "";
    host.innerHTML = `<div class="rowhead"><h2>运行进度</h2><span>${statusBadge(payload.status)} <code>${escapeHTML(payload.run_id || "")}</code></span></div>
      <div data-bench-active-run="${escapeHTML(payload.run_id || "")}" data-object-index="${objIdx}" data-object-total="${totalObj}" data-level-index="${lvlIdx}" data-level-total="${totalLvl}" data-stage="${escapeHTML(payload.stage || "")}">
        <p style="margin:6px 0">对象 <strong>${objIdx}/${totalObj}</strong> · 档位 <strong>${lvlIdx}/${totalLvl}</strong> · 阶段 <strong>${escapeHTML(payload.stage || payload.phase || "—")}</strong>${payload.current_system ? ` · 当前对象 <strong>${escapeHTML(systemLabel(payload.current_system))}</strong>` : ""}</p>
        <p class="muted" style="margin:4px 0">已耗时 ${escapeHTML(elapsed)} · 目标 ${escapeHTML((payload.targets || []).map(systemLabel).join(", ") || "—")} · arm：${escapeHTML(armSummary(payload.arm))}</p>
        ${payload.error ? `<p class="formerror">${escapeHTML(String(payload.error))}</p>` : ""}
        ${payload.can_stop ? `<div class="actions"><button type="button" class="danger-btn" data-bench-stop="${escapeHTML(payload.run_id || "")}">停止评测</button></div>` : ""}
        ${log}
      </div>`;
    host.querySelector("[data-bench-stop]")?.addEventListener("click", (event) => stopRun(event.currentTarget.dataset.benchStop, event.currentTarget));
  }

  async function stopRun(runId, button) {
    if (!runId) return;
    if (button) button.disabled = true;
    try {
      await api(`/api/bench/runs/${encodeURIComponent(runId)}/stop`, {});
      notify(`已请求停止 ${runId}`);
      const [active] = await Promise.all([api("/api/bench/runs/active").catch(() => null), refreshRuns()]);
      if (gen !== state.generation) return;
      if (active) {
        currentActive = active;
        renderActive(active);
      }
      await loadRun(runId);
    } catch (err) {
      if (err?.name === "AbortError") return;
      notify(`停止失败：${err.message}`);
      if (button?.isConnected) button.disabled = false;
    }
  }

  function renderRuns() {
    const host = main.querySelector("[data-bench-runs-panel]");
    if (!host) return;
    const rows = currentRuns
      .map((run) => {
        const id = String(run.run_id || "");
        const progress = `${Number(run.object_index) || 0}/${Number(run.object_total) || 0} 对象 · ${Number(run.level_index) || 0}/${Number(run.level_total) || 0} 档 · ${escapeHTML(run.stage || run.status || "")}`;
        return `<tr data-bench-run-row data-run-id="${escapeHTML(id)}"${id === selectedRunId ? ' aria-selected="true"' : ""}>
          <th scope="row" class="col-fit"><button type="button" class="btn-sm" data-bench-select-run="${escapeHTML(id)}"${id === selectedRunId ? ' aria-pressed="true"' : ""}>${escapeHTML(id || "—")}</button></th>
          <td class="col-fit">${statusBadge(run.status)}</td>
          <td class="col-fit">${progress}</td>
          <td class="col-fit">${escapeHTML(time(run.started_at))}</td>
          <td>${escapeHTML(armSummary(run.arm))}</td>
        </tr>`;
      })
      .join("");
    host.innerHTML = `<div class="rowhead"><h2>评测记录</h2><button type="button" data-bench-refresh-runs>刷新</button></div>
      ${rows ? `<div class="tablewrap" data-bench-runs-table><table><thead><tr><th scope="col" class="col-fit">run_id</th><th scope="col" class="col-fit">状态</th><th scope="col" class="col-fit">进度</th><th scope="col" class="col-fit">启动时间</th><th scope="col">arm</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<p class="muted" data-bench-runs-empty>暂无评测记录。</p>'}`;
    host.querySelector("[data-bench-refresh-runs]")?.addEventListener("click", async () => {
      await refreshRuns();
      await refreshActive();
    });
    host.querySelectorAll("[data-bench-select-run]").forEach((button) => {
      button.addEventListener("click", () => {
        selectedRunId = button.dataset.benchSelectRun || "";
        renderRuns();
        loadRun(selectedRunId);
      });
    });
  }

  async function refreshRuns() {
    try {
      const doc = await api("/api/bench/runs");
      if (gen !== state.generation || !main.querySelector("[data-bench-runs-panel]")) return;
      currentRuns = Array.isArray(doc?.runs) ? doc.runs : [];
      renderRuns();
    } catch (err) {
      if (err?.name !== "AbortError") notify(`评测列表刷新失败：${err.message}`);
    }
  }

  function renderDetail(detail, runId, summary, effectDoc) {
    const systems = summary?.systems && typeof summary.systems === "object" ? summary.systems : {};
    const targets = Array.isArray(summary?.targets) && summary.targets.length ? summary.targets : Object.keys(systems);
    const missing = Array.isArray(summary?.missing) ? summary.missing : [];
    detail.innerHTML = `<div class="rowhead"><h2>运行详情</h2><span>${statusBadge(summary?.status)} <code>${escapeHTML(runId)}</code></span></div>
      ${missing.length ? `<p class="formerror" data-bench-missing>缺失 summary：${escapeHTML(missing.map(systemLabel).join(", "))}</p>` : ""}
      <div data-bench-chart-mount></div>
      <div data-bench-effect-mount></div><div data-bench-resources-mount></div>
      <div data-bench-caveats-mount></div>`;
    const chartHost = detail.querySelector("[data-bench-chart-mount]");
    if (chartHost) mountBenchChart(chartHost, summary || {});
    const effectHost = detail.querySelector("[data-bench-effect-mount]");
    if (effectHost) {
      effectHost.innerHTML = `<div class="rowhead"><h2>效果指标矩阵</h2><span class="muted">${targets.length} 个对象</span></div>${renderEffectTable(effectDoc || summary, targets)}`;
    }
    const resourcesHost = detail.querySelector("[data-bench-resources-mount]");
    if (resourcesHost) resourcesHost.innerHTML = renderResources(summary || {}, targets);
    const caveatHost = detail.querySelector("[data-bench-caveats-mount]");
    if (caveatHost) caveatHost.innerHTML = renderBenchCaveats(summary || {});
  }

  async function loadRun(runId) {
    const detail = main.querySelector("[data-bench-detail-panel]");
    if (!detail) return;
    if (!runId) {
      detail.innerHTML = `<div class="rowhead"><h2>运行详情</h2></div><p class="muted" data-bench-detail-empty>暂无选中的评测记录。</p>`;
      return;
    }
    detail.innerHTML = `<div class="rowhead"><h2>运行详情</h2><code>${escapeHTML(runId)}</code></div><div class="empty"><p class="muted">正在加载运行详情…</p></div>`;
    let summary;
    let effectDoc = null;
    try {
      const [summaryDoc, effectResult] = await Promise.all([
        api(`/api/bench/runs/${encodeURIComponent(runId)}/summary`),
        api(`/api/bench/runs/${encodeURIComponent(runId)}/effect`).catch(() => null),
      ]);
      summary = summaryDoc;
      effectDoc = effectResult;
    } catch (err) {
      if (err?.name === "AbortError" || gen !== state.generation || !detail.isConnected || selectedRunId !== runId) return;
      detail.innerHTML = `<div class="rowhead"><h2>运行详情</h2><code>${escapeHTML(runId)}</code></div><p class="formerror" data-bench-detail-error>加载运行详情失败：${escapeHTML(err.message)}</p>`;
      return;
    }
    if (gen !== state.generation || !detail.isConnected || selectedRunId !== runId) return;
    renderDetail(detail, runId, summary || {}, effectDoc);
  }

  async function refreshActive() {
    let payload;
    try {
      payload = await api("/api/bench/runs/active");
    } catch (err) {
      if (err?.name === "AbortError") return;
      return;
    }
    if (gen !== state.generation || !main.querySelector("[data-bench-active-panel]")) return;
    const wasActive = Boolean(currentActive?.active);
    currentActive = payload && typeof payload === "object" ? payload : {};
    renderActive(currentActive);
    if (currentActive.active) {
      scheduleVisiblePoll(refreshActive, POLL_MS);
    } else if (wasActive) {
      await refreshRuns();
      if (selectedRunId) loadRun(selectedRunId);
    }
  }

  renderActive(currentActive);
  renderRuns();

  const form = main.querySelector("[data-bench-form]");
  const errorEl = form?.querySelector("[data-bench-form-error]");
  const statusEl = form?.querySelector("[data-bench-submit-status]");
  const submitBtn = form?.querySelector("[data-bench-submit]");

  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!errorEl || !statusEl || !submitBtn) return;
    errorEl.textContent = "";
    statusEl.textContent = "";
    delete statusEl.dataset.httpStatus;
    submitBtn.disabled = true;
    try {
      const payload = collectForm(form, defaults);
      const created = await api("/api/bench/runs", payload);
      if (gen !== state.generation || !main.querySelector("[data-bench-form-panel]")) return;
      statusEl.dataset.httpStatus = "202";
      statusEl.textContent = `已触发评测：run ${created?.run_id || "已提交"}（HTTP 202）`;
      notify(`已触发并发评测${created?.run_id ? `：${created.run_id}` : ""}`);
      if (created?.run_id) selectedRunId = String(created.run_id);
      await Promise.all([
        refreshRuns(),
        api("/api/bench/runs/active").then((doc) => {
          currentActive = doc && typeof doc === "object" ? doc : {};
          renderActive(currentActive);
        }).catch(() => {}),
      ]);
      if (gen !== state.generation) return;
      if (selectedRunId) await loadRun(selectedRunId);
      if (currentActive.active) scheduleVisiblePoll(refreshActive, POLL_MS);
    } catch (err) {
      if (err?.name === "AbortError") return;
      errorEl.textContent = err.message || "提交失败";
    } finally {
      if (submitBtn.isConnected) submitBtn.disabled = false;
    }
  });

  form?.querySelector("[data-bench-save-default]")?.addEventListener("click", () => {
    if (!errorEl) return;
    errorEl.textContent = "";
    try {
      const payload = collectForm(form, defaults);
      const saved = {
        targets: payload.targets,
        levels: payload.levels.join(","),
        search_seconds: payload.search_seconds,
        add_multiplier: payload.add_multiplier,
        arm: payload.arm,
      };
      globalThis.localStorage?.setItem(SAVED_DEFAULTS_KEY, JSON.stringify(saved));
      notify("已保存为本地默认参数");
    } catch (err) {
      errorEl.textContent = err?.message || "保存默认参数失败";
    }
  });

  if (selectedRunId) await loadRun(selectedRunId);
  else await loadRun("");
  if (currentActive.active) scheduleVisiblePoll(refreshActive, POLL_MS);
}
