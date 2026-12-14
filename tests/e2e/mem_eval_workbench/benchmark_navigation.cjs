// Manual, offline Chrome benchmark. Run from repo root with PYTHON_BIN=.venv/bin/python.
const assert = require("node:assert/strict");
const {execFileSync} = require("node:child_process");
const {createHash} = require("node:crypto");
const path = require("node:path");
const {setTimeout: delay} = require("node:timers/promises");
const {chromium} = require("playwright");

const origin = "http://workbench.invalid";
const source = path.resolve(process.env.SOURCE_ROOT || ".");
const frontend = path.join(source, "mem_eval_workbench/frontend");
const latency = Number(process.env.PERF_MS || 400);
const idleMs = Number(process.env.PERF_IDLE_MS ?? (latency * 2 + 300));
const rounds = Number(process.env.ROUNDS || 3);
const python = path.resolve(process.env.PYTHON_BIN || ".venv/bin/python");
const data = JSON.parse(execFileSync(python, ["-c", `
from pathlib import Path
from tempfile import TemporaryDirectory
import json, os, re
from fastapi.testclient import TestClient
from mem_eval_workbench.server import WorkbenchConfig, create_app
from mem_eval_workbench.reporting.trend_html import render_daily_trend_html
from mem_eval_workbench.server.middleware import select_csp
with TemporaryDirectory() as tmp:
    root = Path(tmp)
    (root / "sut").mkdir()
    (root / "bench").mkdir()
    config = WorkbenchConfig(bench=root/"bench", sut=root/"sut", root=root/"tasks",
        daily_reports=root/"reports", kit_root=Path(os.environ["BENCH_KIT"]), enable_scheduler=False)
    with TestClient(create_app(config)) as client:
        data = {url:client.get(url).raise_for_status().json() for url in
            ("/api/defaults", "/api/routine-plans", "/api/system-profiles",
             "/api/model-profiles", "/api/cache-defaults", "/api/cache-usage",
             "/api/sut-schema", "/api/alerts/policy")}
        data["/"] = client.get("/").raise_for_status().text
        for url in re.findall('href="([^"]+[.]css)"', data["/"]):
            data[url] = client.get(url).raise_for_status().text
        rows = [dict(run_date="2026-12-12", subject_id="agent", subject_name="Agent Memory",
            config_group="baseline_top50", overall_mean_score_percent=58.38,
            retrieval_p95_ms=48, selection_key="daily-v1-422", is_complete=True)]
        data["chart"] = render_daily_trend_html({"primary_rows":rows})
        data["csp"] = select_csp("/daily-reports/daily-trend.html")
        print(json.dumps(data))
`], {encoding: "utf8", cwd:source, env:{...process.env, BENCH_KIT:process.cwd()}, maxBuffer:4*1024*1024}));

const scope = {org: "local", user: "test"};
const stores = Array.from({length: 96}, (_, i) => ({
  id: "s" + i, name: "h" + i, dataset: "beam", sample: i, scope, question_count: 12, unit_count: 1,
}));
const items = Array.from({length: 1152}, (_, i) => ({
  index: i+1, query_id: "q"+i, store_id: stores[Math.floor(i/12)].id,
  history_id: stores[Math.floor(i/12)].name, has_snapshot: true, question: "Question "+i,
  sample: Math.floor(i/12), dataset: "beam", dataset_label: "BEAM", passed: true, failed: false,
}));
Object.assign(data, {
  "/api/tasks": Array.from({length: 12}, (_, i) => ({
    id: String(i).padStart(32, "0"), config: {name: "Test "+i, sample: "mini", cutoff: 50}, status: "succeeded",
  })),
  "/api/daily/runs": {runs: [], active: {active: false}},
  "/api/daily/runs/active": {active: false},
  "/api/explorer": {tasks: [{id:"t", name:"Test", status:"succeeded"}]},
  "/api/explorer/t/questions": {items, questions: items, stores},
  "/api/explorer/t/s0/backends": {scope},
  "/api/explorer/t/s0/questions": {items: items.slice(0,12), count: 12},
  "/api/explorer/t/s0/list": {items: [{id: "unit1", tier:"core", layers:{l0:"Memory"}}], count: 1},
  "/api/daily-reports": {has_trend:true, days:[{date:"2026-12-12", runs:[]}]},
});

