"""Shadow candidate priority policy for design §4.4.9 (v1.21).

This module is deliberately pure and side-effect free.  The scheduler calls it
only to record what a priority-aware queue would prefer; it never creates or
changes a verdict.  The first implementation is shadow-only: scoring uses
historical attempt outcomes and the current frozen operating point, never an
Agent's self-reported gain.

Known first-version limits are recorded in every PriorityRecord (for example
``success_estimator``): evidence strength is represented by the ready-profile
reference and the historical stratum, not by a separately calibrated
probability model.  Active scheduling and actual duplicate blocking are left
for the calibration phase described in the design.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
from typing import Any, Dict, List, Mapping, Optional, Sequence


PRIORITY_POLICY_VERSION = "priority-v1-shadow"
PRIORITY_OBJECTIVE = "MAX_THROUGHPUT"
PRIORITY_MODES = ("off", "shadow")
WILSON_Z = 1.645
PRIOR_STRENGTH = 4.0

_POINT_FIELDS = (
    "client_concurrency", "requests", "serving_width",
    "admission_per_replica", "expected_serving_width",
    "expected_isl", "expected_osl", "cache_policy",
    "input_order_digest", "input_group", "traffic_mode", "schedule_id",
)
_PROFILE_FIELDS = (
    "source_commit", "profile_basis", "profile_input_tokens",
    "profile_output_tokens", "profile_requests", "profile_workload_scope",
    "stage_waterfall", "hotspots", "live_python_hotpaths",
    "workload_observation", "capture_status",
)
_LEDGERS = (
    "accepted_ledger", "rejected_ledger", "reserve_ledger",
    "invalid_ledger", "isolated_ledger",
)


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def canonical_json(value: Any) -> str:
    """Stable JSON representation used by all evidence/priority digests."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def point_key(operating_point: Optional[Mapping[str, Any]]) -> str:
    """Identity of the frozen work point/load/timing and cache contract."""
    op = operating_point or {}
    return digest({key: _get(op, key) for key in _POINT_FIELDS})


def profile_evidence_ready(profiler_report: Optional[Mapping[str, Any]],
                           current_commit: str) -> bool:
    """Mirror the board's readiness predicate without trusting a stale profile."""
    profile = profiler_report or {}
    waterfall = profile.get("stage_waterfall") or {}
    return bool(
        profile.get("profile_basis") == "full_shape"
        and not profile.get("profile_error")
        and profile.get("capture_status") != "no_device_events"
        and not profile.get("profile_stop_error")
        and not profile.get("profile_export_error")
        and not waterfall.get("profile_error")
        and profile.get("source_commit")
        and str(profile.get("source_commit")) == str(current_commit)
    )


def profile_digest(profiler_report: Optional[Mapping[str, Any]]) -> str:
    """Digest only the stable, readable profile facts (no wall-clock fields)."""
    profile = profiler_report or {}
    return digest({key: profile.get(key) for key in _PROFILE_FIELDS if key in profile})


def champion_identity(operating_point: Optional[Mapping[str, Any]]) -> str:
    """Identity of the reference champion used for the conditional-gain target."""
    op = operating_point or {}
    return digest({
        "commit": _get(op, "champion_commit"),
        "snapshot": _get(op, "champion_snapshot") or {},
    })


def semantic_key_for(request: Any) -> str:
    value = _get(request, "semantic_key", "")
    if value:
        return str(value)
    fn = _get(request, "normalized_fingerprint", None)
    if callable(fn):
        try:
            return str(fn() or "")
        except Exception:
            return ""
    return ""


def target_family(target_scope: Any) -> str:
    """Coarse candidate family used for small-sample historical smoothing."""
    scope = str(target_scope or "").strip()
    left = scope.split("::", 1)[0]
    if "/" in left:
        left = left.rsplit("/", 1)[-1]
    return left or "unknown"


def candidate_stratum(role: str, target_scope: str) -> str:
    return f"{str(role or '')}|{target_family(target_scope)}"


def all_attempts(board: Any) -> List[Any]:
    """Ledger observations visible before the next decision (no future data)."""
    records: List[Any] = []
    for name in _LEDGERS:
        records.extend(list(_get(board, name, []) or []))
    return records


def _success_observation(record: Any) -> bool:
    return bool(_get(record, "accepted", False))


def _accepted_gains(records: Sequence[Any]) -> List[float]:
    gains: List[float] = []
    for record in records:
        if not _success_observation(record):
            continue
        value = _number(_get(record, "speedup_pct"))
        if value is not None:
            gains.append(value)
    return gains


def wilson_lower(successes: float, n: float, z: float = WILSON_Z) -> float:
    """One-sided Wilson lower bound (conservative, not an unbiased estimate)."""
    if n <= 0:
        return 0.0
    p = min(1.0, max(0.0, successes / n))
    denom = 1.0 + z * z / n
    centre = p + z * z / (2.0 * n)
    spread = z * math.sqrt(max(0.0, p * (1.0 - p) / n + z * z / (4.0 * n * n)))
    return max(0.0, (centre - spread) / denom)


