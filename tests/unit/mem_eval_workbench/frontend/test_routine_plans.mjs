import assert from "node:assert/strict";
import test from "node:test";
import { renderRoutinePanel } from "../../../../mem_eval_workbench/frontend/js/pages/tasks-routines.js";
import { launchModes, runStatusHtml, planBadges } from "../../../../mem_eval_workbench/frontend/js/components/routine-plans.js";
import { editorHtml } from "../../../../mem_eval_workbench/frontend/js/components/routine-editor.js";

const plansResp = {
  kit_source: { repo_url: "https://github.com/example/kit.git", commit: "a".repeat(40) },
  plans: [
    { id: "daily", label: "工作日日评", enabled: true, question_count: 422, next_trigger_at: "2026-12-15T00:00:00+08:00", deadline_at: "08:00", targets: ["a", "b"] },
    { id: "weekly_locomo", label: "LoCoMo 周评", enabled: false, deadline_at: "", sut_ref: "<branch>", targets: ["b", "c"] },
  ],
  available_targets: [{ id: "c", profile_id: "custom" }],
};

test("compact controls run a saved plan independently of the timer switch", () => {
  const html = renderRoutinePanel({ plansResp, liveStatus: { active: false } });
  assert.match(html, /定时任务管理.*422 题.*下次触发.*2026\/12\/15 00:00/s);
  assert.match(html, /data-routine-edit="weekly_locomo".*编辑.*data-routine-run="weekly_locomo"[^>]*>立即运行/s);
  assert.match(html, /定时已关闭/);
  assert.doesNotMatch(html, /<form|运行一次/);
  const form = editorHtml({ plansResp, availTargets: plansResp.available_targets });
  assert.match(form, /定时器.*运行方案.*代码配置.*题集配置.*保存设置/s);
  assert.match(form, /type="checkbox" name="routine_target"/);
  assert.doesNotMatch(form, /<select|preset|update_kit|update_competitors|官方仓库/);
  assert.match(form, /name="kit_repo"[^>]*readonly.*name="kit_commit"[^>]*readonly/s);
  assert.match(form, /name="sut_ref".*name="resurface_commit".*name="mnemotree_commit"/s);
});

test("unavailable tool version blocks running but still allows editing", () => {
  const html = renderRoutinePanel({ plansResp: {...plansResp, kit_source: {}}, liveStatus: {active: false} });
  assert.match(html, /无法读取评测工具提交 ID/);
  assert.match(html, /data-routine-run="daily"[^>]*disabled/);
  assert.match(html, /data-routine-edit="daily"[^>]*>编辑/);
});

test("busy runs allow preparation and progress inspection without queuing", () => {
  const liveStatus = { active: true, batch_id: "2026-12-12" };
  const html = renderRoutinePanel({ plansResp, availTargets: [], liveStatus });
  assert.match(html, /data-routine-run="daily"[^>]*disabled/);
  assert.match(html, /data-routine-edit="weekly_locomo"/);
  assert.match(html, /href="#\/suite\/2026-12-12"/);
  assert.match(html, /不会自动排队/);
  assert.doesNotMatch(runStatusHtml({ active: false }), /查看进度/);
  assert.match(runStatusHtml(null), /重试/);
});

test("plan membership comes from target lists, independent of the old daily flag", () => {
  const both = planBadges({ id: "other", routine_target_id: "b" }, plansResp);
  assert.match(both, /日评/);
  assert.match(both, /周评.*已关闭/);
  assert.doesNotMatch(planBadges({ id: "custom", daily_routine: true }, plansResp), /日评/);
  assert.match(planBadges({ id: "custom" }, plansResp), /周评/);
  assert.equal(planBadges({ id: "none", daily_routine: true }, plansResp), "");
  assert.equal(planBadges({ id: "a" }, null), "");
});

test("launcher exposes all modes and never silently falls back to a different plan", () => {
  const nav = launchModes(plansResp, "weekly_locomo");
  assert.match(nav, /自定义评测.*工作日日评.*LoCoMo 周评/s);
  assert.match(nav, /plan=weekly_locomo" aria-current="page"/);
  assert.match(launchModes(null, ""), /加载失败/);
});
