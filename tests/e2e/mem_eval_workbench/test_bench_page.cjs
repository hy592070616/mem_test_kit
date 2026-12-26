// Bench page (#/bench) browser assertions with fully intercepted fixtures (no live workbench).
const assert = require("node:assert/strict");
const path = require("node:path");
const test = require("node:test");
const {chromium} = require("playwright");

const root = path.resolve(__dirname, "../../..");
const frontend = path.join(root, "mem_eval_workbench/frontend");
const origin = "http://workbench.invalid";
const runId = "20261226-100000-bench";
const targets = ["agent_memory", "mem0", "hy_memory", "memos"];

const defaultsDoc = {
  targets,
  levels: [1, 4, 8, 16],
  search_seconds: 30,
  add_multiplier: 10,
  sla_ms: 60000,
  warmup_turns: 2,
  top_k: 10,
  rounds: 1,
  arm: {rerank: "rerank_off", async: "sync_add", user: "same_user"},
  arm_choices: {
    rerank: ["rerank_off", "rerank_on"],
    async: ["sync_add", "async_add"],
    user: ["same_user", "per_worker_user"],
  },
  run_root: "/tmp/bench-runs",
};

const idleActive = {
  active: false, can_stop: false, stale: false, run_id: "", status: "idle", phase: "idle",
  elapsed_seconds: null, object_index: 0, object_total: 0, level_index: 0, level_total: 0,
  stage: "idle", current_system: "", targets: [],
  arm: {rerank: "rerank_off", async: "sync_add", user: "same_user"}, params: {},
  triggered_by: "", log_tail: "", error: null,
};

const runRow = {
  run_id: runId, status: "succeeded", active: false, stale: false,
  started_at: "2026-12-26T10:00:00Z", finished_at: "2026-12-26T10:42:00Z", elapsed_seconds: null,
  targets, arm: {rerank: "rerank_off", async: "sync_add", user: "same_user"}, params: {},
  triggered_by: "console", exit_code: 0, error: null,
  object_index: 4, object_total: 4, level_index: 4, level_total: 4, stage: "done", current_system: "",
};

function concurrencyEntries(scale) {
  return [1, 4, 8, 16].flatMap((level) => [
    {
      kind: "search", level, requests: 100, ok: 100, failed: 0, failed_timeout: 0, qps: 50 / scale,
      latency: {n: 100, mean: 10 * scale, min: 3 * scale, p50: 9 * scale, p90: 15 * scale, p95: 20 * scale, p99: 25 * scale, max: 30 * scale},
    },
    {
      kind: "add", level, requests: 50, ok: 50, failed: 0, failed_timeout: 0, tps: 25 / scale,
      latency: {n: 50, mean: 30 * scale, min: 10 * scale, p50: 28 * scale, p90: 45 * scale, p95: 60 * scale, p99: 70 * scale, max: 80 * scale},
    },
  ]);
}

const systems = {};
targets.forEach((system, index) => {
  systems[system] = {concurrency: concurrencyEntries(index + 1)};
});

const summaryDoc = {
  run_id: runId, status: "succeeded", targets, plan: null, systems, missing: [],
  caveats: [
    {code: "NO_HISTORICAL_COMPARABILITY", message: "与 /opt/bench 历史结果不可比"},
    {code: "SINGLE_ROUND", message: "rounds=1"},
  ],
  concurrency_limits: [{system: "agent_memory", source: "未验证", evidence: ""}],
};

const effectSystems = {};
targets.forEach((system) => {
  effectSystems[system] = {
    "recall@10": 0.8, "precision@10": 0.1, "hit@10": 0.9, "ndcg@10": 0.75, mrr: 0.7,
    "session_recall@10": 0.85, first_relevant_session_rank: {avg: 1.5, p50: 1, p95: 3},
    rank_distribution: {"1": 5, "2-3": 3, "6-10": 2, missing: 2}, graded_events: 12, graded_sessions: 12,
  };
});

const effectDoc = {run_id: runId, systems: effectSystems, missing: []};

let browser;
test.before(async () => {
  browser = await chromium.launch({channel: process.env.PLAYWRIGHT_CHANNEL || "chrome"});
});
test.after(() => browser?.close());

