const assert = require("node:assert/strict");
const test = require("node:test");
const {batch, origin, workbench} = require("./workbench_fixture.cjs");

function gate() {
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  return {pending, release};
}

test("cold task requests start before the renderer arrives and editing stays lazy", async t => {
  const {page} = await workbench(t, 1440, "tasks");
  await page.locator(".task-table").waitFor();
  await page.evaluate(() => sessionStorage.clear());
  const scripts = [];
  const held = gate();
  await page.route("**/tasks-list-render.js", async route => {
    await held.pending;
    await route.fallback();
  });
  page.on("request", request => {
    if (request.resourceType() === "script") scripts.push(new URL(request.url()).pathname.split("/").pop());
  });
  const requests = ["/api/tasks?standalone=true", "/api/daily/runs", "/api/routine-plans"]
    .map(path => page.waitForRequest(origin + path, {timeout:4000}));
  try {
    await page.goto(origin + "/?cold", {waitUntil:"commit"});
    await Promise.all(requests);
    assert.equal(await page.locator(".task-table").count(), 0);
  } finally {
    held.release();
  }
  await page.locator(".task-table").waitFor();
  for (const name of ["routine-editor.js","routine-samples.js","sample-editor.js"]) {
    assert.ok(!scripts.includes(name), name + " loaded without editing");
  }

  const editor = gate();
  await page.route("**/routine-editor.js", async route => {
    await editor.pending;
    await route.fallback();
  });
  const first = page.locator('[data-routine-edit="daily"]');
  const other = page.locator('[data-routine-edit="weekly_locomo"]');
  try {
    await first.click();
    await other.click();
  } finally {
    editor.release();
  }
  await page.locator('[data-plan="weekly_locomo"] #routine-samples').waitFor();
  assert.equal(await first.getAttribute("aria-expanded"), "false");
  assert.equal(await page.locator("#routine-panel form").count(), 1);
  assert.equal(scripts.filter(name => name === "sample-editor.js").length, 1);
});

test("the first snapshot page starts in parallel with scoped questions and is used once", async t => {
  const {page} = await workbench(t, 1440, "tasks");
  const scope = {org:"test", user:"sample"};
  const store = {id:"s", name:"history", scope, sample:1, question_count:1, unit_count:1};
  const items = [{index:1, query_id:"q", store_id:"s", has_snapshot:true, question:"Question"}];
  const questions = gate();
  const lists = [];
  await page.route("**/api/explorer", r => r.fulfill({json:{tasks:[{id:"t", name:"Test", status:"succeeded"}]}}));
  await page.route("**/t/questions?compact=true", r => r.fulfill({json:{items, stores:[store]}}));
  await page.route("**/s/backends", r => r.fulfill({json:{scope}}));
  await page.route("**/s/questions", async r => {
    await questions.pending;
    await r.fulfill({json:{items, count:1}});
  });
  await page.route("**/s/list", r => {
    lists.push(r.request().postDataJSON());
    return r.fulfill({json:{items:[{id:"u", layers:{l0:"Snapshot"}}], count:1}});
  });
  try {
    const listed = page.waitForResponse("**/s/list", {timeout:4000});
    await page.goto(origin + "/#/storage?task=t");
    await listed;
    assert.equal(await page.locator(".mi-rec-card").count(), 0);
  } finally {
    questions.release();
  }
  await page.locator(".mi-rec-card").getByText("Snapshot").waitFor();
  assert.deepEqual(lists, [{scope, offset:0, limit:20}]);
});

test("a failed idle trend request cannot replace the foreground chart", async t => {
  const {page} = await workbench(t, 1440, "configs");
  let charts = 0;
  await page.route("**/api/daily-reports?*", r => r.fulfill({json:{
    has_trend:true, days:[{date:batch, runs:[]}],
  }}));
  await page.route("**/daily-trend.html?*", r => {
    if (++charts === 1) return r.fulfill({status:503, body:"unavailable"});
    return r.fulfill({contentType:"text/html", body:`<button>Chart</button>
      <script>parent.postMessage({type:'mem-eval-daily-trend-height', height:600},location.origin)</script>`});
  });
  const failed = page.waitForResponse("**/daily-trend.html?*");
  await page.goto(origin + "/?cold#/tasks");
  assert.equal((await failed).status(), 503);
  await page.locator('[data-nav="daily"]').click();
  await page.frameLocator("#daily-trend-frame").getByText("Chart").waitFor();
  assert.equal(charts, 2);
});

test("a validated trend document survives navigation and reloads on a report revision", async t => {
  const {page} = await workbench(t, 1440, "configs");
  let revision = "one";
  const charts = [];
  await page.route("**/api/daily-reports?*", r => r.fulfill({json:{
    has_trend:true, trend_revision:revision, days:[{date:batch, runs:[]}],
  }}));
  await page.route("**/daily-trend.html?*", r => {
    charts.push(revision);
    return r.fulfill({contentType:"text/html", body:`<button>${revision}</button>
      <script>parent.postMessage({type:'mem-eval-daily-trend-height', height:600},location.origin)</script>`});
  });
  const frame = page.frameLocator("#daily-trend-frame");
  const enter = async () => {
    await page.locator('[data-nav="daily"]').click();
    await page.locator(".daily-head").waitFor();
    await page.locator('main[aria-busy="false"]').waitFor();
  };
  const leave = async () => {
    await page.locator('[data-nav="tasks"]').click();
    await page.locator(".task-table").waitFor();
  };
  // Finish preheating before navigating. An unfinished background request is
  // intentionally discarded on route changes, as covered by the previous test.
  await page.goto(origin + "/?warm#/tasks");
  await page.locator('body > iframe[hidden][style*="600px"]').waitFor({state:"attached"});
  await enter();
  await frame.getByText("one").waitFor();
  await page.locator('#daily-trend-frame[style*="600px"]').waitFor();
  await leave();
  await enter();
  await frame.getByText("one").waitFor();
  assert.deepEqual(charts, ["one"]);
  await leave();
  revision = "two";
  await enter();
  await frame.getByText("two").waitFor();
  assert.deepEqual(charts, ["one", "two"]);
});
