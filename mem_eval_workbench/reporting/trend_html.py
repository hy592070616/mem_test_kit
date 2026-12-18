"""Self-contained interactive HTML trend dashboard renderer for daily-trend.json."""

from __future__ import annotations

from collections.abc import Mapping
from html import escape
from typing import Any

from mem_eval.metrics.failure_diagnosis import FAILURE_TAXONOMY
from mem_eval_workbench.reporting.assets import load_report_asset
from mem_eval_workbench.reporting.migrations import normalize_daily_trend
from mem_eval_workbench.reporting.theme import (
    REPORT_THEME_CSS,
    THEME_INIT_SCRIPT,
    THEME_TOGGLE_SCRIPT,
    render_topbar_html,
    safe_json_for_script,
)
from mem_eval_workbench.reporting.trend_order import CONFIG_LABELS, display_rows


def _is_smoke_selection_key(sk: str) -> bool:
    low = sk.lower()
    return any(tok in low for tok in ("smoke", "mini", "console-one", "one-"))


def _selection_key_tiebreak(sk: str) -> tuple[int, str]:
    low = sk.lower()
    if low == "daily-v1-1152":
        return (0, sk)
    if low.startswith("daily") and not _is_smoke_selection_key(sk):
        return (1, sk)
    return (2, sk)


def _latest_dates_by_selection(
    primary_rows: list[Any],
    archived_rows: list[Any],
) -> tuple[dict[str, str], dict[str, str]]:
    latest_primary: dict[str, str] = {}
    latest_any: dict[str, str] = {}
    for rows, target in (
        (primary_rows, latest_primary),
        (primary_rows + archived_rows, latest_any),
    ):
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            sk = str(row.get("selection_key") or "default")
            date_str = str(row.get("run_date") or row.get("week") or "")[:10]
            if date_str > target.get(sk, ""):
                target[sk] = date_str
    return latest_primary, latest_any


def _order_selection_keys(
    raw_keys: set[str],
    primary_keys: set[str],
    latest_primary: Mapping[str, str],
    latest_any: Mapping[str, str],
) -> list[str]:
    if not raw_keys:
        return ["default"]
    ordered = sorted(raw_keys, key=_selection_key_tiebreak)
    ordered.sort(
        key=lambda sk: (latest_primary.get(sk, ""), latest_any.get(sk, "")),
        reverse=True,
    )
    ordered.sort(key=lambda sk: (_is_smoke_selection_key(sk), sk not in primary_keys))
    return ordered


def _selection_option_label(sk: str, latest_date: str, *, is_default: bool, multi: bool) -> str:
    if not (multi and latest_date):
        return sk
    tag = f"最新 · 截至 {latest_date}" if is_default else f"截至 {latest_date}"
    return f"{sk}（{tag}）"


def render_daily_trend_html(trend: Mapping[str, Any]) -> str:
    """Render a zero-CDN interactive cross-day evaluation trend dashboard."""
    norm = normalize_daily_trend(trend)
    weekly = norm.get("period") == "weekly"
    title = "每周评测" if weekly else "每日评测"
    period_unit = "周" if weekly else "天"
    query = "?period=weekly" if weekly else ""
    primary_rows = list(norm.get("primary_rows") or ())
    archived_rows = list(norm.get("archived_rows") or ())
    generated_at = str(norm.get("generated_at") or "")
    date_count = int(norm.get("date_count") or 0)
    report_count = int(norm.get("report_count") or 0)

    primary_keys = {
        str(r.get("selection_key") or "default") for r in primary_rows if isinstance(r, Mapping)
    }
    raw_keys = primary_keys.copy()
    for row in archived_rows:
        if not isinstance(row, Mapping) or row.get("is_smoke"):
            continue
        if weekly or not row.get("is_custom_branch"):
            raw_keys.add(str(row.get("selection_key") or "default"))
    if not raw_keys:
        raw_keys = {
            str(r.get("selection_key") or "default")
            for r in archived_rows
            if isinstance(r, Mapping)
        }
    latest_primary, latest_any = _latest_dates_by_selection(primary_rows, archived_rows)
    selection_keys = _order_selection_keys(raw_keys, primary_keys, latest_primary, latest_any)

    payload = {
        "period": "weekly" if weekly else "daily",
        "generated_at": generated_at,
        "date_count": date_count,
        "report_count": report_count,
        "selection_keys": selection_keys,
        "config_labels": list(CONFIG_LABELS.items()),
        "primary_rows": display_rows(primary_rows),
        "archived_rows": display_rows(archived_rows, archived=True),
    }
    embedded_json = safe_json_for_script(payload)
    diag_labels_map = {
        "context_noise": "上下文干扰",
        "reasoning_error": "推理/作答错误",
        "format_mismatch": "格式偏差",
        "judge_mismatch": "判分偏差",
        "passed": "通过",
        **{code: str(meta.get("label") or code) for code, meta in FAILURE_TAXONOMY.items()},
    }
    diag_labels_json = safe_json_for_script(diag_labels_map)
    multi_sel = len(selection_keys) > 1
    sel_option_parts: list[str] = []
    for idx, sk in enumerate(selection_keys):
        latest_dt = latest_primary.get(sk) or latest_any.get(sk, "")
        opt_label = _selection_option_label(sk, latest_dt, is_default=idx == 0, multi=multi_sel)
        sel_option_parts.append(f'<option value="{escape(sk)}">{escape(opt_label)}</option>')
    sel_options = "".join(sel_option_parts)
    topbar_html = render_topbar_html(
        breadcrumbs=[("报告总目录", "./"), ("评测趋势看板", None)],
        badges=[(f"{date_count} {period_unit}", "info"), (f"{report_count} 份报告", "neutral")],
    )
    embed_init_js = load_report_asset("trend_embed_init.js")
    trend_css = load_report_asset("daily_trend.css")
    trend_js = load_report_asset("trend_chart.js") + "\n" + load_report_asset("daily_trend.js")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}历史趋势看板</title>
{THEME_INIT_SCRIPT}
<script>
{embed_init_js}
</script>
<style>
{REPORT_THEME_CSS}
{trend_css}
</style>
</head>
<body>
{topbar_html}
<main>
<header class="page-head">
  <h1>{title}趋势</h1>
  <p class="meta">
    {date_count} {period_unit} · {report_count} 份报告 · 更新于 {escape(generated_at)}
  </p>
