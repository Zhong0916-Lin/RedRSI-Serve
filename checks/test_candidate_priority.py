"""CPU checks for the design §4.4.9 shadow candidate-priority policy."""

import types
import unittest
from unittest.mock import Mock

from redrsi_serve.candidate_priority import (
    build_priority_record,
    evidence_version_for,
    point_key,
    rank_shadow_records,
    wilson_lower,
)
from redrsi_serve.governance.contracts import PatchRequest
from redrsi_serve.orchestration.scheduler import CentralGPUScheduler


def _attempt(seq, role, scope, accepted, speedup, status=None, trial=None, fp=""):
    return types.SimpleNamespace(
        seq_id=seq, role=role, target_scope=scope, accepted=accepted,
        speedup_pct=speedup, status=status or ("MEASURED" if accepted else "MEASURED"),
        decision="ADOPT" if accepted else "REJECT", trial_id=trial or f"t{seq}",
        apply_mode="hot_sched", fingerprint=fp,
    )


def _board():
    op = {
        "client_concurrency": 2, "requests": 10, "serving_width": 16,
        "admission_per_replica": 2, "expected_isl": 3, "expected_osl": 2048,
        "cache_policy": "no_cache", "input_order_digest": "d0",
        "input_group": "3", "traffic_mode": "closed_loop", "schedule_id": "online-c2",
        "champion_commit": "base",
        "champion_snapshot": {"drain_ms": 1000.0, "p50_ttft_ms": 1.0, "avg_tpot_ms": 1.0},
    }
    profile = {
        "profile_basis": "full_shape", "source_commit": "base",
        "capture_status": "device_events_available", "stage_waterfall": {"profile_basis": "full_shape"},
        "profile_input_tokens": [3, 3], "profile_output_tokens": 2048,
        "profile_requests": 2, "hotspots": [],
    }
    return types.SimpleNamespace(
        operating_point=op, current_commit="base", profiler_report=profile,
        accepted_ledger=[
            _attempt(1, "kernel_norm", "layernorm.py::A", True, 10.0),
            _attempt(3, "kernel_norm", "layernorm.py::C", True, 20.0),
        ],
        rejected_ledger=[
            _attempt(2, "kernel_norm", "layernorm.py::B", False, -1.0),
            _attempt(4, "schedule", "scheduler.py::batch", False, -1.0),
        ],
        reserve_ledger=[], invalid_ledger=[], isolated_ledger=[],
    )


