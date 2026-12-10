# Issue #55 P4 — 全天真增量 10,000 行容量验证（2026-12-10）

本报告只记录**可复核的事实**，并明确区分「实测」「投影」「未验证」。
所有数字来自本仓库 `tools/capacity_lab/incremental_day.py` 的一次可重跑运行，
驱动的是**真实的** tick 引擎 / durable SQLite 状态机 / closeout 编排器，
只把六个外部边界替换为离线假替身、把时间替换为虚拟时钟；
**没有**任何真实网络、真实 Provider、真实招商局、真实 CNNC/SaaS 或真实数据库调用。

## 1. 结论摘要

| 结论 | 证据 |
|---|---|
| 10,000 行按生产证据分批到达（不是一次性注入），14:57 全部到达 | 到达表 §3；`500` 行初始批 + `80` 行/`180` 秒，共 120 批 |
| 真引擎把 10,000 行全部处理完并真实 `FINALIZED`：冻结快照 10,000 行、出表 10,000 行 | `final_run.state=FINALIZED`；completeness=`COMPLETE` counts={'missing_price_rows': 0, 'remote_incomplete': 0, 'unaccounted_input_rows': 0, 'unresolved_remote_tasks': 0} |
| 处理跟得上到达（在文档化上界延迟 + 无故障边界下）：日终 backlog = 0 | DETAIL 虚拟吞吐约 690 docs/h（到达需求约 109 docs/h）；瓶颈阶段 = submit (40.1% 本地阶段虚拟工作量) |
| 18:00 收口边界残余 backlog = 0（逐阶段见 §5）；收盘进程数 = 1 | 首个 closeout 触发处的 durable 视图 |
| 12:00（到达 54%）硬杀 tick 进程：durable CLAIMED claim 恢复 1 个，0 丢行/重复行，0 重复建任务 | restart run §6 |
| 重启 run 与 baseline 的最终冻结 artifact identity multiset **完全一致**（SHA256 相同） | `True`；sha256=`20cd1164c4b5b659a73e9ac9be3b36359fa1b7cadc9685407957dfacbd4f40ce` |
| 全程稳定性：lost=0, extra=0, duplicate POST=0, duplicate harvest=0 | §7 |

**容量判定（离线）**：在文档化边界上界假设下，10,000 行/天的到达速度没有把本地流水线拖垮
（日终 backlog=0）。最大**聚合**虚拟工作量阶段是 `submit`（40.1%），
因为增量到达把 10,000 行拆成 **385 个爬虫任务**
（单快照批处理在 `CAPACITY_10K.md` 里同口径只有约 109 个）——增量模式的优化重点因此从
「单任务延迟」转向「任务碎片化 / 提交与回收次数」；DETAIL 仍是**单请求最慢**阶段
（5.22 s/document），但串行上界仍有约 6 倍余量。真正的风险不是 10K 本地吞吐，
而是**外部边界故障与远端尾部**（本实验故意不注入故障；由 18 项故障场景与生产证据覆盖）。

## 2. 身份、环境与命令

| 项 | 值 |
|---|---|
| worktree | `E:\.A中核运维\cnnc-throughput-stability-20261210` |
| branch | `fix/cnnc-throughput-stability-20261210` |
| **本次运行起始 HEAD** | `04348dd4e0a34f83fc2575406c29a5aebb6a11ec` |
| business_date | `2026-12-04` |
| 驱动 | `tools/capacity_lab/incremental_day.py`（本次测量使用的就是本提交中的版本；`run.log` 记录起始 HEAD） |
| Python | `3.14.5 (tags/v3.14.5:5607950, May 10 2026, 10:43:50) [MSC v.1944 64 bit (AMD64)]` |
| 失败场景数 | baseline errors=0, restart errors=0 |
| 总真实耗时（两个 run） | 1,805.6 s |
| 证据目录（不提交） | `E:\.A中核运维\_run\issue55_10k_20261210T205814` |

复现命令：

```powershell
Set-Location 'E:\.A中核运维\cnnc-throughput-stability-20261210'
$env:TEMP='E:\_zcode_tmp\temp'; $env:TMP='E:\_zcode_tmp\temp'; $env:PYTHONUTF8='1'
& E:\Python314\python.exe -B -m tools.capacity_lab.incremental_day --rows 10000 --mode both
```

## 3. 方法（真实引擎 + 假边界 + 虚拟时钟）