async function openBench(t) {
  const page = await browser.newPage({viewport: {width: 1440, height: 900}, serviceWorkers: "block"});
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(12000);
  t.after(async () => {
    await page.close();
    assert.deepEqual(errors, []);
  });
  const posted = [];
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();
    if (url.origin !== origin) return route.abort();
    const key = url.pathname;
    if (key === "/favicon.ico") return route.fulfill({status: 204, body: ""});
    if (method === "GET" && key === "/") return route.fulfill({path: path.join(frontend, "index.html")});
    if (method === "GET" && key.startsWith("/static/")) return route.fulfill({path: path.join(frontend, key.slice(8))});
    if (method === "GET" && key === "/api/defaults") return route.fulfill({json: {current_user: "tester"}});
    if (method === "GET" && key === "/api/bench/defaults") return route.fulfill({json: defaultsDoc});
    if (method === "GET" && key === "/api/bench/runs/active") return route.fulfill({json: idleActive});
    if (method === "GET" && key === "/api/bench/runs") return route.fulfill({json: {runs: [runRow], count: 1, active_run_id: ""}});
    if (method === "POST" && key === "/api/bench/runs") {
      posted.push(request.postDataJSON());
      return route.fulfill({status: 202, json: {run_id: runId, started: true}});
    }
    if (method === "GET" && key === `/api/bench/runs/${runId}/summary`) return route.fulfill({json: summaryDoc});
    if (method === "GET" && key === `/api/bench/runs/${runId}/effect`) return route.fulfill({json: effectDoc});
    return route.fulfill({status: 404, json: {}});
  });
  await page.goto(origin + "/#/bench");
  await page.locator("[data-bench-form]").waitFor();
  await page.locator("[data-bench-chart]").waitFor();
  return {page, posted};
}

test("bench page renders chart series, metric switch, effect rows, and disabled competitor switches", async t => {
  const {page} = await openBench(t);
  assert.match(await page.title(), /并发评测/);
  assert.equal(await page.locator("[data-bench-active-idle]").count(), 1);

  const chart = page.locator("[data-bench-chart]");
  assert.equal(await chart.getAttribute("data-series-count"), "4");
  assert.equal(await chart.getAttribute("data-metric-key"), "search_p95");
  const pointValue = (system, level) =>
    page.locator(`[data-tip-system="${system}"][data-tip-level="${level}"]`).getAttribute("data-point-value");
  assert.equal(await pointValue("agent_memory", "16"), "20.00");
  assert.equal(await pointValue("memos", "16"), "80.00");

  await page.locator("[data-metric-select]").selectOption("add_p95");
  assert.equal(await chart.getAttribute("data-metric-key"), "add_p95");
  assert.equal(await pointValue("agent_memory", "16"), "60.00");
  assert.equal(await pointValue("memos", "16"), "240.00");

  const rows = page.locator("[data-bench-effect-table] [data-effect-row]");
  assert.equal(await rows.count(), 4);
  assert.deepEqual(await rows.evaluateAll(els => els.map(el => el.dataset.system)), targets);
  assert.equal(await rows.nth(0).locator('[data-effect-metric="ndcg@10"]').textContent(), "0.7500");
  assert.equal(await rows.nth(0).locator('[data-effect-metric="graded_events"]').textContent(), "12");

  for (const sys of ["mem0", "hy_memory", "memos"]) {
    const row = page.locator(`[data-arm-row="${sys}"]`);
    assert.equal((await row.textContent()).split("不适用").length - 1, 2, `${sys} must mark both switches 不适用`);
    for (const kind of ["rerank", "async"]) {
      const input = row.locator(`input[data-arm-competitor="${kind}"]`);
      assert.equal(await input.count(), 1);
      assert.equal(await input.isDisabled(), true, `${sys} ${kind} switch must be disabled`);
    }
  }
  const amRow = page.locator('[data-arm-row="agent_memory"]');
  assert.equal(await amRow.locator('input[data-arm="rerank"]').isDisabled(), false);
  assert.equal(await amRow.locator('input[data-arm="async"]').isDisabled(), false);
});

test("bench form POSTs /api/bench/runs and reflects HTTP 202", async t => {
  const {page, posted} = await openBench(t);
  await page.locator('[data-field="levels"]').fill("1,8");
  await page.locator('[data-field="search_seconds"]').fill("5");
  await page.locator('[data-arm-row="agent_memory"] input[data-arm="rerank"]').check({force: true});
  const created = page.waitForResponse(
    r => r.request().method() === "POST" && new URL(r.url()).pathname === "/api/bench/runs",
  );
  await page.locator("[data-bench-submit]").click();
  assert.equal((await created).status(), 202);

  assert.equal(posted.length, 1);
  assert.deepEqual(posted[0].targets, targets);
  assert.deepEqual(posted[0].levels, [1, 8]);
  assert.equal(posted[0].search_seconds, 5);
  assert.equal(posted[0].add_multiplier, 10);
  assert.equal(posted[0].arm.rerank, "rerank_on");
  assert.equal(posted[0].arm.async, "sync_add");
  assert.equal(posted[0].arm.user, "same_user");

  const status = page.locator("[data-bench-submit-status]");
  await page.locator('[data-bench-submit-status][data-http-status="202"]').waitFor();
  assert.match(await status.textContent(), /已触发评测：run /);
  assert.match(await status.textContent(), /HTTP 202/);
  assert.equal(await page.locator("[data-bench-chart]").getAttribute("data-series-count"), "4");
  if (process.env.BENCH_PAGE_SHOT) {
    await page.screenshot({path: process.env.BENCH_PAGE_SHOT, fullPage: true});
  }
});