</header>

<div class="toolbar">
  <label for="sel-filter"><strong>样本集：</strong></label>
  <select id="sel-filter">{sel_options}</select>
  <div class="chip-group" id="metric-tabs"
       role="group" aria-label="趋势指标切换">
    <button type="button" class="chip active" data-metric="score">综合均分 (%)</button>
    <button type="button" class="chip" data-metric="retrieval_p95">检索 P95 (ms)</button>
    <button type="button" class="chip" data-metric="retrieval_local_p95">本地检索 P95 (ms)</button>
    <button type="button" class="chip" data-metric="add_turn_p50">写入 P50 (ms/turn)</button>
    <button type="button" class="chip" data-metric="add_effective_turn">写入均摊 (ms/turn)</button>
    <button type="button" class="chip" data-metric="user_e2e_p50">用户 E2E P50 (s)</button>
  </div>
  <div class="trend-options">
    <label id="auto-scale-wrap">
      <input type="checkbox" id="auto-scale-y" checked> Y 轴自适应缩放
    </label>
    <label>
      <input type="checkbox" id="show-incomplete"> 包含未完成记录
    </label>
  </div>
</div>

<h2>各配置最新完整结果</h2>
<div class="cards" id="kpi-cards"></div>

<h2 id="chart-heading">综合均分趋势</h2>
<div class="chart-wrap" id="chart-wrap">
  <div class="legend" id="chart-legend"></div>
  <svg class="trend-svg" id="trend-svg" viewBox="0 0 960 320"
       preserveAspectRatio="xMidYMid meet"></svg>
  <div class="chart-popover" id="chart-popover"></div>
  <details id="trend-changes" hidden><summary>变更记录</summary><ul></ul></details>
</div>

<div class="embed-hide">
<h2>主趋势明细（最新在前）</h2>
<div class="scroll">
  <table>
    <thead>
      <tr>
        <th class="col-nowrap">评测日期</th>
        <th class="col-nowrap">测试对象（配置组）</th>
        <th class="col-nowrap">代码版本</th>
        <th class="num">完成题数</th>
        <th class="num">综合均分</th>
        <th class="num">较上次</th>
        <th class="num">金标召回率</th>
        <th class="num">检索 P50/P95 (ms)</th>
        <th class="num">写入 P50 (ms/turn)</th>
        <th class="col-nowrap">主要错因分布</th>
        <th class="num">LLM Token</th>
        <th class="num">总耗时（秒）</th>
        <th class="num">LLM / Emb 缓存</th>
        <th class="col-nowrap col-sticky-r">报告链接</th>
      </tr>
    </thead>
    <tbody id="primary-tbody"></tbody>
  </table>
</div>

<details id="archived-box">
  <summary id="archived-summary">重跑与未完成记录归档</summary>
  <div class="scroll" style="margin-top:10px">
    <table>
      <thead>
        <tr>
          <th class="col-nowrap">批次目录</th>
          <th class="col-nowrap">测试对象（配置组）</th>
          <th class="col-nowrap">代码版本</th>
          <th class="num">完成题数</th>
          <th class="num">综合均分</th>
          <th class="col-nowrap">归档原因</th>
          <th class="num">LLM Token</th>
          <th class="col-nowrap col-sticky-r">报告链接</th>
        </tr>
      </thead>
      <tbody id="archived-tbody"></tbody>
    </table>
  </div>
</details>
</div>

<footer>
  <a href="daily-trend.json{query}" target="_blank" rel="noopener noreferrer">趋势数据 (JSON)</a> ·
  <a href="daily-trend.md{query}" target="_blank" rel="noopener noreferrer">Markdown 版本</a> ·
  <a href="./" target="_blank" rel="noopener noreferrer">全部报告目录</a>
</footer>
</main>
{THEME_TOGGLE_SCRIPT}
<script type="application/json" id="trend-data">{embedded_json}</script>
<script type="application/json" id="trend-diag-labels">{diag_labels_json}</script>
<script>
{trend_js}
</script>
</body></html>
"""
