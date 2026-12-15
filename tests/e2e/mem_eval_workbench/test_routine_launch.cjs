const assert = require("node:assert/strict");
const test = require("node:test");
const {chromium} = require("playwright");

const base = process.env.BENCH_CONSOLE_URL || "http://127.0.0.1:8744";

test("a busy batch permits preparation, but submission needs idle status and an explicit click", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1680, height: 920}});
  page.setDefaultTimeout(12000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const requests = [];
  let busy = true;
  const active = () => ({active: busy, batch_id: "2026-12-12_10-09-53"});
  await page.route("**/api/routine-plans/weekly_locomo/run", route => {
    requests.push(route.request().postDataJSON());
    busy = true;
    return route.fulfill({status: 409, json: {error: "测试批次占用"}});
  });
  await page.route("**/api/daily/runs/active", route => {
    if (busy === null) return route.fulfill({status: 503, json: {}});
    return route.fulfill({json: active()});
  });
  await page.goto(base + "/#/launch?plan=weekly_locomo");
  await page.getByRole("link", {name: /查看进度/}).waitFor();
  const run = page.locator('[data-routine-run="weekly_locomo"]');
  assert.ok(await run.isDisabled());
  await page.locator("[data-routine-edit]").click();
  const panel = page.locator("#routine-panel");
  assert.ok(await panel.locator("#routine-samples input").first().isEnabled());
  assert.match(await panel.locator("#routine-sample-count").textContent(), /1382/);
  assert.ok(await panel.getByRole("switch", {name: "LoCoMo Refined"}).isChecked());
  const size = panel.getByRole("combobox", {name: "LoCoMo Refined 题量"});
  assert.ok(await size.isEnabled());
  assert.equal(await size.inputValue(), "1382");
  const sample = panel.locator("#routine-samples");
  assert.equal(await sample.locator(".sample-row").count(), 9);
  await size.selectOption("500");
  await sample.getByRole("switch", {name: "PerLTQA 中文"}).check();
  assert.equal(await panel.locator("#routine-sample-count").textContent(), "已选 800 / 1174 题");
  await sample.getByRole("button", {name: "按测试维度"}).click();
  assert.equal(await panel.locator("#routine-sample-count").textContent(), "已选 800 / 1174 题");
  await sample.getByRole("button", {name: "按数据集"}).click();
  assert.equal(await size.inputValue(), "500");
  assert.equal(await panel.locator('[data-view="native"]').count(), 0);
  await panel.locator('[data-target-action="clear"]').click();
  await panel.locator('input[name="routine_target"]').first().check();
  busy = null;
  await page.getByText(/正在自动重试/).waitFor();
  assert.ok(await run.isDisabled());
  busy = false;
  await panel.locator("[data-routine-run]:enabled").waitFor();
  assert.equal(await panel.locator('input[name="routine_target"]:checked').count(), 1);
  assert.equal(requests.length, 0);
  await run.click();
  await page.getByText(/测试批次占用/).waitFor();
  assert.deepEqual(requests, [{}]);
  assert.equal(await panel.locator("#routine-sample-count").textContent(), "已选 800 / 1174 题");
  await page.setViewportSize({width: 390, height: 844});
  assert.ok(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1), "周评表单不应横向溢出");
  assert.deepEqual(errors, []);
});