def success_probability(records: Sequence[Any], stratum: str) -> Dict[str, Any]:
    """Shrunken binomial estimate for P(S | current evidence).

    The prior is the all-attempt success rate; the stratum is shrunk toward it
    with ``PRIOR_STRENGTH`` pseudo observations.  The reported ranking input is
    the one-sided Wilson lower bound, never the point estimate.
    """
    total = len(records)
    global_successes = sum(1 for r in records if _success_observation(r))
    global_rate = (global_successes + 1.0) / (total + 2.0)
    matched = [r for r in records
               if candidate_stratum(str(_get(r, "role", "")),
                                    str(_get(r, "target_scope", ""))) == stratum]
    n = len(matched)
    successes = sum(1 for r in matched if _success_observation(r))
    effective_successes = successes + PRIOR_STRENGTH * global_rate
    effective_n = n + PRIOR_STRENGTH
    point = effective_successes / effective_n
    return {
        "success_sample_n": n,
        "success_sample_successes": successes,
        "success_probability_point": round(point, 6),
        "success_probability_lower": round(wilson_lower(effective_successes, effective_n), 6),
        "success_estimator": (
            f"wilson-lower(z={WILSON_Z}) over role/target-family stratum; "
            f"Laplace-global prior strength={PRIOR_STRENGTH}; "
            f"global_successes={global_successes}; global_attempts={total}"
        ),
    }


def conditional_gain(records: Sequence[Any], stratum: str) -> Dict[str, Any]:
    """Empirical E[G | accepted, current stratum], with a global fallback.

    The first shadow version has no candidate-specific counterfactual forecast;
    it deliberately uses only realised accepted end-to-end gains.  A missing
    estimate is recorded as null instead of treating a hypothesis as truth.
    """
    matched = [r for r in records
               if candidate_stratum(str(_get(r, "role", "")),
                                    str(_get(r, "target_scope", ""))) == stratum]
    matched_gains = _accepted_gains(matched)
    all_gains = _accepted_gains(records)
    if matched_gains:
        value = float(statistics.median(matched_gains))
        source = "stratum_accepted_median"
        sample_n = len(matched_gains)
    elif all_gains:
        value = float(statistics.median(all_gains))
        source = "global_accepted_median"
        sample_n = len(all_gains)
    else:
        value = None
        source = "missing_no_accepted_gain"
        sample_n = 0
    return {
        "gain_conditional_pct": round(value, 6) if value is not None else None,
        "gain_basis": "CONDITIONAL_PERCENT",
        "gain_source": source,
        "gain_sample_n": sample_n,
    }


def relevant_facts_digest(records: Sequence[Any], stratum: str,
                          semantic_key: str = "") -> str:
    """Digest of current-stratum facts, excluding the candidate's own outcome.

    Attempts sharing this candidate's semantic identity are not new evidence
    for a re-review of the same candidate; rotate them out of the fact digest.
    """
    facts = []
    for record in records:
        if candidate_stratum(str(_get(record, "role", "")),
                             str(_get(record, "target_scope", ""))) != stratum:
            continue
        if semantic_key and str(_get(record, "fingerprint", "")) == semantic_key:
            continue
        facts.append({
            "seq": _get(record, "seq_id"),
            "trial": _get(record, "trial_id"),
            "status": _get(record, "status"),
            "decision": _get(record, "decision"),
            "accepted": _success_observation(record),
            "speedup_pct": _get(record, "speedup_pct"),
            "apply_mode": _get(record, "apply_mode"),
        })
    facts.sort(key=lambda x: (str(x.get("seq")), str(x.get("trial"))))
    return digest({"stratum": stratum, "facts": facts})


def evidence_version_for(board: Any, request: Any) -> Dict[str, Any]:
    op = getattr(board, "operating_point", None) or {}
    current_commit = str(getattr(board, "current_commit", "") or "")
    profile = getattr(board, "profiler_report", None) or {}
    ready = profile_evidence_ready(profile, current_commit)
    pk = point_key(op)
    rg = profile_digest(profile) if ready else ""
    strat = candidate_stratum(str(_get(request, "role", "")),
                              str(_get(request, "target_scope", "")))
    relevant = relevant_facts_digest(all_attempts(board), strat,
                                     semantic_key_for(request))
    version = digest({
        "base_commit": current_commit,
        "base_champion": champion_identity(op),
        "point_key": pk,
        "ready_profile_digest": rg,
        "relevant_facts_digest": relevant,
    })
    return {
        "point_key": pk,
        "base_commit": current_commit,
        "base_champion": champion_identity(op),
        "ready_profile_digest": rg,
        "relevant_facts_digest": relevant,
        "evidence_version": version,
        "profile_evidence_ready": ready,
    }


