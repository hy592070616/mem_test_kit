"""Integration test for the workbench perf run orchestration with a fake gateway."""

from __future__ import annotations

from pathlib import Path

from mem_eval.common.contracts.perf import (
    PerfCorpus,
    PerfGatewayProfile,
    PerfLoadProfile,
    PerfPlan,
    PerfQA,
    PerfSUTTarget,
    PerfTurn,
    compute_selection_sha256,
)
from mem_eval.sut.perf_selftest import SelfTestPerfSUT
from mem_eval_workbench.perf.isolation import IsolationConfig
from mem_eval_workbench.perf.run_service import execute_perf_plan
from mem_eval_workbench.perf.stub_gateway import GatewayConfig, make_gateway_server


def _plan(gateway_base: str) -> PerfPlan:
    turns = (
        PerfTurn("D1:1", "session_1", "Caroline", "Caroline likes fish"),
        PerfTurn("D1:2", "session_1", "Melanie", "Melanie likes tea"),
    )
    qa = (PerfQA(0, 1, 1, "what does Caroline like", "a" * 64, ("D1:1",)),)
    corpus = PerfCorpus(
        0,
        "sample_0",
        turns,
        qa,
        "b" * 64,
        compute_selection_sha256(turns, qa),
    )
    return PerfPlan(
        run_id="perf-service-1",
        system="selftest",
        corpus=corpus,
        load=PerfLoadProfile(
            levels=(1, 2),
            search_duration_s=0.03,
            add_multiplier=1,
            sla_ms=1000.0,
            join_grace_s=0.03,
            rss_limit_mb=999999.0,
            warmup_turns=1,
            top_k=2,
            visibility_timeout_s=1.0,
        ),
        gateway=PerfGatewayProfile(
            base_url=gateway_base,
            model="bge-m3",
            dimensions=4,
            digest="fixture-digest",
            workers=1,
            batch_max=4,
            batch_window_s=0.001,
            max_length=32,
            backlog=16,
        ),
        sut=PerfSUTTarget(kind="selftest", base_url="http://127.0.0.1:8200"),
    )


def test_execute_perf_plan_writes_report_and_passes_verification(tmp_path: Path) -> None:
    config = GatewayConfig(
        model_path="/nonexistent",
        model_name="bge-m3",
        dimensions=4,
        digest="fixture-digest",
        batch_max=4,
        batch_window_s=0.001,
        workers=1,
        max_length=32,
        backlog=16,
        port=0,
    )
    server = make_gateway_server(
        config,
        lambda texts: [[1.0, 2.0, 3.0, 4.0] for _ in texts],
    )
    import threading

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        outcome = execute_perf_plan(
            _plan(base_url),
            perf_root=tmp_path,
            isolation_config=IsolationConfig(lock_path=str(tmp_path / "perf.lock")),
            sut=SelfTestPerfSUT(),
        )
        assert outcome.verification.ok is True, outcome.verification.problems
        assert outcome.report_path.is_file()
        assert "## 1. 并发梯度与延迟表现" in outcome.report_path.read_text("utf-8")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
