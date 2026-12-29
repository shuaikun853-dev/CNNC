# Issue #55 P1 — 批量招商 harvest 只读并发（≤3 路）证据报告（2026-12-10）

本报告记录 `fix/cnnc-throughput-stability-20261210` 分支上一次**只读并发**改动的可复核事实。
代码提交：`23be2ef62489d3fc9e909281c48e43cd5a50b737`。
改动范围严格限制在 `batch_zhaoshang_bridge.harvest` 的只读部分：
**创建 / 提交 / 优先级写入 / SUBMIT_UNKNOWN 对账的语义与顺序均未改变**，
DETAIL 行为未触碰。全程只用本地假 HTTP/假适配器，无真实网络、无 SQL 写。

## 1. 结论

| 项 | 结果 |
|---|---|
| 生产接缝 | `app/services/incremental_audit_runtime.py::batch_zhaoshang_bridge.harvest` |
| 只读并发上限 | 3（默认 3，允许 1..3，非法值 fail-closed） |
| 只读并发是否会到 3 | 会。假适配器实测 3 个独立 mall 的真实重叠 `peak_inflight == 3` |
| 串行 vs 并发证据等价 | 相同 fixture 下 `read_concurrency=1` 与 `=3` 的 evidence map **逐字段相等** |
| 单 mall 失败隔离 | 失败 mall 只得到自己的 `retryable_error` evidence，其他 mall 结果精确不变 |
| 单一绝对 deadline | 6 job / 10s 假时钟：第 2 波 lane 只拿到 4.0s 残差；未启动 job 得到 `{"deferred": True}` |
| 写入顺序 | 3 个 PRIORITY_PENDING 写入严格串行且保持原始顺序；3 个只读 job 同时 3 路重叠 |
| 对账顺序 | 2 个 SUBMIT_UNKNOWN 严格串行且先于只读 fan-out |
| 观测 | 每 pass 统计写入 durable tick counters（bridge 填 `harvest_read_stats`，`_harvest_batch` 汇总） |
| 生产吞吐测量 | 6 job × 80ms 假读：串行 ≈0.49s，3 lane ≈0.17s（≈2.8–2.9x） |

## 2. 设计

### 2.1 入口与分类

`harvest(jobs, timeout)` 在入口处只做三件事：

1. `deadline = monotonic() + max(0, timeout)` —— **整次 sweep 唯一的绝对 deadline**，所有 lane 共享；
2. 清空并初始化 `read_stats`；
3. 按原顺序把 job 分为两类（不重排、不丢项）：

```text
serial_jobs = [SUBMIT_UNKNOWN] ∪ [PRIORITY_PENDING 且 priority_runner 已装配]
read_jobs   = 其余状态（RUNNING / EXPORTED / SUBMITTED / PRIORITY_PENDING 但无写能力）
```

`batch_zhaoshang_bridge.harvest` 只在两个条件同时满足时进入 fan-out：
`len(jobs) >= 3` 且 `read_concurrency >= 2`；否则走**与改动前逐字行为一致**的单 lane sweep
（见 §8 的边界决策）。

### 2.2 两个阶段

```text
Phase 1（严格串行，保持原始顺序）
  SUBMIT_UNKNOWN 对账 -> 仍是原 adapter.reconcile_unknown 代码路径
  PRIORITY_PENDING 写入 -> 仍是原 priority_runner 代码路径
Phase 2（只读 fan-out，≤3 lane）
  reconstruct -> identity validate -> adapter.query_progress
  -> materialization_probe_runner -> result_adapter.fetch_batch_results
  -> 组装 evidence（原逐 job 逻辑整体搬进 harvest_job()，分支 return 化）
```

- 每个只读 lane 的每次外部调用都用 `shared_remaining_timeout()` = `deadline - monotonic()`，
  **只看到残差时间，绝不会重置成完整 timeout**。
- Phase 1 的写 job 也只用残差：`min(deadline, share_deadline)`，其中
  `share_deadline` 按“剩余写 job + 全部只读 job”均分，避免一个写 job 吃光只读窗口。
- deadline 耗尽时：Phase 1 未开始的（写 + 读）job 与 Phase 2 队列里未开始的 job 一律得到
  精确哨兵 `{"deferred": True}`；已开始但超时的 job 得到原有形状的 retryable evidence。

### 2.3 并发安全措施

