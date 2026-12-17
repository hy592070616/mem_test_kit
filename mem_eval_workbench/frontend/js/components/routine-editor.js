// Draft edits are committed only by the save action.
import { escapeHTML } from "../core/format.js";
import { mountRoutineSamples } from "./routine-samples.js";

function targetOption(t) {
  const label = t.name || [t.subject_name, t.config_group].filter(Boolean).join(" · ") || t.id;
  const link = t.profile_id
    ? `<a href="#/profile-edit/${encodeURIComponent(t.profile_id)}" target="_blank" rel="noopener" aria-label="查看方案 ${escapeHTML(label)}">↗</a>` : "";
  return `<div class="routine-option"><label>
    <input type="checkbox" name="routine_target" value="${escapeHTML(t.id)}">
    <span>${escapeHTML(label)}</span></label>${link}</div>`;
}

function timerFields() {
  return `<div class="routine-timer">
    <label class="routine-enable">
      <span class="memory-switch"><input type="checkbox" role="switch" name="enabled"><span aria-hidden="true"></span></span>
      启用定时</label>
      <span id="routine-editor-days"></span>
      <label>触发时间<input type="time" name="trigger_at" required></label>
    <label>截止时间<input type="time" name="deadline_at"></label>
    <button type="button" class="link-btn" data-no-deadline>清除截止时间</button>
    <small id="routine-deadline-hint"></small>
  </div>`;
}

const competitors = [["resurface", "Resurface"], ["mnemotree", "mnemotree"]];
const MIN_DEADLINE_WINDOW_MINUTES = 30;

function parseClockMinutes(hhmm) {
  const m = /^([01]\d|2[0-3]):([0-5]\d)$/.exec(String(hhmm || "").trim());
  return m ? Number(m[1]) * 60 + Number(m[2]) : null;
}

export function describeDeadlineWindow(triggerAt, deadlineAt) {
  if (!deadlineAt) return { text: "未设置截止时间", tooShort: false, minutes: null };
  const start = parseClockMinutes(triggerAt || "00:00");
  const end = parseClockMinutes(deadlineAt);
  if (start === null || end === null) return { text: "", tooShort: false, minutes: null };
  const minutes = ((end - start) % 1440 + 1440) % 1440 || 1440;
  const overnight = end <= start;
  const hours = Math.floor(minutes / 60);
  const mins = minutes % 60;
  const dur = hours && mins ? `${hours} 小时 ${mins} 分钟` : hours ? `${hours} 小时` : `${mins} 分钟`;
  if (minutes < MIN_DEADLINE_WINDOW_MINUTES) {
    return {
      text: `仅 ${dur}（至少 ${MIN_DEADLINE_WINDOW_MINUTES} 分钟，请确认是否填反如 08:00）`,
      tooShort: true,
      minutes,
    };
  }
  return {
    text: overnight ? `次日截止（约 ${dur}）` : `窗口约 ${dur}`,
    tooShort: false,
    minutes,
  };
}

function codeRow(id, label) {
  const repoName = id === "sut" ? "Agent Memory 代码仓（支持 Fork）" : `${label} 代码仓`;
  const version = "分支名或 Commit ID";
  return `<div class="routine-code-row" role="group" aria-label="${label}">
    <strong>${label}</strong>
    <label><span>代码仓${id === "sut" ? "（支持 Fork）" : ""}</span>
      <input type="url" name="${id}_repo" aria-label="${repoName}" spellcheck="false" required></label>
    <label><span>${version}</span>
      <input type="text" name="${id}_ref" aria-label="${label} ${version}" spellcheck="false" required></label>
  </div>`;
}

function codeFields() {
  return `<div class="routine-code">
    ${codeRow("kit", "评测工具")}
    ${codeRow("sut", "Agent Memory")}
    ${competitors.map(([id, label]) => codeRow(id, label)).join("")}
  </div>`;
}

