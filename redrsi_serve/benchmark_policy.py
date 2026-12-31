"""Controller-owned benchmark policy. Only applied at start or between runs."""
from __future__ import annotations

import argparse
import copy
import json
import statistics
from pathlib import Path

from .run_spec import RunSpecError, _int, _num, derive_noise_gates

POLICY_KEYS = frozenset({
    "adaptive_repeats", "adaptive_min_gain_pct", "noise_band_pct",
    "benchmark_timeout_factor", "gain_multiplier", "drift_floor_pct",
    "drift_backstop_trials",
})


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
    if clean.get("gates") == {}:
        clean.pop("gates", None)
    return clean, policy


def validate_policy(policy):
    if not isinstance(policy, dict):
        raise RunSpecError("benchmark policy must be a JSON object")
    unknown = policy.keys() - POLICY_KEYS
    if unknown:
        raise RunSpecError(f"unknown benchmark policy keys: {sorted(unknown)}")
    if type(policy.get("adaptive_repeats", False)) is not bool:
        raise RunSpecError("adaptive_repeats must be a boolean")
    for key in ("adaptive_min_gain_pct", "noise_band_pct", "drift_floor_pct"):
        if key in policy:
            _num(policy[key], key, minimum=0.0)
    if "gain_multiplier" in policy:
        _num(policy["gain_multiplier"], "gain_multiplier", minimum=0.0, allow_zero=False)
    if "drift_backstop_trials" in policy:
        _int(policy["drift_backstop_trials"], "drift_backstop_trials", minimum=1)
    if "benchmark_timeout_factor" in policy:
        _num(policy["benchmark_timeout_factor"], "benchmark_timeout_factor", minimum=1.0)
    if not policy.get("adaptive_repeats") and policy.keys() & {"adaptive_min_gain_pct", "noise_band_pct"}:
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
    policy = dict(previous)
    if overrides.get("adaptive_repeats") is False:
        policy.pop("adaptive_min_gain_pct", None)
        policy.pop("noise_band_pct", None)
    for k, v in overrides.items():
        if v is None and k in ("benchmark_timeout_factor", "noise_band_pct"):
            policy.pop(k, None)
        else:
            policy[k] = v
    validate_policy(policy)
    if (policy.get("adaptive_repeats") or policy.get("benchmark_timeout_factor")) and getattr(args, "agent_session_spec", ""):
        raise RunSpecError("benchmark policy requires the closed-loop request collector")
    return policy


def apply_policy(op, policy, *, drains=None):
    """Refresh derived settings using the original baseline. Keep the current champion."""
    validate_policy(policy)
    gates = derive_noise_gates(
        cv_req_pct=op.get("cv_req"), cv_run_pct=op.get("cv_run"),
        n_requests=op["requests"], gates=policy,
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
        center = statistics.median(drains)
        measured = max(abs(center / t - 1) for t in drains) * 100
        op["adaptive_repeats"] = True
        op["noise_band_pct"] = policy.get("noise_band_pct", measured)
        op["g"] = policy.get("adaptive_min_gain_pct", 0.0)
    if "benchmark_timeout_factor" in policy:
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
    spec, supplied = split_spec(raw)
    if saved != spec:
        raise RunSpecError("Resume cannot change the frozen RunSpec; start a new stage instead.")
    if saved is None:
        return None, resolve_policy(args, None, {}), None

    op = checkpoint.get("operating_point")
    if not isinstance(op, dict) or not op.get("requests") or not checkpoint.get("baseline_tok_s"):
        raise RunSpecError("Restored RunSpec has no locked baseline and operating point")
    previous = op.get("benchmark_policy", legacy)
    # Only an explicitly supplied legacy file can override saved preferences.
    base = {**previous, **supplied} if path else previous
    policy = resolve_policy(args, spec, base)
    if policy != previous:
        apply_policy(op, policy)
    else:
        op["benchmark_policy"] = dict(policy)
    return spec, policy, op