def shadow_duplicate(board: Any, request: Any, evidence_version: str) -> Optional[Dict[str, Any]]:
    """Return a prior same-patch terminal attempt in this evidence epoch, if known.

    This only records what an evidence-version-aware duplicate check would skip.
    It never blocks the request; actual blocking is calibration work.
    """
    semantic = semantic_key_for(request)
    if not semantic or not evidence_version:
        return None
    for record in all_attempts(board):
        telemetry = _get(record, "eval_telemetry", {}) or {}
        prior = _get(telemetry, "priority_record", {}) if isinstance(telemetry, Mapping) else {}
        if not isinstance(prior, Mapping):
            prior = _get(telemetry, "trial_record", {}) or {}
            prior = _get(prior, "priority_record", {}) if isinstance(prior, Mapping) else {}
        if not isinstance(prior, Mapping) or not prior:
            continue
        same_evidence = prior.get("evidence_version") == evidence_version
        same_patch = (str(_get(record, "fingerprint", "")) == semantic
                      or prior.get("semantic_key") == semantic)
        if same_evidence and same_patch:
            return {
                "duplicate_of": str(_get(record, "trial_id", "") or _get(record, "seq_id", "")),
                "duplicate_evidence_version": evidence_version,
            }
    return None


def build_priority_record(request: Any, board: Any, cost_estimate_sec: float) -> Dict[str, Any]:
    """Return a complete, program-generated PriorityRecord for shadow use."""
    records = all_attempts(board)
    op = getattr(board, "operating_point", None) or {}
    role = str(_get(request, "role", "") or "")
    target_scope = str(_get(request, "target_scope", "") or "")
    stratum = candidate_stratum(role, target_scope)
    evidence = evidence_version_for(board, request)
    probability = success_probability(records, stratum)
    gain = conditional_gain(records, stratum)
    cost = _number(cost_estimate_sec)
    if cost is None or cost <= 0:
        cost = None
    evidence_refs = []
    if evidence["profile_evidence_ready"]:
        evidence_refs.append({
            "kind": "profile", "source_commit": evidence["base_commit"],
            "digest": evidence["ready_profile_digest"],
        })
    score = None
    if (evidence["profile_evidence_ready"] and cost is not None
            and gain["gain_conditional_pct"] is not None):
        score = (probability["success_probability_lower"]
                 * gain["gain_conditional_pct"] / max(1.0, cost))
    semantic = semantic_key_for(request)
    duplicate = shadow_duplicate(board, request, evidence["evidence_version"])
    return {
        "policy_version": PRIORITY_POLICY_VERSION,
        "objective_mode": PRIORITY_OBJECTIVE,
        "proposal_id": str(_get(request, "proposal_id", "") or _get(request, "req_id", "") or ""),
        "parent_proposal_id": str(_get(request, "parent_proposal_id", "") or ""),
        "root_proposal_id": str(_get(request, "root_proposal_id", "") or ""),
        "origin": str(_get(request, "origin", "new") or "new"),
        "repair_count": int(_get(request, "repair_count", 0) or 0),
        "semantic_key": semantic,
        "change_digest": semantic,
        "stratum": stratum,
        "evidence_version": evidence["evidence_version"],
        "evidence_refs": evidence_refs,
        **{k: evidence[k] for k in (
            "point_key", "base_commit", "base_champion", "ready_profile_digest",
            "relevant_facts_digest", "profile_evidence_ready")},
        **probability,
        **gain,
        "cost_estimate_sec": round(cost, 3) if cost is not None else None,
        "cost_source": "scheduler_service_costs_ewma",
        "priority_score": round(score, 6) if score is not None else None,
        "missing_fields": [
            name for name, ok in (
                ("profile_evidence", evidence["profile_evidence_ready"]),
                ("cost_estimate_sec", cost is not None),
                ("gain_conditional_pct", gain["gain_conditional_pct"] is not None),
            ) if not ok
        ],
        "would_skip": duplicate is not None,
        "duplicate_of": (duplicate or {}).get("duplicate_of", ""),
        "shadow_only": True,
    }


def rank_shadow_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Assign deterministic shadow ranks to already-eligible hot records.

    This is only a simulation.  Missing score/cost stay behind complete
    records, then original order wins ties.  No active scheduler path uses
    this ordering.
    """
    eligible = [r for r in records if r.get("eligible_for_shadow")]
    def key(record: Dict[str, Any]):
        score = record.get("priority_score")
        cost = record.get("cost_estimate_sec")
        return (score is None, -(score or 0.0), cost is None, cost or 0.0,
                int(record.get("queue_seq") or 0))
    ranked = sorted(eligible, key=key)
    for index, record in enumerate(ranked, 1):
        record["shadow_rank"] = index
    return ranked
