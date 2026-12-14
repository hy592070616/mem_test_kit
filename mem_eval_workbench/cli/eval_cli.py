"""Thin CLI entrypoint for ``mem-eval`` dispatching to mem_eval.engine workers."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from mem_eval.common.errors import ConfigError, ExitCode
from mem_eval_workbench.cli.terminal import CliParser, failure

_SUBCOMMANDS: dict[str, str] = {
    "ctl": "管理网关、评测任务、调度与存储",
    "e2e": "端到端评测（写入、召回、模型判分）",
    "ir": "评测离线检索指标",
    "scheduler": "启动 RunStore 调度工作进程",
    "cache-doctor": "诊断或离线清理模型响应缓存",
    "identity": "计算方法指纹与运行时身份",
}


def _build_parser() -> argparse.ArgumentParser:
    parser = CliParser(
        prog="mem-eval",
        description="记忆评测引擎",
    )
    parser.commands = _SUBCOMMANDS
    parser.add_argument(
        "command",
        choices=tuple(_SUBCOMMANDS.keys()),
        help="子命令：" + " | ".join(_SUBCOMMANDS.keys()),
    )
    parser.add_argument(
        "args",
        nargs=argparse.REMAINDER,
        help="透传给目标子命令的参数（可使用 --help 查看详情）",
    )
    return parser


def _dispatch(command: str, rest: list[str]) -> int:
    if command == "ctl":
        from mem_eval.engine.workers.evalctl_commands import main as target_main
    elif command == "e2e":
        from mem_eval.engine.workers.e2e_runner import main as target_main
    elif command == "ir":
        from mem_eval.engine.workers.ir_runner import main as target_main
    elif command == "scheduler":
        from mem_eval.engine.workers.scheduler_worker import main as target_main
    elif command == "cache-doctor":
        from mem_eval.engine.cache_doctor import main as target_main
    elif command == "identity":
        from mem_eval.engine.identity.cli import main as target_main
    else:
        raise ConfigError(f"未知子命令: {command}")
    return int(target_main(rest))


def main(argv: Sequence[str] | None = None) -> int:
    """Parse top-level ``mem-eval`` command and dispatch with standard ExitCode mapping."""
    parser = _build_parser()
    try:
        ns = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.CONFIG_ERROR)
    rest = list(ns.args)
    if rest and rest[0] == "--":
        rest = rest[1:]
    try:
        return _dispatch(ns.command, rest)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.RUNTIME_ERROR)
    except Exception as exc:
        return failure(f"{parser.prog} {ns.command}", exc)


if __name__ == "__main__":
    raise SystemExit(main())