test("weekly and daily share all sample controls and keep separate saved selections", async t => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1440, height: 920}});
  page.setDefaultTimeout(8000);
  const catalog = await (await page.request.get(base + "/api/routine-plans")).json();
  const weekly = catalog.plans.find(plan => plan.id === "weekly_locomo");
  const saved = [];
  await page.route("**/api/routine-plans", route => route.fulfill({json: catalog}));
  await page.route("**/api/routine-plans/weekly_locomo", route => {
    const {sample} = route.request().postDataJSON();
    saved.push(sample);
    Object.assign(weekly, {sample, question_count: sample.query_ids.length});
    return route.fulfill({json: weekly});
  });
  await page.goto(base + "/#/tasks?schedule=1");
  const panel = page.locator("#routine-samples");
  const controls = () => panel.locator("[data-view], [data-all], [data-group]").evaluateAll(
    nodes => nodes.map(n => [n.getAttribute("aria-label") || n.textContent, n.disabled]),
  );
  const dailyEdit = page.locator('[data-routine-edit="daily"]');
  const weeklyEdit = page.locator('[data-routine-edit="weekly_locomo"]');
  await dailyEdit.click();
  const dailyControls = await controls();
  const dailyCount = await page.locator("#routine-sample-count").textContent();
  await weeklyEdit.click();
  assert.deepEqual(await controls(), dailyControls);
  await panel.getByRole("button", {name: "清空"}).click();
  await panel.getByRole("switch", {name: "PerLTQA 中文"}).check();
  assert.match(await page.locator("#routine-sample-count").textContent(), /已选 300 /);
  const targeted = panel.getByRole("button", {name: "定向题单"});
  await targeted.click();
  const picker = page.locator("#routine-targeted");
  await picker.getByText("编辑 ID 列表").click();
  const ids = picker.getByRole("textbox", {name: "题目 ID 列表"});
  await ids.fill("01493427,conv-47#q0007");
  assert.equal(saved.length, 0);
  await page.locator("#routine-editor-save").click();
  await page.locator('[data-plan="weekly_locomo"] .routine-description').getByText("定向题单 2 题").waitFor();
  assert.deepEqual(saved, [{kind: "targeted", query_ids: ["01493427", "conv-47#q0007"]}]);
  await weeklyEdit.click();
  assert.equal(await targeted.getAttribute("aria-pressed"), "true");
  await picker.getByText("编辑 ID 列表").click();
  assert.equal(await ids.inputValue(), "01493427\nconv-47#q0007");
  await dailyEdit.click();
  assert.equal(await page.locator("#routine-sample-count").textContent(), dailyCount);
  assert.equal(await targeted.getAttribute("aria-pressed"), "false");
});

test("custom launch can use all LoCoMo questions without mixing daily quotas or schedule identity", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(8000);
  let payload;
  await page.route("**/api/launch", route => {
    payload = route.request().postDataJSON();
    return route.fulfill({status: 400, json: {error: "测试拦截"}});
  });
  await page.goto(base + "/#/launch");
  const panel = page.locator("#launch-sample-editor");
  const count = page.locator("#launch-sample-count");
  const toggle = panel.getByRole("switch", {name: "LoCoMo Refined", exact: true});
  const size = panel.getByRole("combobox", {name: "LoCoMo Refined 题量"});
  const {sampling} = await (await page.request.get(base + "/api/defaults")).json();
  const submit = async () => {
    await Promise.all([
      page.waitForResponse(r => new URL(r.url()).pathname === "/api/launch"),
      page.locator("#launch-submit").click(),
    ]);
    return payload.sample;
  };
  assert.equal(await panel.getByRole("button", {name: /LoCoMo/}).count(), 0);
  await toggle.waitFor();
  assert.equal(await panel.getByRole("switch", {name: /LoCoMo/}).count(), 1);
  assert.equal(await panel.getByRole("switch").count(), Object.keys(sampling.capacity).length);
  assert.equal(await size.inputValue(), "500");
  await size.selectOption("1382");
  assert.equal(await count.textContent(), "已选 2034 / 2056 题");
  assert.ok(await toggle.isChecked());
  assert.deepEqual((await submit()).quotas, {...sampling.initial.quotas, ...sampling.native_locomo});
  await size.selectOption("500");
  assert.deepEqual(await submit(), sampling.initial);
  await toggle.uncheck();
  assert.ok(await size.isDisabled());
  assert.equal(await count.textContent(), "已选 652 / 1174 题");
  assert.equal((await submit()).quotas.locomo_refined, undefined);
  await panel.getByRole("button", {name: "清空"}).click();
  await toggle.check();
  await size.selectOption("1382");
  assert.deepEqual(await submit(), {view: "dataset", quotas: sampling.native_locomo});
  assert.equal(payload.routine_plan, undefined);
  await panel.getByRole("button", {name: "按测试维度"}).click();
  assert.deepEqual(await submit(), {view: "dimension", quotas: sampling.native_locomo});
  await panel.getByRole("button", {name: "全选"}).click();
  assert.deepEqual((await submit()).quotas, {...sampling.capacity, ...sampling.native_locomo});
  await panel.locator('label:has(input[data-group="single_fact_recall"])').click();
  await panel.getByRole("button", {name: "按数据集"}).click();
  assert.ok(await toggle.evaluate(el => el.indeterminate));
  assert.equal(await size.inputValue(), "partial");
  assert.equal(await size.locator("option:checked").textContent(), "已选 580 题");
  const partial = await submit();
  assert.equal(partial.quotas.locomo_refined.single_fact_recall, undefined);
  assert.equal(partial.quotas.locomo_refined.temporal_reasoning, 299);
  await size.selectOption("1382");
  assert.ok(await toggle.isChecked());
  assert.deepEqual((await submit()).quotas.locomo_refined, sampling.native_locomo.locomo_refined);
  await toggle.uncheck();
  assert.ok(await size.isDisabled());
  await toggle.check();
  assert.equal(await size.inputValue(), "1382");
  await toggle.uncheck();
  assert.equal((await submit()).quotas.locomo_refined, undefined);
});

