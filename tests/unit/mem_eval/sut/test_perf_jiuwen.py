"""Unit tests for the JiuwenMemory perf SUT adapter using a fake API."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from mem_eval.common.contracts.perf import PERF_PROTOCOL, PerfComparability


class _FakeAPI:
    def __init__(self) -> None:
        self.items: dict[str, list[SimpleNamespace]] = {}
        self.closed = False

    def add(
        self,
        content: str,
        scope: object,
        *,
        security: object,
        occurred_at: object = None,
        system_metadata: object = None,
    ) -> list[SimpleNamespace]:
        del security, occurred_at, system_metadata
        unit = SimpleNamespace(id=f"u{len(self.items.get(scope.org, []))}", content=content)
        self.items.setdefault(scope.org, []).append(unit)
        return [unit]

    def list(
        self,
        *,
        scope: object,
        security: object,
        offset: int = 0,
        limit: int = 1000,
    ) -> object:
        del security
        items = self.items.get(scope.org, [])
        return SimpleNamespace(items=items[offset : offset + limit], count=len(items))

    def delete(self, selector: object, *, security: object) -> list[str]:
        del security
        ids = set(selector.unit_ids)
        remaining = [unit for unit in self.items.get(selector.scope.org, []) if unit.id not in ids]
        self.items[selector.scope.org] = remaining
        return [unit.id for unit in self.items.get(selector.scope.org, []) if unit.id in ids]

    def search(self, question: str, context: object, *, security: object, top_k: int) -> object:
        del question, context, security
        items = self.items.get("placeholder", [])
        return SimpleNamespace(items=items[:top_k])


class _FakeRuntime:
    def __init__(self) -> None:
        self.api = _FakeAPI()
        self.closed = False

    def start(self) -> None:
        return None

    def close(self, wait: bool = False) -> None:
        del wait
        self.closed = True


def test_jiuwen_adapter_describes_and_clears_scope() -> None:
    from mem_eval.sut.perf_jiuwen import JiuwenPerfConfig, JiuwenPerfSUT

    runtime = _FakeRuntime()
    with (
        patch("mem_eval.sut.perf_jiuwen._assemble_runtime", return_value=runtime),
        patch(
            "mem_eval.sut.perf_jiuwen._make_scope",
            side_effect=lambda org, space: SimpleNamespace(org=org, space=space),
        ),
        patch("mem_eval.sut.perf_jiuwen._make_security", return_value=SimpleNamespace()),
        patch(
            "mem_eval.sut.perf_jiuwen._make_context",
            side_effect=lambda scope: SimpleNamespace(scope=scope),
        ),
        patch(
            "mem_eval.sut.perf_jiuwen._make_delete_selector",
            side_effect=lambda unit_ids, scope: SimpleNamespace(unit_ids=unit_ids, scope=scope),
        ),
    ):
        sut = JiuwenPerfSUT(
            JiuwenPerfConfig(
                config_path=None,
                org_prefix="perf-test",
                embedding_digest="local-bge-m3",
            )
        )
        identity = sut.describe()
        assert identity["protocol"] == PERF_PROTOCOL
        comparability = PerfComparability.from_dict(identity["comparability"])
        assert comparability.embedding_model == "bge-m3"
        assert comparability.write_contains_embedding is True
        turn = {
            "dia_id": "D1:1",
            "session": "session_1",
            "speaker": "Caroline",
            "text": "likes fish",
            "event_time": "2023-05-08T13:56:00+00:00",
        }
        assert sut.count("corpus") == 0
        sut.add("corpus", turn)
        assert sut.count("corpus") == 1
        result = sut.reset("corpus")
        assert result == {"count_before": 1, "count_after": 0}
        sut.close()
        assert runtime.closed is True