| 层 | 实现 | 是否真实 |
|---|---|---|
| tick 引擎 | `app.workflows.incremental_price_audit.run_incremental_tick` | **真实** |
| durable 状态 | `app.services.daily_audit_store.DailyAuditStore`（真实 SQLite，真实事务/lease/claim 状态机）+ `ProcessLock` | **真实** |
| evening closeout | `app.services.incremental_audit_closeout.run_closeout` | **真实** |
| finalize/物化 | `app.workflows.incremental_price_audit_finalize.materialize_frozen_daily_run`（真实 workbook+manifest，真实 `FINALIZED` 事务） | **真实** |
| 六个外部边界 | `tools/capacity_lab/doubles.py` 脚本替身 | 假（无网络） |
| 时间 | `tools/capacity_lab/clock.py` `VirtualClock`（`monotonic`/`wall_clock` 都指向虚拟钟） | 虚拟 |

### 3.1 行数据来源（provenance）

- 使用既有 `tools/capacity_lab/shape.py::generate(rows)`：确定性、脱敏、生产形状
  （16 个实测商城、14.70 SaaS 行/documentId、最长 122 行/文档、889 B/行、
  34 条合法重复行）；未另造生成器。
- 本次 shape：`{"rows": 10000, "documents_joined": 680, "documents_customer": 1027, "rows_per_joined_document": 14.706, "rows_per_customer_document": 9.737, "max_rows_in_one_document": 122, "duplicate_rows": 34, "unique_identities": 9966, "avg_row_bytes": 889.2, "malls": ["colipu", "comix", "ehsy", "guangbo", "haoxiny", "lxwl", "lxwlmall", "mymro", "nbdeli", "ofs", "qstbg", "tima", "xfs", "xhgj", "zjmi", "zkh"], "mall_counts": {"lxwl": 1330, "nbdeli": 1328, "comix": 1271, "zjmi": 1243, "xhgj": 939, "lxwlmall": 695, "qstbg": 572, "tima": 525, "xfs": 510, "guangbo": 498, "zkh": 440, "colipu": 231, "haoxiny": 204, "ehsy": 138, "mymro": 66, "ofs": 10}}`

### 3.2 到达模型（不是一次性注入）

- 生产证据（2026-12-04）：`today_discovered` 508 → 2,126 → 6,246 → 6,694，约 1,600 行/小时。
- 缩放到 10,000 行：09:00 初始 **500** 行（≈生产首个观测 508），之后每 **180 秒**到达 **80** 行（≈1,600 行/小时），带确定性 burst 模式 `[0, 16, -16, 8, -8, 4, -4, 0]`。
- discovery 每次只暴露「已到达前缀」，证据计数 `saas_count = 已到达行数`、`customer_count = 已观测客户文档数`，与真实增长中的生产快照一致。
- 全部 10,000 行在 **14:57**（21,420 s 后）到达完毕，远早于 18:00 cutoff。

### 3.3 Scheduler cadence / budget（逐条引用 runbook）

`docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md`：

- line 54：09:00-16:45 每 15 分钟 tick；17:00-17:57 每 3 分钟 tick；
  18:00-20:00 每 5 分钟 closeout；20:35 Safety Closeout；`Multiple instances = IgnoreNew`。
- line 56：tick/harvest-only 应用预算 **720 s**；closeout **1,680 s**。
- lines 90-93：closeout 自行推进（SaaS 观测 ≥300 s、remote full sweep ≤600 s）；
  `(row_count, ordered_hash, content_hash)` 连续 **600 s** 一致且观测可证明时才 freeze。
- line 95：34 条 `duplicate_ordinal>0` 的合法重复原样保留，禁止唯一键去重。

- 本实验触发表：`production`，共 78 个唤醒（tick=52，closeout=26），首个 closeout=18:00，cutoff 32,400 s（18:00 Asia/Shanghai），source stability 600 s。
- 因 `IgnoreNew` 被丢弃的唤醒：baseline 0 个，restart 0 个（被丢弃的唤醒不会堆积，下一可启动槽位继续）。

## 4. 容量指标表（baseline，10,000 行）

