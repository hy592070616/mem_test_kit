// Schedule membership, launch navigation and shared batch availability.
import { api } from "../core/api.js";
import { escapeHTML } from "../core/format.js";

async function optionalGet(path) {
  try {
    return await api(path);
  } catch (error) {
    if (error.name === "AbortError") throw error;
    return null;
  }
}

export const fetchPlans = () => optionalGet("/api/routine-plans");
export const fetchActive = () => optionalGet("/api/daily/runs/active");

export function planBadges(profile, plansResp) {
  const target = profile.routine_target_id ||
    plansResp?.available_targets?.find((t) => t.profile_id === profile.id)?.id || profile.id;
  return (plansResp?.plans || []).filter((p) => p.targets?.includes(target)).map((p) => {
    const name = { daily: "日评", weekly_locomo: "周评" }[p.id] || p.label;
    const label = p.enabled ? name : `${name} · 定时已关闭`;
    return `<span class="source-tag${p.enabled ? " scheduled" : " routine"}">${escapeHTML(label)}</span>`;
  }).join("");
}

export function launchModes(plansResp, current) {
  const modes = [{ id: "", label: "自定义评测" }, ...(plansResp?.plans || [])];
  return `<nav class="launch-modes" aria-label="发起方式">${modes.map(({ id, label }) =>
    `<a href="#/launch${id ? "?plan=" + encodeURIComponent(id) : ""}"${current === id ? ' aria-current="page"' : ""}>${escapeHTML(label)}</a>`
  ).join("")}</nav>${plansResp ? "" : '<p class="schedule-warn">定时任务加载失败，请刷新重试。自定义评测仍可使用。</p>'}`;
}

export function runStatusHtml(status) {
  if (typeof status?.active !== "boolean") {
    return '<div class="routine-notice">暂时无法确认批次状态，正在自动重试。</div>';
  }
  if (!status.active) return "";
  const id = status.batch_id;
  const link = id ? `<a class="btn" href="#/suite/${encodeURIComponent(id)}" target="_blank" rel="noopener">查看进度 ↗</a>` : "";
  return `<div class="routine-notice"><span><strong>批次 ${escapeHTML(id || "")} 正在运行</strong>
    同时只能运行一个批次。可先确认配置，待当前批次结束后手动启动，不会自动排队。</span>${link}</div>`;
}

export function updateRunStatus(main, status) {
  const slot = main.querySelector("#routine-status");
  const html = runStatusHtml(status);
  if (slot.innerHTML !== html) slot.innerHTML = html;
  for (const button of main.querySelectorAll("[data-routine-run]")) {
    const empty = button.dataset.empty === "true";
    const noKit = button.dataset.noKit === "true";
    button.disabled = noKit || empty || status?.active !== false || Boolean(button.closest("[data-launching]"));
    button.title = noKit ? "无法确认评测工具版本" : empty ? "请先选择运行方案" : status?.active ? "已有批次正在运行" :
      status?.active === false ? "按已保存的配置手动运行一次" : "正在确认批次状态";
  }
}
