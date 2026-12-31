"""CPU-only coverage of policy changes at the resume boundary."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from checks.test_hongteng_gates import SPEC, drain_of, window
from redrsi_serve.benchmark_policy import DEFAULT_POLICY, resolve_start
from redrsi_serve.board import SharedOptimizationBoard
from redrsi_serve.run import _build_parser, cmd_start
from redrsi_serve.run_spec import RunSpecError, build_operating_point, update_champion


class PolicyResumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "shared_board.json"
        self.spec = copy.deepcopy(SPEC)
        self.spec["gates"] = {"gain_multiplier": 2, "track_regression_cap_pct": 10}
        self.spec["budget"] = {"wall_minutes": 70}
        baseline = window(300)
        baseline["baseline_windows"] = [window(r) for r in (276, 300, 324)]
        self.op = build_operating_point(self.spec, serving_width=16, baseline_measurement=baseline)
        update_champion(self.op, window(330), commit="winner", confirmed=False)
        self.op.pop("benchmark_policy")  # Simulate a pre-migration checkpoint.
        self.op.pop("best_validated_ms", None)
        self.save(self.spec, self.op)

    def save(self, spec, op):
        (self.root / "run_spec.json").write_text(json.dumps(spec))
        self.path.write_text(json.dumps(dict(run_spec=spec, operating_point=op,
                                            baseline_tok_s=300, current_commit="winner",
                                            promotion_blocked=True)))

    def args(self, *flags):
        return _build_parser().parse_args(["start", "--model", ".", "--resume-dir", str(self.root), *flags])

    def resume(self, *flags):
        return resolve_start(self.args(*flags), self.root)

    def test_migrate_preserve_champion_and_change_only_policy(self):
        spec, policy, op = self.resume("--adaptive-repeats", "--benchmark-timeout-factor",
                                       "--adaptive-min-gain-pct", "1", "--noise-band-pct", "4")
        self.assertEqual(spec["gates"], dict(self.spec["gates"], drift_floor_pct=3.0))
        self.assertNotIn("gain_multiplier", policy)
        self.assertEqual(op["noise_band_pct"], 4)
        self.assertEqual(op["g"], 1)
        self.assertEqual(op["best_validated_ms"], drain_of(330))
        self.assertEqual(op["benchmark_timeout_factor"], 1.5)
        for key in ("baseline_windows", "champion_commit", "champion_snapshot", "champion_confirmed",
                    "baseline_ms", "input_order_digest", "entry_snapshot"):
            self.assertEqual(op[key], self.op[key])
        board = SharedOptimizationBoard(self.root, "model", "device", 16)
        self.assertTrue(board.restore_from_existing())
        board.set_operating_point(op)
        board.set_run_spec(spec)
        self.assertTrue(board.promotion_blocked)
        self.assertEqual(self.resume()[1:], (policy, board.operating_point))
        self.assertNotIn("adaptive_repeats", json.loads((self.root / "run_spec.json").read_text())["gates"])
        _, _, fixed = self.resume("--no-adaptive-repeats", "--no-benchmark-timeout")
        for key in ("adaptive_repeats", "noise_band_pct", "benchmark_timeout_factor"):
            self.assertNotIn(key, fixed)
        for key in ("g", "n_repeats", "eps", "drift_threshold"):
            self.assertEqual(fixed[key], self.op[key])

    def test_policy_file_cli_precedence_and_measured_band(self):
        path = self.root / "override.json"
        path.write_text(json.dumps({"benchmark_timeout_factor": 2, "adaptive_repeats": True,
                                    "adaptive_min_gain_pct": 0,
                                    "drift_backstop_trials": 20}))
        _, _, op = self.resume("--benchmark-policy", str(path), "--benchmark-timeout-factor", "1.2")
        self.assertEqual(op["benchmark_timeout_factor"], 1.2)
        self.assertAlmostEqual(op["noise_band_pct"], 8, places=3)
        self.assertEqual(op["drift_threshold"], self.op["drift_threshold"])
        self.assertEqual(op["benchmark_policy"]["drift_backstop_trials"], 20)
        self.assertEqual(op["benchmark_policy"]["noise_band_pct"], op["noise_band_pct"])
        self.assertEqual(op["g"], 0)

    def test_preflight_cannot_change_frozen_fields_or_write(self):
        before = self.path.read_bytes()
        other = self.root / "other.json"
        for group, field in (("operating_point", "client_concurrency"), ("workload", "isl"),
                             ("budget", "wall_minutes"), ("gates", "track_regression_cap_pct"),
                             ("gates", "gain_multiplier"), ("gates", "drift_floor_pct"),
                             ("gates", "unknown")):
            edited = copy.deepcopy(self.spec)
            edited[group][field] = 123
            other.write_text(json.dumps(edited))
            with self.subTest(field=field), self.assertRaises(RunSpecError), patch("subprocess.Popen") as popen:
                cmd_start(self.args("--run-spec", str(other), "--adaptive-repeats"))
            popen.assert_not_called()
            self.assertEqual(self.path.read_bytes(), before)
            self.assertFalse((self.root / "daemon.pid").exists())

    def test_missing_evidence_and_bad_policy_are_rejected(self):
        self.op.pop("baseline_windows")
        self.save(self.spec, self.op)
        with self.assertRaisesRegex(RunSpecError, "three valid"):
            self.resume("--adaptive-repeats")
        for flags in (("--noise-band-pct", "4"), ("--adaptive-repeats", "--noise-band-pct", "-1"),
                      ("--benchmark-timeout-factor", "nan"), ("--benchmark-timeout-factor", "0.9"),
                      ("--agent-session-spec", "other.json", "--benchmark-timeout-factor")):
            with self.subTest(flags=flags), self.assertRaises(RunSpecError):
                self.resume(*flags)
        path = self.root / "policy.json"
        path.write_text('{"client_concurrency": 12}')
        with self.assertRaisesRegex(RunSpecError, "unknown"):
            self.resume("--benchmark-policy", str(path))

    def test_cli_disable_overrides_file_and_restores_automatic_band(self):
        path = self.root / "override.json"
        path.write_text(json.dumps({"benchmark_timeout_factor": 2, "adaptive_repeats": True,
                                    "adaptive_min_gain_pct": 1, "noise_band_pct": 4}))
        spec, _, op = self.resume("--benchmark-policy", str(path))
        self.save(spec, op)
        _, policy, _ = self.resume("--benchmark-policy", str(path),
                                   "--no-adaptive-repeats", "--no-benchmark-timeout")
        self.assertEqual(policy, DEFAULT_POLICY)
        path.write_text('{"noise_band_pct": null}')
        _, _, automatic = self.resume("--benchmark-policy", str(path))
        self.assertAlmostEqual(automatic["noise_band_pct"], 8, places=3)
        self.assertEqual(automatic["g"], 1)

    def test_reenable_deadline_after_recalibration_preserves_fastest_time(self):
        from redrsi_serve.run_spec import refresh_champion_from_retest
        spec, _, op = self.resume("--benchmark-timeout-factor")
        self.save(spec, op)
        spec, _, op = self.resume("--no-benchmark-timeout")
        refresh_champion_from_retest(op, window(340))
        refresh_champion_from_retest(op, window(310))
        self.save(spec, op)
        _, _, resumed = self.resume("--benchmark-timeout-factor", "2")
        self.assertEqual(resumed["best_validated_ms"], drain_of(340))
        self.assertEqual(resumed["champion_snapshot"]["drain_ms"], drain_of(310))
        self.assertFalse(resumed["champion_confirmed"])

    def test_policy_cannot_override_frozen_thresholds(self):
        path = self.root / "policy.json"
        for key in ("gain_multiplier", "drift_floor_pct"):
            with self.subTest(key=key), self.assertRaisesRegex(RunSpecError, "unknown"):
                path.write_text(json.dumps({key: 3}))
                self.resume("--benchmark-policy", str(path))

    def test_effective_defaults_survive_changed_code_defaults(self):
        spec, policy, op = self.resume()
        self.assertEqual(policy, {
            "adaptive_repeats": False, "adaptive_min_gain_pct": 0.0, "noise_band_pct": None,
            "benchmark_timeout_factor": None, "drift_backstop_trials": 100,
        })
        self.assertEqual(op["benchmark_policy"], policy)
        self.save(spec, op)
        with patch.dict(DEFAULT_POLICY, drift_backstop_trials=999), patch.dict(
            "redrsi_serve.run_spec.DEFAULT_GATES", gain_multiplier=5.0, drift_floor_pct=9.0
        ):
            _, resumed, updated = self.resume("--benchmark-timeout-factor")
        self.assertEqual(resumed["drift_backstop_trials"], 100)
        self.assertEqual(updated["g"], 3.0)
        self.assertEqual(updated["drift_threshold"], 2.25)

    def test_explicit_old_spec_does_not_reenable_saved_options(self):
        self.spec["gates"].update(adaptive_repeats=True, adaptive_min_gain_pct=1,
                                  benchmark_timeout_factor=1.5, drift_backstop_trials=20)
        old = self.root / "original.json"
        old.write_text(json.dumps(self.spec))
        self.op.update(adaptive_repeats=True, g=1, noise_band_pct=4, benchmark_timeout_factor=1.5)
        self.save(self.spec, self.op)
        spec, policy, op = self.resume("--no-adaptive-repeats", "--no-benchmark-timeout")
        self.save(spec, op)
        _, restored, updated = self.resume("--run-spec", str(old))
        self.assertEqual(restored, policy)
        self.assertFalse(restored["adaptive_repeats"])
        self.assertIsNone(restored["benchmark_timeout_factor"])
        self.assertNotIn("adaptive_repeats", updated)
        self.assertEqual(restored["drift_backstop_trials"], 20)
        self.assertEqual(updated["g"], 3.0)

    def test_nondefault_frozen_gates_survive_toggling_adaptive(self):
        self.spec["gates"].update(gain_multiplier=4, drift_floor_pct=0)
        self.op["cv_req"] = 2
        self.save(self.spec, self.op)
        spec, _, adaptive = self.resume("--adaptive-repeats", "--adaptive-min-gain-pct", "1")
        self.assertEqual(adaptive["g"], 1)
        self.save(spec, adaptive)
        _, _, fixed = self.resume("--no-adaptive-repeats")
        self.assertAlmostEqual(fixed["g"], 4 * 2 / 10 ** 0.5, places=5)
        self.assertEqual(fixed["eps"], fixed["g"])
        for key in ("eps", "drift_threshold", "n_repeats"):
            self.assertEqual(adaptive[key], fixed[key])