| 指标 | 值 |
|---|---|
| 行：实际到达 | 10,000 |
| 行：冻结快照成员 | 10,000 |
| 行：已出表 (`published_rows`) | 10,000 |
| DETAIL：完成（stage SUCCESS） | 9,967 |
| DETAIL：失败（TERMINAL_FAILED） | 0 |
| DETAIL：重试（attempts>1） | 0 |
| DETAIL：真实边界请求数（每 documentId 一次） | 680 |
| MODEL：完成 | 9,967 |
| MODEL：失败 | 0 |
| MODEL：重试 | 0 |
| MODEL：真实边界调用数 | 9,967 |
| MODEL：durable `model_max_inflight` 计数 | 0 |
| MODEL：lab 实测真实线程峰值在途 | 1 |
| MODEL：engine worker 数（投影模式） | 1 |
| MODEL：吞吐假设 C（L/C 投影） | 256 |
| 爬虫：已提交任务数 | 385 |
| 爬虫：重复建任务尝试 | 0 |
| 爬虫：远端已完成任务 | 385 |
| 爬虫：18:00 时未完成远端任务 | 0 |
| 爬虫：日终未完成远端任务 | 0 |
| 回收：harvest sweep 次数 | 249 |
| 回收：harvest job 次数 | 1,155 |
| 回收：已恢复结果（crawl SUCCESS） | 9,966 |
| 收口：run state | FINALIZED |
| 收口：completeness state | COMPLETE |
| 收口：completeness reason | — |
| 收口：四计数 | {"missing_price_rows": 0, "remote_incomplete": 0, "unaccounted_input_rows": 0, "unresolved_remote_tasks": 0} |
| 收口：物化 workbook/manifest | 是 |
| 收口：closeout 进程数 | 1 |
| 稳定性：identity order match | 是 |
| 稳定性：identity multiset match | 是 |
| 稳定性：丢行（identity 次数） | 0 |
| 稳定性：多行 | 0 |
| 稳定性：34 条合法重复（dup_ordinal） | 34 |
| 稳定性：重复 identity 行数 | 34 |
| 稳定性：非预期重复行 | 0 |
| 稳定性：crawl identity 完全一致 | 是 |
| 稳定性：remote task identity 完全一致 | 是 |
| 稳定性：重复 harvest 结果证据 | 0 |
| durable view：已发布行 | 10,000 |
| durable view：complete | 是 |

### 4.1 阶段虚拟工作量（baseline）

| 阶段 | 虚拟秒 | 占本地阶段比例 |
|---|---|---|
| detail | 3,549.6 s | 32.6% |
| harvest | 2,471.7 s | 22.7% |
| model | 193.3 s | 1.8% |
| snapshot | 318.0 s | 2.9% |
| submit | 4,369.8 s | 40.1% |

- 真实 CPU 787.9 s，峰值 RSS 600.4 MB，峰值线程 1；SQLite：`{"db_bytes": 46551040, "journal_mode": "delete", "integrity_check": "ok", "rows_audit_items": 9967, "rows_stage_work": 19934, "rows_crawl_work": 9966, "rows_remote_jobs": 385}`
- 模型时序是**聚合吞吐投影**：engine 只跑 1 个 worker，每次调用记 `L/C` 虚拟时间，
  不是真实并行 Provider 测量；durable 的 `model_max_inflight` 只在 fan-out 路径维护，
  因此串行投影模式读数为 0，lab 侧真实线程观测峰值为 1。

## 5. 到达 vs 处理速率、backlog 趋势与瓶颈

### 5.1 理论速率对比（使用本次 LatencyProfile 上界）

| 阶段 | 上界吞吐 |
|---|---|
| 到达（SaaS 行） | ~1,600 行/h（80 行/180 s） |
| DETAIL（documentId） | 690 docs/h ≈ 10,138 行/h 等效（串行 5.22 s/doc） |
| submit（crawler task） | 317 tasks/h（串行 11.35 s/task，未并发） |
| harvest（remote job） | 1,682 jobs/h（2.14 s/job） |
| MODEL（聚合投影 C=256） | 185,619 calls/h 等效（L=4.965 s） |

- 到达对 DETAIL 的需求 ≈ 109 docs/h，低于串行 DETAIL 上界 690 docs/h，约 **6.3× 余量**。

### 5.2 小时级 backlog 趋势（baseline，逐小时采样）

