"""Integration tests for the mem-eval-perf-sut-v1 HTTP client and server."""

from __future__ import annotations

import threading
import unittest

from mem_eval.common.contracts.perf import PERF_PROTOCOL
from mem_eval.sut.perf_http_client import HttpPerfSUT, PerfHTTPError
from mem_eval.sut.perf_http_service import make_perf_server
from mem_eval.sut.perf_selftest import SelfTestPerfSUT


class PerfHTTPContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = SelfTestPerfSUT()
        self.server = make_perf_server(self.backend, token="fixture-secret")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.endpoint = f"http://127.0.0.1:{self.server.server_port}"
        self.client = HttpPerfSUT(self.endpoint, token="fixture-secret")

    def tearDown(self) -> None:
        self.client.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_round_trips_identity_add_search_count_and_reset(self) -> None:
        identity = self.client.describe()
        self.assertEqual(identity["protocol"], PERF_PROTOCOL)
        turn = {
            "dia_id": "D1:1",
            "session": "session_1",
            "speaker": "Caroline",
            "text": "Caroline likes fish",
            "event_time": None,
        }
        self.client.add("corpus", turn)
        self.assertEqual(self.client.count("corpus"), 1)
        self.assertEqual(len(self.client.search("corpus", "Caroline", 10)), 1)
        cleared = self.client.reset("corpus")
        self.assertEqual(cleared, {"count_before": 1, "count_after": 0})
        self.assertEqual(self.client.count("corpus"), 0)

    def test_requires_bearer_token(self) -> None:
        with self.assertRaises(PerfHTTPError) as failure:
            HttpPerfSUT(self.endpoint).describe()
        self.assertEqual(failure.exception.status, 401)

    def test_wrong_protocol_is_rejected(self) -> None:
        with self.assertRaises(PerfHTTPError):
            HttpPerfSUT(
                self.endpoint,
                token="fixture-secret",
                expected_protocol="wrong-protocol",
            ).describe()


if __name__ == "__main__":
    unittest.main()
