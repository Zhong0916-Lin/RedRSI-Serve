"""CPU-only tests using the same synthetic request evidence as the RunSpec gates."""
import argparse
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from checks import test_hongteng_gates as fixtures
from redrsi_serve.async_benchmark import BenchmarkDeadlineExceeded, run_requests
from redrsi_serve.run_spec import (
    RunSpecError, adaptive_verdict, build_operating_point, build_stage_report,
    refresh_champion_from_retest, update_champion, validate_run_spec,
)


def point(**gates):
    spec = dict(fixtures.SPEC, gates=gates)
    validate_run_spec(spec)
    return build_operating_point(
        spec, serving_width=16, baseline_measurement=fixtures.window(300),
        baseline_run_drains_ms=[fixtures.drain_of(r) for r in (276, 300, 324)],
    )


class PolicyTests(unittest.TestCase):
    def test_cli_switches_are_separate_from_spec(self):
        from redrsi_serve.run import _build_parser
        from redrsi_serve.benchmark_policy import resolve_start
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "spec.json"
            path.write_text(json.dumps(fixtures.SPEC))
            args = _build_parser().parse_args([
                "start", "--model", root, "--run-spec", str(path),
                "--benchmark-timeout-factor", "--adaptive-repeats",
            ])
            spec, policy, _ = resolve_start(args, Path(root))
            self.assertEqual(policy, {
                "benchmark_timeout_factor": 1.5, "adaptive_repeats": True,
                "adaptive_min_gain_pct": 0.0, "noise_band_pct": None, "drift_backstop_trials": 100,
            })
            self.assertEqual(spec, dict(fixtures.SPEC, gates={"gain_multiplier": 2.0, "drift_floor_pct": 3.0}))
            self.assertEqual(json.loads(path.read_text()), fixtures.SPEC)
            args.run_spec = ""
            with self.assertRaises(RunSpecError):
                resolve_start(args, Path(root))

    def test_timeout_notes_survive_resume(self):
        from redrsi_serve.investigator import TaskNotesManager
        with tempfile.TemporaryDirectory() as root:
            notes = TaskNotesManager(Path(root))
            notes.record_round_outcome(round_num=5, outcome_class="BENCHMARK_TIMEOUT",
                                       hypothesis="change X", result_summary="6/10 completed")
            saved = TaskNotesManager(Path(root))
            self.assertIn("6/10 completed", saved.render_markdown())
            self.assertFalse(saved.to_dict().get("falsified_hypotheses"))

    def test_invalid_switches(self):
        for options in ({"benchmark_timeout_factor": 0.99}, {"benchmark_timeout_factor": float("nan")},
                        {"adaptive_repeats": "false"}, {"adaptive_min_gain_pct": 1}):
            with self.subTest(options=options), self.assertRaises(RunSpecError):
                point(**options)

    def test_baseline_and_resume(self):
        op = point(benchmark_timeout_factor=1.5, adaptive_repeats=True)
        self.assertAlmostEqual(op["noise_band_pct"], 8, places=3)
        update_champion(op, fixtures.window(330), commit="adopted")
        op = json.loads(json.dumps(op))
        refresh_champion_from_retest(op, fixtures.window(310))
        self.assertEqual(op["best_validated_ms"], fixtures.drain_of(330))
        self.assertEqual(op["champion_snapshot"]["drain_ms"], fixtures.drain_of(310))
        with self.assertRaises(RunSpecError):
            build_operating_point(dict(fixtures.SPEC, gates={"adaptive_repeats": True}),
                                  serving_width=16, baseline_measurement=fixtures.window(300))

    def test_run_spec_budget_and_profile_mode_are_frozen(self):
        from redrsi_serve.run import _apply_run_spec_to_args
        spec = json.loads(json.dumps(fixtures.SPEC))
        spec["budget"] = {"wall_minutes": 45, "max_no_adopt": 9, "max_invalid_retries": 2}
        args = argparse.Namespace(
            speed_concurrency=2, speed_requests=10, speed_input_len=3,
            speed_output_len=2048, workload_mode="online", max_minutes=10,
            max_no_gain=0, profile_mode="full_shape",
        )
        with self.assertRaisesRegex(RunSpecError, "authoritative"):
            _apply_run_spec_to_args(args, spec)
        args.max_minutes = 45
        args.max_no_gain = 0
        _apply_run_spec_to_args(args, spec)
        self.assertEqual((args.max_minutes, args.max_no_gain), (45, 9))
        args.profile_mode = "fast"
        with self.assertRaisesRegex(RunSpecError, "profile-mode full_shape"):
            _apply_run_spec_to_args(args, spec)

    def test_equality_and_votes(self):
        op = point(adaptive_repeats=True)
        op["noise_band_pct"] = abs(fixtures.drain_of(300) / fixtures.drain_of(324) - 1) * 100
        def decide(*rates):
            return adaptive_verdict([fixtures.window(r) for r in rates], op)
        self.assertIsNone(decide(324))
        self.assertIsNone(decide(301))
        self.assertIsNone(decide(298, 304))
        self.assertIsNone(decide(301, 300))
        for rates, expected in [([330], True), ([270], False), ([301, 302], True),
                                ([300, 298], False), ([298, 302, 303], True),
                                ([301, 300, 290], False)]:
            with self.subTest(rates=rates):
                self.assertEqual(decide(*rates)["qualified"], expected)

    def test_bad_windows_cannot_be_outvoted(self):
        op = point(adaptive_repeats=True)
        for bad, verdict in [(fixtures.failed_window(503), "REJECT"),
                             (fixtures.failed_window("timeout_unattributed"), "ISOLATE"),
                             (dict(fixtures.window(), requests=9), "INVALID")]:
            self.assertEqual(adaptive_verdict([fixtures.window(301), bad], op)["decision"], verdict)
        slo = adaptive_verdict([fixtures.window(301), fixtures.window(302, tpot=13)], op)
        self.assertFalse(slo["qualified"])


