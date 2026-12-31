# 候选压测超时与自适应复测

闭环评测使用 RunSpec 固定 SLO、工作负载、运行条件、探索退步上限及预算。压测策略独立保存，可在下次启动或恢复时调整。多轮 Agent Session 使用另一种计时方式，不支持候选超时和自适应复测。

首次启动与恢复时都可以使用独立的 JSON 文件。以下示例开启 1.5 倍超时、4% 固定波动范围和 1% 收益门槛。

```bash
./redrsi-serve start --model "$MODEL_PATH" --run-spec examples/run_spec.example.json \
  --benchmark-policy examples/benchmark_policy.example.json
./redrsi-serve start --model "$MODEL_PATH" --resume-dir runs/my-run \
  --adaptive-repeats --noise-band-pct 4 --adaptive-min-gain-pct 1 --benchmark-timeout-factor 1.5
```

### 策略如何生效

- 显式命令行开关优先，其次是 `--benchmark-policy` JSON 文件。文件只需写要修改的字段。恢复时省略的设置继承自上次保存的策略。新实验默认关闭自适应复测和超时。
- `--no-adaptive-repeats` 恢复常规复测并清除自适应投票门槛和波动范围。使用 `--no-benchmark-timeout` 关闭超时。策略文件中的 `"noise_band_pct": null` 恢复基线推导，`"benchmark_timeout_factor": null` 关闭超时。
- 新建实验时可从旧版 RunSpec 1.3 的 `gates` 导入下表五项。续跑时以检查点为准。即使再次传入旧 `--run-spec`，也只核对冻结字段，忽略文件中的旧策略值。要调整策略，请使用 `--benchmark-policy` 或专用开关。无 RunSpec 的历史任务仍按原模式续跑。
- `operating_point.json` 和 `search_protocol.json` 的 `benchmark_policy` 保存全部五项生效值，后续 `trial_records.jsonl` 也记录当次策略。变更只影响后续评测，保留历史成绩和冠军确认状态。

| 可调整字段 | 默认值 | 作用 |
| --- | --- | --- |
| `adaptive_repeats` | `false` | 开启一至三轮自适应复测 |
| `adaptive_min_gain_pct` | `0` | 自适应模式下的最低收益百分比 |
| `noise_band_pct` | `null` | 开启自适应后从三次基线耗时推导并保存实际百分比，也可直接指定，如 4 表示 4% |
| `benchmark_timeout_factor` | `null` | 默认关闭超时，启用后按最佳耗时的倍数设限 |
| `drift_backstop_trials` | `100` | 定期漂移复测间隔，单位为试验次数 |

`gain_multiplier` 和 `drift_floor_pct` 保留在冻结的 `RunSpec.gates` 中，默认值为 2 和 3。常规模式按 `g = max(gain_multiplier × cv_eff, drift_floor_pct)` 计算收益门槛。**开启自适应复测会把 `g` 改为 `adaptive_min_gain_pct`，同时切换确认流程**。单轮采纳标记为未确认。`eps` 和 `drift_threshold` 仍按冻结参数推导。关闭自适应后使用原基线和冻结参数恢复常规门槛。原有 `--min-gain-pct` 仅用于传统流程。

## 超时拒绝

单独指定 `--benchmark-timeout-factor` 时默认倍数为 1.5，可显式传入不小于 1 的有限数。比较限定在同一阶段，核对请求顺序摘要、请求数、客户端并发及已声明的输出长度。参考耗时从基线中位数开始，只用通过验证的新最佳结果或校准结果向下更新。单次偶然跑快不会在同一轮内收紧预算。

每个候选窗口独立计时。若参考耗时为 20 分钟，倍数为 1.5，则该窗口达到 30 分钟时取消排队和执行中的客户端任务，关闭连接并回滚。多窗测量中每个窗口都有自己的上限。下次评测前重新加载服务。连接清理与恢复可能需要额外时间。基线、预热、精度检查、短探测、漂移校准和 Profile 不占用该预算。

超时以 `TIMEOUT / REJECT` 入账，保留耗时、预算、进度、阶段、候选配置及已完成轮次的耗时，不产生吞吐分数。它是**预算拒绝**，不再要求独立复验：计入 `rejected_count`、一次连续无增益（因此也计入 `max_no_adopt`），Agent 在任务笔记和经验库记录这次预算失败；但它不计 `error_count`，不消耗 `max_invalid_retries`，也不算 INVALID / ISOLATE。可从 `attempts.jsonl` 和 `trial_records.jsonl` 检查 `benchmark_timeout`，从 `stage_report.timeout_count` 看本阶段次数。排查时应区分服务停顿和持续慢速。单个 HTTP 请求超时仍走原有错误归因流程。

## 自适应复测

新开启自适应复测需要三次有效的基线全量压测记录。未指定固定波动范围时，设三次耗时中位数为 M，波动范围取三次 `abs(M / 耗时 - 1) × 100%` 的最大值。候选收益采用相同口径，将 M 换成当前最佳配置的参考耗时。波动范围决定是否追加测试，最低收益决定每次投票，两者独立。

| 条件 | 动作 |
| --- | --- |
| 第一次收益或退步的绝对值严格超过波动范围 | 按本次结果判定 |
| 第一次在范围内，含边界 | 测第二次 |
| 前两次都达标或都未达标 | 结束，按一致意见判定 |
| 前两次各一票 | 只加测第三次，按多数判定 |

最终使用已完成窗口的中位耗时。若配置了正的最低收益，未过线的正收益仍可标为 `RESERVE`。原有首个满足 SLO 的候选规则保留。每次都必须满足数据完整性、零错误和 SLO 等检查，失败不能被中位数掩盖。开启后不会追加固定的独立确认组。单次明显收益可能来自偶然波动，单次采纳记录的 `confirmed` 为 false；`operating_point.champion_confirmed`、`stage_report.champion_confirmed` 和 `capacity_frontier` 候选上的 `confirmed` 会保留这个证据层级，外层不得把它当作已确认采纳。

接近水位且仍在容差边界内的候选不会被 adaptive 路径丢掉：先按自适应规则判定主测，若它只得到一次边界补测标记，再做一次全新的 screen。补测本身不再次触发补测；正常非自适应路径的补测后独立确认也保持不变。

在 `operating_point.json` 查看 `noise_band_pct`、`g`、`champion_confirmed` 和 `best_validated_ms`。实际测试次数以每条试验的 `n_repeats` 为准，正常结束时 `eval_telemetry.watermark` 会记录投票及停止原因。
