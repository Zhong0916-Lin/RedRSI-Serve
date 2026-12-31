"""Controller-owned benchmark policy. Only applied at start or between runs."""
from __future__ import annotations

import argparse
import copy
import json
import statistics
from pathlib import Path

from .run_spec import DEFAULT_GATES, RunSpecError, _int, _num, derive_noise_gates

DEFAULT_POLICY = {
    "adaptive_repeats": False,
    "adaptive_min_gain_pct": 0.0,
    "noise_band_pct": None,  # Resolve from the baseline when adaptive repeats are enabled.
    "benchmark_timeout_factor": None,
    "drift_backstop_trials": 100,
}
POLICY_KEYS = frozenset(DEFAULT_POLICY)


def add_policy_arguments(parser):
    parser.add_argument("--benchmark-policy", help="JSON file with benchmark policy overrides")
    parser.add_argument("--adaptive-repeats", action=argparse.BooleanOptionalAction, default=None,
                        help="Decide after 1-3 windows using noise and vote agreement")
    parser.add_argument("--adaptive-min-gain-pct", type=float, help="Adaptive vote threshold in percent")
    parser.add_argument("--noise-band-pct", type=float, help="Fixed adaptive band in percent (default: measured)")
    timeout = parser.add_mutually_exclusive_group()
    timeout.add_argument("--benchmark-timeout-factor", type=float, nargs="?", const=1.5,
                         help="Limit a candidate window to a multiple of the best validated duration")
    timeout.add_argument("--no-benchmark-timeout", action="store_true", help="Disable the candidate deadline")


def split_spec(spec):
    """Only migrate named legacy fields. All other gates and unknown fields stay frozen."""
    if spec is None:
        return None, {}
    clean = copy.deepcopy(spec)
    gates = clean.get("gates") or {}
    policy = {k: gates.pop(k) for k in POLICY_KEYS if k in gates}
    # Persist resolved thresholds so changed code defaults cannot move an existing gate.
    for key in ("gain_multiplier", "drift_floor_pct"):
        gates.setdefault(key, DEFAULT_GATES[key])
    clean["gates"] = gates
    return clean, policy


def validate_policy(policy):
    if not isinstance(policy, dict):
        raise RunSpecError("benchmark policy must be a JSON object")
    unknown = policy.keys() - POLICY_KEYS
    if unknown:
        raise RunSpecError(f"unknown benchmark policy keys: {sorted(unknown)}")
    if type(policy.get("adaptive_repeats", False)) is not bool:
        raise RunSpecError("adaptive_repeats must be a boolean")
    if "adaptive_min_gain_pct" in policy:
        _num(policy["adaptive_min_gain_pct"], "adaptive_min_gain_pct", minimum=0.0)
    if policy.get("noise_band_pct") is not None:
        _num(policy["noise_band_pct"], "noise_band_pct", minimum=0.0)
    if "drift_backstop_trials" in policy:
        _int(policy["drift_backstop_trials"], "drift_backstop_trials", minimum=1)
    if policy.get("benchmark_timeout_factor") is not None:
        _num(policy["benchmark_timeout_factor"], "benchmark_timeout_factor", minimum=1.0)
    if not policy.get("adaptive_repeats") and (
        policy.get("adaptive_min_gain_pct") or policy.get("noise_band_pct") is not None
    ):
        raise RunSpecError("adaptive_min_gain_pct and noise_band_pct require adaptive_repeats")


def resolve_policy(args, spec, previous):
    overrides = {}
    if getattr(args, "benchmark_policy", None):
        try:
            overrides = json.loads(Path(args.benchmark_policy).read_text(encoding="utf-8"))
        except (ValueError, OSError) as exc:
            raise RunSpecError(f"Cannot read benchmark policy: {exc}") from exc
        if not isinstance(overrides, dict):
            raise RunSpecError("benchmark policy must be a JSON object")
    if getattr(args, "adaptive_repeats", None) is False:
        overrides.pop("adaptive_min_gain_pct", None)
        overrides.pop("noise_band_pct", None)
    overrides.update({k: getattr(args, k) for k in POLICY_KEYS if getattr(args, k, None) is not None})
    if getattr(args, "no_benchmark_timeout", False):
        overrides["benchmark_timeout_factor"] = None
    if spec is None and (overrides or getattr(args, "benchmark_policy", None)):
        raise RunSpecError("benchmark policy requires --run-spec")
    if spec is None:
        return {}
    policy = {**DEFAULT_POLICY, **previous}
    if overrides.get("adaptive_repeats") is False:
        policy.update(adaptive_min_gain_pct=0.0, noise_band_pct=None)
    policy.update(overrides)
    validate_policy(policy)
    if (policy.get("adaptive_repeats") or policy.get("benchmark_timeout_factor")) and getattr(args, "agent_session_spec", ""):
        raise RunSpecError("benchmark policy requires the closed-loop request collector")
    return policy