| 时间窗 | 新增到达 | DETAIL 完成Δ | MODEL 完成Δ | crawl SUCCESS Δ | remote 完成Δ | backlog_total |
|---|---|---|---|---|---|---|
| 09:06 | 580 | 500 | 500 | 0 | 0 | 515 |
| 09:06→10:07 | 1,684 | 1,608 | 1,608 | 1,316 | 46 | 823 |
| 10:07→11:07 | 1,612 | 1,592 | 1,592 | 1,588 | 62 | 826 |
| 11:07→12:07 | 1,588 | 1,608 | 1,608 | 1,612 | 61 | 823 |
| 12:07→13:07 | 1,612 | 1,592 | 1,592 | 1,588 | 62 | 827 |
| 13:07→14:07 | 1,588 | 1,608 | 1,608 | 1,612 | 62 | 823 |
| 14:07→15:06 | 1,336 | 1,459 | 1,459 | 1,588 | 61 | 693 |
| 15:06→16:00 | 0 | 0 | 0 | 662 | 31 | 0 |
| 16:00→17:00 | 0 | 0 | 0 | 0 | 0 | 0 |
| 17:00→18:00 | 0 | 0 | 0 | 0 | 0 | 0 |

### 5.3 18:00 收口边界 / 日终 backlog（逐阶段）

**18:00 收口边界**（latest_snapshot_rows=10000, stage_pending=0, backlog_total=0）

| 阶段 | 总数 | pending/open | 完成 | 其他 |
|---|---|---|---|---|
| DETAIL | 9,967 | 0 | 9,967 | terminal=0 retried=0 |
| MODEL | 9,967 | 0 | 9,967 | terminal=0 retried=0 |
| crawl work | 9,966 | 0 | 9,966 | no_result=0 terminal=0 manual=0 |
| remote jobs | 385 | 0 | 385 | manual=0 unknown=0 |

**日终**（latest_snapshot_rows=10000, stage_pending=0, backlog_total=0）

| 阶段 | 总数 | pending/open | 完成 | 其他 |
|---|---|---|---|---|
| DETAIL | 9,967 | 0 | 9,967 | terminal=0 retried=0 |
| MODEL | 9,967 | 0 | 9,967 | terminal=0 retried=0 |
| crawl work | 9,966 | 0 | 9,966 | no_result=0 terminal=0 manual=0 |
| remote jobs | 385 | 0 | 385 | manual=0 unknown=0 |

**结论（诚实陈述）**：

- 到达是否被跟上：**是**（在本实验的文档化上界延迟 + 无故障边界下）。
- 阻塞其它阶段/最重阶段：**submit**，占本地阶段虚拟工作量 40.1%（4,369.8 s）；DETAIL 是单请求最慢阶段（5.22 s/document，680 次请求），但逐 tick 预算足以吸收；submit 的聚合成本来自增量到达造成的任务碎片化（385 个任务）。
- 日终残留：stage_pending=0, crawl_pending=0, remote_open=0；即 **无未完成/无人工/无 SUBMIT_UNKNOWN 残留**。
- 收口路径：18:00 closeout 进程先按 600 s stability 冻结，然后真实 materialize；
  closeout 进程 1 个，最终 run state=`FINALIZED`。

## 6. 日中进程重启（12:00 硬杀）与等价性

### 6.1 重启设计

- 触发点：调度唤醒 `12:00`（默认 production 日 `12:00`，此时已到达 5,380 行 ≈ 54%）。
- 方式：在 DETAIL 回调内部抛 `KeyboardInterrupt`（越过引擎的 per-row `except Exception`），
  CLAIMED 的 DETAIL stage_work 原样留在 SQLite；引擎 finally 释放 lease/进程锁（等价于 OS kill 后由 OS 释放）。
- 随后丢弃 store/ProcessLock/边界替身，在同一 SQLite 文件 + 同一虚拟钟 + 同一**外部世界**（已创建任务/提交时间/已完成 job）上重建；harness 实例数=2。

### 6.2 恢复证据

- 重启后第一个 tick 的 `recovered_stage_claims` = **1**（合计 1）
- 外部世界幸存：已提交任务 385 个，已完成 job 385 个，重复建任务尝试 0
- restart run 结果：`final_run.state=FINALIZED`，completeness=`COMPLETE`，errors=0

### 6.3 restart vs baseline 对账

