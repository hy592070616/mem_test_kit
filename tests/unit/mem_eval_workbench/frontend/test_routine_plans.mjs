import assert from "node:assert/strict";
import test from "node:test";
import { renderRoutinePanel } from "../../../../mem_eval_workbench/frontend/js/pages/tasks-routines.js";
import { launchModes, runStatusHtml, planBadges } from "../../../../mem_eval_workbench/frontend/js/components/routine-plans.js";
import { editorHtml, describeDeadlineWindow } from "../../../../mem_eval_workbench/frontend/js/components/routine-editor.js";
import { isValidTaskBundle } from "../../../../mem_eval_workbench/frontend/js/components/page-data.js";
import { resolveLiveAnchors } from "../../../../mem_eval_workbench/frontend/js/core/format.js";
import { renderDailyLiveBar } from "../../../../mem_eval_workbench/frontend/js/pages/daily-live.js";
import { renderResolvedCodeHtml } from "../../../../mem_eval_workbench/frontend/js/pages/suite-detail.js";
import { renderSuiteRows } from "../../../../mem_eval_workbench/frontend/js/pages/tasks-list-render.js";
import { reportLink } from "../../../../mem_eval_workbench/frontend/js/core/dom.js";

const plansResp = {
  kit_source: { repo_url: "https://github.com/example/kit.git", commit: "a".repeat(40) },
  plans: [
    {
      id: "daily",
      label: "工作日日评",
      enabled: true,
      question_count: 422,
      next_trigger_at: "2026-12-15T00:00:00+08:00",
      deadline_at: "08:00",
      kit_repo: "https://github.com/xy3pe/mem_test_kit.git",
      kit_ref: "master",
      targets: ["a", "b"],
    },
    {
      id: "weekly_locomo",
      label: "每周评测",
      enabled: false,
      deadline_at: "",
      kit_repo: "https://github.com/xy3pe/mem_test_kit.git",
      kit_ref: "master",
      sut_ref: "<branch>",
      targets: ["b", "c"],
    },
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
  assert.match(form, /name="kit_repo"[^>]*required.*name="kit_ref"[^>]*required/s);
  assert.doesNotMatch(form, /readonly|只读|pattern="/);
  assert.match(form, /name="sut_ref".*name="resurface_ref".*name="mnemotree_ref"/s);
});

test("missing plan kit config blocks running that plan while still allowing editing", () => {
  const broken = {
    ...plansResp,
    plans: plansResp.plans.map(p => (p.id === "daily" ? { ...p, kit_repo: "", kit_ref: "" } : p)),
  };
  const html = renderRoutinePanel({ plansResp: broken, liveStatus: { active: false } });
  assert.match(html, /缺少评测工具代码配置/);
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
  assert.match(nav, /自定义评测.*工作日日评.*每周评测/s);
  assert.match(nav, /plan=weekly_locomo" aria-current="page"/);
  assert.match(launchModes(null, ""), /加载失败/);
});

test("resolved code commit IDs render cleanly for branch-tracked and SHA-pinned repos", () => {
  const kitSha = "1234567890ab" + "0".repeat(28);
  const amSha = "abcdef123456" + "0".repeat(28);
  const rsSha = "fedcba654321" + "0".repeat(28);
  const resolved = {
    kit: { repo_url: "https://github.com/xy3pe/mem_test_kit.git", ref: "master", commit: kitSha, short_commit: kitSha.slice(0, 12) },
    agent_memory: { repo_url: "https://gitcode.com/openJiuwen/agent-memory.git", ref: "mem2.0", commit: amSha, short_commit: amSha.slice(0, 12) },
    resurface: { repo_url: "https://github.com/lilysttail/Resurface.git", ref: rsSha.slice(0, 10), commit: rsSha, short_commit: rsSha.slice(0, 12) },
  };
  const html = renderResolvedCodeHtml(resolved);
  assert.match(html, /评测工具 <code>master @ 1234567890ab<\/code>/);
  assert.match(html, /Agent Memory <code>mem2\.0 @ abcdef123456<\/code>/);
  assert.match(html, /Resurface <code>fedcba654321<\/code>/);
  assert.match(html, new RegExp(kitSha));
  const rowHtml = renderSuiteRows(
    {
      batch_id: "2026-12-15",
      status: "running",
      active: true,
      completed_targets: 0,
      total_targets: 4,
      report_count: 0,
      sut_source: { repo_label: "openJiuwen/agent-memory", ref: "mem2.0", short_commit: amSha.slice(0, 12) },
      resolved_code: resolved,
      targets: [],
    },
    [],
  );
  assert.match(rowHtml, /mem2\.0 · abcdef123456/);
  assert.doesNotMatch(rowHtml, /工具 1234567890ab/);
});

test("degraded or null-active task bundles are rejected before polluting viewCache", () => {
  assert.equal(isValidTaskBundle({ dailyRunsResp: { runs: [], active: { active: false } } }), true);
  assert.equal(isValidTaskBundle({ dailyRunsResp: { runs: [{ batch_id: "2026-12-15" }], active: { active: true } } }), true);
  assert.equal(isValidTaskBundle({ dailyRunsResp: { runs: [], active: null, degraded: true } }), false);
  assert.equal(isValidTaskBundle({ dailyRunsResp: { runs: [], active: null } }), false);
  assert.equal(isValidTaskBundle(null), false);
});

test("live clock anchors stay pinned to immutable started_at and deadline_iso across refreshes", () => {
  const startedAt = "2026-12-15T02:35:05+00:00";
  const deadlineIso = "2026-12-16T08:00:00+08:00";
  const item = {
    started_at: startedAt,
    elapsed_seconds: 120,
    deadline_at: "08:00",
    deadline_iso: deadlineIso,
    remaining_seconds: 60000,
  };
  const first = resolveLiveAnchors(item, Date.parse("2026-12-15T03:00:00.100Z"));
  const second = resolveLiveAnchors(item, Date.parse("2026-12-15T03:00:05.800Z"));
  assert.equal(first.startMs, Date.parse(startedAt));
  assert.equal(second.startMs, Date.parse(startedAt));
  assert.equal(first.endMs, Date.parse(deadlineIso));
  assert.equal(second.endMs, Date.parse(deadlineIso));

  const liveHtml = renderDailyLiveBar({
    active: true,
    phase: "running",
    batch_id: "2026-12-15_10-35-05",
    ...item,
    targets: [],
  });
  assert.match(liveHtml, new RegExp(`data-live-since="${Date.parse(startedAt)}"`));
  assert.match(liveHtml, new RegExp(`data-live-until="${Date.parse(deadlineIso)}"`));
});

test("deadline window helper flags swapped short windows like 00:00 -> 00:08", () => {
  const shortWin = describeDeadlineWindow("00:00", "00:08");
  assert.equal(shortWin.tooShort, true);
  assert.equal(shortWin.minutes, 8);
  assert.match(shortWin.text, /仅 8 分钟/);

  const normal = describeDeadlineWindow("00:00", "08:00");
  assert.equal(normal.tooShort, false);
  assert.equal(normal.minutes, 480);
  assert.match(normal.text, /8 小时/);

  const overnight = describeDeadlineWindow("23:00", "07:00");
  assert.equal(overnight.tooShort, false);
  assert.equal(overnight.minutes, 480);
  assert.match(overnight.text, /次日截止/);

  assert.equal(describeDeadlineWindow("00:00", "").tooShort, false);
});

test("routine panel surfaces skipped_busy and error from last scheduled trigger", () => {
  const skippedResp = {
    ...plansResp,
    plans: plansResp.plans.map(p => (
      p.id === "daily"
        ? { ...p, last_status: "skipped_busy", last_triggered_at: "2026-12-17T00:00:12+08:00" }
        : { ...p, last_status: "error", last_triggered_at: "2026-12-12T00:00:19+08:00" }
    )),
  };
  const html = renderRoutinePanel({ plansResp: skippedResp, liveStatus: { active: false } });
  assert.match(html, /上次定时触发（2026\/12\/17 00:00）因已有批次正在运行而被跳过/);
  assert.match(html, /上次定时触发（2026\/12\/12 00:00）启动失败/);
});

test("report and summary links open in a new tab with noopener noreferrer", () => {
  const link = reportLink("0123456789abcdef0123456789abcdef");
  assert.match(link, /href="\/reports\/0123456789abcdef0123456789abcdef\/daily_eval_report\.html"/);
  assert.match(link, /target="_blank"/);
  assert.match(link, /rel="noopener noreferrer"/);

  const rowHtml = renderSuiteRows(
    {
      batch_id: "2026-12-12_10-09-53",
      status: "succeeded",
      active: false,
      has_summary: true,
      summary_url: "/daily-reports/2026-12-12_10-09-53/daily-summary.html",
      completed_targets: 1,
      total_targets: 1,
      report_count: 1,
      targets: [],
    },
    [],
  );
  assert.match(
    rowHtml,
    /href="\/daily-reports\/2026-12-12_10-09-53\/daily-summary\.html" target="_blank" rel="noopener noreferrer">汇总对比 ↗<\/a>/,
  );
});