def apply_policy(op, policy, *, frozen_gates, drains=None):
    """Refresh derived settings using the original baseline. Keep the current champion."""
    validate_policy(policy)
    policy = {**DEFAULT_POLICY, **policy}
    gates = derive_noise_gates(
        cv_req_pct=op.get("cv_req"), cv_run_pct=op.get("cv_run"),
        n_requests=op["requests"], gates=frozen_gates,
    )
    for key in ("cv_eff", "g", "eps", "n_repeats", "drift_threshold"):
        op[key] = gates[key]
    if drains is not None and not op.get("baseline_windows"):
        op["baseline_run_drains_ms"] = list(drains)
    for key in ("adaptive_repeats", "noise_band_pct", "benchmark_timeout_factor"):
        op.pop(key, None)
    if policy.get("adaptive_repeats"):
        if drains is None:
            drains = op.get("baseline_run_drains_ms")
        if drains is None:
            windows = op.get("baseline_windows") or []
            drains = [w.get("latency_ms") if isinstance(w, dict) else None for w in windows]
        if len(drains) != 3:
            raise RunSpecError("adaptive repeats require three valid baseline durations")
        for t in drains:
            _num(t, "baseline duration", minimum=0.0, allow_zero=False)
        if policy["noise_band_pct"] is None:
            center = statistics.median(drains)
            policy["noise_band_pct"] = max(abs(center / t - 1) for t in drains) * 100
        op["adaptive_repeats"] = True
        op["noise_band_pct"] = policy["noise_band_pct"]
        op["g"] = policy["adaptive_min_gain_pct"]
    if policy.get("benchmark_timeout_factor") is not None:
        op["benchmark_timeout_factor"] = policy["benchmark_timeout_factor"]
        best = [op["baseline_ms"]]
        if "best_validated_ms" in op:
            best.append(op["best_validated_ms"])
        current = (op.get("champion_snapshot") or {}).get("drain_ms")
        if current is not None and op.get("champion_all_feasible"):
            best.append(current)
        op["best_validated_ms"] = min(_num(t, "validated duration", minimum=0.0, allow_zero=False) for t in best)
    op["benchmark_policy"] = dict(policy)


def resolve_start(args, run_dir):
    """Read and validate the entire change before a controller touches the board."""
    from .run_spec import load_run_spec, validate_run_spec

    path = Path(args.run_spec) if args.run_spec else None
    if not args.resume_dir:
        spec, initial = split_spec(load_run_spec(path) if path else None)
        return spec, resolve_policy(args, spec, initial), None

    try:
        checkpoint = json.loads((run_dir / "shared_board.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RunSpecError(f"Cannot read resume checkpoint: {exc}") from exc
    if not isinstance(checkpoint, dict):
        raise RunSpecError("Invalid resume checkpoint")
    original = checkpoint.get("run_spec")
    if original is not None:
        validate_run_spec(original)
    saved, legacy = split_spec(original)
    source = path or run_dir / "run_spec.json"
    raw = load_run_spec(source) if path or source.is_file() else None
    spec, _ = split_spec(raw)
    if saved != spec:
        raise RunSpecError("Resume cannot change the frozen RunSpec; start a new stage instead.")
    if saved is None:
        return None, resolve_policy(args, None, {}), None

    op = checkpoint.get("operating_point")
    if not isinstance(op, dict) or not op.get("requests") or not checkpoint.get("baseline_tok_s"):
        raise RunSpecError("Restored RunSpec has no locked baseline and operating point")
    # A re-supplied legacy spec proves contract compatibility only. It must
    # never turn on features the user explicitly disabled on an earlier resume.
    previous = {**DEFAULT_POLICY, **op.get("benchmark_policy", legacy)}
    if previous["adaptive_repeats"] and previous["noise_band_pct"] is None:
        previous["noise_band_pct"] = op.get("noise_band_pct")
    policy = resolve_policy(args, spec, previous)
    if policy != previous:
        apply_policy(op, policy, frozen_gates=spec["gates"])
    else:
        op["benchmark_policy"] = dict(policy)
    return spec, op["benchmark_policy"], op