| 对账项 | 值 |
|---|---|
| 冻结 artifact identity multiset SHA256 相同 | 是 |
| baseline SHA256 | `20cd1164c4b5b659a73e9ac9be3b36359fa1b7cadc9685407957dfacbd4f40ce` |
| restart SHA256 | `20cd1164c4b5b659a73e9ac9be3b36359fa1b7cadc9685407957dfacbd4f40ce` |
| expected SHA256（shape 生成） | `20cd1164c4b5b659a73e9ac9be3b36359fa1b7cadc9685407957dfacbd4f40ce` |
| frozen 成员数 | 10,000（baseline 10,000） |
| identity order match | 是 |
| 丢行 / 多行（restart） | 0 / 0 |
| 34 条合法重复保留（restart） | 34 |
| 重复建任务尝试（restart） | 0 |
| 已提交任务数（baseline → restart） | 385 → 385 |
| MODEL 边界调用（baseline → restart） | 9,967 → 9,967 |
| DETAIL 边界请求（baseline → restart） | 680 → 681 |
| DETAIL retried（baseline → restart） | 0 → 1 |
| harvest sweeps（baseline → restart） | 249 → 246 |
| 日终 backlog 差异 | {"detail.retried": 1} |
| 虚拟钟差异 | 0 |

差异解释：

- restart re-issued the one DETAIL boundary read whose result was never persisted before the simulated kill; the durable CLAIMED row was recovered and completed, so this is a read replay, not lost work
- model calls and crawler tasks are identical: durable stage/crawl/remote state (not process memory) decided everything after the restart
- end-of-day backlog differs in the listed counters; both runs still froze the same 10,000-row authoritative multiset
- 重启后第一个 tick 需要把被杀 tick 中未完成的 DETAIL 读重放一次（读操作、幂等），
  因此 DETAIL 边界请求数 +1、`retried` +1；这是**读重放**，不是行丢失或重复处理。
- submit/model 的边界调用数完全一致：重启后所有工作由 durable SQLite 状态决定，
  不依赖进程内缓存，也不会重新 POST 已存在的任务。
- `harvest_sweeps` 由 249 变为 246（-3）只是重启改变了 tick 边界后、对仍在 RUNNING 的 job 多做/少做一轮空闲 sweep 的调度计数差异；
  两端 `remote completed` 都是 385/385、`crawl SUCCESS` 都是 9,966，最终结果集不变。
- 真实耗时：baseline 874.7 s → restart 930.9 s（restart 略慢来自一次额外重启 + 冷缓存重建；虚拟钟结果完全相同：两者都在 18:05 收口）。

## 7. 稳定性不变量（硬断言）

| 不变量 | 结果 |
|---|---|
| 到达 == 冻结快照多集（含 34 条合法重复） | 是 |
| 冻结顺序 == shape 生成顺序 | 是 |
| 丢失行（identity 次数） | 0 |
| 多余行 | 0 |
| 合法重复行保留（34） | 34 条 dup_ordinal>0 / 34 条重复 identity |
| 非预期重复行 | 0 |
| crawl identity 集合精确相等 | 是 |
| remote task identity 集合精确相等 | 是 |
| 任务名唯一 / 与 durable remote_jobs 一致 | 是 / 是 |
| 任务 payload mall 错绑 | 0 |
| 重复 remote 建任务（POST） | 0 |
| 重复 harvest 结果 | 0 |
| COMPLETED harvest 证据数 == 任务数 | 385 / 385 |

- 冻结快照成员数 = 10,000，arrived = 10,000。
- 合法重复行规则：shape 生成 34 条（同一 `(vCommodityId, skuId, extLink)`、不同易变观测），durable 层按不同 source fingerprint 保留为不同 audit item / snapshot member，`duplicate_ordinal>0` 原样物化，**未做唯一键去重**。

## 8. 测试

新增 `tests/capacity/test_incremental_day.py`（9 项，400 行压缩日，全程 <20 s）：

