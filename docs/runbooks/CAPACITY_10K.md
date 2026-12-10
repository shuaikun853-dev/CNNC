# CAPACITY_10K — 10,000-row capacity model, offline lab and verdict

- 日期：2026-12-10（Asia/Shanghai）
- 产品树：`fix/phase1-capacity-evidence-20261210`（基线 `ca1f8f7`；生产快照 `380ec48`）
- 容量判定：**`CNNC_10K_CAPACITY_VERDICT=NOT_READY`**
- 配套离线实验台：`tools/capacity_lab/`（离线、无网络、无生产库）
- 证据与结果：`E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\capacity\20261210T-c12-candidate\`
- 独立事实底稿：`_run\cnnc-phase1-fixes-20261210\recon\R6_capacity.md`
- 爬虫任务模型重算：同目录 `production-model\`

> 本文件是**容量模型 + 离线实验台说明**。所有“实测”数字均标注来源；
> 所有外部边界延迟（模型/上游/DETAIL/招商局）在没有授权隔离 Provider 实测前
> 一律为 `NOT_VERIFIED`，不得当作真实容量通过。

---

## 1. 结论（先给判定）

**`CNNC_10K_CAPACITY_VERDICT=NOT_READY`**

1. **模型硬上限已恢复为 C=256（Issue #55）**。部署中的生产代码 `380ec48`
   就是 `MAX_CONCURRENCY = 256`、`config/same_product_match.json` 也是 256；
   把上限改成 12 的是 `ca1f8f7`（"one-shot audit remediation"）本身，
   且没有任何 Provider 配额 / RPM / 429 证据支持 12。因此本文件此前
   "C=12 是产品硬上限"的前提作废：12 是该提交自造的钳制，不是业务约束。
2. **C=12 的离线结果只代表"被钳到 12"这一个假设**，仅作历史对照保留：
   1K 可在 40 min 内全部完成；6K 40 min 仅出表 143 行、全完成 6,663 s；
   10K 40 min 仅出表 69 行、全完成 11,050.6 s；12K 全完成 13,026.1 s。
   这些数字是 `L/C` 投影（单 worker + 每次只记 `L/C`），不是并行实测。
3. **真实并发实测（Issue #55）**：`tools/capacity_lab/real_concurrency.py`
   用真实线程 + 本地假 Provider 测量 Provider 侧观测到的在途并发。
   第一轮：在 1.0 s Provider 延迟下 4→4、12→12、32→32、64→64、128→128 全部
   到达配置值且零错误；256 档 512 次调用中出现 20 次错误（旧版本）。
   **第二轮（2026-12-10 续修）已定位并修复**：该错误全部是每 worker 线程重建
   默认 TLS context（~107 ms CPU/线程）造成的连接阶段 `ECONNREFUSED`，与持久化
   无关；共享进程级 `ssl.SSLContext` 后 256 档 **0/512 错误、Provider 观测在途 256、
   140.5 QPS**（本地 loopback 假 Provider）。生产 tick 主线程的真实剩余瓶颈是
   每行 3 个 SQLite 事务（实测 49.90 → 38.22 ms/行，≈26 行/s），本轮未合并事务，
   不宣称生产 tick 达到 50 行/s。详见 §15 与
   `docs/audits/ISSUE55_MODEL_PERSISTENCE_20261210.md`。
4. **即使按 C=256 投影**，10K 全完成仍需 ~94 min，因为 DETAIL 串行
   3,550 s（59 min）和 submit 1,146 s（19 min）才是那时的主墙；
   “提高并发就能 40min”不成立。
5. **爬虫任务数量旧外推 470 错误**：318 是 38 个快照的累计任务数；
   单快照 6,671 个 crawl-required 行按生产 3-key、100 URL/片只需 **74** 个任务；
   10K 正确外推 **109–111** 个，不是 470。
6. **没有授权隔离 Provider 实测**：模型 p50/p95/p99、QPS 配额、429、
   DETAIL 并发、招商局 create→export 分布均为 `NOT_VERIFIED`。

---

## 2. 口径（必须先把数字分开）

| 口径 | 2026-12-04 实测 | 比率 |
|---|---:|---:|
| SaaS 快照行（`audit_items`） | **6,761** | 1.00 |
| 客户文档（最后快照 `customer_count`） | **694** | 0.103 |
| 发生 join 的 `documentId` 数 | **460** | 0.068 |
| DETAIL 行数（不同指纹 460） | **6,761**（**460 次请求**） | 1.00 |
| 爬虫任务行 `crawl_work` | **7,456** | 1.10 |
| 模型候选/调用 `stage_work MODEL` | **6,759**（全部 attempts=1） | 1.00 |
| 最终有效输出 | 6,688 必需 / **48 缺失**（强制收口） | 0.99 |

换算：**9.74 SaaS 行/客户文档**；**14.70 SaaS 行/documentId（最多 122）**。

- **口径 A = 10,000 SaaS 行**（本容量模型采用）：约 680 个 `documentId`、
  约 1,027 个客户文档、DETAIL 请求约 680、模型调用 9,967。
- **口径 B = 10,000 客户文档**：约 97,400 SaaS 行、约 87 MB 单页、
  ≥17 页 @6,000 行、DETAIL 请求约 10,000；40 min 在任何 deadline 下都不成立。
  业务方尚未书面确认 A/B。

---

## 3. P0：并发模型纠正（本轮最重要）

修复前：

| 位置 | 值 |
|---|---:|
| `same_product_match_policy.MAX_CONCURRENCY` | 12 |
| `LatencyProfile.model_concurrency` | 256 |
| `run_capacity` conservative/optimistic | 256 |
| `lab._tick_config` 意图 | `model_max_concurrency=1` |
| 实际 engine worker | `min(policy 256, hard 12)` = **12** |
| 每次调用虚拟耗时 | `L / 256` |

实际虚拟模型时间 = `N*L/256`，而 C=12 的正确吞吐 = `N*L/12`，
**低估 21.33 倍**；同时 12 个真实 worker 又并发推进虚拟时钟，
属于重复计算并发收益。

修复后：

```text
policy.max_concurrency        = 12   # 产品硬上限，构造期强制
config.model_worker_limit     = 1    # 实验执行 worker（串行）
profile.model_concurrency     = 12   # 聚合吞吐假设 C
每次调用虚拟耗时              = L / 12
capacity_model.timing_mode    = aggregate_throughput_projection
capacity_model.is_real_parallel_measurement = false
```

- `SameProductPolicy.__post_init__` 现在拒绝任何 >12 的直接构造，
  `build_binary_policy()` 不再吞掉构造错误。
- `LatencyProfile` 默认 12；C=256 必须 `unverified_sensitivity=True`，
  且只能得到 `NOT_VERIFIED_SENSITIVITY`，不能作为候选判定。
- 这是**单 worker + L/C 的聚合吞吐投影**，不是真实并行执行测量。
  若将来改为真实 12 worker 模拟，必须每个请求记完整 L，由并发调度器
  计算墙钟，不得再除以 12；本实验台未采用该模型。

TDD：新增 `tests/capacity/test_capacity_evidence_contract.py`（8）+
`tests/capacity/test_capacity_crawl_grouping.py`（4）；
RED 10 failed / 2 passed → GREEN 15 passed。

---

## 4. C=12 正式离线结果

运行：

```powershell
python tools\capacity_lab\run_capacity.py `
  --rows 1000 6000 10000 12000 --profile conservative `
  --out E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\capacity\20261210T-c12-candidate