| 风险点 | 措施 |
|---|---|
| `results` 共享映射 | 单个 `Lock` 保护每次写；主线程在关池后持锁补齐缺失 id |
| 晚到写入 | 关池前置 `closed = True`；lane 的 `record` 在锁内检查 `closed`，晚到 evidence 被丢弃，返回值返回后结果不会再变 |
| `prepared` durable 重建缓存 | `reconstruct()` 全函数持 `prepared_lock`（纯本地 JSON 解析，无 I/O），无检查后写入竞态 |
| join 卡死 | 不做 `with ThreadPoolExecutor(...)`（其 `__exit__` 会无限 join）；改用 `future.result(timeout=remaining)`，超时后 `shutdown(wait=False, cancel_futures=True)` |
| 单 lane 异常 | `harvest_job()` 内部 `except Exception` 产出原 `retryable_error` 形状；lane 再包一层 last-resort 隔离，绝不影响其他 lane |
| SQLite / store | 只读 lane 只调用 HTTP 适配器、materialization probe（只读 DB 连接）、result adapter（只读 DB 连接）；**不触碰 `DailyAuditStore`／工作流 SQLite**，所有 claim/record/release 仍在主线程 `_harvest_batch` |
| 结果键 | 一律 `results[int(job["id"])]`，绝不按列表位置映射 |
| identity 校验 | `validate_remote_identity`（batchNumber / mallLogo / executeNumbers / taskNumber）与 persisted mall 比对逐字保留在 `harvest_job()` 内，先校验后查询 |

### 2.4 与原实现的等价性

- 原逐 job 逻辑被整体搬进 `harvest_job(job, remaining_timeout)`：所有 `results[...] = ... ; continue`
  变为 `return ...`，分支条件、错误字符串（含
  `batch harvest read failed: <ExcType>`、`batch result identity conflict`、
  `manual_error` 各文案）与 `_exact_batch_crawl_mapping` / probe / SQL 目标构造逐字不变。
- 唯一新增的“无 evidence”分支：`SUBMIT_UNKNOWN` 出现 FOUND 但无 remote identity / 未知
  reconcile 状态时，原实现是 `continue`（该 job 无 evidence）。新实现返回空 mapping，
  编排层不发布空 mapping，从而保持“无 evidence”语义。
- 小批量（<3 job）与 `read_concurrency=1` 走原单 lane sweep，连 per-job
  fair-share deadline 分配都保持一致。

## 3. 保持不变的 Invariant（逐条对应任务要求）

1. **显式合并锁**：`results` 仅在 `merge_lock` 内变更；关池后 `closed` 丢弃晚到写入。
2. **单一绝对 deadline**：入口计算一次；子任务只看到残差（测试实测第二波 lane 只有 4.0s，不是 10s）。
3. **deferred 哨兵**：未启动 job 精确为 `{"deferred": True}`，写/读阶段都适用。
4. **identity 校验逐字保留**：`batchNumber`/`mallLogo`/`executeNumbers`/`taskNumber` + persisted mall
   全部先校验；结果一律按 `int(job["id"])` 键控。
5. **单 job 异常隔离**：一个 mall 抛异常/超时只产生自己的 `retryable_error`（state/remote_identity 保留）。
6. **写入串行**：`SUBMIT_UNKNOWN` 先于 fan-out 且严格串行；`PRIORITY_PENDING` 写入严格串行、原始顺序。
7. **创建/提交未改**：`propose` / `finalize` / `submit` 与 `_route_zhaoshang_creation` 未触碰。
8. **claim / release / resume 未改**：`_harvest_batch` 的 claim/record/release 语义保持；deferred 仍退回 claim（集成测试验证）。
9. **worker 不碰 store**：只读 lane 无 SQLite/store 访问。
10. **join 受 deadline 约束**：有界 `future.result` + `shutdown(wait=False, cancel_futures=True)`。
11. **DETAIL 行为不变**：本改动不涉及 detail worker / detail 并发 / detail lock。
12. **无新任务系统**：仍复用原 batch bridge / 原 durable job / 原 evidence，只加并发编排与计数。

## 4. RED 证据（先写测试，在 `82a8c35` 上先失败）

新增测试模块：`tests/test_issue55_harvest_read_concurrency.py`（19 项）。
未实现前在 HEAD `82a8c35` 上运行：

