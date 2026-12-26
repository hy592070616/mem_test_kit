"""Machine-readable caveats and concurrency limits for bench summary.json (todo 22).

Pure stdlib, no IO. Every per-object summary carries the same eleven base caveat
codes plus the concurrency-limit rows verified from the compose files, entry
scripts and backend sources on this host. Consumers render by ``code``;
messages are informational. An unknown code is accepted and preserved verbatim.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

UNVERIFIED = "未验证"

CAVEAT_CODES: tuple[str, ...] = (
    "ASYNC_WRITE_SEMANTICS_EQUIVALENT",
    "RERANK_ASSEMBLY_TIME_PER_ARM",
    "NO_HISTORICAL_COMPARABILITY",
    "SINGLE_ROUND",
    "CORPUS_EXTENDED_SESSION_1_6",
    "ZERO_LLM_NOT_PRODUCTION",
    "EFFECT_SAMPLE_12_QA",
    "GATEWAY_SHARED_BOTTLENECK",
    "CORPUS_ANSWER_ABSENT",
    "RETRIEVAL_MODE_ASYMMETRY",
    "STORE_GROWS_ACROSS_LEVELS",
)


def caveats_for(*, rounds: int = 1, qa_count: int | None = None) -> list[dict[str, str]]:
    """Return the eleven base caveats; SINGLE_ROUND reflects the actual rounds value."""
    qa_n = qa_count if isinstance(qa_count, int) and qa_count > 0 else 12
    per_question = 100.0 / qa_n
    single_round = (
        f"rounds={rounds}：单轮采样，<10% 的差异不构成结论"
        if rounds < 2
        else f"rounds={rounds}：<10% 的差异不构成结论（建议多轮复测）"
    )
    messages = {
        "ASYNC_WRITE_SEMANTICS_EQUIVALENT": (
            "add 与 add_async 均阻塞到写入完成，异步写入开/关不产生可观测延迟差异"
        ),
        "RERANK_ASSEMBLY_TIME_PER_ARM": (
            "精排是装配期开关：每臂启动时重新装配后端再检索，不是检索期参数"
        ),
        "NO_HISTORICAL_COMPARABILITY": (
            "与 /opt/bench 历史结果不可比：协议层多一次 localhost HTTP 往返，"
            "且语料已扩到 session 1-6"
        ),
        "SINGLE_ROUND": single_round,
        "CORPUS_EXTENDED_SESSION_1_6": (
            "语料为 LoCoMo session 1-6（108 turns, 12 QA），与旧语料不可直接对比"
        ),
        "ZERO_LLM_NOT_PRODUCTION": "零 LLM 存原始 chunk（非生产记忆管线），recall 可能偏高",
        "EFFECT_SAMPLE_12_QA": f"效果指标仅基于 {qa_n} 道 QA，单题权重约 {per_question:.1f}%",
        "GATEWAY_SHARED_BOTTLENECK": (
            "共享 embedding 网关是四个系统的共同组件，高并发下可能成为共同瓶颈"
        ),
        "CORPUS_ANSWER_ABSENT": "语料不含 answer 字段，不做端到端 QA 准确率评估",
        "RETRIEVAL_MODE_ASYMMETRY": (
            "hy_memory 在 lite 模式只检索 L1_RAW 原始层，其余三者走完整管线，召回口径不对称"
        ),
        "STORE_GROWS_ACROSS_LEVELS": (
            "每档使用独立 store_id 并在下一档前删除上一档；若删除遗漏，库会逐档变大"
        ),
    }
    return [{"code": code, "message": messages[code]} for code in CAVEAT_CODES]


def concurrency_limits() -> list[dict[str, str]]:
    """Rows verified from deploy/compose, entry scripts and backend sources."""
    return [
        {
            "system": "memos",
            "source": "deploy/bench/compose/memos.yml:42 (api entrypoint)",
            "evidence": (
                "exec uvicorn memos.api.server_api:app --host 127.0.0.1 --port 8000"
                "（未指定 --workers，uvicorn 默认单进程单 worker）"
            ),
        },
        {
            "system": "agent_memory",
            "source": (
                "/opt/agent-memory/jiuwen_memory/control/write_orchestrator_impl/grouped.py"
                ":307-318,382-385; /opt/agent-memory/jiuwen_memory/config/defaults.py:388"
            ),
            "evidence": (
                "grouped 写编排按 Scope(org, space, user) 取 per-user 写锁，"
                "默认 lock.target=memory（进程内锁）；同 (org, space, user) 的并发写被串行化，"
                "per_worker_user 臂按 worker 分 user 绕开"
            ),
        },
        {
            "system": "mem0",
            "source": "mem_eval_workbench/bench/backends/mem0.py:10-15,235-252,306-307",
            "evidence": (
                "每 handler 线程一个 Memory.from_config 客户端（threading.local），"
                "同一 collection 与 user_id，无全局操作锁（仅 store 计数器走 _state_lock）"
            ),
        },
        {
            "system": "hy_memory",
            "source": (
                "mem_eval_workbench/bench/backends/hy_memory.py:205-209,221-227,305-311,336-341"
            ),
            "evidence": (
                "bench 后端共享单个 HyMemoryClient(mode='lite')，add/search 不持 bench 侧锁，"
                "仅 store 计数器走 self._lock；SDK 内部真实并发度未实测"
            ),
        },
        {
            "system": "gateway",
            "source": "mem_eval_workbench/bench/gateway.py:112-113,251-255",
            "evidence": (
                "GATEWAY_WORKERS 默认 8、GATEWAY_TORCH_THREADS 默认 2；"
                "单进程 8 个编码线程 + 共享微批队列，四个对象共用 127.0.0.1:8101"
            ),
        },
        {
            "system": "bench_backends",
            "source": (
                "mem_eval/sut/http_service.py:136-154; mem_eval/sut/service_backend.py:111-115"
            ),
            "evidence": (
                "四个 bench 后端由 make_server 的 ConcurrentThreadingHTTPServer（每请求一线程）"
                "托管，请求路径不引入 NativeSUTBackend._store_guard 的 per-store 锁"
            ),
        },
    ]


def validate_caveats(
    items: Any,
    *,
    required: Sequence[str] = CAVEAT_CODES,
) -> list[str]:
    """Return contract violations for a caveats array (empty list = valid).

    Unknown codes are allowed and left untouched; only shape, uniqueness and the
    required code set are enforced.
    """
    errors: list[str] = []
    if not isinstance(items, list):
        return ["caveats 必须是数组"]
    seen: set[str] = set()
    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            errors.append(f"caveats[{idx}] 必须是对象")
            continue
        code = item.get("code")
        message = item.get("message")
        if not isinstance(code, str) or not code.strip():
            errors.append(f"caveats[{idx}].code 必须是非空字符串")
            continue
        if not isinstance(message, str) or not message.strip():
            errors.append(f"caveats[{idx}]({code}).message 必须是非空字符串")
        if code in seen:
            errors.append(f"caveats 出现重复 code: {code}")
        seen.add(code)
    for code in required:
        if code not in seen:
            errors.append(f"caveats 缺少必需 code: {code}")
    return errors


def validate_concurrency_limits(items: Any) -> list[str]:
    """Return contract violations for a concurrency_limits array (empty = valid).

    Rules: ``system``/``source`` non-empty strings, ``evidence`` a string;
    ``source == "未验证"`` forces ``evidence == ""`` and every other source
    forces non-empty ``evidence``.
    """
    errors: list[str] = []
    if not isinstance(items, list):
        return ["concurrency_limits 必须是数组"]
    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            errors.append(f"concurrency_limits[{idx}] 必须是对象")
            continue
        label = f"concurrency_limits[{idx}]"
        system = item.get("system")
        source = item.get("source")
        evidence = item.get("evidence")
        if not isinstance(system, str) or not system.strip():
            errors.append(f"{label}.system 必须是非空字符串")
        if not isinstance(source, str) or not source.strip():
            errors.append(f"{label}.source 必须是非空字符串")
            continue
        if not isinstance(evidence, str):
            errors.append(f"{label}.evidence 必须是字符串")
            continue
        if source == UNVERIFIED:
            if evidence != "":
                errors.append(f"{label}: source=未验证 时 evidence 必须为空字符串")
        elif not evidence.strip():
            errors.append(f"{label}({system}): source 非 未验证 时 evidence 必须非空")
    return errors


__all__ = [
    "CAVEAT_CODES",
    "UNVERIFIED",
    "caveats_for",
    "concurrency_limits",
    "validate_caveats",
    "validate_concurrency_limits",
]