```

| rows | 全部完成 | 40 min 出表 | 全完成虚拟墙钟 s | 模型调用 | DETAIL 请求 | submit 任务 | DB MB | RSS MB | 调度 pass |
|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 是 | **1,000** | 1,234.4 | 967 | 68 | 20 | 4.1 | 89.9 | 3 |
| 6,000 | 是 | **143** | 6,663.2 | 5,967 | 408 | 68 | 24.8 | 190.3 | 11 |
| **10,000** | 是 | **69** | **11,050.6** | 9,967 | 680 | 109 | 41.4 | 279.1 | 17 |
| 12,000 | 是 | **57** | **13,026.1** | 11,967 | 816 | 127 | 49.7 | 323.6 | 20 |

阶段虚拟耗时（s）：

| rows | snapshot | detail | submit | model | harvest |
|---:|---:|---:|---:|---:|---:|
| 1,000 | 12.0 | 355.0 | 227.0 | 400.1 | 98.4 |
| 6,000 | 12.0 | 2,129.8 | 771.8 | 2,468.8 | 325.3 |
| 10,000 | 12.0 | 3,549.6 | 1,237.2 | 4,123.8 | 436.6 |
| 12,000 | 12.0 | 4,259.5 | 1,441.5 | 4,951.3 | 498.6 |

40 min 时的四口径（必须分开）：

| rows | DETAIL SUCCESS | MODEL SUCCESS | 已出表 | 远端未完成 |
|---:|---:|---:|---:|---:|
| 1,000 | 967 | 967 | 1,000 | 0 |
| 6,000 | 2,795 | 278 | 143 | 38 |
| 10,000 | 1,472 | 276 | 69 | 79 |
| 12,000 | 887 | 275 | 57 | 97 |

- artifact 逐行身份/顺序等价：四个尺寸均 `True`。
- 重复建任务尝试：0。
- 正常路径无 429/超时/自动重试；故障路径由 §9 的 18 项注入覆盖。
- SQLite：实验台 `journal_mode=OFF`（SQLite 读回 `delete`）、`synchronous=OFF`、WAL=0，
  这是真实耗时加速；生产仍 WAL+FULL。
- `store_ops`：10K 312,149 次；SQLite lock errors：0。
- 主机 CPU：10K 1,202.7 s；RSS 峰值 279.1 MB。

---

## 5. 模型吞吐与 40 min 可行性

```text
T_model = N_calls × L / C
C_req(T) = N_calls × L / T
QPS_req  = N_calls / T
```

| rows | calls | C=12, L=4.965 | 40 min 所需 C | 40 min 所需 QPS |
|---:|---:|---:|---:|---:|
| 1,000 | 967 | 400.1 s | 2.0 | 0.40/s |
| 6,000 | 5,967 | 2,468.8 s | 12.4 | 2.48/s |
| **10,000** | **9,967** | **4,123.8 s** | **20.6** | **4.15/s** |
| 12,000 | 11,967 | 4,951.3 s | 24.8 | 4.99/s |

若模型窗口只有 1,800 s，10K 需要 **C≥27.5、QPS≥5.54/s**；
6K 需要 **C≥16.5**。

结论：

- C=12 下 10K 模型阶段单独 68.7 min，已超过整个 40 min 预算。
- 6K 模型阶段 41.1 min，同样单独超过 40 min；1K 可行。
- 要把 10K 压进 40 min，只有三条路：
  1. Provider 书面授权 C≥28（L≈5 s）且 QPS≥5.6/s；
  2. 改变模型契约（batch_size=1 → 有等价性证明的批量），需业务/架构批准；
  3. 接受跨窗口/多日续跑，不再宣称“40 min 完整”。
- 缓存/去重只能省 34/10,000 行（0.34%），不改变数量级。

---

## 6. 爬虫任务数量模型纠正

旧报告：

```text
318 remote_jobs / 6,761 rows × 10,000 = 470 tasks
```

错误：318 是 38 个快照的累计任务数，不是单快照比例。

只读重算（2026-12-04 生产库副本，原件 SHA 前后一致）：

- 冻结快照 38：6,759 行，其中 **6,671 行 crawl-required 且有 extLink**。
- 按 `(mall_key, mall_source_id, mall_name)` 分组、100 URL/片：
  **16 个组、74 个任务**。
- 318 个任务 state：COMPLETED 300 / MANUAL_REQUIRED 10 / RUNNING 3 /
  SUBMITTED 4 / SUBMIT_UNKNOWN 1；312 个 `-001`、3 个 `-002`、1 个 `-003`、
  2 个 legacy 名称。
- 318 个 payload 合计 7,453 成员、5,005 distinct URL；`crawl_work` 有
  7,456 distinct fingerprint。证明 318 是跨快照增量。
- 10K 正确外推：**109–111** 个任务（生成器实测 109）。
- 旧容量实验 101 个任务来自错误的 18 商城分布；修复后 `shape.py`
  使用实测 16 商城，10K 为 109。

修复：

- `shape.py` 18 → 16 实测商城，携带真实 `source_id`/`shop_name`；
  不再填充 `shopName`（否则每行一个 task），改填充 `vendorName`。
- `doubles.plan_crawl()` 按 3-key 分组、100 URL/片；身份元组包含
  `mall_source_id`，避免跨 source 误去重。
- 新增测试覆盖：同 mall 不同 source 拆任务、每组 ≤100、
  6,671 行/16 组 = 74 任务、shape 16 商城。

---

## 7. DETAIL 优化方案（研究，不在本轮改产品）

现状：

- 每行一次 `_stage`：`ensure_stage_work` + `claim_stage_work` +
  `complete_stage_work`，每行独立事务。
- `_detail_worker` 用全局 `detail.lock` 串行化；每请求后 0.5 s interval。
- 10K 只有 680 个 documentId 请求，但每行仍走一次 stage 状态机；
  DETAIL 虚拟阶段 3,549.6 s ≈ 59 min。

可安全优化：

| 优化 | 预期 | 前置 |
|---|---|---|
| DETAIL 按 documentId 批量 ensure/claim | 10K 事务降到 680 | 保持行级结果映射/幂等 |
| 4–8 有界 worker + 全局 token bucket | 680×5.22/8 ≈ 444 s | 上游 429/401 实测与授权 |
| 保留 0.5 s interval 的全局令牌桶 | 不放大 QPS | Provider/DETAIL 配额 |
| 跨日 DETAIL 缓存 | 省重复请求 | 价格/属性 TTL，业务确认 |

不接受：无界并发、直接去掉 0.5 s interval、假设存在批量 DETAIL 接口。

建议顺序：先批量 stage 事务（低风险），再有界 HTTP 池（需实测），
最后评估跨日缓存（需业务确认）。本轮不改产品 DETAIL 路径。

---

## 8. 爬虫提交/回收优化方案

提交：

- 10K 约 109–111 任务；11.35 s/任务上界 ⇒ **1,237–1,260 s（20.6–21.2 min）**，
  不是旧报告的 89 min。
- 可做 2–4 个有界 POST worker：durable `SUBMIT_INTENT`/`post_attempted` 不变；
  同一 task 只 POST 一次；响应丢失进 `SUBMIT_UNKNOWN`，不自动重试；
  任务名/逻辑键幂等；建任务与优先级更新分离。
- 预期 4 worker ≈ 310 s；招商局并发配额未验证，不能默认开启。
- 跨 tick 增量复用：318 累计 vs 单快照 74，稳态增量远小于全量 109。

回收：

| 口径 | 字段 | 不得混写 |
|---|---|---|
| 已处理 | `detail_success` / `model_success` | 本地阶段成功 |
| 已出表 | `published_rows` | 冻结快照可发布行 |
| 远端已完成 | `remote_completed_jobs` | 远端 COMPLETED |
| 远端未完成 | `remote_open` | 非终态 job |

生产尾部：9.1 h 后仍有 10 个未决远端任务，3 个 4 天后仍 RUNNING；
最快批次 ≤15 min。因此“40 min 完整”在远端语义上不成立；
只能定义“40 min 处理完本地阶段、远端异步完成”，或用
`COMPLETE_WITH_EXCEPTIONS` / 多窗口。禁止把远端未完成伪装成完整完成。

---

## 9. 18 项故障注入

最新运行：**18 PASS / 0 FAIL / 0 NA**（`scenarios.json/.md`）。

覆盖：快照漂移/整页重放/跨页重叠/coherent truncation 诚实标记/双侧超时/
DETAIL 超时/提交超时/响应丢失/长任务/丢失回调/重复任务与结果/模型 429/
迟到成功/worker 挂起/SQLite 锁/进程中断/发布中断/预算耗尽/并发竞争与调度重叠。

> 若某项 FAIL，必须保留 FAIL，不得放宽断言；本轮结果以
> `scenarios.json` 为准，报告只引用实际状态。

---

## 10. C=256 历史敏感性（未验证，不是候选）

来源：修复前 `20261210T-final-frozen`（旧实验台，12 worker + L/256）。
仅用于说明“即使放宽到 256，40 min 仍不成立”，不得作为候选配置。

| 配置 | 10K 40min 出表 | 10K 全完成 | 模型阶段 | DETAIL | submit | 判定 |
|---|---:|---:|---:|---:|---:|---|
| C=12 候选 | 69 | 11,050.6 s | 4,123.8 s | 3,549.6 s | 1,237.2 s | NOT_READY |
| C=256 敏感性（旧） | 662 | 5,651.8 s | 193.3 s | 3,549.6 s | 1,146.4 s | NOT_VERIFIED_SENSITIVITY |

- C=256 下模型只需 3.2 min，但 DETAIL 59 min + submit 19 min，
  40 min 仍不成立；旧 662 行不是“模型解决”。
- C=256 的 Provider 配额、429、持续并发均无证据；不得重新配置为 256。
- 若按修复后的 109 任务重算 submit，约 +91 s，全完成约 5,743 s；
  未重跑，标记 `RECOMPUTED_FROM_OLD_EVIDENCE`。

---

## 11. OFFLINE_VERIFIED vs NOT_VERIFIED

### 11.1 可离线证明

- 精确调用/任务计数：模型调用=有效行数；DETAIL=documentId 数；
  submit=分片任务数；harvest=任务轮询数。
- 冻结快照与输入逐行身份/顺序等价（四个尺寸均 True）。
- 预算/deadline/幂等/恢复/重复任务/发布中断/并发竞争。
- 18 项故障注入的可执行不变量。
- SQLite 大小/WAL/page/integrity；CPU/RSS/线程峰值。
- C=12 数学吞吐与 40 min 可行性。

### 11.2 必须授权隔离实测

- 模型 Provider：p50/p95/p99、QPS、持续 C≥28 的 429/Retry-After。
- SaaS/客户快照：页上限、截断语义、8.4 MB 生成时间。
- DETAIL：4/8 并发的 429/401 率、p95 延迟。
- 招商局：POST 并发配额、create→export 分布、远端尾部。
- 端到端真实 wall/CPU/RSS、锁等待 p95。

---

## 12. 生产真实容量验证计划

1. 业务书面确认口径 A；确认“处理完成 vs 远端完成”语义。
2. Provider 隔离租户实测 L 分布、QPS、429；不碰生产租户/库。
3. DETAIL 固定 100 documentId，4/8 并发测 429/401。
4. 用实测值替换 `LatencyProfile`，离线回放 1K/6K/10K/12K；
   这一步通过才谈生产窗口。
5. 生产单批次、可回滚、只读证据：1K → 6K → 10K；
   每步报告 `published_rows` 与 `remote_open` 双口径。
6. 只有 10K/40min、四计数 0、artifact 等价、无重复 POST 才升级 READY。

通过判据：`published_rows=10,000`、`remote_open=0`、`crawl_manual=0`、
`COMPLETE` 四计数 0、artifact 逐行等价、无 identity 漂移。
失败判据：任何远端未完成、429 熔断、非预期 TERMINAL_FAILED、
`COMPLETE` 但计数非 0、identity 漂移。

---

## 13. 复现命令

```powershell
$env:TEMP='E:\_zcode_tmp'; $env:TMP='E:\_zcode_tmp'
$env:PYTHONDONTWRITEBYTECODE='1'; $env:PYTHONIOENCODING='utf-8'; $env:PYTHONUTF8='1'
$env:PYTHONPATH='E:\.A中核运维\cnnc-phase1-fixes-20261210'
Set-Location 'E:\.A中核运维\cnnc-phase1-fixes-20261210'