| 测试 | 断言的不变量 |
|---|---|
| `test_arrival_schedule_is_cumulative_not_all_at_once` | 到达是>10 个累计批次、单调、首批<总量、t=0 前为零 |
| `test_production_scale_schedule_matches_the_documented_rate` | 默认 10K 计划 = 500 初始 + 80/3min，~1600 行/h，确定性 burst |
| `test_simulation_reveals_rows_progressively` | 真实 tick 观测到的到达量逐 tick 增长，首次观测远小于 10K |
| `test_frozen_artifact_is_exactly_the_arrived_identity_multiset` | 冻结 artifact 顺序/多集/34 条合法重复/0 丢行 |
| `test_no_duplicate_remote_submission_and_no_lost_crawl_identity` | crawl/remote identity 精确覆盖、0 重复 POST、每任务恰好 1 次 COMPLETED |
| `test_backlog_is_accounted_at_closeout_and_at_end_of_day` | 各阶段 backlog 在收口边界如实计数、日终归零 |
| `test_restart_recovers_durable_claims_and_matches_baseline` | 重启恢复 CLAIMED claim、不重发、冻结多集与 baseline 相同、差异被解释 |
| `test_restart_trigger_fails_closed_for_unknown_wakeup` | 非 tick/未知重启点 fail-closed |
| `test_frozen_source_headers_exclude_legacy_appended_columns` | 物化 header 矩阵契约（防止 materializer 拒绝 workbook） |

运行结果（本次）：

```powershell
& E:\Python314\python.exe -B -m pytest tests/capacity -q -p no:cacheprovider
```

**28 passed**（既有 19 项 + 新增 9 项），约 17-19 s。

## 9. 明确未验证 / 限制

1. **这是真实引擎的假边界仿真，不是真实容量实测**：没有任何真实 Zhaoshang/Provider/
   CNNC/SaaS/DB 调用；可证明的是「该代码路径 + 该延迟假设」下的调度/持久化行为。
2. **模型时序是 L/C 聚合投影**：单 worker、每次记 `L/C` 虚拟时间；`is_real_parallel_measurement=false`，
   不能作为真实 Provider 并发证据。真实并发证据见 `tools/capacity_lab/real_concurrency.py`
   与 `docs/audits/ISSUE55_THROUGHPUT_STABILITY_20261210.md`。
3. **边界延迟是 2026-12-04 的保守上界**（DETAIL 5.22 s、submit 11.35 s、harvest 2.14 s/job、
   remote round trip 900 s），真实 p50/p95/p99、429/QPS 配额未验证。
4. **重启是在同一进程内模拟的硬 kill**（异常穿越 per-row handlers，durable CLAIMED 行保留）；
   未覆盖 OS 层数据文件损坏/多进程锁竞争（由 `tests/test_issue55_model_persistence.py` 的 kill/多进程用例覆盖）。
5. **10,000 行是按文档速率缩放的合成日**：真实 2026-12-04 只到 6,694 行；本实验没有注入
   429/认证中断/stall/drift 等故障（它们由 18 项故障场景与生产证据覆盖）。
6. **真实耗时/CPU/RSS 是本机（E 盘慢盘）数字**，换机器会变；容量结论不依赖这些绝对值。
7. final workbook/manifest 写在 lab 临时目录（`%TEMP%\capacity_lab\...`），未写 `runtime/`，
   未触碰任何生产路径；证据 JSON 在 `_run/issue55_10k_<timestamp>/`（不提交）。
8. 模型并发假设取部署值 C=256（`docs/audits/ISSUE55_THROUGHPUT_STABILITY_20261210.md` §1/A2 恢复的值）；
   若 Provider 授权并发更低，模型阶段虚拟时间按 `N*L/C` 线性增加，但本实验显示模型只占本地
   阶段虚拟工作量的一小部分，不改变「本地阶段在日预算内可吸收」的结论；
   submit 的增量任务碎片化（385 vs 单快照约 109）才是增量模式的主要聚合成本。

## 10. 文件与提交

| 文件 | 变更 |
|---|---|
| `tools/capacity_lab/incremental_day.py` | 新增：全天真增量日驱动（真实 tick/closeout/materialize + 虚拟钟 + 增长快照 + 重启场景 + 证据 JSON/Markdown） |
| `tools/capacity_lab/doubles.py` | 加性：`BoundaryExternalState`（重启后外部世界幸存）、model 真实线程 in-flight 峰值观测；默认行为不变 |
| `tools/capacity_lab/lab.py` | 加性：`CountingStore` 的批量 ensure/reuse SUCCESS 记忆化（lab 加速；语义不变） |
| `tests/capacity/test_incremental_day.py` | 新增 9 项硬不变量测试 |
| `docs/audits/ISSUE55_INCREMENTAL_10K_20261210.md` | 本证据报告 |

> 原始测量 JSON/Markdown（`_run/issue55_10k_<timestamp>/`）不提交；本报告中的每个数字都可由
> §2 的命令重跑得到。