export function editorHtml({ availTargets }) {
  return `<form id="routine-plan-form" class="routine-editor" hidden>
    <p class="routine-unsaved" role="status" hidden>修改尚未保存，立即运行和定时触发仍使用已保存的配置。</p>
    <section class="routine-section">
      <h3>定时器<small>上海时间</small></h3>
      ${timerFields()}
    </section>
    <section class="routine-section">
      <h3>运行方案<small>可多选</small></h3>
      <div>
        <div class="routine-options">${availTargets.map(targetOption).join("") || '<span class="muted">暂无可用方案，请先在配置管理中添加。</span>'}</div>
        <div class="routine-shortcuts">
          <button type="button" class="link-btn" data-target-action="all">全选</button>
          <button type="button" class="link-btn" data-target-action="clear">清空</button>
          <button type="button" class="link-btn" data-target-action="saved">恢复原选择</button>
          <a href="#/configs" target="_blank" rel="noopener">管理方案 ↗</a>
        </div>
      </div>
    </section>
    <section class="routine-section">
      <h3>代码配置</h3>
      ${codeFields()}
    </section>
    <section class="routine-section">
      <h3>题集配置<output id="routine-sample-count" aria-live="polite"></output></h3>
      <div>
        <div id="routine-samples"></div>
        <div id="routine-targeted" hidden></div>
      </div>
    </section>
    <div class="daily-trigger-foot">
      <span class="help" id="routine-selection" aria-live="polite"></span>
      <div class="actions">
        <span class="formerror" role="alert" id="routine-editor-err"></span>
        <button type="button" id="routine-editor-cancel">取消</button><button type="submit" class="primary" id="routine-editor-save">保存设置</button>
      </div>
    </div>
  </form>`;
}

function bindSource(form, plan) {
  const fields = form.elements;
  fields.kit_repo.value = plan.kit_repo || "";
  fields.kit_ref.value = plan.kit_ref || "";
  fields.sut_repo.value = plan.sut_repo || "";
  fields.sut_ref.value = plan.sut_ref || "";
  for (const [id] of competitors) {
    const row = plan.competitors?.[id] || {};
    fields[`${id}_repo`].value = row.repo_url || "";
    fields[`${id}_ref`].value = row.ref || row.commit || "";
  }
  return () => ({
    kit_repo: fields.kit_repo.value.trim(),
    kit_ref: fields.kit_ref.value.trim(),
    sut_repo: fields.sut_repo.value.trim(),
    sut_ref: fields.sut_ref.value.trim(),
    competitors: Object.fromEntries(competitors.map(([id]) => [id, {
      repo_url: fields[`${id}_repo`].value.trim(),
      ref: fields[`${id}_ref`].value.trim(),
    }])),
  });
}

export function bindEditor(main, { submit, signal }) {
  const form = main.querySelector("#routine-plan-form");
  const fields = form.elements;
  const err = form.querySelector("#routine-editor-err");
  const button = form.querySelector('button[type="submit"]');
  const boxes = [...form.querySelectorAll('input[name="routine_target"]')];
  const chosen = () => boxes.filter(b => b.checked).map(b => b.value);

  return function openEditor(plan) {
    form.setAttribute("aria-label", plan.label);
    form.querySelector("#routine-editor-days").textContent = plan.weekday_label;
    fields.enabled.checked = Boolean(plan.enabled);
    fields.trigger_at.value = plan.trigger_at || "00:00";
    fields.deadline_at.value = plan.deadline_at || "";
    const setTargets = (kind) => boxes.forEach(box => {
      box.checked = kind === "saved" ? plan.targets.includes(box.value) : kind === "all";
    });
    setTargets("saved");
    const source = bindSource(form, plan);
    let count = 0;
    function updateSelection() {
      const deadline = fields.deadline_at.value;
      const info = describeDeadlineWindow(fields.trigger_at.value, deadline);
      form.querySelector("[data-no-deadline]").hidden = !deadline;
      const hintEl = form.querySelector("#routine-deadline-hint");
      hintEl.textContent = info.text;
      hintEl.classList.toggle("formerror", info.tooShort);
      form.querySelector("#routine-selection").textContent = `已选 ${chosen().length} 个方案 · 每个方案 ${count} 题`;
    }
    const sample = mountRoutineSamples(form, plan, n => { count = n; updateSelection(); }, signal);
    form.addEventListener("change", updateSelection);
    form.querySelector("[data-no-deadline]").onclick = () => {
      fields.deadline_at.value = "";
      form.dispatchEvent(new Event("change"));
    };
    form.querySelectorAll("[data-target-action]").forEach(b => {
      b.onclick = () => {
        setTargets(b.dataset.targetAction);
        form.dispatchEvent(new Event("change"));
      };
    });
    updateSelection();
    form.hidden = false;
    form.onsubmit = async ev => {
      ev.preventDefault();
      if (form.hidden || button.hidden || button.disabled) return;
      err.textContent = "";
      button.disabled = true;
      try {
        const targets = chosen();
        if (fields.enabled.checked && !targets.length) throw Error("请至少选择 1 个运行方案");
        const deadlineInfo = describeDeadlineWindow(fields.trigger_at.value, fields.deadline_at.value);
        if (deadlineInfo.tooShort) {
          throw Error(`截止时间窗口${deadlineInfo.text}`);
        }
        await submit(plan, {
          enabled: fields.enabled.checked, trigger_at: fields.trigger_at.value,
          deadline_at: fields.deadline_at.value,
          targets,
          ...sample(),
          ...source(),
        });
      } catch (error) {
        err.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    };
  };
}
