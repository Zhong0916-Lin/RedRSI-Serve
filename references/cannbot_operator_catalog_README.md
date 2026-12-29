# CANNBot operator / communication reference catalog

`cannbot_operator_catalog.json` is a curated **source-path catalog** for Ascend
operator and communication specialists. It does not copy CANNBot text into this
repository. At run time `redrsi_serve.cannbot_reference` reads bounded verbatim
excerpts from a local, read-only CANNBot checkout and records source path,
file SHA-256, source commit, line range and platform metadata.

## Use

Pass a directory that contains `cannbot-knowledge/` and `cannbot-skills/`
(or point directly at either checkout):

```bash
./redrsi-serve start ... \
  --cannbot-reference-root /path/to/cannbot-root
# or export REDRSI_CANNBOT_REFERENCE_ROOT=/path/to/cannbot-root
```

Only `accelerator_profile.vendor == "ascend"` is eligible. The operator and
communication roles `kernel_attn`, `kernel_moe`, `kernel_norm`, `comm_compile`,
`model_layer`, `pd_kv_transport` (and a small global set for
`global_coordinator`) receive up to three entries per round. The result is stored
in `runtime_overview["cannbot_references"]` in `evidence_pack.json` as
`advisory_only` context, not as current profile evidence, and has no effect on
gate decisions.

## Rebuild the catalog from local CANNBot checkouts

The catalog pins the file hashes of the curated CANNBot cards. If the local
CANNBot checkout changes, entries whose hash no longer matches are skipped.
Rebuild after reviewing the change:

```bash
CANNBOT_HOME=/path/to/parent-of-cannbot-repos \
  python3 scripts/build_cannbot_operator_catalog.py
```

The builder records the current `cannbot-knowledge` and `cannbot-skills` Git
commit IDs plus the SHA-256 of each selected source file. It does not copy the
source text. Selected paths cover tiling/memory, attention, MoE, MC2/HCCL,
communication timing, and the relevant CANNBot skill procedures; the knowledge
content itself remains owned by its CANNBot source under its own license.
