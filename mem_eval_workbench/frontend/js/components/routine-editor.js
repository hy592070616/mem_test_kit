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

function codeRow(id, label, version, locked = false) {
  const repoName = id === "sut" ? "Agent Memory 代码仓（支持 Fork）" : `${label} 代码仓`;
  const versionName = id === "sut" ? "sut_ref" : `${id}_commit`;
  const attributes = locked ? "readonly" : "required";
  const pattern = id === "sut" || locked ? "" : 'pattern="[a-fA-F0-9]{7,40}" title="7 至 40 位十六进制提交 ID"';
  return `<div class="routine-code-row" role="group" aria-label="${label}">
    <strong>${label}${locked ? "<small>只读</small>" : ""}</strong>
    <label><span>代码仓${id === "sut" ? "（支持 Fork）" : ""}</span>
      <input type="${locked ? "text" : "url"}" name="${id}_repo" aria-label="${repoName}" spellcheck="false" ${attributes}></label>
    <label><span>${version}</span>
      <input type="text" name="${versionName}" aria-label="${label} ${version}" spellcheck="false" ${attributes} ${pattern}></label>
  </div>`;
}

function codeFields() {
  return `<div class="routine-code">
    ${codeRow("kit", "评测工具", "Commit ID", true)}
    ${codeRow("sut", "Agent Memory", "分支名或 Commit ID")}
    ${competitors.map(([id, label]) => codeRow(id, label, "Commit ID")).join("")}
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
        <p class="help" id="routine-weekly-note" hidden>周评固定使用 LoCoMo Refined 全量题集，覆盖 10 段完整对话。</p>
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

function bindSource(form, plansResp, plan) {
  const fields = form.elements;
  const kit = plansResp.kit_source || {};
  fields.kit_repo.value = kit.repo_url || "本地工作台";
  fields.kit_commit.value = kit.commit || "无法读取提交 ID";
  fields.kit_commit.title = fields.kit_commit.value;
  fields.sut_repo.value = plan.sut_repo;
  fields.sut_ref.value = plan.sut_ref;
  for (const [id] of competitors) {
    fields[`${id}_repo`].value = plan.competitors[id].repo_url;
    fields[`${id}_commit`].value = plan.competitors[id].commit;
  }
  return () => ({
    sut_repo: fields.sut_repo.value.trim(),
    sut_ref: fields.sut_ref.value.trim(),
    competitors: Object.fromEntries(competitors.map(([id]) => [id, {
      repo_url: fields[`${id}_repo`].value.trim(),
      commit: fields[`${id}_commit`].value.trim(),
    }])),
  });
}

export function bindEditor(main, { plansResp, submit, signal }) {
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
    const source = bindSource(form, plansResp, plan);
    let count = 0;
    function updateSelection() {
      const deadline = fields.deadline_at.value;
      const overnight = deadline && deadline <= fields.trigger_at.value;
      form.querySelector("[data-no-deadline]").hidden = !deadline;
      form.querySelector("#routine-deadline-hint").textContent = !deadline
        ? "未设置截止时间" : overnight ? "次日截止" : "";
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