```text
> pytest tests/test_issue55_harvest_read_concurrency.py -q
...
FFF... (18 项失败)
FAILED test_three_independent_malls_overlap_reads_at_most_three_way
FAILED test_serial_and_three_lane_evidence_maps_are_identical
FAILED test_one_failing_mall_is_isolated_to_its_own_evidence
FAILED test_later_lanes_only_see_the_residual_of_one_absolute_deadline
FAILED test_exhausted_deadline_marks_unstarted_jobs_exactly_deferred
FAILED test_identity_conflict_is_per_job_and_never_cross_keyed
FAILED test_priority_writes_stay_serial_and_ordered_while_reads_overlap
FAILED test_submit_unknown_reconcile_is_serial_before_read_fan_out
FAILED test_read_concurrency_config_is_validated_and_fails_closed
FAILED test_bridge_rejects_out_of_range_concurrency
FAILED test_builders_wire_the_validated_env_setting
FAILED test_builders_reject_invalid_env_setting[0|4|-1|abc]
FAILED test_twelve_jobs_three_lanes_merge_every_id_exactly_once
FAILED test_harvest_batch_records_read_stats_and_releases_deferred_claims
FAILED test_measure_serial_vs_three_lane_wall_time
18 failed, 1 passed in 24.19s
```

代表性失败信息（证明原因是“当前实现串行/缺少配置与观测”，不是测试写错）：

```text
assert gate.peak == 3, f"expected 3 overlapping read lanes, observed {gate.peak}"
E  AssertionError: expected 3 overlapping read lanes, observed 1
E  assert 1 == 3

E  TypeError: batch_zhaoshang_bridge() got an unexpected keyword argument 'read_concurrency'
E  TypeError: batch_zhaoshang_bridge() got an unexpected keyword argument 'read_stats'

E  AttributeError: module 'app.services.incremental_audit_runtime'
   has no attribute '_runtime_batch_harvest_read_concurrency_from'

E  Failed: DID NOT RAISE RuntimeConfigurationError   # 非法 env 未 fail-closed
E  KeyError: 'harvest_read_jobs'                     # _harvest_batch 未落统计
E  assert [] == [4, 5, 6, 7, 8, 9]                   # 串行路径未给出预期 deferred
```

唯一在 HEAD 上通过的用例是 `test_join_is_bounded_by_the_absolute_deadline_not_by_hung_lanes`：
旧串行实现靠“deadline 耗尽即 deferred”也能保持 wall 有界，因此它不是 RED 用例；
保留它是为了守住新并发 join 的有界性（无界 join 会在两波 0.4s 假适配器下 >=0.8s）。
RED 原始输出保存在本机暂存 `E:\_zcode_tmp\issue55-harvest\red.txt`（不入库）。

## 5. GREEN 与测试

实现后（`23be2ef`）：

| 命令 | 结果 |
|---|---|
| `pytest tests/test_issue55_harvest_read_concurrency.py -q` | **19 passed**（约 6.7–7.4s） |
| `pytest tests/test_incremental_audit_runtime.py tests/test_incremental_audit_operations.py tests/test_issue55_model_concurrency.py tests/test_auth_outage_attempts.py -q` | **204 passed** |
| `pytest tests/test_harvest_only.py tests/test_harvest_result_recovery.py tests/test_incremental_tick_harvest_conflict.py tests/test_partial_exact_harvest.py tests/test_zhaoshang_identity_persistence.py tests/test_zhaoshang_resume_modes.py tests/test_zhaoshang_task_phases.py tests/test_zhaoshang_progress_probe.py tests/test_manual_zhaoshang_batch.py tests/test_batch_zhaoshang_adapter.py tests/test_batch_sql_result_adapter.py tests/test_zhaoshang_env_concurrency.py -q` | **303 passed, 1 xfailed** |
| `pytest tests/test_closeout_before_1830.py tests/test_incremental_price_audit.py tests/test_incremental_audit_recovery.py tests/test_incremental_price_audit_finalize.py tests/test_customer_prewarm_batch_reuse.py tests/test_customer_prewarm_cross_day_reconcile.py -q` | **310 passed** |
| `pytest tests/test_incremental_local_fallback.py tests/test_remote_running_recovery.py tests/test_crawl_model_decoupling.py tests/test_incremental_audit_resilience.py tests/test_closeout_daily_guard.py tests/test_closeout_transient_recovery.py tests/test_remote_stall_classification.py -q`（`TickDependencies`/deadline 其他消费者回归） | **355 passed** |
| 最终合并复跑（新模块 + 上表前两组 + harvest 相关 10 文件） | **373 passed in 271.34s** |

测试覆盖（与任务 10 项要求一一对应）：

1. 3 个独立 mall 真重叠（线程屏障记录 `peak==3`）；
2. 串行(1 lane)与并发(3 lane) evidence map 完全相等；
3. 单 mall 抛 `RuntimeError` 隔离 + 其余精确结果 + `errors==1`；
4. 假时钟两波：第二波 lane 只拿 4.0s 残差；deadline 耗尽时未启动 job 精确 deferred；
   真实时钟有界 join（两波 0.4s 假适配器下 wall < 0.6s）；
