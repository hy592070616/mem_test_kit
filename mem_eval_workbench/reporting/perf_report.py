"""Markdown reports for perf-profile runs and cross-system perf comparisons."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

_HARD_COMPARABILITY_FIELDS = (
    "embedding_model",
    "embedding_dimensions",
    "embedding_digest",
    "llm_mode",
    "embedding_via_gateway",
    "cache_disabled",
    "retry_disabled",
    "write_contains_embedding",
)
_SOFT_COMPARABILITY_FIELDS = (
    "version",
    "backend",
    "rerank_enabled",
    "process_model",
    "async_index",
    "retrieval_api",
    "write_api",
    "reset_semantics",
)
_GATEWAY_COMPARE_FIELDS = (
    "model",
    "dimensions",
    "digest",
    "workers",
    "batch_max",
    "batch_window_s",
    "max_length",
    "backlog",
    "chat_stub",
    "cache_disabled",
    "retry_disabled",
)


def _cell(value: Any) -> str:
    if value is None:
        return "—"
    return str(value).replace("|", "\\|").replace("\n", " ")


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    lines = [
        "| " + " | ".join(_cell(item) for item in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_cell(item) for item in row) + " |")
    return "\n".join(lines)


def _number(value: Any, digits: int = 3) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return _cell(value)


def _ladder_rows(
    entries: Sequence[Mapping[str, Any]],
    kind: str,
) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for entry in sorted(
        (item for item in entries if item.get("kind") == kind),
        key=lambda item: int(item.get("level", 0)),
    ):
        latency = entry.get("latency", {})
        state = "作废" if entry.get("invalid") else "有效"
        rows.append(
            [
                entry.get("level"),
                entry.get("requests"),
                entry.get("ok"),
                entry.get("failed"),
                entry.get("failed_timeout"),
                entry.get("stragglers"),
                _number(entry.get("throughput")),
                _number(latency.get("p50")),
                _number(latency.get("p90")),
                _number(latency.get("p95")),
                _number(latency.get("p99")),
                latency.get("n"),
                state,
            ]
        )
    return rows


def _knee_rows(knee: Mapping[str, Any]) -> list[list[Any]]:
    rows: list[list[Any]] = []
    for kind in ("search", "add"):
        item = knee.get(kind, {})
        rows.append(
            [
                "检索" if kind == "search" else "写入",
                item.get("saturation_level"),
                item.get("peak_level"),
                _number(item.get("peak_throughput")),
                item.get("cliff_level"),
                ", ".join(str(level) for level in item.get("levels", [])),
            ]
        )
    return rows


def _environment_rows(environment: Mapping[str, Any]) -> list[list[Any]]:
    gateway_health = environment.get("gateway_health")
    if not isinstance(gateway_health, Mapping):
        gateway_health = {}
    isolation = environment.get("isolation")
    if not isinstance(isolation, Mapping):
        isolation = {}
    containers = environment.get("docker_ps")
    names = (
        ", ".join(str(item.get("name", "")) for item in containers if isinstance(item, Mapping))
        if isinstance(containers, list)
        else ""
    )
    disk = environment.get("disk")
    disk_text = ""
    if isinstance(disk, Mapping):
        disk_text = f"free={disk.get('free_gb')} GB / total={disk.get('total_gb')} GB"
    gateway_text = (
        f"ok={gateway_health.get('ok')} model={gateway_health.get('model')} "
        f"dim={gateway_health.get('dim')} digest={gateway_health.get('digest')}"
    )
    isolation_text = (
        f"enabled={isolation.get('enabled')} verified={isolation.get('verified')} "
        f"problems={isolation.get('problems', [])}"
    )
    return [
        ["平台", f"{environment.get('platform')} {environment.get('machine')}"],
        ["CPU / 内存", f"{environment.get('cpu_count')} / {environment.get('mem_total_mb')} MB"],
        ["磁盘", disk_text or "—"],
        ["网关健康", gateway_text],
        ["隔离", isolation_text],
        ["docker ps（测量中）", names or "无容器或不可用"],
    ]


def _empty_guard(block: Mapping[str, Any]) -> str:
    return _number(block.get("empty_rate"), 4)


def render_perf_run_report(
    summary: Mapping[str, Any],
    plan: Mapping[str, Any] | None = None,
    environment: Mapping[str, Any] | None = None,
    reference: Mapping[str, Any] | None = None,
) -> str:
    """Render one run's perf chapter without inventing any numbers."""
    del plan
    comparability = summary.get("comparability", {}) or {}
    system = str(summary.get("system", ""))
    version = str(comparability.get("version", "unknown"))
    embedding_text = (
        f"{comparability.get('embedding_model')} / {comparability.get('embedding_dimensions')}d"
        f" / {comparability.get('embedding_digest')}"
    )
    cache_text = f"{comparability.get('cache_disabled')} / {comparability.get('retry_disabled')}"
    lines: list[str] = [f"## 1. 并发梯度与延迟表现 — {system} {version}", ""]
    lines += ["### 1.1 环境与可比性快照", ""]
    comparability_rows: list[list[Any]] = [
        ["版本", comparability.get("version")],
        ["存储后端", comparability.get("backend")],
        ["Embedding", embedding_text],
        ["LLM 处理", comparability.get("llm_mode")],
        ["精排", comparability.get("rerank_enabled")],
        ["进程模型", comparability.get("process_model")],
        ["异步索引", comparability.get("async_index")],
        ["检索原语", comparability.get("retrieval_api")],
        ["写入原语", comparability.get("write_api")],
        ["写入含 embedding", comparability.get("write_contains_embedding")],
        ["Embedding 经共享网关", comparability.get("embedding_via_gateway")],
        ["缓存 / 重试禁用", cache_text],
        ["清库语义", comparability.get("reset_semantics")],
    ]
    lines.append(_table(["字段", "值"], comparability_rows))
    lines.append("")
    if isinstance(environment, Mapping):
        lines.append(_table(["环境项", "值"], _environment_rows(environment)))
        lines.append("")
    else:
        lines += ["环境证据见同目录 `environment.json`。", ""]
    visibility = summary.get("visibility", {}) or {}
    lines.append(
        f"- 可见性探针：visible_after_ms={visibility.get('visible_after_ms')}，"
        f"items={visibility.get('items')}，hit={visibility.get('hit')}，"
        f"content_match={visibility.get('content_match')}"
    )
    completed = summary.get("rounds_completed", summary.get("rounds"))
    lines.append(f"- 轮次：{summary.get('rounds')}（已完成 {completed}）")
    lines += ["", "### 1.2 检索梯度", ""]
    search_rows = _ladder_rows(summary.get("concurrency", []), "search")
    ladder_headers = [
        "C",
        "请求",
        "成功",
        "异常",
        "SLA超时",
        "stragglers",
        "QPS",
        "p50",
        "p90",
        "p95",
        "p99",
        "样本数",
        "状态",
    ]
    lines.append(_table(ladder_headers, search_rows) if search_rows else "无检索梯度数据。")
    empty_rate = (summary.get("search") or {}).get("empty_rate")
    guard_text = _empty_guard(summary.get("search", {}) or {})
    lines.append(f"\n单线程检索 empty_rate={guard_text}（summary 记录 {empty_rate}）。")
    lines += ["", "### 1.3 写入梯度", ""]
    add_rows = _ladder_rows(summary.get("concurrency", []), "add")
    add_headers = [header.replace("QPS", "TPS") for header in ladder_headers]
    lines.append(_table(add_headers, add_rows) if add_rows else "无写入梯度数据。")
    write_block = summary.get("write", {}) or {}
    bimodal = write_block.get("bimodal")
    lines.append(
        f"\n写入双峰检查：bimodal={bimodal}；"
        + ("主口径使用 mean，禁止单点引用 p50。" if bimodal else "未检测到双峰。")
    )
    lines += ["", "### 1.4 拐点三值", ""]
    overview = summary.get("overview", {}) or {}
    knee = overview.get("knee", {}) or {}
    lines.append(
        _table(
            ["类型", "饱和点", "峰值档", "峰值吞吐", "断崖点", "参与判定的档位"],
            _knee_rows(knee),
        )
    )
    for kind in ("search", "add"):
        item = knee.get(kind, {}) or {}
        label = "检索" if kind == "search" else "写入"
        lines.append(
            f"- {label}：饱和点规则 `{item.get('saturation_rule', '')}`；"
            f"断崖点规则 `{item.get('cliff_rule', '')}`。"
        )
    lines += ["", "### 1.5 安全阀与提前终止", ""]
    stop = summary.get("ladder_stop")
    if stop:
        stop_reason = stop.get("reason")
        stop_rss = stop.get("rss_mb")
        lines.append(
            f"- 安全阀在 C={stop.get('after_level')} 触发，原因：{stop_reason}，"
            f"RSS={stop_rss} MB；未再外推更高档位。"
        )
    else:
        lines.append("- 安全阀未触发，跑完声明的全部档位。")
    lines += ["", "### 1.6 隔离与清库证据", ""]
    resets = summary.get("resets", []) or []
    reset_text = "; ".join(
        f"{item.get('store')}:{item.get('count_before')}->{item.get('count_after')}"
        for item in resets
        if isinstance(item, Mapping)
    )
    lines.append(f"- 清库记录：{reset_text or '无'}")
    cleanup = summary.get("cleanup", {}) or {}
    lines.append(
        "- 收尾清理：stores="
        + "; ".join(
            f"{item.get('store')}:{item.get('count_before')}->{item.get('count_after')}"
            for item in cleanup.get("stores", [])
            if isinstance(item, Mapping)
        )
        + f"，errors={cleanup.get('errors', [])}"
    )
    docker = (environment or {}).get("docker_ps") if isinstance(environment, Mapping) else None
    if isinstance(docker, list):
        lines.append(
            "- 测量中的 docker ps："
            + (
                ", ".join(str(item.get("name", "")) for item in docker if isinstance(item, Mapping))
                or "无容器或快照为空"
            )
        )
    lines += ["", "### 1.7 与参照对照", ""]
    if reference is None:
        lines.append("- 未提供参照 run；本报告不做跨系统速度断言。")
    else:
        hard = _hard_differences(reference, summary)
        soft = _soft_differences(reference, summary)
        if hard:
            lines.append("- 不可直接比较：" + "；".join(hard + soft))
        elif soft:
            lines.append("- 可并排但存在可比性差异：" + "；".join(soft))
        else:
            lines.append("- 参照与本次测量指纹/可比性字段一致，可并排；不据此声明更快或更慢。")
    lines += ["", "### 1.8 本章结论", ""]
    invalid = [
        f"{entry.get('kind')} C={entry.get('level')}"
        for entry in summary.get("concurrency", [])
        if entry.get("invalid")
    ]
    if invalid:
        lines.append("- 作废档：" + "，".join(invalid) + "（不参与拐点与结论）。")
    else:
        lines.append("- 所有声明档位均有效。")
    for kind in ("search", "add"):
        item = knee.get(kind, {}) or {}
        lines.append(
            f"- {'检索' if kind == 'search' else '写入'}：饱和点={item.get('saturation_level')}，"
            f"峰值档={item.get('peak_level')}，断崖点={item.get('cliff_level')}。"
        )
    for warning in summary.get("warnings", []) or []:
        lines.append(f"- 告警：{warning}")
    if int(summary.get("rounds", 1)) < 2:
        lines.append("- 单轮数据：<10% 的差异不构成结论。")
    lines.append("")
    return "\n".join(lines)


