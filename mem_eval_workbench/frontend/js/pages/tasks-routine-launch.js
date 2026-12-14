// Use the same saved-plan controls from both entry points.
import { header } from "../core/dom.js";
import { getMain, scheduleVisiblePoll, state } from "../core/state.js";
import { fetchActive, fetchPlans, launchModes, updateRunStatus } from "../components/routine-plans.js";
import { renderRoutinePanel, wireRoutinePanel } from "./tasks-routines.js";

export async function showRoutineLaunch(gen, planId, defaultsP) {
  const [catalog, liveStatus] = await Promise.all([fetchPlans(), fetchActive(), defaultsP]);
  if (gen !== state.generation) return;
  const main = getMain();
  const plan = catalog?.plans?.find(p => p.id === planId);
  main.innerHTML = header(
    "发起评测", "", '<a class="btn" href="#/tasks?schedule=1">全部定时任务</a>', "发起评测",
  ) + launchModes(catalog, planId);
  if (!plan) {
    if (catalog) main.insertAdjacentHTML("beforeend", '<p role="alert">找不到这项定时任务，请重新选择。</p>');
    return;
  }
  const plansResp = { ...catalog, plans: [plan] };
  main.insertAdjacentHTML("beforeend", renderRoutinePanel({ plansResp, liveStatus }));
  wireRoutinePanel(main, { plansResp, availTargets: catalog.available_targets, liveStatus });
  async function refresh() {
    const status = await fetchActive().catch(() => null);
    if (gen !== state.generation) return;
    updateRunStatus(main, status);
    scheduleVisiblePoll(refresh, 5000);
  }
  scheduleVisiblePoll(refresh, 5000);
}
