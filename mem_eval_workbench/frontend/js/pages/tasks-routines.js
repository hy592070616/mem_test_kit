// Compact routine rows below the task table. Only the selected editor is mounted.
import { api } from "../core/api.js";
import { confirmModal, notify, preloadModules } from "../core/dom.js";
import { escapeHTML, routineSampleLabel } from "../core/format.js";
import { state, triggerRoute } from "../core/state.js";
import { fetchActive, runStatusHtml, updateRunStatus } from "../components/routine-plans.js";

const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", hourCycle: "h23", year: "numeric", month: "2-digit",
  day: "2-digit", hour: "2-digit", minute: "2-digit",
});

function nextTrigger(plan) {
  if (!plan.enabled) return "定时已关闭";
  if (!plan.next_trigger_at) return "暂未确定";
  return `<time datetime="${escapeHTML(plan.next_trigger_at)}">${clock.format(new Date(plan.next_trigger_at))}</time>`;
}

function lastTriggerNotice(plan) {
  if (!plan.last_triggered_at) return "";
  if (plan.last_status !== "skipped_busy" && plan.last_status !== "error") return "";
  const parsed = new Date(plan.last_triggered_at);
  const when = Number.isNaN(parsed.getTime()) ? String(plan.last_triggered_at) : clock.format(parsed);
  const msg = plan.last_status === "skipped_busy"
    ? `上次定时触发（${when}）因已有批次正在运行而被跳过`
    : `上次定时触发（${when}）启动失败`;
  return `<p class="schedule-warn">${escapeHTML(msg)}</p>`;
}

function planRow(plan, liveStatus) {
  const id = escapeHTML(plan.id);
  const description = [plan.weekday_label, plan.trigger_at].filter(Boolean).join(" ");
  const count = plan.targets?.length || 0;
  const hasKit = Boolean(plan.kit_repo && plan.kit_ref);
  return `<article class="routine-row" data-plan="${id}" aria-labelledby="routine-name-${id}">
    <div class="routine-line">
      <div class="routine-name">
        <i class="sched-dot${plan.enabled ? " on" : ""}" aria-hidden="true"></i>
        <strong id="routine-name-${id}">${escapeHTML(plan.label)}</strong>
      </div>
      <div class="routine-description">
        <span>${escapeHTML(description)}</span><span>${count} 个方案</span><span>${escapeHTML(routineSampleLabel(plan))}</span>
      </div>
      <div class="routine-next"><span>下次触发</span>${nextTrigger(plan)}</div>
      <div class="actions">
        <button type="button" class="btn-sm" data-routine-edit="${id}" aria-expanded="false" aria-controls="routine-slot-${id}">编辑</button>
        <button type="button" class="btn-sm primary" data-routine-run="${id}" data-empty="${!count}" data-no-kit="${!hasKit}" ${hasKit && liveStatus?.active === false && count ? "" : "disabled"}>立即运行</button>
      </div>
    </div>
    ${lastTriggerNotice(plan)}
    <div id="routine-slot-${id}" class="routine-slot" hidden></div>
  </article>`;
}

export function renderRoutinePanel({ plansResp, liveStatus }) {
  const plans = plansResp?.plans || [];
  const missingKit = plans.some(p => !(p.kit_repo && p.kit_ref));
  const rows = plans.map(p => planRow(p, liveStatus)).join("");
  return `<section class="panel" id="routine-panel" aria-labelledby="routine-title">
    <div class="routine-heading">
      <h2 id="routine-title">定时任务管理</h2>
      <small>上海时间</small>
    </div>
    ${plansResp?.host_cron_detected ? '<p class="schedule-warn">检测到旧版定时任务，请检查是否会重复触发。</p>' : ""}
    ${plans.length && missingKit ? '<p class="schedule-warn">部分定时任务缺少评测工具代码配置，请先编辑保存后再运行。</p>' : ""}
    <div id="routine-status" role="status">${runStatusHtml(liveStatus)}</div>
    ${rows || (plansResp ? '<p class="muted">暂无定时任务</p>' : '<p class="schedule-warn">定时任务加载失败，请刷新重试。</p>')}
  </section>`;
}

