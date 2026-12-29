import hashlib, json, os, pathlib, subprocess
root=pathlib.Path(os.environ.get("CANNBOT_HOME", pathlib.Path(__file__).resolve().parents[1].parent)).expanduser()
kb=root/'cannbot-knowledge'; sk=root/'cannbot-skills'
out_path=pathlib.Path(__file__).resolve().parents[1]/'references'/'cannbot_operator_catalog.json'
entries=[
 # Operator tiling / memory reference
 ("ascendc-tiling-search-roles","knowledge","knowledge/ops/ascendc/guides/tiling/tiling_search_parameter_roles_and_semantic_constraints.md",["kernel_attn","kernel_moe","kernel_norm","model_layer"],["tiling","buffer","ub","l1","l0","shape","specialization","constraint","parameters"]),
 ("ascendc-buffer-capacity-formulas","knowledge","knowledge/ops/ascendc/guides/tiling/buffer_capacity_formulas_and_branch_boundaries.md",["kernel_attn","kernel_moe","kernel_norm"],["tiling","buffer","ub","l1","l0","capacity","alignment","quantization"]),
 ("ascendc-shape-specialization-dispatch","knowledge","knowledge/ops/ascendc/guides/tiling/shape_specialization_dispatch_and_shared_resources.md",["kernel_attn","kernel_moe","kernel_norm"],["tiling","shape","specialization","dispatch","tilingkey","branch"]),
 ("ascendc-vector-shape-tiling","knowledge","knowledge/ops/ascendc/guides/tiling/vector_shape_tiling_source_observations.md",["kernel_norm","kernel_attn"],["vector","tiling","shape","template","norm"]),
 ("ascendc-attention-memory-budget","knowledge","knowledge/ops/ascendc/guides/attention/tiling_memory_budget_and_streaming_limits.md",["kernel_attn"],["attention","tiling","memory","ub","l1","l0","workspace","streaming"]),
 ("ascendc-online-softmax-state","knowledge","knowledge/ops/ascendc/guides/attention/online_softmax_state_and_partition_merge.md",["kernel_attn"],["attention","softmax","online","tiling","merge","kv"]),
 ("ascendc-flashattention-tiling-routing","knowledge","knowledge/contrib/ascendc/runbooks/performance/p115_flashattention_tiling_routing.md",["kernel_attn"],["attention","flash","flashattention","tiling","routing","a2"]),
 ("ascendc-rmsnorm-fp32-rne","knowledge","knowledge/ops/ascendc/runbooks/precision/rmsnorm_fp32_internal_single_rne_downcast.md",["kernel_norm"],["rmsnorm","norm","fp32","precision","rounding"]),
 ("ascendc-reduction-multiaxis-tiling","knowledge","knowledge/contrib/ascendc/runbooks/performance/p109_reduction_multi_axis_tiling.md",["kernel_norm"],["reduction","tiling","norm","vector"]),
 # MoE / communication reference
 ("ascendc-moe-capacity-routing","knowledge","knowledge/ops/ascendc/guides/moe/moe_capacity_formulas_and_routing_assumptions.md",["kernel_moe","comm_compile"],["moe","expert","capacity","routing","dispatch","combine","ep"]),
 ("ascendc-moe-fusion-metadata-overlap","knowledge","knowledge/ops/ascendc/guides/moe/moe_fusion_internal_metadata_and_overlap_conditions.md",["kernel_moe","comm_compile"],["moe","fusion","metadata","overlap","dispatch","combine"]),
 ("ascendc-mc2-communication-fusion","knowledge","knowledge/ops/ascendc/guides/communications/mc2_communication_fusion_patterns.md",["comm_compile","kernel_moe","pd_kv_transport"],["mc2","communication","hccl","rank","hccs","rdma","overlap","fusion"]),
 ("ascendc-hccl-commit-peer-counts","knowledge","knowledge/ops/ascendc/guides/communications/hccl_commit_flag_and_peerwise_counts.md",["comm_compile","pd_kv_transport"],["hccl","communication","alltoallv","moe","rank","commit","buffer"]),
 ("ascendc-local-matmul-communication-overlap","knowledge","knowledge/ops/ascendc/guides/communications/local_matmul_and_communication_dependencies.md",["comm_compile","kernel_moe"],["mc2","communication","matmul","overlap","tiling","local","dependency"]),
 ("ascendc-communication-timing-bandwidth","knowledge","knowledge/ops/ascendc/guides/performance/communication_timing_and_bandwidth.md",["comm_compile","pd_kv_transport"],["communication","bandwidth","timing","shmem","multi-card","measurement"]),
 ("ascendc-mc2-compatibility-fallback","knowledge","knowledge/model/inference/runbooks/runtime/mc2_fused_comm_op_compatibility_fallback.md",["comm_compile","kernel_moe"],["mc2","communication","compatibility","fallback","moe","a2"]),
 ("ascendc-moe-hccl-buffsize","knowledge","knowledge/model/inference/runbooks/runtime/moe_dispatch_combine_hccl_buffsize.md",["kernel_moe","comm_compile"],["moe","dispatch","combine","hccl","buffsize","buffer","a3"]),
 ("ascendc-mc2-dedicated-comm-domain","knowledge","knowledge/model/inference/optimizations/rules/mc2_dedicated_comm_domain.md",["comm_compile","kernel_moe"],["mc2","dispatch","combine","hccl","domain","ep","tp","cp"]),
 ("vllm-ascend-fused-mc2-ffn","knowledge","knowledge/model/inference/guides/integration/vllm_ascend_fused_mc2_ffn_host_contract.md",["comm_compile","kernel_moe","model_layer"],["vllm","ascend","mc2","ffn","host","ep","weight","buffer"]),
 ("ascendc-profiler-bottleneck-hypotheses","knowledge","knowledge/ops/ascendc/guides/performance/profiler_metrics_and_bottleneck_hypotheses.md",["kernel_attn","kernel_moe","kernel_norm","comm_compile"],["profiler","bottleneck","metrics","utilization","pipeline","memory"]),
 # CANNBot skill procedures, read as reference only (not mounted skills)
 ("cannbot-skill-ascendc-tiling-design","skills","ops/ascendc-tiling-design/SKILL.md",["kernel_attn","kernel_moe","kernel_norm","model_layer"],["tiling","buffer","ub","l1","l0","design","multi-core"]),
 ("cannbot-skill-ascendc-perf-optimize","skills","ops/ascendc-perf-optimize/SKILL.md",["kernel_attn","kernel_moe","kernel_norm"],["performance","tiling","pipeline","profile","optimization","mc2"]),
 ("cannbot-skill-ascendc-mc2-best-practice","skills","ops/ascendc-mc2-best-practice/SKILL.md",["comm_compile","kernel_moe","pd_kv_transport"],["mc2","communication","hccl","matmul","dispatch","combine","overlap"]),
 ("cannbot-skill-hccl-ccu-best-practice","skills","communication/hccl-ccu-best-practice/SKILL.md",["comm_compile","pd_kv_transport"],["hccl","hccom","ccu","communication","stream","algorithm"]),
 ("cannbot-skill-ascendc-performance-best-practices","skills","ops/ascendc-performance-best-practices/SKILL.md",["kernel_attn","kernel_moe","kernel_norm"],["performance","tiling","pipeline","memory","optimization"]),
]
# validate all files
for eid,repo,rel,roles,kw in entries:
    base=(kb if repo=='knowledge' else sk)
    assert (base/rel).is_file(), (repo,rel)
data={
 "schema_version":1,
 "name":"cannbot-operator-communication",
 "scope":"Curated read-only source catalog for Ascend operator and communication references. Entries are source paths, not copied knowledge. Use only as advisory reference; current source/profile evidence wins.",
 "sources":{
   "cannbot-knowledge":{"root_name":"cannbot-knowledge","commit":subprocess.check_output(["git","-C",str(kb),"rev-parse","HEAD"],text=True).strip()},
   "cannbot-skills":{"root_name":"cannbot-skills","commit":subprocess.check_output(["git","-C",str(sk),"rev-parse","HEAD"],text=True).strip()},
 },
 "entries":[
   {"id":e[0],"repo":e[1],"path":e[2],"roles":e[3],"keywords":e[4],
    "sha256":hashlib.sha256(((kb if e[1]=="knowledge" else sk)/e[2]).read_bytes()).hexdigest()}
   for e in entries
 ],
}
out_path.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
print('wrote',out_path,len(entries),'entries')
