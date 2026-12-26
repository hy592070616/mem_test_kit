"""Thin CLI entrypoint for ``mem-daily`` dispatching to daily runner and reporting."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from mem_eval.common.errors import ConfigError, ExitCode, LockConflictError
from mem_eval_workbench.cli.terminal import CliParser, failure, notice
from mem_eval_workbench.daily.runtime_config import (
    DailyRuntimeConfig,
    DailyRuntimeOverrides,
    load_bench_local_env,
    load_daily_runtime_config,
    merge_local_env_defaults,
    resolve_retention_days,
    scoped_daily_env,
)
from mem_eval_workbench.reporting.diff import DiffOptions, write_daily_diff
from mem_eval_workbench.reporting.summary import generate_daily_summary
from mem_eval_workbench.reporting.trend import write_daily_trend


def _add_run_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("run", description="执行每日评测套件批次")
    p.add_argument("--suite-config", type=Path, help="daily_suite.yml 路径")
    p.add_argument("--reports-root", type=Path, default=None, help="日评报告根目录")
    p.add_argument("--bench", type=Path, default=None, help="bench 根目录")
    p.add_argument("--sut", type=Path, default=None, help="Agent Memory SUT 源码目录")
    p.add_argument("--date", default="", help="批次日期/ID（默认当日）")
    p.add_argument("--targets", default="", help="逗号分隔的目标 ID 列表")
    p.add_argument("--deadline-at", default="", help="优雅截止时间 HH:MM")
    p.add_argument("--sampling-config", type=Path, default=None, help="采样配置 YAML 路径")
    p.add_argument("--no-auto-update", action="store_true", help="跳过仓库自动更新")
    p.add_argument("--routine-code", type=Path, help="已保存的定时任务代码配置文件")
    p.add_argument("--sut-repo", default="", help="自定义 SUT 代码仓库 URL")
    p.add_argument("--sut-ref", default="", help="自定义 SUT 分支或 Commit")
    p.add_argument("--sut-mr", default="", help="自定义 SUT MR/PR 编号")
    p.add_argument("--allow-local-sut", action="store_true", help="允许本地 SUT 仓库路径")
    p.add_argument(
        "--prune-keep-days",
        type=int,
        default=None,
        help="日例行重型中间产物保留天数（0 表示禁用，默认读 DAILY_PRUNE_KEEP_DAYS）",
    )
    p.add_argument(
        "--weekly-prune-keep-days",
        type=int,
        default=None,
        help="周例行重型中间产物保留天数（默认读 WEEKLY_PRUNE_KEEP_DAYS 或 30 天）",
    )
    p.add_argument(
        "--worker-log-keep-days",
        type=int,
        default=None,
        help="日例行 canonical-worker 原始日志保留天数（0 表示禁用）",
    )


def _add_target_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("target", description="执行单个日评目标")
    p.add_argument("--suite-config", type=Path, required=True, help="suite YAML 路径")
    p.add_argument("--target-id", required=True, help="目标 ID")
    p.add_argument("--run-dir", type=Path, required=True, help="输出目录")
    p.add_argument("--bench", type=Path, default=None, help="bench 根目录")
    p.add_argument("--sut", type=Path, default=None, help="SUT 源码目录")


def _add_prune_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("prune", description="预览或清理超期重型中间产物")
    p.add_argument("--reports-root", type=Path, required=True, help="日评报告根目录")
    p.add_argument("--keep-days", type=int, default=7, help="日例行保留天数（1-365，默认 7）")
    p.add_argument(
        "--weekly-keep-days",
        type=int,
        default=30,
        help="周例行保留天数（1-365，默认 30）",
    )
    p.add_argument("--apply", action="store_true", help="真正执行删除（默认为 dry-run）")
    p.add_argument("--skip-backend", action="store_true", help="跳过在线后端清理")


def _add_update_subparser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("update", description="更新 kit / SUT / 竞品仓库")
    p.add_argument("--bench", type=Path, required=True, help="bench 根目录")
    p.add_argument("--kit", type=Path, help="mem_test_kit 仓库路径")
    p.add_argument("--sut", type=Path, help="SUT 仓库路径")


def _add_reporting_subparsers(sub: argparse._SubParsersAction) -> None:
    diff_p = sub.add_parser("diff", description="生成两份日评报告的同题差异报告")
    diff_p.add_argument("--base", type=Path, required=True, help="基线报告目录")
    diff_p.add_argument("--head", type=Path, required=True, help="对照报告目录")
    diff_p.add_argument("--out", type=Path, required=True, help="输出目录")
    diff_p.add_argument("--cutoff", type=int, default=None, help="指定 Top-K cutoff")

    sum_p = sub.add_parser("summary", description="生成单日批次汇总对比报告")
    sum_p.add_argument("--date-dir", type=Path, required=True, help="日期报告目录")

    trend_p = sub.add_parser("trend", description="生成跨天趋势看板（HTML/JSON/MD）")
    trend_p.add_argument("--reports-root", type=Path, required=True, help="日评报告根目录")


def _build_parser() -> argparse.ArgumentParser:
    parser = CliParser(
        prog="mem-daily",
        description="每日评测与报告",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _add_run_subparser(sub)
    _add_target_subparser(sub)
    _add_prune_subparser(sub)
    _add_update_subparser(sub)
    _add_reporting_subparsers(sub)
    return parser


def _build_sut_source_env(
    ns: argparse.Namespace,
    runtime_cfg: DailyRuntimeConfig,
) -> dict[str, str]:
    repo = str(ns.sut_repo or "").strip()
    ref = str(ns.sut_ref or "").strip()
    mr = str(ns.sut_mr or "").strip()
    if not (repo or ref or mr):
        return {}
    from mem_eval_workbench.daily.routine_sources import agent_environment
    from mem_eval_workbench.daily.sut_source import (
        SutResolveOptions,
        is_official_default_source,
        prepare_sut_checkout,
    )

    effective_ref = (f"pr/{mr}" if mr.isdigit() else mr) if mr else ref
    if is_official_default_source(repo, effective_ref):
        out: dict[str, str] = {"MINI8_SUT_NON_PRIMARY": "false"}
        if repo:
            out["MINI8_SUT_REPO"] = repo
        if effective_ref:
            out["MINI8_SUT_REF"] = effective_ref
        return out
    resolved = prepare_sut_checkout(
        runtime_cfg.bench_root,
        repo_url=repo,
        ref=effective_ref,
        options=SutResolveOptions(
            allow_local=runtime_cfg.allow_local_sut,
            materialize=True,
            base_sut=runtime_cfg.sut_root,
        ),
    )
    return agent_environment(resolved)


def _reexec_in_kit(kit_dir: Path, raw_argv: Sequence[str], env: Mapping[str, str]) -> None:
    """Replace the current process with ``daily_cli`` running from the freshly checked-out kit."""
    os.chdir(kit_dir)
    os.execvpe(
        sys.executable,
        [sys.executable, "-m", "mem_eval_workbench.cli.daily_cli", *raw_argv],
        dict(env),
    )


def _bootstrap_routine_kit(
    ns: argparse.Namespace,
    runtime_cfg: DailyRuntimeConfig,
    raw_argv: Sequence[str],
) -> dict[str, str]:
    from mem_eval_workbench.daily.routine_sources import (
        KIT_REEXEC_ENV,
        prepare_routine_kit,
        reexec_env_for_kit,
    )

    if not ns.routine_code or os.getenv(KIT_REEXEC_ENV) == "1":
        return {}
    kit_info = prepare_routine_kit(ns.routine_code, runtime_cfg.bench_root)
    target_kit = Path(kit_info["checkout_dir"]).resolve()
    current_kit = runtime_cfg.kit_root.resolve()
    if target_kit != current_kit:
        short_sha = kit_info["commit"][:12]
        print(
            f"[routine-kit] 已拉取评测工具 {kit_info['ref']}@{short_sha}，切换执行目录",
            flush=True,
        )
        reexec_env = reexec_env_for_kit(os.environ, target_kit, kit_info["commit"], current_kit)
        _reexec_in_kit(target_kit, raw_argv, reexec_env)
    return {
        KIT_REEXEC_ENV: "1",
        "MINI8_KIT": str(target_kit),
        "MINI8_KIT_REV": kit_info["commit"],
    }


def _guard_bench_mutex() -> None:
    from mem_eval_workbench.server.errors import ConflictError
    from mem_eval_workbench.server.services import bench_trigger

    try:
        bench_trigger.reconcile_or_conflict()
    except ConflictError as exc:
        raise LockConflictError(str(exc)) from exc


def _cmd_run(ns: argparse.Namespace, raw_argv: Sequence[str] = ()) -> int:
    _guard_bench_mutex()
    from mem_eval.common.timefmt import now_shanghai
    from mem_eval_workbench.daily.runner import DailyRunOptions, run_daily_suite
    from mem_eval_workbench.daily.suite_config import load_suite_config

    runtime_cfg = load_daily_runtime_config(
        DailyRuntimeOverrides(
            bench=ns.bench,
            sut=ns.sut,
            reports_root=ns.reports_root,
            sampling_config=ns.sampling_config,
            deadline_at=ns.deadline_at,
            no_auto_update=bool(ns.no_auto_update),
            allow_local_sut=bool(ns.allow_local_sut),
        )
    )
    if ns.routine_code and (ns.sut_repo or ns.sut_ref or ns.sut_mr or ns.suite_config):
        raise ValueError("定时任务的代码配置不能用命令行参数覆盖")
    kit_updates = _bootstrap_routine_kit(ns, runtime_cfg, raw_argv)
    sut_updates = _build_sut_source_env(ns, runtime_cfg)
    local_defaults = merge_local_env_defaults(
        os.environ,
        load_bench_local_env(runtime_cfg.bench_root, base_env=os.environ),
    )
    updates, unset = runtime_cfg.to_env_overlay(extra_updates={**sut_updates, **kit_updates})
    merged_updates = {**local_defaults, **updates}
    with scoped_daily_env(merged_updates, unset=unset) as active_env:
        suite = load_suite_config(
            ns.suite_config.resolve() if ns.suite_config else None,
            env=active_env,
        )
        targets = tuple(t.strip() for t in ns.targets.split(",") if t.strip()) if ns.targets else ()
        run_date = str(ns.date or now_shanghai().strftime("%Y-%m-%d"))
        retention = resolve_retention_days(
            active_env,
            prune_keep_days=ns.prune_keep_days,
            weekly_keep_days=ns.weekly_prune_keep_days,
            worker_log_keep_days=ns.worker_log_keep_days,
        )
        opts = DailyRunOptions(
            run_date=run_date,
            reports_root=runtime_cfg.reports_root,
            target_ids=targets,
            deadline_at=runtime_cfg.deadline_at,
            prune_keep_days=retention.daily_keep_days,
            weekly_prune_keep_days=retention.weekly_keep_days,
            worker_log_keep_days=retention.worker_log_keep_days,
        )
        code_env: dict[str, str] = {}
        if ns.routine_code:
            from mem_eval_workbench.daily.routine_sources import prepare_routine_code

            code_env = prepare_routine_code(
                ns.routine_code, runtime_cfg, suite.select_targets(target_ids=targets)
            )
        notice("开始日评", run_date)
        with scoped_daily_env(code_env):
            rc, summary = run_daily_suite(suite, options=opts)
        if summary.get("interrupted"):
            title = "日评已中断"
        else:
            title = {0: "日评完成", 3: "达到时间上限"}.get(rc, "日评失败")
        notice(title, summary.get("summary", {}).get("html_path") or run_date, code=rc)
        return int(rc)


def _cmd_target(ns: argparse.Namespace) -> int:
    _guard_bench_mutex()
    from mem_eval_workbench.daily.run_target import run_target

    runtime_cfg = load_daily_runtime_config(DailyRuntimeOverrides(bench=ns.bench, sut=ns.sut))
    local_defaults = merge_local_env_defaults(
        os.environ,
        load_bench_local_env(runtime_cfg.bench_root, base_env=os.environ),
    )
    updates, unset = runtime_cfg.to_env_overlay()
    with scoped_daily_env({**local_defaults, **updates}, unset=unset):
        return int(
            run_target(
                ns.run_dir.resolve(),
                suite_config=ns.suite_config.resolve(),
                target_id=ns.target_id,
            )
        )


def _cmd_prune(ns: argparse.Namespace) -> int:
    if not 1 <= ns.keep_days <= 365:
        raise ConfigError("keep_days 必须是 1 至 365 的整数")
    if not 1 <= ns.weekly_keep_days <= 365:
        raise ConfigError("weekly_keep_days 必须是 1 至 365 的整数")
    from mem_eval_workbench.daily.retention import prune_reports_root

    result = prune_reports_root(
        ns.reports_root.resolve(),
        keep_days=ns.keep_days,
        weekly_keep_days=ns.weekly_keep_days,
        apply=bool(ns.apply),
        skip_backend=bool(ns.skip_backend),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(ExitCode.OK)


def _cmd_update(ns: argparse.Namespace) -> int:
    from mem_eval_workbench.daily.suite_config import load_suite_config
    from mem_eval_workbench.daily.updater import run_daily_update

    runtime_cfg = load_daily_runtime_config(
        DailyRuntimeOverrides(bench=ns.bench, kit_root=ns.kit, sut=ns.sut)
    )
    updates, unset = runtime_cfg.to_env_overlay()
    with scoped_daily_env(updates, unset=unset) as active_env:
        suite = load_suite_config(env=active_env)
        result = run_daily_update(
            suite=suite,
            reports_root=runtime_cfg.reports_root,
            kit_dir=ns.kit.resolve() if ns.kit else None,
            sut_dir=ns.sut.resolve() if ns.sut else None,
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(ExitCode.OK)


def _cmd_reporting(ns: argparse.Namespace) -> int:
    if ns.command == "diff":
        from mem_eval_workbench.reporting.diff import diff_runs

        diff_doc = diff_runs(
            ns.base.resolve(),
            ns.head.resolve(),
            options=DiffOptions(cutoff=ns.cutoff),
        )
        paths = write_daily_diff(diff_doc, ns.out.resolve())
        notice("差异报告", paths["html_path"])
        return int(ExitCode.OK)
    if ns.command == "summary":
        _, paths = generate_daily_summary(ns.date_dir.resolve())
        notice("日评汇总", paths["html_path"])
        return int(ExitCode.OK)
    from mem_eval_workbench.reporting.trend import build_daily_trend

    reports_root = ns.reports_root.resolve()
    paths = write_daily_trend(build_daily_trend(reports_root), reports_root)
    notice("趋势看板", paths["html_path"])
    return int(ExitCode.OK)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse ``mem-daily`` arguments and execute the selected subcommand."""
    parser = _build_parser()
    raw_argv = list(argv) if argv is not None else list(sys.argv[1:])
    try:
        ns = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.CONFIG_ERROR)
    try:
        if ns.command == "run":
            return _cmd_run(ns, raw_argv)
        if ns.command == "target":
            return _cmd_target(ns)
        if ns.command == "prune":
            return _cmd_prune(ns)
        if ns.command == "update":
            return _cmd_update(ns)
        return _cmd_reporting(ns)
    except Exception as exc:
        return failure(f"{parser.prog} {ns.command}", exc)


if __name__ == "__main__":
    raise SystemExit(main())