5. identity 冲突（mallLogo 错绑）只让该 job manual，两个正常 job 仍 2 路重叠且不串键；
6. 3 个 PRIORITY_PENDING 写入严格串行/原始顺序，同时 3 个只读 job `peak==3`；
7. 2 个 SUBMIT_UNKNOWN 先串行对账，之后只读 fan-out；
8. env/构造参数 1..3 合法、0/4/-1/abc/1.5 全部 `RuntimeConfigurationError`；
   builder 把 env 校验值接入并挂载同一个 `harvest_read_stats` dict；
9. 12 job / 3 lane：12 个 id 各出现一次，各自只含自己的 crawl 结果；
10. `_harvest_batch` 集成：统计进入 counters，deferred 退回 claim（`harvest_attempts==0`），
    下一次 pass 能再次 claim 同一 job，且已有 claim/release/counters 语义未变。

## 6. 测量（串行 vs 3 lane，本地假适配器）

方法：6 个独立 mall 的只读 job，fake `query_progress` 每次 `time.sleep(0.08)`（模拟远端 RTT），
其余 probe/SQL 为纯内存假实现；同一个 fixture 分别 `read_concurrency=1` 与 `=3` 跑完整 harvest。
测试 `test_measure_serial_vs_three_lane_wall_time` 断言并发 wall < 串行 × 0.75，并打印原始值。

| 运行 | 串行 1 lane | 并发 3 lane | speedup |
|---|---:|---:|---:|
| 1 | 0.501s | 0.175s | 2.86x |
| 2 | 0.490s | 0.169s | 2.90x |
| 3（最终复跑） | 0.491s | 0.173s | 2.84x |

6 job 在 3 lane 下需要 2 波，理论上限 = 2 × 0.08s = 0.16s，实测与理论上限一致；
相对 3 路以内的理论下限（6/3=2 波）已无更多可压缩空间。该数字只代表**只读编排层**，
不代表真实招商局或 DB 的端到端延迟（见 §9 未验证项）。

## 7. 配置与可观测性

### 7.1 配置（fail-closed）

| 项 | 值 |
|---|---|
| 环境变量 | `ZHAOSHANG_BATCH_HARVEST_READ_CONCURRENCY` |
| 默认 | 3 |
| 允许范围 | 1..3（>3 一律拒绝，不做 silent clamp） |
| 非法值 | `RuntimeConfigurationError`：`build_default_dependencies` / `build_drain_dependencies` 在构造任何 adapter **之前**校验失败，无副作用 |
| 空/未设置 | 使用默认 3（与现有 model 并发 env 的“空=默认”先例一致） |
| 构造参数 | `batch_zhaoshang_bridge(..., read_concurrency=1|2|3)`（kw-only），同样 1..3 校验 |
| 接入点 | `build_default_dependencies`、`build_drain_dependencies` |

### 7.2 观测（durable tick counters）

`batch_zhaoshang_bridge(..., read_stats={})`：bridge 每个 pass 开始清空并写满 6 个键；
`TickDependencies.harvest_read_stats` 持有同一个 dict；`_harvest_batch` 在每次 harvest 之后
`_merge_harvest_read_stats(counters, deps)` 汇总：

| stats 键 | tick counter | 汇总方式 | 含义 |
|---|---|---|---|
| `read_jobs` | `harvest_read_jobs` | 累加 | 本 pass 真正开始执行的只读 job 数 |
| `lanes` | `harvest_read_lanes` | 取 max | 本 pass 有效 lane 数（1..3） |
| `peak_inflight` | `harvest_read_peak_inflight` | 取 max | 本 pass 真实峰值并发 |
| `deferred` | `harvest_read_deferred` | 累加 | 本 pass 收到 `{"deferred": True}` 的 job 数 |
| `errors` | `harvest_read_errors` | 累加 | 产出 retryable evidence 的只读 job 数 |
| `wall_ms` | `harvest_read_wall_ms` | 累加 | 本 pass wall 毫秒（int，可被 `int()` 持久化） |

- 多个 harvest batch 在一个 tick 内：jobs/deferred/errors/wall 累加，lanes/peak 取最大。
- counter 全为 int，满足 `_record_batch_result` 的 `int(value)` 持久化约束。
- 只有 batch bridge 装配时才出现这些 counter（legacy-only / 未装配写路径保持旧 counter 集合），
  避免影响既有 BATCH_STATE 字段消费者。