def _hard_differences(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> list[str]:
    problems: list[str] = []
    base_comp = baseline.get("comparability", {}) or {}
    cand_comp = candidate.get("comparability", {}) or {}
    for field in _HARD_COMPARABILITY_FIELDS:
        if base_comp.get(field) != cand_comp.get(field):
            problems.append(
                f"comparability.{field} 基线={base_comp.get(field)} 当前={cand_comp.get(field)}"
            )
    if baseline.get("measurement_fingerprint") != candidate.get("measurement_fingerprint"):
        problems.append("measurement_fingerprint 不同（语料或测量协议不同）")
    base_corpus = baseline.get("corpus", {}) or {}
    cand_corpus = candidate.get("corpus", {}) or {}
    if base_corpus.get("selection_sha256") != cand_corpus.get("selection_sha256"):
        problems.append("corpus.selection_sha256 不同")
    if (baseline.get("load") or {}) != (candidate.get("load") or {}):
        problems.append("load 负载参数不同")
    base_gateway = baseline.get("gateway", {}) or {}
    cand_gateway = candidate.get("gateway", {}) or {}
    for field in _GATEWAY_COMPARE_FIELDS:
        if base_gateway.get(field) != cand_gateway.get(field):
            problems.append(f"gateway.{field} 不同")
    return problems


def _soft_differences(
    baseline: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> list[str]:
    notes: list[str] = []
    base_comp = baseline.get("comparability", {}) or {}
    cand_comp = candidate.get("comparability", {}) or {}
    for field in _SOFT_COMPARABILITY_FIELDS:
        if base_comp.get(field) != cand_comp.get(field):
            notes.append(
                f"comparability.{field} 基线={base_comp.get(field)} 当前={cand_comp.get(field)}"
            )
    return notes


def render_perf_comparison(
    summaries: Sequence[Mapping[str, Any]],
    *,
    title: str = "并发梯度对照",
    ceiling: Mapping[str, Any] | None = None,
) -> str:
    """Render a cross-system comparison that fails closed when fields differ."""
    lines: list[str] = [f"# {title}", "", "## 1. 可比性矩阵", ""]
    matrix: list[list[Any]] = []
    for summary in summaries:
        comp = summary.get("comparability", {}) or {}
        embedding_cell = (
            f"{comp.get('embedding_model')} ({comp.get('embedding_dimensions')}d"
            f"/{comp.get('embedding_digest')})"
        )
        matrix.append(
            [
                summary.get("system"),
                comp.get("version"),
                comp.get("backend"),
                embedding_cell,
                comp.get("llm_mode"),
                comp.get("rerank_enabled"),
                comp.get("process_model"),
                comp.get("async_index"),
                comp.get("retrieval_api"),
                comp.get("write_api"),
                comp.get("write_contains_embedding"),
                comp.get("embedding_via_gateway"),
                str(summary.get("measurement_fingerprint", ""))[:12],
            ]
        )
    lines.append(
        _table(
            [
                "系统",
                "版本",
                "存储后端",
                "embedding",
                "LLM",
                "精排",
                "进程模型",
                "异步索引",
                "检索原语",
                "写入原语",
                "写入含embedding",
                "embedding经网关",
                "measurement指纹",
            ],
            matrix,
        )
    )
    lines += ["", "## 2. 并排表", ""]
    for kind in ("search", "add"):
        rows: list[list[Any]] = []
        for summary in summaries:
            for entry in sorted(
                (item for item in summary.get("concurrency", []) if item.get("kind") == kind),
                key=lambda item: int(item.get("level", 0)),
            ):
                latency = entry.get("latency", {})
                rows.append(
                    [
                        summary.get("system"),
                        entry.get("level"),
                        _number(entry.get("throughput")),
                        _number(latency.get("p50")),
                        _number(latency.get("p95")),
                        _number(latency.get("p99")),
                        entry.get("failed"),
                        entry.get("failed_timeout"),
                        entry.get("stragglers"),
                        "作废" if entry.get("invalid") else "有效",
                    ]
                )
        section_number = 1 if kind == "search" else 2
        section_title = "检索 QPS" if kind == "search" else "写入 TPS"
        lines += [
            f"### 2.{section_number} {section_title}",
            "",
            _table(
                ["系统", "C", "吞吐", "p50", "p95", "p99", "异常", "SLA超时", "stragglers", "状态"],
                rows,
            )
            if rows
            else "无数据。",
            "",
        ]
    lines += ["## 3. 拐点与长梯度", ""]
    knee_rows: list[list[Any]] = []
    for summary in summaries:
        knee = (summary.get("overview", {}) or {}).get("knee", {}) or {}
        for kind in ("search", "add"):
            item = knee.get(kind, {}) or {}
            knee_rows.append(
                [
                    summary.get("system"),
                    "检索" if kind == "search" else "写入",
                    item.get("saturation_level"),
                    item.get("peak_level"),
                    _number(item.get("peak_throughput")),
                    item.get("cliff_level"),
                ]
            )
    lines.append(
        _table(["系统", "类型", "饱和点", "峰值档", "峰值吞吐", "断崖点"], knee_rows)
        if knee_rows
        else "无拐点数据。"
    )
    lines += ["", "## 4. 可比性判定", ""]
    if len(summaries) < 2:
        lines.append("- 仅一个系统，无非对照。")
    else:
        baseline = summaries[0]
        for candidate in summaries[1:]:
            hard = _hard_differences(baseline, candidate)
            soft = _soft_differences(baseline, candidate)
            if hard:
                lines.append(
                    f"- {baseline.get('system')} vs {candidate.get('system')}：不可直接比较 — "
                    + "；".join(hard + soft)
                )
            elif soft:
                lines.append(
                    f"- {baseline.get('system')} vs {candidate.get('system')}：可直接并排，"
                    "但存在可比性差异 — " + "；".join(soft)
                )
            else:
                lines.append(
                    f"- {baseline.get('system')} vs {candidate.get('system')}："
                    "测量指纹与可比性字段一致，可直接并排；仍须结合单轮/样本量纪律解读。"
                )
    if isinstance(ceiling, Mapping) and ceiling:
        lines += ["", "## 5. 共享 embedding 天花板", ""]
        lines.append(
            f"- 峰值 QPS={ceiling.get('peak_qps')} @ C={ceiling.get('peak_level')}；"
            "接近该上限的系统不应被解读为自身容量上限。"
        )
    lines += [
        "",
        "## 6. 明确未做",
        "",
        "- 多 Scope / 多租户对照：各系统命名空间与写入 API 语义不统一，本轮不做。",
        "- 召回质量专项（Recall@10）：需要把 LoCoMo 的 dia_id 映射到各系统记录 id，本轮不做。",
        "- 子阶段耗时拆解（parse/recall/rerank 等）：本剖面只测写入/检索原语的整链耗时。",
        "- 参数敏感度与交互效应：不在本剖面范围。",
        "",
    ]
    return "\n".join(lines)


__all__ = ["render_perf_comparison", "render_perf_run_report"]