async function measure(browser) {
  const page = await browser.newPage({viewport: {width:1440, height:900}, serviceWorkers:"block"});
  const errors = [];
  const requests = [];
  page.on("pageerror", e => errors.push(e.message));
  await page.route("**/*", async route => {
    const url = new URL(route.request().url());
    const key = url.pathname;
    if (url.origin !== origin) return route.abort();
    requests.push(key);
    await delay(latency);
    if (page.isClosed()) return;
    if (key === "/") return route.fulfill({contentType:"text/html", body:data[key]});
    if (key.endsWith(".css")) return route.fulfill({contentType:"text/css", body:data[key]});
    if (key.startsWith("/static/v/")) return route.fulfill({path:path.join(frontend,...key.split("/").slice(4))});
    if (key === "/daily-reports/daily-trend.html") {
      return route.fulfill({contentType:"text/html", body:data.chart, headers:{"Content-Security-Policy":data.csp}});
    }
    if (Object.hasOwn(data,key)) {
      const json = url.searchParams.has("compact") ? {items, stores} : data[key];
      return route.fulfill({json});
    }
    errors.push(key);
    return route.fulfill({status:404, json:{}});
  });
  const result = {};
  const hashes = {};
  await page.goto(origin, {waitUntil:"commit"});
  for (const [name, selector] of Object.entries({
    tasks: ".task-table tbody tr",
    config: "#profiles-body .panel",
    environments: ".env-ops-grid .panel",
    storage: "#mi-rec-list .mi-rec-card",
    daily: ".daily-head .tab-count",
    returnTasks: ".task-table tbody tr",
    returnDaily: ".daily-head .tab-count",
  })) {
    const menu = name.replace(/^return/, "").toLowerCase();
    const start = name === "tasks" ? 0 : await page.evaluate(value => {
      const before = performance.now();
      document.querySelector('[data-nav="'+value+'"]').click();
      return before;
    }, menu);
    await page.waitForFunction(selector => document.querySelector(selector)?.getClientRects().length, selector, {timeout:15000});
    if (menu === "daily") {
      await page.waitForFunction(() => document.querySelector("#daily-trend-frame")?.style.height);
      assert.ok(await page.frameLocator("#daily-trend-frame").locator(".trend-point").count());
      await page.waitForFunction(() => document.querySelector(".daily-head small")?.textContent.includes("1 个批次"));
    }
    if (menu === "environments") await page.waitForFunction(() => !!document.querySelector("[data-policy] input"));
    result[name] = Math.round(await page.evaluate(() => performance.now()) - start);
    let text = await page.locator("#main").innerText();
    if (menu === "daily") text += await page.frameLocator("#daily-trend-frame").locator("main").innerText();
    hashes[name] = createHash("sha256").update(text).digest("hex").slice(0,12);
    if (name === "tasks") {
      result.homeResources = await page.evaluate(() => performance.getEntriesByType("resource")
        .filter(entry => entry.name.includes("/static/") && entry.responseEnd).length);
      // Give both builds the same idle time. No delay between subsequent menu clicks.
      if (idleMs) await delay(idleMs);
    }
  }
  result.chartRequests = requests.filter(v => v.endsWith("daily-trend.html")).length;
  result.totalRequests = requests.length;
  await page.close();
  assert.deepEqual(errors, []);
  console.log(JSON.stringify({result, hashes}));
  return result;
}

async function run() {
  const browser = await chromium.launch({channel:process.env.PLAYWRIGHT_CHANNEL || "chrome", args:["--no-proxy-server"]});
  try {
    const samples = [];
    for (let i=0; i<rounds; i++) samples.push(await measure(browser));
    const median = Object.fromEntries(Object.keys(samples[0]).map(key =>
      [key, samples.map(s => s[key]).sort((a,b) => a-b)[Math.floor(rounds/2)]]));
    console.log(JSON.stringify({latency, idleMs, rounds, median}));
  } finally {
    await browser.close();
  }
}
run().catch(e => { console.error(e); process.exitCode = 1; });
