"""Unit tests for transient HTTP retries in competitor memory ingestion and retrieval."""

from __future__ import annotations

import json as json_mod
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from mem_eval_workbench.daily.competitors import memory_run


def _make_response(status_code: int, payload: dict[str, Any], path: str) -> httpx.Response:
    request = httpx.Request("POST", f"http://testserver{path}")
    return httpx.Response(status_code, json=payload, request=request)


class _ScriptedClient:
    def __init__(self, responses: list[httpx.Response]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, path: str, *, json: dict[str, Any]) -> httpx.Response:  # noqa: A002
        self.calls.append((path, dict(json)))
        return self._responses.pop(0)


class CompetitorMemoryRetryTests(unittest.TestCase):
    """Tests for bounded retries on transient competitor HTTP errors."""

    def test_ingest_retries_transient_503_with_same_request_id(self) -> None:
        client = _ScriptedClient(
            [
                _make_response(503, {"detail": "ingestion failed; retry this request"}, "/v1/add"),
                _make_response(200, {"status": "ok"}, "/v1/add"),
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            doc = {
                "source_id": "personamem",
                "history": {
                    "history_id": "55",
                    "events": [
                        {"session_id": "persona:55", "role": "user", "content": "hello"},
                    ],
                },
            }
            runtime = {
                "out_dir": out_dir,
                "current_scope": {},
                "batch_size": 32,
                "deadline_epoch": None,
            }
            with patch.object(memory_run.time, "sleep") as sleep_mock:
                timed_out = memory_run._ingest_history(  # pylint: disable=protected-access
                    client, "/v1", doc=doc, runtime=runtime
                )
            self.assertFalse(timed_out)
            self.assertEqual(len(client.calls), 2)
            self.assertEqual(
                client.calls[0][1]["request_id"],
                client.calls[1][1]["request_id"],
            )
            sleep_mock.assert_called_once_with(1.0)
            state_files = list(out_dir.glob("history-*.json"))
            self.assertEqual(len(state_files), 1)
            state = json_mod.loads(state_files[0].read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "complete")

    def test_post_with_retry_does_not_retry_non_transient_422(self) -> None:
        client = _ScriptedClient(
            [
                _make_response(422, {"detail": "invalid message"}, "/v1/add"),
                _make_response(200, {"status": "ok"}, "/v1/add"),
            ]
        )
        with (
            patch.object(memory_run.time, "sleep") as sleep_mock,
            self.assertRaises(httpx.HTTPStatusError) as ctx,
        ):
            memory_run._post_with_retry(  # pylint: disable=protected-access
                client, "/v1/add", {"request_id": "r1"}
            )
        self.assertEqual(ctx.exception.response.status_code, 422)
        self.assertEqual(len(client.calls), 1)
        sleep_mock.assert_not_called()

    def test_post_with_retry_stops_when_attempts_or_deadline_exhausted(self) -> None:
        client = _ScriptedClient(
            [
                _make_response(503, {"detail": "busy"}, "/v1/add"),
                _make_response(503, {"detail": "busy"}, "/v1/add"),
                _make_response(503, {"detail": "busy"}, "/v1/add"),
            ]
        )
        policy = memory_run._RetryPolicy(  # pylint: disable=protected-access
            max_attempts=3, base_delay_s=0.5
        )
        with (
            patch.object(memory_run.time, "sleep") as sleep_mock,
            self.assertRaises(httpx.HTTPStatusError) as ctx,
        ):
            memory_run._post_with_retry(  # pylint: disable=protected-access
                client, "/v1/add", {"request_id": "r2"}, policy=policy
            )
        self.assertEqual(ctx.exception.response.status_code, 503)
        self.assertEqual(len(client.calls), 3)
        self.assertEqual([call.args[0] for call in sleep_mock.call_args_list], [0.5, 1.0])

        expired_client = _ScriptedClient(
            [
                _make_response(503, {"detail": "busy"}, "/v1/add"),
            ]
        )
        expired_policy = memory_run._RetryPolicy(  # pylint: disable=protected-access
            deadline_epoch=time.time() - 1.0
        )
        with (
            patch.object(memory_run.time, "sleep") as sleep_mock,
            self.assertRaises(httpx.HTTPStatusError),
        ):
            memory_run._post_with_retry(  # pylint: disable=protected-access
                expired_client,
                "/v1/add",
                {"request_id": "r3"},
                policy=expired_policy,
            )
        self.assertEqual(len(expired_client.calls), 1)
        sleep_mock.assert_not_called()

    def test_search_retries_transient_503_before_saving_evidence(self) -> None:
        client = _ScriptedClient(
            [
                _make_response(503, {"detail": "retrieval failed"}, "/v1/search"),
                _make_response(200, {"data": [{"content": "fact 1"}]}, "/v1/search"),
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            doc = {"source_id": "personamem", "history": {"history_id": "55", "events": []}}
            questions = [
                {
                    "source_id": "personamem",
                    "query": {"history_id": "55", "query_id": "q1", "question": "What?"},
                }
            ]
            runtime = {
                "out_dir": out_dir,
                "current_scope": {},
                "deadline_epoch": None,
                "max_k": 50,
                "subject_name": "mnemotree",
            }
            with patch.object(memory_run.time, "sleep") as sleep_mock:
                timed_out = memory_run._search_history_queries(  # pylint: disable=protected-access
                    client, "/v1", doc=doc, questions=questions, runtime=runtime
                )
            self.assertFalse(timed_out)
            self.assertEqual(len(client.calls), 2)
            sleep_mock.assert_called_once_with(1.0)
            ev_files = list(out_dir.glob("evidence-*.json"))
            self.assertEqual(len(ev_files), 1)
            ev = json_mod.loads(ev_files[0].read_text(encoding="utf-8"))
            self.assertEqual(ev["status"], "complete")
            self.assertEqual(ev["hits"], [{"content": "fact 1"}])


if __name__ == "__main__":
    unittest.main()