export function wireRoutinePanel(main, { plansResp, availTargets, liveStatus }) {
  const panel = main.querySelector("#routine-panel");
  const plans = plansResp?.plans || [];
  let current;
  let dirty = false;
  state.activeFormDirtyCheck = () => dirty;
  updateRunStatus(panel, liveStatus);

  function close() {
    if (!current) return;
    current.abort.abort();
    current.slot.replaceChildren();
    current.slot.hidden = true;
    current.opener.setAttribute("aria-expanded", "false");
    current.opener.textContent = "编辑";
    current.opener.focus({ preventScroll: true });
    dirty = false;
    current = null;
  }

  async function edit(opener) {
    if (panel.querySelector("#routine-editor-save:disabled")) return;
    const closing = current?.opener === opener;
    if (dirty && !await confirmModal({ title: "放弃未保存的修改？", message: "已保存的定时任务将保持原样。", confirmText: "放弃修改" })) return;
    close();
    if (closing || !panel.isConnected) return;
    const plan = plans.find(p => p.id === opener.dataset.routineEdit);
    const slot = opener.closest(".routine-row").querySelector(".routine-slot");
    const abort = new AbortController();
    current = { opener, slot, abort };
    const signal = AbortSignal.any([abort.signal, state.routeAbort.signal]);
    opener.setAttribute("aria-expanded", "true");
    opener.textContent = "收起";
    let editor;
    try {
      preloadModules(["../components/routine-samples.js", "../components/sample-editor.js"], import.meta.url);
      editor = await import("../components/routine-editor.js");
    } catch (error) {
      if (signal.aborted || !panel.isConnected) return;
      close();
      notify(error.message);
      return;
    }
    if (signal.aborted || !panel.isConnected) return;
    const { bindEditor, editorHtml } = editor;
    slot.hidden = false;
    slot.innerHTML = editorHtml({ availTargets });
    const openEditor = bindEditor(slot, {
      plansResp, signal,
      async submit(selected, payload) {
        if (panel.hasAttribute("data-launching")) throw Error("正在启动批次，请稍后再保存");
        const saved = await api(`/api/routine-plans/${encodeURIComponent(selected.id)}`, payload);
        if (signal.aborted) return;
        dirty = false;
        notify(saved.enabled ? `${saved.label}已保存，下次触发时间为 ${clock.format(new Date(saved.next_trigger_at))}` : `${saved.label}已保存，定时已关闭`);
        triggerRoute({ fresh: true, preserveScroll: window.scrollY });
      },
    });
    openEditor(plan);
    const form = slot.querySelector("form");
    function markEdited() {
      dirty = true;
      form.querySelector(".routine-unsaved").hidden = false;
    }
    form.onchange = e => { if (e.target.type !== "search") markEdited(); };
    form.oninput = e => { if (e.target.type !== "search") markEdited(); };
    form.querySelector("#routine-editor-cancel").onclick = () => {
      if (!form.querySelector("#routine-editor-save").disabled) close();
    };
    form.elements.enabled.focus({ preventScroll: true });
    const row = opener.closest(".routine-row");
    if (row.getBoundingClientRect().bottom > window.innerHeight) row.scrollIntoView({ block: "start" });
  }

  async function run(button) {
    if (panel.querySelector("#routine-editor-save:disabled")) return;
    if (button.disabled || panel.hasAttribute("data-launching")) return;
    const id = button.dataset.routineRun;
    panel.setAttribute("data-launching", "");
    panel.querySelectorAll("[data-routine-run]").forEach(b => { b.disabled = true; });
    button.textContent = "启动中…";
    try {
      const started = await api(`/api/routine-plans/${encodeURIComponent(id)}/run`, {});
      if (!panel.isConnected) return;
      if (started.batch_id) state.expandedSuites.add(started.batch_id);
      Object.assign(state.taskFilter, { kind: "all", page: 1, s: "", q: "", hideFailed: false });
      notify(`已按保存的配置启动${plans.find(p => p.id === id).label}，定时计划保持不变`);
      if (current) {
        panel.removeAttribute("data-launching");
        button.textContent = "立即运行";
        updateRunStatus(panel, { active: true, batch_id: started.batch_id });
        return;
      }
      history.replaceState(null, "", "#/tasks");
      triggerRoute({ fresh: true, preserveScroll: 0 });
    } catch (error) {
      if (!panel.isConnected) return;
      panel.removeAttribute("data-launching");
      button.textContent = "立即运行";
      notify(`启动失败 · ${error.message}`);
      updateRunStatus(panel, await fetchActive().catch(() => null));
    }
  }

  panel.querySelectorAll("[data-routine-edit]").forEach(b => { b.onclick = () => edit(b); });
  panel.querySelectorAll("[data-routine-run]").forEach(b => { b.onclick = () => run(b); });
  return { panel };
}