test("the daily editor restores the saved LoCoMo switch with other sources", async t => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1366, height: 850}});
  page.setDefaultTimeout(8000);
  const data = await (await page.request.get(base + "/api/routine-plans")).json();
  const plan = data.plans.find(p => p.id === "daily");
  const {sampling} = await (await page.request.get(base + "/api/defaults")).json();
  await page.route("**/api/routine-plans", route => route.fulfill({json: data}));
  await page.route("**/api/routine-plans/daily", route => {
    Object.assign(plan, route.request().postDataJSON(), {question_count: 2034});
    return route.fulfill({json: plan});
  });
  await page.goto(base + "/#/tasks?schedule=1");
  const edit = page.locator('[data-routine-edit="daily"]');
  await edit.click();
  const panel = page.locator("#routine-samples");
  await panel.waitFor();
  assert.equal(await panel.getByRole("button", {name: /LoCoMo/}).count(), 0);
  const size = panel.getByRole("combobox", {name: "LoCoMo Refined 题量"});
  await size.selectOption("1382");
  assert.equal(await page.locator("#routine-sample-count").textContent(), "已选 2034 / 2056 题");
  assert.deepEqual(plan.sample, sampling.initial);
  await page.locator("#routine-editor-save").click();
  await page.getByText("2,034 题", {exact:true}).waitFor();
  assert.deepEqual(plan.sample.quotas, {...sampling.initial.quotas, ...sampling.native_locomo});
  await edit.click();
  assert.equal(await size.inputValue(), "1382");
  assert.ok(await panel.getByRole("switch", {name: "LoCoMo Refined"}).isChecked());
  assert.equal(await panel.getByRole("switch", {name: /LoCoMo/}).count(), 1);
  assert.ok(await panel.getByRole("switch", {name: "PerLTQA 中文"}).isChecked());
});