## 8. 兼容性与边界决策

- **<3 个 job 或 `read_concurrency=1` 保持原串行 sweep**。原因有两条：
  1. 2 个 job 并发没有 throughput 收益，却会改变旧的 per-job fair-share deadline 行为；
  2. 既有回归测试 `tests/test_incremental_audit_runtime.py::test_batch_harvest_marks_unattempted_jobs_deferred_when_deadline_expires`
     精确锁定“2 job 时第二个 job deferred”的旧语义（该文件不在本任务 write scope 内）。
  因此 3 才是并发起点，与“3 个独立 mall 必须 peak==3”的要求一致。
- **混合 backend**：`_route_zhaoshang_harvest` 仍是 legacy 先、batch 后串行；本改动只影响 batch
  部分内部只读 job 的并发，counter 只统计 batch 部分。
- **shadow（`enable_zhaoshang=False`）**：`priority_runner is None` 时 `PRIORITY_PENDING` 不产生写，
  被视为只读 job；其中“batch priority writes are disabled” evidence 含 retryable_error，
  会计入 `errors`（该状态在正常 tick 中会被 `harvest_accepts` 提前 deferred，不会进入 bridge）。
- **既有测试**：`test_batch_harvest_shares_one_absolute_deadline_across_progress_probe_and_sql`、
  `test_batch_sql_runtime_probe_receives_its_absolute_deadline`、
  `test_batch_harvest_marks_unattempted_jobs_deferred_when_deadline_expires`
  等 deadline/identity/priority 回归测试均保持通过（单 job 或 2 job 场景走原路径）。

## 9. 剩余风险 / 未验证

1. **真实远端/DB 并发未验证**：所有数字来自本地假适配器；未对真实招商局发压，也未测真实只读 DB
   的 3 连接并发。3 路只读连接与 `BatchSqlResultAdapter(max_concurrency=3)` 的既有设计一致，
   但仍标记 `LIVE_REMOTE_NOT_VERIFIED`。
2. **读放大**：只读 GET 峰值从 1 提到 3（`query_progress`）；这是 issue 要求的目标，但如果远端
   对并发 GET 敏感，需要把 env 调成 1 立即回到旧行为（无需改代码）。
3. **lane 忽略 timeout 的最坏情况**：join 已被绝对 deadline 限定，晚到写入被丢弃；但底层 client
   线程可能继续运行到自身返回（进程退出时 ThreadPoolExecutor 的 atexit join 仍会等待）。
   生产适配器都带 timeout，故实际风险低，但**不是可证明的强隔离**。
4. **`read_stats` 为单 pass 共享 dict**：依赖“同一 tick 内 harvest 顺序调用、不重入”的既有约定；
   若未来出现并发调用同一 bridge 的场景，需要改为 per-call stats 对象。
5. **阈值决策**：<3 job 串行是刻意保留的兼容边界（见 §8）；若未来把
   `test_batch_harvest_marks_unattempted_jobs_deferred_when_deadline_expires` 的语义更新为并发语义，
   可去掉阈值让 2 job 也并行。
6. **未做真实生产整轮跑**：本任务禁止真实写/网络；端到端效果需要在授权的生产窗口用真实
   BATCH_STATE counters（`harvest_read_*`）观察后再评估。
7. **DETAIL / 创建 / 提交 / 优先级写入未改**：这些路径的既有风险与 issue 原报告一致，不在本轮修复范围。

## 10. 文件与提交

| 文件 | 变更 |
|---|---|
| `app/services/incremental_audit_runtime.py` | 配置解析/校验；bridge `read_concurrency`/`read_stats` 参数；`prepared_lock`；harvest 拆分 `harvest_job` + 串行/并发编排；bounded join；两处 builder 接线 |
| `app/workflows/incremental_price_audit.py` | `TickDependencies.harvest_read_stats` 字段；`_merge_harvest_read_stats`；`_harvest_batch` 复制 per-pass 统计 |
| `tests/test_issue55_harvest_read_concurrency.py` | 新增 19 项 RED→GREEN 测试（并发/等价/隔离/deadline/identity/写入顺序/配置/12 job 合并/_harvest_batch 集成/测量） |
| `docs/audits/ISSUE55_HARVEST_CONCURRENCY_20261210.md` | 本证据报告 |

代码提交：`23be2ef62489d3fc9e909281c48e43cd5a50b737`
（`perf(harvest): fan out batch harvest read-only work at most 3 lanes`）。
