import { state } from "../core/state.js";
import { mountSampleEditor, mountTargetedPicker } from "./sample-editor.js";

export function routineSampleLabel(plan) {
  const prefix = plan.sample?.kind === "targeted" ? "定向题单 " : "";
  return plan.question_count ? `${prefix}${plan.question_count.toLocaleString("zh-CN")} 题` : "题量未知";
}

export function mountRoutineSamples(form, plan, onChange, signal) {
  const settings = state.settings;
  const panel = form.querySelector("#routine-samples");
  const output = form.querySelector("#routine-sample-count");
  const weekly = plan.id === "weekly_locomo";
  if (!settings?.sampling || !plan.sample) {
    panel.textContent = "题集配置加载失败，请刷新页面后重试。";
    return () => { throw Error(panel.textContent); };
  }
  const targetedPanel = weekly ? null : form.querySelector("#routine-targeted");
  const picker = weekly ? null : mountTargetedPicker(
    targetedPanel, settings, plan.sample.query_ids || [], () => {
      onChange(picker.ids().length);
      form.dispatchEvent(new Event("change"));
    }, signal,
  );
  form.querySelector("#routine-weekly-note").hidden = !weekly;
  let view;
  const collect = mountSampleEditor(panel, settings, plan.sample, {
    output, targetedPanel, startTargeted: plan.sample.kind === "targeted",
    readOnly: weekly,
    onChange(selection) {
      view = selection.view;
      onChange(view === "targeted" ? picker.ids().length : selection.count);
    },
  });
  return () => {
    if (view !== "targeted") return { sample: collect() };
    const ids = picker.ids();
    const max = settings.sampling.max_targeted;
    if (!ids.length || ids.length > max) throw Error(`定向题单请选 1 至 ${max} 题`);
    return { sample: { kind: "targeted", query_ids: ids } };
  };
}