test("the expanded panel updates availability while keeping schedule edits intact", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1366, height: 800}});
  page.setDefaultTimeout(12000);
  const active = {active: true, batch_id: "2026-12-12_10-09-53"};
  await page.route("**/api/daily/runs", route => route.fulfill({json: {runs: [], active}}));
  await page.route("**/api/daily/runs/active", route => route.fulfill({json: active}));
  await page.goto(base + "/#/tasks?schedule=1");
  const progress = page.getByRole("link", {name: /查看进度/});
  await progress.waitFor();
  await page.locator('[data-routine-edit="daily"]').click();
  const time = page.locator('[name="trigger_at"]');
  await time.fill("05:37");
  active.active = false;
  await progress.waitFor({state: "hidden"});
  assert.equal(await time.inputValue(), "05:37");
  assert.equal(await page.locator("#routine-editor-save").isEnabled(), true);
  await page.getByRole("button", {name: "取消", exact: true}).click();
  assert.equal(await time.isHidden(), true);
});

test("unsaved edits never override the persisted plan, including after a failed save", async (t) => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1440, height: 940}});
  page.setDefaultTimeout(7000);
  const data = await (await page.request.get(base + "/api/routine-plans")).json();
  const daily = data.plans.find(p => p.id === "daily");
  const seen = [];
  let fail = true;
  let saved;
  const originalCode = structuredClone(daily.competitors);
  const fork = "https://gitcode.com/example/agent-memory.git";
  await page.route("**/api/routine-plans", r => r.fulfill({json: data}));
  await page.route("**/api/routine-plans/daily", r => {
    if (fail) return r.fulfill({status: 400, json: {error: "模拟保存失败"}});
    const config = r.request().postDataJSON();
    saved = config;
    Object.assign(daily, config);
    daily.question_count = Object.values(daily.sample.quotas).flatMap(Object.values).reduce((x, y) => x + y, 0);
    return r.fulfill({json: daily});
  });
  await page.route("**/api/routine-plans/daily/run", r => {
    seen.push([r.request().postDataJSON(), daily.question_count]);
    return r.fulfill({status: 202, json: {batch_id: "2026-12-12"}});
  });
  await page.route("**/api/daily/runs", r => r.fulfill({json: {runs: [], active: {active: false}}}));
  await page.route("**/api/daily/runs/active", r => r.fulfill({json: {active: false}}));
  await page.goto(base + "/#/tasks?schedule=1");
  await page.locator('[data-routine-edit="daily"]').click();
  const panel = page.locator("#routine-panel");
  assert.ok(await panel.evaluate(el => document.querySelector("#rows").compareDocumentPosition(el) & 4));
  const summary = page.locator('[data-plan="daily"] .routine-description');
  const original = await summary.textContent();
  const code = panel.locator(".routine-code");
  await code.waitFor();
  assert.equal(await code.locator(".routine-code-row").count(), 4);
  assert.equal(await code.locator("button, input[type=checkbox]").count(), 0);
  const field = name => code.locator(`input[name="${name}"]`);
  for (const name of ["kit_repo", "kit_ref"]) assert.equal(await field(name).evaluate(el => el.readOnly), false);
  assert.equal(await field("kit_repo").inputValue(), daily.kit_repo);
  assert.equal(await field("kit_ref").inputValue(), daily.kit_ref);
  assert.equal(await field("resurface_ref").inputValue(), daily.competitors.resurface.ref);
  assert.equal(await field("mnemotree_ref").inputValue(), daily.competitors.mnemotree.ref);
  assert.equal(await page.locator(".workbench-version").textContent(), data.kit_source.commit.slice(0, 8));
  await field("kit_ref").fill("feat/kit-next");
  await field("sut_repo").fill(fork);
  await field("sut_ref").fill("feature/next");
  await field("resurface_ref").fill("dev/resurface");
  await field("mnemotree_ref").fill("b".repeat(40));
  const run = page.locator('[data-routine-run="daily"]');
  const sample = page.locator("#routine-samples");
  await sample.locator('[data-all="false"]').click();
  await sample.locator('label:has([data-group="perltqa_zh"])').click();
  await page.locator(".routine-unsaved").waitFor();
  assert.equal(await summary.textContent(), original);
  await page.locator("#routine-editor-save").click();
  await page.getByText("模拟保存失败").waitFor();
  await run.click();
  await page.getByRole("link", {name: /查看进度/}).waitFor();
  assert.deepEqual(seen, [[{}, 1152]]);
  assert.deepEqual(daily.competitors, originalCode);
  assert.match(await page.locator("#routine-sample-count").textContent(), /300 /);
  fail = false;
  await page.locator("#routine-editor-save").click();
  await summary.getByText("300 题", {exact: true}).waitFor();
  await page.locator('[data-routine-edit="daily"]').click();
  for (const name of ["kit_commit", "kit_source", "update_kit", "update_competitors"]) {
    assert.equal(Object.hasOwn(saved, name), false);
  }
  assert.equal(saved.kit_ref, "feat/kit-next");
  assert.equal(saved.sut_repo, fork);
  assert.equal(saved.sut_ref, "feature/next");
  assert.equal(await field("kit_ref").inputValue(), "feat/kit-next");
  assert.equal(await field("sut_repo").inputValue(), fork);
  assert.equal(await field("resurface_ref").inputValue(), "dev/resurface");
  assert.equal(await field("mnemotree_ref").inputValue(), "b".repeat(40));
  assert.equal(await sample.locator("input:checked").count(), 1);
  assert.ok(await sample.locator('[data-group="perltqa_zh"]').isChecked());
  await run.click();
  await page.getByRole("link", {name: /查看进度/}).waitFor();
  assert.deepEqual(seen, [[{}, 1152], [{}, 300]]);
});

