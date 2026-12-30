# 候选压测超时与自适应复测

这两个选项适用于使用 RunSpec 的原生闭环请求压测，默认均关闭。两者可以单独开启。多轮 Agent Session 使用另一种计时方式，不支持这两个选项。

在现有启动命令中追加 `--benchmark-timeout-factor 1.5 --adaptive-repeats`，或在 RunSpec 的 `gates` 中加入以下字段。

```json
{
  "gates": {
    "benchmark_timeout_factor": 1.5,
    "adaptive_repeats": true,
    "adaptive_min_gain_pct": 1.0
  }
}
```

这两个 CLI 开关在启动前合并进 `gates`，合并后的 RunSpec 保存在运行目录；进入运行后它只是合同的一部分。恢复时使用该目录的 `run_spec.json` 或提供与之完全一致的参数。变更策略需要新建阶段。`budget.wall_minutes` / `budget.max_no_adopt` 以 RunSpec 为准，不能再由 CLI 覆盖或在线延长。示例设置了 1% 的最低收益。如果只开启自适应复测，任意严格正收益算一票，持平算未胜。这里的收益门槛由 `adaptive_min_gain_pct` 控制，原有启动参数 `--min-gain-pct` 仍用于传统流程。

## 超时拒绝

单独指定 `--benchmark-timeout-factor` 时默认倍数为 1.5，可显式传入不小于 1 的有限数。比较限定在同一阶段，核对请求顺序摘要、请求数、客户端并发及已声明的输出长度。参考耗时从基线中位数开始，只用通过验证的新最佳结果或校准结果向下更新。单次偶然跑快不会在同一轮内收紧预算。

每个候选窗口独立计时。若参考耗时为 20 分钟，倍数为 1.5，则该窗口达到 30 分钟时取消排队和执行中的客户端任务，关闭连接并回滚。多窗测量中每个窗口都有自己的上限。下次评测前重新加载服务。连接清理与恢复可能需要额外时间。基线、预热、精度检查、短探测、漂移校准和 Profile 不占用该预算。

超时以 `TIMEOUT / REJECT` 入账，保留耗时、预算、进度、阶段、候选配置及已完成轮次的耗时，不产生吞吐分数。它是**预算拒绝**，不再要求独立复验：计入 `rejected_count`、一次连续无增益（因此也计入 `max_no_adopt`），Agent 在任务笔记和经验库记录这次预算失败；但它不计 `error_count`，不消耗 `max_invalid_retries`，也不算 INVALID / ISOLATE。可从 `attempts.jsonl` 和 `trial_records.jsonl` 检查 `benchmark_timeout`，从 `stage_report.timeout_count` 看本阶段次数。排查时应区分服务停顿和持续慢速。单个 HTTP 请求超时仍走原有错误归因流程。

## 自适应复测

使用三次有效基线全量压测。设三次耗时中位数为 M，波动范围取三次 `abs(M / 耗时 - 1) × 100%` 的最大值。候选收益采用相同口径，将 M 换成当前最佳配置的参考耗时。波动范围决定是否追加测试，最低收益决定每次投票，两者独立。

| 条件 | 动作 |
| --- | --- |
| 第一次收益或退步的绝对值严格超过波动范围 | 按本次结果判定 |
| 第一次在范围内，含边界 | 测第二次 |
| 前两次都达标或都未达标 | 结束，按一致意见判定 |
| 前两次各一票 | 只加测第三次，按多数判定 |

最终使用已完成窗口的中位耗时。若配置了正的最低收益，未过线的正收益仍可标为 `RESERVE`。原有首个满足 SLO 的候选规则保留。每次都必须满足数据完整性、零错误和 SLO 等检查，失败不能被中位数掩盖。开启后不会追加固定的独立确认组。单次明显收益可能来自偶然波动，单次采纳记录的 `confirmed` 为 false；`operating_point.champion_confirmed`、`stage_report.champion_confirmed` 和 `capacity_frontier` 候选上的 `confirmed` 会保留这个证据层级，外层不得把它当作已确认采纳。

接近水位且仍在容差边界内的候选不会被 adaptive 路径丢掉：先按自适应规则判定主测，若它只得到一次边界补测标记，再做一次全新的 screen。补测本身不再次触发补测；正常非自适应路径的补测后独立确认也保持不变。

在 `operating_point.json` 查看 `noise_band_pct`、`g`、`champion_confirmed` 和 `best_validated_ms`。实际测试次数以每条试验的 `n_repeats` 为准，正常结束时 `eval_telemetry.watermark` 会记录投票及停止原因。