class CandidatePriorityTests(unittest.TestCase):
    def test_wilson_lower_is_conservative(self):
        self.assertEqual(wilson_lower(0, 0), 0.0)
        self.assertLess(wilson_lower(4, 4), 1.0)
        self.assertLess(wilson_lower(4, 4), 0.9)
        self.assertEqual(wilson_lower(0, 4), 0.0)

    def test_point_key_tracks_frozen_workload_inputs(self):
        op = _board().operating_point
        base = point_key(op)
        changed = dict(op, client_concurrency=3)
        self.assertNotEqual(base, point_key(changed))
        changed = dict(op, input_order_digest="other")
        self.assertNotEqual(base, point_key(changed))
        changed = dict(op, cache_policy="prefix_cache")
        self.assertNotEqual(base, point_key(changed))
        changed = dict(op, unrelated_marker=123)
        self.assertEqual(base, point_key(changed))

    def test_priority_record_uses_survival_rate_and_real_gain(self):
        board = _board()
        request = PatchRequest("prop-1", "agent_kernel_norm", "kernel_norm",
                               "layernorm.py::D", "hypothesis", proposal_id="prop-1")
        record = build_priority_record(request, board, 10.0)
        self.assertEqual(record["objective_mode"], "MAX_THROUGHPUT")
        self.assertEqual(record["success_sample_n"], 3)  # kernel_norm stratum only
        self.assertEqual(record["success_sample_successes"], 2)
        self.assertLess(record["success_probability_lower"],
                        record["success_probability_point"])
        self.assertEqual(record["gain_conditional_pct"], 15.0)  # median(10,20)
        self.assertEqual(record["gain_source"], "stratum_accepted_median")
        expected = (record["success_probability_lower"] * 15.0 / 10.0)
        self.assertAlmostEqual(record["priority_score"], round(expected, 6))
        self.assertTrue(record["profile_evidence_ready"])
        self.assertEqual(record["evidence_refs"][0]["kind"], "profile")

    def test_missing_evidence_or_history_leaves_score_empty(self):
        board = _board()
        request = PatchRequest("prop-1", "a", "kernel_norm", "layernorm.py::D", "h")
        board.profiler_report = dict(board.profiler_report, capture_status="no_device_events")
        record = build_priority_record(request, board, 5.0)
        self.assertIsNone(record["priority_score"])
        self.assertIn("profile_evidence", record["missing_fields"])

        empty = _board()
        empty.accepted_ledger = []
        empty.rejected_ledger = []
        empty.profiler_report = dict(empty.profiler_report)
        record = build_priority_record(request, empty, 5.0)
        self.assertIsNone(record["gain_conditional_pct"])
        self.assertIsNone(record["priority_score"])

    def test_evidence_version_ignores_own_outcome_and_changes_with_profile(self):
        board = _board()
        request = PatchRequest("prop-1", "a", "kernel_norm", "layernorm.py::D", "h")
        own_fp = request.normalized_fingerprint()
        before = evidence_version_for(board, request)["evidence_version"]
        board.rejected_ledger.append(
            _attempt(5, "kernel_norm", "layernorm.py::D", False, -1.0, fp=own_fp))
        after = evidence_version_for(board, request)["evidence_version"]
        self.assertEqual(before, after)  # its own failed outcome is not new evidence
        board.profiler_report = dict(board.profiler_report,
                                     profile_input_tokens=[3, 3, 3])
        changed = evidence_version_for(board, request)["evidence_version"]
        self.assertNotEqual(before, changed)

    def test_shadow_duplicate_keeps_evidence_epoch(self):
        board = _board()
        request = PatchRequest("prop-1", "a", "kernel_norm", "layernorm.py::D", "h")
        before = build_priority_record(request, board, 10.0)
        attempt = _attempt(5, "kernel_norm", "layernorm.py::D", False, -1.0,
                           fp=request.normalized_fingerprint())
        attempt.eval_telemetry = {"priority_record": before}
        board.rejected_ledger.append(attempt)
        after = build_priority_record(request, board, 10.0)
        self.assertEqual(before["evidence_version"], after["evidence_version"])
        self.assertTrue(after["would_skip"])
        self.assertEqual(after["duplicate_of"], "t5")

    def test_shadow_rank_boundaries(self):
        records = [
            {"eligible_for_shadow": True, "priority_score": 2.0, "cost_estimate_sec": 10.0,
             "queue_seq": 2, "proposal_id": "a"},
            {"eligible_for_shadow": True, "priority_score": None, "cost_estimate_sec": 1.0,
             "queue_seq": 1, "proposal_id": "b"},
            {"eligible_for_shadow": True, "priority_score": 2.0, "cost_estimate_sec": 3.0,
             "queue_seq": 3, "proposal_id": "c"},
            {"eligible_for_shadow": False, "priority_score": 99.0, "cost_estimate_sec": 1.0,
             "queue_seq": 4, "proposal_id": "d"},
        ]
        ranked = rank_shadow_records(records)
        self.assertEqual([r["proposal_id"] for r in ranked], ["c", "a", "b"])
        self.assertEqual([r["shadow_rank"] for r in ranked], [1, 2, 3])
        self.assertNotIn("shadow_rank", records[3])

    def test_scheduler_shadow_hook_never_changes_choice(self):
        board = _board()
        scheduler = CentralGPUScheduler.__new__(CentralGPUScheduler)
        scheduler.priority_mode = "shadow"
        scheduler.board = board
        scheduler._estimated_seconds = lambda item: 10.0
        scheduler._scheduler_error = ""
        scheduler._event = Mock()
        req = PatchRequest("prop-2", "a", "kernel_norm", "layernorm.py::D", "h")
        chosen = types.SimpleNamespace(req=req, kind="candidate", priority=0,
                                       seq=7, queued_at=1.0)
        other = types.SimpleNamespace(req=PatchRequest(
            "prop-3", "a", "kernel_norm", "layernorm.py::E", "h"),
            kind="candidate", priority=0, seq=8, queued_at=1.0)
        scheduler._observe_priority_shadow([other, chosen], chosen, 1.0)
        self.assertTrue(chosen.priority_record["actual_choice"])
        args = scheduler._event.call_args.kwargs
        self.assertEqual(args["actual_choice_req_id"], "prop-2")
        self.assertIn("candidates", args)


if __name__ == "__main__":
    unittest.main()