test("a migrated 422-question plan only expands to 1152 after saving both partial sources", async t => {
  const browser = await chromium.launch({channel: "chrome"});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1366, height: 850}});
  page.setDefaultTimeout(7000);
  const data = await (await page.request.get(base + "/api/routine-plans")).json();
  const {sampling} = await (await page.request.get(base + "/api/defaults")).json();
  const plan = data.plans.find(p => p.id === "daily");
  plan.sample = structuredClone(sampling.initial);
  plan.question_count = 422;
  plan.sample.quotas.locomo_refined = {
    single_fact_recall: 10, multi_fact_synthesis: 10, temporal_reasoning: 10, inferential_reasoning: 30,
  };
  plan.sample.quotas.perltqa_zh = {
    multi_fact_synthesis: 4, ownership_attribution: 3, preference_personalization: 1, single_fact_recall: 2,
  };
  plan.sample.pinned = {perltqa_zh: Array.from({length: 10}, (_, i) => "old-" + i)};
  plan.sample.source_keys = {locomo_refined: "daily-v1-422:locomo_refined"};
  let saved;
  await page.route("**/api/routine-plans", r => r.fulfill({json: data}));
  await page.route("**/api/routine-plans/daily", r => {
    saved = r.request().postDataJSON();
    Object.assign(plan, saved, {question_count: 1152});
    return r.fulfill({json: plan});
  });
  await page.goto(base + "/#/tasks?schedule=1");
  await page.locator('[data-routine-edit="daily"]').click();
  const row = page.locator('[data-plan="daily"]');
  const sample = row.locator("#routine-samples");
  const summary = row.locator(".routine-description");
  await sample.waitFor();
  assert.equal(await sample.locator(".is-partial").count(), 2);
  const size = sample.getByRole("combobox", {name: "LoCoMo Refined 题量"});
  assert.equal(await size.locator("option:checked").textContent(), "已选 60 题");
  assert.match(await row.locator("#routine-sample-count").textContent(), /422 /);
  for (const source of ["locomo_refined", "perltqa_zh"]) {
    await sample.locator('label:has(input[data-group="' + source + '"])').click();
  }
  assert.match(await row.locator("#routine-sample-count").textContent(), /1152 /);
  assert.match(await summary.textContent(), /422 题/);
  assert.equal(saved, undefined);
  await page.locator("#routine-editor-save").click();
  await summary.getByText("1,152 题", {exact: true}).waitFor();
  assert.deepEqual(saved.sample, sampling.initial);
});
