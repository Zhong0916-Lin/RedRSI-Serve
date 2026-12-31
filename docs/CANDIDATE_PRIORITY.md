# Candidate priority (shadow v1)

This is the optional candidate-ordering layer described in design §4.4.9. It
is **shadow-only** in this first implementation: it records what a
priority-aware ready queue would prefer, but the existing hot/cold tiering,
shortest-service-time choice, 60-second aging and all gates are unchanged.

Enable it with the default `--priority-mode shadow`; use `--priority-mode off`
to disable the bookkeeping. There is no active reordering mode yet. Actual
duplicate blocking and priority inheritance also remain calibration work.

## What is recorded

At each dequeue, `CentralGPUScheduler` builds a `PriorityRecord` for each
non-probe candidate in the ready set and appends a `priority_shadow` event to
`scheduler_events.jsonl`. The selected candidate's record is also attached to
its trial telemetry and `trial_record`. A record includes:

- frozen policy/objective (`MAX_THROUGHPUT`), proposal identity and lineage,
  normalized patch fingerprint, point identity, base commit/champion,
  ready-profile digest and an evidence version;
- a shrunken one-sided Wilson lower bound for historical success in the
  candidate's role/target-family stratum;
- the median realised gain among accepted attempts in that stratum (global
  accepted median as fallback);
- the scheduler's EWMA service-time estimate and the resulting
  `priority_score = success_probability_lower × gain_conditional_pct /
  max(1, cost_estimate_sec)`.

An attempt's own fingerprint is excluded from the relevant-facts digest: a
previous verdict on the same patch is not new evidence for re-review. Missing
profile evidence, history or gain leaves the score `null` and records the
missing item; it never fills the value with an Agent claim.

`would_skip` / `duplicate_of` record whether an earlier terminal attempt has
the same patch and evidence version. These are observations only: the current
shadow path never blocks a request. Older attempts without a stored priority
record cannot establish the evidence epoch and are left unclassified.
The pre-existing exact-fingerprint duplicate gate is intentionally unchanged
in this first slice; it is global and not evidence-version aware.

## Deliberate limits of v1

- The probability estimate is a first empirical shrinkage model. It records
  its method and sample counts; it is not a calibrated proof.
- Candidate gain is the realised accepted median for the stratum/global pool.
  Candidate-specific counterfactual forecasts are not available yet.
- Shadow ranks only cover unaged hot candidates. Probe, cold and aged entries
  keep their existing paths.
- Repair lineage fields are assigned at proposal/pre-repair time and carried
  in the offset logs, but inheritance of computed order is not applied yet.
- The `active` policy, exploration quota and actual evidence-version
  duplicate blocking require shadow calibration and are intentionally left
  out of this version.

These limits are recorded in each record (`shadow_only`, `missing_fields`,
`success_estimator`, `gain_source`) so a future calibration does not have to
guess which evidence the score used.
