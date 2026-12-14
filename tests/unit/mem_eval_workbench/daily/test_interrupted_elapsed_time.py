"""Regression tests for interrupted run-status finalization and SIGTERM launcher cleanup."""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mem_eval_workbench.daily import run_target_exec, runner
from mem_eval_workbench.daily.runner_deadlines import DeadlineWindow
from mem_eval_workbench.server.services import daily_index


class InterruptedElapsedTimeTests(unittest.TestCase):
    """Tests for stale ``run-status.json`` finalization and SIGTERM interrupt hooks."""

    def test_finalize_stale_run_status_updates_running_and_preserves_terminal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            status_path = out_dir / "run-status.json"
            status_path.write_text(
                json.dumps(
                    {
                        "started_at": "2026-12-08T15:09:59+08:00",
                        "updated_at": "2026-12-08T15:10:00+08:00",
                        "state": "running",
                        "completion_reason": "running",
                        "note": "",
                    }
                ),
                encoding="utf-8",
            )
            runner.finalize_stale_run_status(
                out_dir,
                status="interrupted",
                elapsed_seconds=1784.4,
                error="Interrupted by SIGTERM/SIGINT",
            )
            doc = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(doc["state"], "interrupted")
            self.assertEqual(doc["completion_reason"], "interrupted")
            self.assertEqual(doc["elapsed_seconds"], 1784.4)
            self.assertNotEqual(doc["updated_at"], "2026-12-08T15:10:00+08:00")

            saved_updated = doc["updated_at"]
            runner.finalize_stale_run_status(
                out_dir,
                status="failed",
                elapsed_seconds=5.0,
                error="should not overwrite",
            )
            doc2 = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(doc2["state"], "interrupted")
            self.assertEqual(doc2["updated_at"], saved_updated)

    def test_run_launcher_with_timebox_invokes_on_interrupt_on_sigterm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            called: list[str] = []

            def _send_term() -> None:
                time.sleep(0.15)
                os.kill(os.getpid(), signal.SIGTERM)

            sender = threading.Thread(target=_send_term, daemon=True)
            sender.start()
            with self.assertRaises(KeyboardInterrupt):
                run_target_exec.run_launcher_with_timebox(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    Path(tmp),
                    on_interrupt=lambda: called.append("flushed"),
                )
            sender.join(timeout=2.0)
            self.assertEqual(called, ["flushed"])

    def test_single_target_sigterm_marks_interrupted_not_time_boxed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            date_dir = Path(tmp) / "2026-12-14_10-20-12"
            date_dir.mkdir(parents=True, exist_ok=True)
            fake_target = SimpleNamespace(
                id="agent_memory__baseline_top50",
                run_dir_name="agent_memory__baseline_top50",
                subject_type="agent_memory",
                profile_metadata={},
            )
            fake_suite = SimpleNamespace(config_path=Path(tmp) / "suite.yml")
            deadlines = DeadlineWindow(
                hard_deadline=None,
                soft_deadline=None,
                time_limit_seconds=None,
                effective_max_hours=8.0,
                effective_grace=300.0,
                target_time_limit_seconds=None,
            )
            state = runner._SuiteRunState(  # pylint: disable=protected-access
                opts=runner.DailyRunOptions(
                    run_date="2026-12-14_10-20-12",
                    reports_root=Path(tmp),
                ),
                deadlines=deadlines,
                date_dir=date_dir,
                target_env_fn=lambda _target: {},
                entries=[],
                prepared_frozen={},
            )
            with patch.object(
                runner,
                "_run_target_step",
                return_value=(3, "Interrupted by SIGTERM/SIGINT", True),
            ):
                stop_early = runner._run_single_target_in_suite(  # pylint: disable=protected-access
                    fake_suite,  # type: ignore[arg-type]
                    fake_target,  # type: ignore[arg-type]
                    state,
                )
            self.assertTrue(stop_early)
            self.assertTrue(state.interrupted)
            self.assertFalse(state.any_time_boxed)
            self.assertEqual(len(state.entries), 1)
            self.assertEqual(state.entries[0]["status"], "interrupted")
            self.assertEqual(state.entries[0]["error"], "Interrupted by SIGTERM/SIGINT")

            index_doc = json.loads((date_dir / "daily-suite-index.json").read_text("utf-8"))
            self.assertEqual(index_doc["reports"][0]["status"], "interrupted")
            index_md = (date_dir / "daily-suite-index.md").read_text("utf-8")
            self.assertIn("已中断", index_md)
            self.assertNotIn("达到时间上限", index_md)

    def test_single_target_real_timebox_still_marks_time_boxed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            date_dir = Path(tmp) / "2026-12-14"
            date_dir.mkdir(parents=True, exist_ok=True)
            fake_target = SimpleNamespace(
                id="agent_memory__baseline_top50",
                run_dir_name="agent_memory__baseline_top50",
                subject_type="agent_memory",
                profile_metadata={},
            )
            fake_suite = SimpleNamespace(config_path=Path(tmp) / "suite.yml")
            deadlines = DeadlineWindow(
                hard_deadline=None,
                soft_deadline=None,
                time_limit_seconds=None,
                effective_max_hours=8.0,
                effective_grace=300.0,
                target_time_limit_seconds=None,
            )
            state = runner._SuiteRunState(  # pylint: disable=protected-access
                opts=runner.DailyRunOptions(
                    run_date="2026-12-14",
                    reports_root=Path(tmp),
                ),
                deadlines=deadlines,
                date_dir=date_dir,
                target_env_fn=lambda _target: {},
                entries=[],
                prepared_frozen={},
            )
            with patch.object(runner, "_run_target_step", return_value=(3, None, False)):
                stop_early = runner._run_single_target_in_suite(  # pylint: disable=protected-access
                    fake_suite,  # type: ignore[arg-type]
                    fake_target,  # type: ignore[arg-type]
                    state,
                )
            self.assertFalse(stop_early)
            self.assertFalse(state.interrupted)
            self.assertTrue(state.any_time_boxed)
            self.assertEqual(state.entries[0]["status"], "time_boxed")
            index_md = (date_dir / "daily-suite-index.md").read_text("utf-8")
            self.assertIn("达到时间上限", index_md)

    def test_resolve_batch_status_distinguishes_interrupted_from_time_boxed(self) -> None:
        self.assertEqual(
            daily_index._resolve_batch_status(  # pylint: disable=protected-access
                False,
                [{"status": "interrupted"}],
                0,
            ),
            "interrupted",
        )
        self.assertEqual(
            daily_index._resolve_batch_status(  # pylint: disable=protected-access
                False,
                [{"status": "succeeded"}, {"status": "interrupted"}],
                1,
            ),
            "interrupted",
        )
        self.assertEqual(
            daily_index._resolve_batch_status(  # pylint: disable=protected-access
                False,
                [{"status": "time_boxed"}],
                0,
            ),
            "time_boxed",
        )


if __name__ == "__main__":
    unittest.main()
