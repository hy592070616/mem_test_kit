"""CLI entrypoint for ``mem-perf`` (perf-profile run, report, verify, gateway, SUT)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mem_eval.common.atomic_io import atomic_write_text
from mem_eval.common.errors import ExitCode
from mem_eval.engine.perf.runner import PerfRunError
from mem_eval.engine.perf.verify import verify_perf_run
from mem_eval_workbench.perf.ceiling_probe import probe_gateway
from mem_eval_workbench.perf.isolation import load_isolation_config
from mem_eval_workbench.perf.plan_loader import load_perf_plan
from mem_eval_workbench.perf.run_service import execute_perf_plan
from mem_eval_workbench.perf.stub_gateway import GatewayConfig, serve_gateway
from mem_eval_workbench.reporting.perf_report import (
    render_perf_comparison,
    render_perf_run_report,
)


def _add_run_parser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("run", description="执行一次性能评测剖面")
    parser.add_argument("--config", "--plan", dest="config", type=Path, required=True)
    parser.add_argument("--perf-root", type=Path, default=Path("work/perf"))
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--isolation-config", type=Path, default=None)


def _add_verify_parser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("verify", description="验证一次性能评测产出")
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--perf-root", type=Path, default=None)
    parser.add_argument("--no-report", action="store_true")


def _add_report_parser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("report", description="重新渲染单次性能评测报告")
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--perf-root", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)


def _add_compare_parser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser("compare", description="生成跨系统性能对照报告")
    parser.add_argument("--run-dir", type=Path, nargs="+", required=True)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--ceiling", type=Path, default=None)


def _add_gateway_parser(sub: argparse._SubParsersAction) -> None:
    gateway = sub.add_parser("gateway", description="本地 perf-stub 网关")
    inner = gateway.add_subparsers(dest="gateway_action", required=True)
    serve = inner.add_parser("serve", description="启动共享 embedding + chat stub 网关")
    serve.add_argument("--model-path", required=True)
    serve.add_argument("--model-name", default="bge-m3")
    serve.add_argument("--dimensions", type=int, default=1024)
    serve.add_argument("--digest", default="local-bge-m3")
    serve.add_argument("--max-length", type=int, default=1024)
    serve.add_argument("--batch-max", type=int, default=16)
    serve.add_argument("--batch-window", type=float, default=0.02)
    serve.add_argument("--workers", type=int, default=1)
    serve.add_argument("--torch-threads", type=int, default=16)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8100)
    serve.add_argument("--backlog", type=int, default=256)
    probe = inner.add_parser("probe", description="测量共享 embedding 天花板")
    probe.add_argument("--url", required=True)
    probe.add_argument("--levels", default="1,4,8,16,32,64,128")
    probe.add_argument("--seconds", type=float, default=10.0)
    probe.add_argument("--model", default="bge-m3")
    probe.add_argument("--out", type=Path, default=None)


def _add_sut_parser(sub: argparse._SubParsersAction) -> None:
    sut = sub.add_parser("sut", description="启动 perf SUT HTTP 服务")
    inner = sut.add_subparsers(dest="sut_action", required=True)
    serve = inner.add_parser("serve", description="以 mem-eval-perf-sut-v1 暴露 SUT")
    serve.add_argument("--kind", choices=("selftest", "jiuwen"), default="selftest")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8200)
    serve.add_argument("--token-env", default="")
    serve.add_argument("--backlog", type=int, default=256)
    serve.add_argument("--jiuwen-config", type=Path, default=None)
    serve.add_argument("--org-prefix", default="mem-eval-perf")
    serve.add_argument("--space", default="")
    serve.add_argument("--version", default="agent-memory")
    serve.add_argument("--backend", default="jiuwen_memory")
    serve.add_argument("--embedding-model", default="bge-m3")
    serve.add_argument("--embedding-dimensions", type=int, default=1024)
    serve.add_argument("--embedding-digest", default="local-bge-m3")
    serve.add_argument("--rerank-enabled", action="store_true")
    serve.add_argument("--embedding-via-gateway", action="store_true")
    serve.add_argument("--process-model", default="http")
    serve.add_argument("--notes", default="")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mem-perf", description="性能评测剖面")
    sub = parser.add_subparsers(dest="action", required=True)
    _add_run_parser(sub)
    _add_verify_parser(sub)
    _add_report_parser(sub)
    _add_compare_parser(sub)
    _add_gateway_parser(sub)
    _add_sut_parser(sub)
    return parser


def _cmd_run(args: argparse.Namespace) -> int:
    perf_root = args.perf_root.resolve()
    plan = load_perf_plan(args.config, run_id=args.run_id)
    isolation = load_isolation_config(
        args.isolation_config,
        default_lock_path=perf_root / "perf.lock",
    )
    outcome = execute_perf_plan(
        plan,
        perf_root=perf_root,
        isolation_config=isolation,
    )
    print(f"run_dir={outcome.run_dir}")
    print(f"report={outcome.report_path}")
    print(outcome.verification.text())
    for warning in outcome.verification.warnings:
        print(f"WARNING: {warning}")
    return int(ExitCode.OK if outcome.verification.ok else ExitCode.RUNTIME_ERROR)


def _cmd_verify(args: argparse.Namespace) -> int:
    result = verify_perf_run(
        args.run_dir,
        perf_root=args.perf_root,
        require_report=not args.no_report,
    )
    print(result.text())
    for warning in result.warnings:
        print(f"WARNING: {warning}")
    return int(ExitCode.OK if result.ok else ExitCode.RUNTIME_ERROR)


def _cmd_report(args: argparse.Namespace) -> int:
    run_dir = args.run_dir.resolve()
    perf_root = args.perf_root.resolve() if args.perf_root else None
    plan = json.loads((run_dir / "plan.json").read_text(encoding="utf-8"))
    summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
    environment = json.loads((run_dir / "environment.json").read_text(encoding="utf-8"))
    report = render_perf_run_report(summary, plan, environment)
    target = args.out or run_dir / "report.md"
    atomic_write_text(target, report)
    _ = perf_root
    print(f"report={target}")
    return int(ExitCode.OK)


def _cmd_compare(args: argparse.Namespace) -> int:
    summaries: list[dict[str, Any]] = []
    for run_dir in args.run_dir:
        path = run_dir.resolve() / "summary.json"
        summaries.append(json.loads(path.read_text(encoding="utf-8")))
    ceiling = None
    if args.ceiling:
        ceiling = json.loads(args.ceiling.read_text(encoding="utf-8"))
    report = render_perf_comparison(summaries, ceiling=ceiling)
    if args.out:
        target = args.out.resolve()
        atomic_write_text(target, report)
        print(f"comparison={target}")
    else:
        print(report)
    return int(ExitCode.OK)


def _cmd_gateway(args: argparse.Namespace) -> int:
    if args.gateway_action == "serve":
        config = GatewayConfig(
            model_path=args.model_path,
            model_name=args.model_name,
            dimensions=args.dimensions,
            digest=args.digest,
            max_length=args.max_length,
            batch_max=args.batch_max,
            batch_window_s=args.batch_window,
            workers=args.workers,
            torch_threads=args.torch_threads,
            host=args.host,
            port=args.port,
            backlog=args.backlog,
        )
        serve_gateway(config)
        return int(ExitCode.OK)
    levels = tuple(int(part) for part in args.levels.split(",") if part.strip())
    payload = probe_gateway(
        args.url,
        levels=levels,
        seconds=args.seconds,
        model=args.model,
    )
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"ceiling={args.out}")
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return int(ExitCode.OK)


def _cmd_sut(args: argparse.Namespace) -> int:
    from mem_eval.sut.perf_http_service import make_perf_server
    from mem_eval.sut.perf_protocol import PerfSUT

    backend: PerfSUT
    if args.kind == "selftest":
        from mem_eval.sut.perf_selftest import SelfTestPerfSUT

        backend = SelfTestPerfSUT()
    else:
        from mem_eval.sut.perf_jiuwen import JiuwenPerfConfig, JiuwenPerfSUT

        backend = JiuwenPerfSUT(
            JiuwenPerfConfig(
                config_path=args.jiuwen_config,
                org_prefix=args.org_prefix,
                space=args.space,
                version=args.version,
                backend=args.backend,
                embedding_model=args.embedding_model,
                embedding_dimensions=args.embedding_dimensions,
                embedding_digest=args.embedding_digest,
                rerank_enabled=args.rerank_enabled,
                embedding_via_gateway=args.embedding_via_gateway,
                process_model=args.process_model,
                notes=args.notes,
            )
        )
    token = os.environ.get(args.token_env, "").strip() if args.token_env else ""
    server = make_perf_server(
        backend,
        host=args.host,
        port=args.port,
        token=token,
        backlog=args.backlog,
    )
    print(
        f"[perf-sut] listening on http://{args.host}:{server.server_port} (kind={args.kind})",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        backend.close()
    return int(ExitCode.OK)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse and dispatch one ``mem-perf`` command."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.action == "run":
            return _cmd_run(args)
        if args.action == "verify":
            return _cmd_verify(args)
        if args.action == "report":
            return _cmd_report(args)
        if args.action == "compare":
            return _cmd_compare(args)
        if args.action == "gateway":
            return _cmd_gateway(args)
        if args.action == "sut":
            return _cmd_sut(args)
    except (PerfRunError, ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"mem-perf: {exc}", file=sys.stderr)
        return int(ExitCode.CONFIG_ERROR)
    return int(ExitCode.CONFIG_ERROR)


if __name__ == "__main__":
    raise SystemExit(main())


if __name__ == "__main__":
    raise SystemExit(main())