E:\Python314\python.exe -B tools\capacity_lab\run_capacity.py `
  --rows 1000 6000 10000 12000 --profile conservative `
  --out 'E:\.A中核运维\_run\cnnc-phase1-fixes-20261210\capacity\20261210T-c12-candidate'

E:\Python314\python.exe -B -m pytest tests\capacity -q
E:\Python314\python.exe -B -m pytest tests\test_model_scheduler_gate.py -q
```

---

## 14. 回滚

- 实验台主要为新增文件/测试；本轮另有 `SameProductPolicy` 构造期边界与
  `TickConfig.model_worker_limit` 两个加性改动。仅删除实验台不影响产品；
  回退产品改动需整体 revert 本轮提交。
- 产品策略边界与 `model_worker_limit` 是加性改动；回退需整体 revert 本轮提交。
- `config/same_product_match.json` 的 `max_concurrency` 当前为 256（Issue #55 恢复生产值）；
  `12` 是 `ca1f8f7` 自造的历史值，**不是**产品合同，不得再改回 12。
- 生产库无 schema 迁移；本轮只读复制，原件 SHA 未变。

---

## 15. Issue #55 第二轮更新（2026-12-10，续修）

分支 `fix/cnnc-throughput-stability-20261210`（BASE `a4eb8c7`）第二轮完成内容：

1. **MODEL 持久化开销逐项测量**（`tools/capacity_lab/persistence_profile.py`，可重复运行）：
   breaker 稳态成功写回 14.83 → 0.49 ms；batch claim 生命周期 29.00 → 2.82 ms；
   主线程 `claim+renew+complete` 49.90 → 38.22 ms/行（≈20.0 → 26.2 行/s）；
   gate+adapter 真实线程吞吐（32 并发/0.25 s）37.4 → 104.6 calls/s。
2. **256 档 20/512 错误分类与修复**：优化前 32/512~57/512 失败全部为连接阶段
   `ECONNREFUSED`、假 Provider 收到 0 请求；受控 A/B 证明与每线程重建默认 TLS
   context 强相关。共享进程级 `SSLContext` 后 256 档 0/512 错误、Provider 观测
   在途 256、140.5 QPS。`LIVE_PROVIDER_NOT_VERIFIED`。
3. **招商局 batch-bridge harvest 只读段 ≤3 路并发**：fake adapter 6 job × 80 ms 时
   串行 0.49–0.50 s → 3 lane 0.17 s（2.84–2.90x）；建任务、`crawlTaskManage/add`、
   Priority 写及其他远端写仍严格串行；单一绝对 deadline、`deferred` 哨兵、
   `results` 合并锁、逐 job 身份校验、故障隔离均有 RED→GREEN 测试。
   配置 `ZHAOSHANG_BATCH_HARVEST_READ_CONCURRENCY`（默认 3，允许 1..3，fail-closed），
   观测 counters `harvest_read_*`。
4. **F2/F3/F4 修复**：DETAIL 认证中断传播到 `FAILED`/`WAITING_USER`（DETAIL 请求行为未改）；
   `FinalizeReadiness.ready` 纳入 `detail_terminal`；`normalize_counts` 缺失/未知计数 fail-closed。
5. **全天增量 10K 模拟（已完成）**：见 `docs/audits/ISSUE55_INCREMENTAL_10K_20261210.md`。
   在生产证据节奏（500 初始 + 80 行/180s）下，真实 tick/closeout/materialize 引擎把
   10,000 行处理到 `FINALIZED`/`COMPLETE`（四计数全 0、出表 10,000、0 丢行/重复 POST、
   34 条合法重复保留、日终 backlog 0）；12:00 硬杀重启后最终 artifact identity multiset
   与 baseline 完全相同（SHA256 一致，仅幂等重放导致 DETAIL 请求 680→681）。
   增量到达把爬虫建任务碎片化为 385 个（单快照口径约 109 个），submit 成为最大聚合
   本地阶段（40.1%）——这是增量调度形态的优化重点，不是缺陷。10K/40min 不是验收指标。
6. 详细证据：`docs/audits/ISSUE55_MODEL_PERSISTENCE_20261210.md`、
   `docs/audits/ISSUE55_HARVEST_CONCURRENCY_20261210.md`、
   `docs/audits/ISSUE55_THROUGHPUT_STABILITY_20261210.md` §7-§15。
7. 仍未验证：真实 Provider / 真实招商局 / 生产库均未发压或写入；
   `LIVE_PROVIDER_NOT_VERIFIED` / `LIVE_REMOTE_NOT_VERIFIED` 保持不变。
   本文 §4-§10 的 C=12 结果保留为历史对照，不再代表当前产品合同。
