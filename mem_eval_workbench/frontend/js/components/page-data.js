// Start read-only requests at navigation time, before the lazy view is available.
import { api } from "../core/api.js";
import { readViewCache, warmViewCache } from "../core/cache.js";
import { state } from "../core/state.js";
import { fetchPlans } from "./routine-plans.js";

export function isValidTaskBundle(bundle) {
  const resp = bundle?.dailyRunsResp;
  return Boolean(resp && !resp.degraded && resp.active !== null && resp.active !== undefined);
}

export async function taskData(defaults) {
  const [, items, dailyRunsResp, plansResp] = await Promise.all([
    defaults,
    api("/api/tasks?standalone=true"),
    api("/api/daily/runs").catch(error => {
      if (error.name === "AbortError") throw error;
      return { runs: [], active: null, degraded: true };
    }),
    fetchPlans(),
  ]);
  return { items, dailyRunsResp, plansResp };
}

export async function profileData(defaults) {
  const [, spRes, mpRes, plansResp] = await Promise.all([
    defaults, api("/api/system-profiles"), api("/api/model-profiles"), fetchPlans(),
  ]);
  return { spRes, mpRes, plansResp };
}

export function cacheData(get = api) {
  return Promise.allSettled([get("/api/cache-defaults"), get("/api/cache-usage")]);
}

export function opsData(get = api) {
  return Promise.allSettled([get("/api/sut-schema"), get("/api/alerts/policy")]);
}

export function explorerCatalog(get = api) {
  return get("/api/explorer");
}

export function questionIndex(task, get = api) {
  return get(`/api/explorer/${encodeURIComponent(task)}/questions?compact=true`);
}

export function reportCatalog(period, get = api) {
  return get("/api/daily-reports?period=" + period + "&revision=true");
}

// A route change or a write must never let speculative results replace newer data.
export function warmMenus() {
  const signal = state.routeAbort.signal;
  const tasks = readViewCache("tasks");
  if (!tasks || signal.aborted || document.hidden) return;
  const get = path => api(path, undefined, { signal, priority: "low" });
  async function warm(key, load) {
    if (readViewCache(key)) return;
    try {
      const value = await load();
      if (value && !signal.aborted && readViewCache("tasks") === tasks && !readViewCache(key)) {
        return warmViewCache(key, value);
      }
    } catch {
      // A miss or cancellation leaves the normal foreground request in charge.
    }
  }
  warm("profiles", async () => {
    const plansResp = tasks.value.plansResp;
    if (!plansResp) return null;
    const [spRes, mpRes] = await Promise.all([get("/api/system-profiles"), get("/api/model-profiles")]);
    return { spRes, mpRes, plansResp };
  });
  warm("env-cache", async () => {
    const [policy, usage] = await cacheData(get);
    return policy.status === "fulfilled" && usage.status === "fulfilled"
      ? { policy: policy.value, usage: usage.value } : null;
  });
  warm("env-ops", async () => {
    const [schema, alert] = await opsData(get);
    return schema.status === "fulfilled" && alert.status === "fulfilled"
      ? { sc: schema.value, ap: alert.value } : null;
  });
  warm("explorer-catalog", () => explorerCatalog(get)).then(entry => {
    const task = entry?.value.tasks?.[0];
    if (!signal.aborted && task?.id && task.status === "succeeded" && task.id !== "mcp") {
      warm(`explorer-q:${task.id}`, () => questionIndex(task.id, get));
    }
  });
  warm("daily-reports:daily", () => reportCatalog("daily", get)).then(async entry => {
    if (!entry?.value.has_trend || !entry.value.days?.length || signal.aborted) return;
    const { warmDailyTrend } = await import("./trend-frame.js");
    if (!signal.aborted && readViewCache("daily-reports:daily") === entry) warmDailyTrend(entry, signal);
  }).catch(() => {});
}