class TransactionTests(unittest.TestCase):
    def setUp(self):
        # Reuse the real git+rollback harness without inheriting its test suite.
        t = self.tx = fixtures.TransactionTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        t.engine.speed_concurrency = 2
        t.engine.speed_output_len = 2048
        t.engine.operating_point = point(adaptive_repeats=True, benchmark_timeout_factor=1.5)

    def test_two_wins_commit_and_refresh_reference(self):
        t = self.tx
        out = t.trial(fixtures.window(302), fixtures.window(305))
        self.assertTrue(out["accepted"])
        self.assertEqual(t.engine._run_speed_once.call_count, 2)
        self.assertAlmostEqual(t.engine._run_speed_once.call_args.kwargs["deadline_sec"],
                               fixtures.drain_of(300) * 1.5 / 1000)
        self.assertEqual(out["eval_telemetry"]["watermark"]["stopping_rule"], "agreement")
        board = t.record(out)
        self.assertEqual(board.operating_point["best_validated_ms"], out["after_ms"])

    def test_large_gain_stops_early(self):
        out = self.tx.trial(fixtures.window(340))
        self.assertTrue(out["accepted"])
        self.assertEqual(self.tx.engine._run_speed_once.call_count, 1)
        self.assertFalse(out["eval_telemetry"]["trial_record"]["confirmed"])
        board = self.tx.record(out)
        self.assertFalse(board.operating_point["champion_confirmed"])
        self.assertFalse(board.operating_point_summary()["champion_confirmed"])
        report = build_stage_report(
            spec=fixtures.SPEC, operating_point=board.operating_point, board_summary={},
        )
        self.assertFalse(report["champion_confirmed"])

    def test_adaptive_boundary_still_gets_one_fresh_screen(self):
        t = self.tx
        out = t.trial(fixtures.window(330, 12.15), fixtures.window(330))
        self.assertTrue(out["accepted"])
        self.assertEqual(out["decision"], "ADOPT")
        self.assertTrue(out["eval_telemetry"]["watermark"].get("boundary_retry"))
        self.assertTrue(out["eval_telemetry"].get("boundary_retry"))
        self.assertEqual(t.engine._run_speed_once.call_count, 2)

    def test_two_losses_stop_before_third(self):
        out = self.tx.trial(fixtures.window(298), fixtures.window(290))
        self.assertEqual(out["decision"], "REJECT")
        self.assertEqual(self.tx.engine._run_speed_once.call_count, 2)
        self.assertEqual(self.tx.git("rev-parse", "HEAD"), self.tx.parent)

    def test_split_uses_third_only(self):
        out = self.tx.trial(fixtures.window(297), fixtures.window(302), fixtures.window(304))
        self.assertTrue(out["accepted"])
        self.assertEqual(self.tx.engine._run_speed_once.call_count, 3)
        self.assertEqual(out["after_tok_s"], 302)

    def test_deadline_rolls_back_without_fake_score(self):
        t = self.tx
        out = t.trial(fixtures.window(299), BenchmarkDeadlineExceeded(102.4, 102.41, 6, 10))
        self.assertEqual((out["trial_status"], out["decision"]), ("TIMEOUT", "REJECT"))
        self.assertTrue(t.engine._server_dirty)
        self.assertEqual(t.git("rev-parse", "HEAD"), t.parent)
        self.assertEqual((t.root / "layer.py").read_text(), "value = 1\n")
        board = t.record(out)
        rec = board.rejected_ledger[-1]
        self.assertIn("6/10", rec.reject_reason)
        self.assertIsNone(rec.after_tok_s)
        self.assertEqual(rec.eval_telemetry["benchmark_timeout"]["window"], 2)
        self.assertEqual(board.current_commit, t.parent)
        record = json.loads((board.run_dir / "trial_records.jsonl").read_text())
        self.assertIsNone(record["drain_ms"])
        self.assertFalse(record["feasible"])
        self.assertEqual(board.consecutive_gpu_no_gain, 1)
        report = build_stage_report(
            spec=fixtures.SPEC, operating_point=board.operating_point,
            board_summary={"timeout_count": 1},
        )
        self.assertEqual(report["timeout_count"], 1)

    def test_deadline_only_keeps_independent_confirmation(self):
        t = self.tx
        t.engine.operating_point = point(benchmark_timeout_factor=1.5)
        t.engine.operating_point["n_repeats"] = 1
        out = t.trial(fixtures.window(340), BenchmarkDeadlineExceeded(102.4, 102.45, 7, 10))
        self.assertEqual(out["trial_status"], "TIMEOUT")
        self.assertEqual(out["eval_telemetry"]["benchmark_timeout"]["phase"], "confirmation")
        self.assertFalse(out["accepted"])

    def test_adaptive_only_and_explicit_gain_floor(self):
        t = self.tx
        t.engine.operating_point = point(adaptive_repeats=True, adaptive_min_gain_pct=1)
        out = t.trial(fixtures.window(301), fixtures.window(302))
        self.assertEqual(out["decision"], "RESERVE")
        self.assertEqual(t.engine._run_speed_once.call_count, 2)
        t.engine._run_speed_once.assert_called_with()

    def test_reordered_dataset_is_invalid(self):
        self.tx.engine.golden_speed_inputs = list(reversed(fixtures.INPUTS))
        self.assertEqual(self.tx.trial()["decision"], "INVALID")
        self.tx.engine._run_speed_once.assert_not_called()

    def test_mismatched_load_is_invalid(self):
        self.tx.engine.speed_concurrency = 3
        out = self.tx.trial()
        self.assertEqual(out["decision"], "INVALID")
        self.tx.engine._run_speed_once.assert_not_called()


class DeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def test_slow_http_connection_is_closed(self):
        disconnected = asyncio.Event()
        async def hang(reader, writer):
            try:
                await reader.read()
                disconnected.set()
            finally:
                writer.close()

        async with await asyncio.start_server(hang, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with self.assertRaises(BenchmarkDeadlineExceeded):
                await run_requests([[1, 2]], 1, 8, port, "sglang", deadline_sec=0.25)
            await asyncio.wait_for(disconnected.wait(), 2.0)

    async def test_cancel_active_and_queued_requests(self):
        active, closed = [], []
        async def slow(*args, **kwargs):
            active.append(True)
            try:
                await asyncio.sleep(30)
            finally:
                closed.append(True)

        with patch("redrsi_serve.async_benchmark.post_json_stream", slow):
            with self.assertRaises(BenchmarkDeadlineExceeded) as err:
                await run_requests(fixtures.INPUTS, 2, 8, 1, "sglang", deadline_sec=0.1)
        self.assertEqual(err.exception.completed, 0)
        self.assertEqual(len(active), 2)
        self.assertEqual(active, closed)
        self.assertEqual(len(asyncio.all_tasks()), 1)
