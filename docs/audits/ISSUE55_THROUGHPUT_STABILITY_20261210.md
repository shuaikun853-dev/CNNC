# Issue #55 — MODEL 并发 / 稳定性修复证据报告（2026-12-10）

本报告只记录**可复核的事实**，并明确区分「实测」「投影」「未验证」。

## 1. 基线身份（已证明）

| 名称 | SHA | 含义 |
|---|---|---|
| `PROD_AUTHORITY` | `f8bf93672af3edd5f58129757d7ba7d6cb270c8e` | GitHub `prod/closeout-20260818` |
| `PROD_RUNTIME` | `380ec48f5319ab35dda3fb7e6a2882b74c5e02a8` | **生产实际运行代码**（快照提交） |
| `BASE_SHA` | `a4eb8c7ca32ab4d25c9e643e1a75d8a147962786` | 本次开发基线（生产快照的唯一线性后代） |

生产身份证明方法：把 `380ec48` 的 490 个 blob 逐一与
`E:\.A中核运维\cnnc-prod-runtime` 工作树字节比对（文本按 `core.autocrlf=true`
先做 CRLF→LF 归一）。结果 `missing=0`、`text content differs=0`，仅 21 个
`.pyc` 不同（该提交自身声明排除）。生产入口为计划任务
`\CNNC-PriceAudit-Incremental`，指向该目录与 `E:\Python314\python.exe`。

## 2. 分类结论（KEEP / FIX / DROP / NEEDS_EVIDENCE）

| id | 项 | 结论 | 依据 |
|---|---|---|---|
| A1 | `MAX_CONCURRENCY = 12` | **DROP** | `git show 380ec48:app/services/same_product_match_policy.py` = `256`；`ca1f8f7` 把它改成 12。12 是整改提交自造，无 Provider 证据 |
| A2 | `config/same_product_match.json` = 12 | **DROP** | 生产快照该文件为 256 |
| A3 | "生产日志证明 12 在途" | **DROP（失实）** | 该数字来自容量实验自身的 JSON；真实生产日志为 `model_max_inflight=256` |
| A4 | 边界在 dataclass 构造期强制 | **KEEP 机制 / FIX 常量** | 构造期 fail-closed 正确；但常量把 12 变成不可超越，已改为 256 |
| A5 | `HARD_MODEL_MAX_CONCURRENCY` 单一权威 | **KEEP** | 所有入口共用 gate；新增 Provider 配额只在同一处收敛 |
| B1 | 容量实验 `L/C` 聚合投影 | **DROP（作为并发证据）** | 单 worker + 每次只记 `L/C`，任何 C 都能"证明"，无法被证伪 |
| B2 | 容量实验故障注入 18 场景 | **KEEP** | 驱动真实生产类，行为级证据 |
| C1 | `10K/40min` 硬指标 | **DROP（已由用户作废）** | 内部预算，非业务 SLO |
| E1 | 快照身份 / 重放 / drift 链 | **KEEP（不改）** | `cnnc_saas_snapshot_adapter` 分页摘要链 |
| E2 | SUBMIT_UNKNOWN 幂等、不盲目重发 | **KEEP（不改）** | durable intent + `post_attempted` |
| E3 | COMPLETE 完整度状态机 | **KEEP（不改）** | 四计数 + 例外覆盖校验 |
| F1 | **收盘丢失缺价例外交接** | **FIX（Critical，已修）** | 见 §4 |
| F2 | DETAIL 认证中断被逐行吞掉 | **FIX（第二轮已修，见 §10）** | commit `083a194`；RED 复现 3 行→3 次无效调用且 closeout 误发布 |
| F3 | `FinalizeReadiness.ready` 忽略 `detail_terminal` | **FIX（第二轮已修，见 §11）** | commit `40f1ea2` |
| F4 | `normalize_counts` 缺失计数按 0 | **FIX（第二轮已修，见 §11）** | commit `40f1ea2`；缺失/未知计数 fail-closed |

## 3. MODEL 提速：测量 → 定位 → 修复

### 3.1 定位（先测量，后优化）

用真实线程 + 本地假 Provider 测生产路径（gate + adapter）：

| 观察 | 数值 | 说明 |
|---|---|---|
| `build_opener` 每次调用 CPU | **~104 ms** | `http.client` 新建连接仅 0.253 s（含 0.25 s 服务端延迟），`urllib` 新建 opener 为 0.357 s，复用 opener 为 0.253 s |
| 修复前吞吐 | **~10 calls/s** 且与并发无关 | 10 QPS × 104 ms ≈ 1.0 core，**GIL 单核饱和** |
| 4 / 12 / 32 档在途 | 4 / 5 / 6 | 提高并发完全不转化为在途请求 |

结论：真正的瓶颈不是 12 这个数字，而是**每次调用重建 opener 把客户端 CPU 打满**。
只把上限改大不会有任何提速。

### 3.2 修复

1. `MAX_CONCURRENCY` 12 → **256**（恢复生产值），`config` 同步 256。
2. 新增可选 Provider 配额 `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY`，
   有效并发 = `min(配置, Provider 配额, 256)`，由 `resolve_concurrency` 单点收敛。
3. `_post_model_payload` 改为**线程内复用 opener**（保留 `ProxyHandler({})` 无代理红线），
   并在工厂函数被替换时自动失效，避免缓存把测试替身或故障恢复挡掉。

### 3.3 修复后实测（`tools/capacity_lab/real_concurrency.py`）

Provider 侧观测的**真实在途并发**（真实线程、真实 socket）：

| 档位 | 修复前（配额=12） | 修复后（上限 256） |
|---:|---:|---:|
| 4 | 4 | 4 |
| 12 | 12 | 12 |
| 32 | 12 | **32** |
| 64 | 12 | 41（0.05 s 延迟，受固定开销限制） |
| 128 | 8 | 38 |
| 256 | 9 | 37 |

把 Provider 延迟调到现实的 1.0 s 后（固定开销被摊薄）：

| 档位 | 观测在途 | 错误 |
|---:|---:|---:|
| 64 | **64** | 0 |
| 128 | **128** | 0 |
| 256 | **256** | 20 / 512 |

即：**配置并发确实到达了 Provider**，256 可达但尚未稳定。

### 3.4 仍存在的瓶颈（下一轮）

单次调用仍有约 45–50 ms 的**持久化固定开销**（durable batch claim 文件、
429 breaker 的进程级文件锁读改写、每次调用一行 audit JSONL，以及主线程
每行 3 次 SQLite 事务）。它把稳态吞吐压在 ~20–22 calls/s，因此在
`L=4.965 s` 的 Provider 上可持续在途约 100–110，而不是 256。
这解释了为什么"只放开并发"不足以跑满 256，也是下一轮该做的事。

## 4. F1：收盘丢失缺价例外交接（Critical，已修）

- 缺陷：`incremental_audit_closeout.run_closeout` 调用
  `materialize(store, lock, day, path)` 时**没有**传
  `_integrity_materialize_kwargs()`，而一次性入口 `incremental_audit_runtime`
  传了。结果：计划任务收盘时 `CNNC_MISSING_PRICE_EXCEPTION_FILE` /
  `CNNC_EXPECTED_*` / `CNNC_MAX_*` 被静默忽略，缺价例外永远无法收口，
  只能人工 force-finalize。
- 修复：`run_closeout(..., materialize_kwargs=...)`，由 runtime 传入
  `_integrity_materialize_kwargs()`，两条入口走同一份交接。
- 测试：`tests/test_closeout_integrity_handoff.py`（3 项）——交接内容、
  无交接时仍可裸调用、runtime 确实传了真实映射。

## 5. 测试与验证

| 命令 | 结果 |
|---|---|
| `pytest tests\capacity tests\test_config_validation.py tests\test_same_product_release.py tests\test_m2_step1_cross_contract.py tests\test_title_match_calibrated_adapter.py tests\test_same_product_binary_policy.py tests\test_closeout_integrity_handoff.py tests\test_issue55_model_concurrency.py -q` | 137 passed, 1 skipped |
| `pytest tests\test_model_scheduler_gate.py tests\test_incremental_audit_runtime.py -q` | 160 passed |
| `python -m tools.capacity_lab.real_concurrency` | 见 §3.3 |

## 6. 未验证 / 剩余风险

- **真实 Provider 持续负载未验证**：没有授权的隔离配额，未对真实 Provider
  发压。所有 Provider 数字都是本地假 Provider 的客户端路径测量，标记
  `LIVE_PROVIDER_NOT_VERIFIED`。
- **256 未稳定**（第一轮结论；第二轮已修正：256 档 0/512 错误，但生产 tick 主线程
  仍受持久化事务限制，见 §9）：第二轮把每线程 TLS context 重建修复后，256 档
  512 次调用 0 错误、Provider 观测在途 256；但“生产 tick 稳定跑满 256”仍未验证。
- DETAIL 行为**完全未改**：并发、锁、0.5 s 间隔、URL/Cookie/重试均未触碰。
- 招商局建任务与 Priority 写入**保持串行**（第二轮只对 batch harvest 只读段做了 ≤3 路并发，见 §8）。
- F2 / F3 / F4 已在本轮（第二轮）修复：见 §10 / §11。

---

# 第二轮（2026-12-10 续修）—— 只读并发 / MODEL 真实瓶颈 / F2·F3·F4 / 独立审查

> 本节接续上文。上文 §2 中 F2/F3/F4、招商局只读并发、MODEL 持久化瓶颈的“未修/未验证”
> 状态由本节结论取代；其余 DROP/KEEP 结论不变。第二轮起点 HEAD：`82a8c352...`，BASE_SHA 不变。

## 7. 第二轮交付提交

| Commit | 内容 |
|---|---|
| `23be2ef` | 招商局 batch-bridge harvest 只读 ≤3 路并发（代码+测试） |
| `9104d71` / `7d97d96` | 上述证据报告与消费者回归补录 |
| `40f1ea2` | F3 `FinalizeReadiness.ready` 纳入 `detail_terminal`；F4 `normalize_counts` fail-closed |
| `083a194` | F2 DETAIL 认证中断传播到 `FAILED` / `WAITING_USER` |
| `36040ba` | MODEL 每调用持久化开销：逐项测量 + 4 项安全优化 + 256 档错误分类 |
| `e3d860f` | 独立审查修复：claim 创建失败时丢弃进程内所有权（防误删他人 claim） |
| `805b48c` | 独立审查修复：认证中断分类单一来源（`CnncAuthError` 别名同样传播）；持久化 block 只读解码损坏字段不再抛异常 |

## 8. 招商局 / 多商城只读并发（≤3 路）

- 接缝：`app/services/incremental_audit_runtime.py::batch_zhaoshang_bridge.harvest`；
  详细证据见 `docs/audits/ISSUE55_HARVEST_CONCURRENCY_20261210.md`。
- 设计边界：`SUBMIT_UNKNOWN` 对账与 `PRIORITY_PENDING` 写入严格串行、保持原顺序；
  其余只读 job（progress 查询 / materialization probe / SQL 结果读取）进入 ≤3 lane fan-out。
  小批量（<3 job）或 `read_concurrency=1` 走与旧实现逐字一致的单 lane sweep。
- 保护性 invariant：`results` 合并锁 + 关池后丢弃晚到写入；整次 sweep 单一绝对 deadline，
  子任务只看到残差；未启动 job 精确 `{"deferred": True}`；逐 job 身份校验
  （batchNumber / mallLogo / executeNumbers / taskNumber + persisted mall）且结果一律按
  `int(job["id"])` 键控；单 mall 异常隔离；worker 不触碰 `DailyAuditStore`/SQLite；
  `future.result(timeout=remaining)` + `shutdown(wait=False)` 有界 join。
- 配置：`ZHAOSHANG_BATCH_HARVEST_READ_CONCURRENCY` 默认 3、允许 1..3、非法值在任何 adapter
  构造前 `RuntimeConfigurationError`。
- 可观测性：`harvest_read_jobs / lanes / peak_inflight / deferred / errors / wall_ms`
  六项 durable tick counters（bridge 填 `read_stats`，`_harvest_batch` 汇总）。
- 测试证据：新增 19 项 RED→GREEN（在 `82a8c35` 上 18 failed / 1 passed）；相关 suites
  204 / 303 / 310 / 355 passed；最终合并复跑 373 passed。
- 实测（本地假适配器，6 job × 80ms 假 RTT）：串行 0.49–0.50s → 3 lane 0.17s，
  **2.84–2.90x**（等价于 2 波理论下限）。
- 未验证：`LIVE_REMOTE_NOT_VERIFIED` —— 未对真实招商局 / 真实只读 DB 做并发压测；
  只读 GET 峰值 1→3 可用 env=1 即时回退。

## 9. MODEL 每调用持久化开销：测量 → 错误分类 → 安全优化

详细证据见 `docs/audits/ISSUE55_MODEL_PERSISTENCE_20261210.md`；工具
`tools/capacity_lab/persistence_profile.py` 可重复运行，另含 contract 测试
`tests/capacity/test_persistence_profile_contract.py`。

### 9.1 逐项测量（优化前，median/25 samples）

| 项 | 优化前 | 占比/含义 |
|---|---:|---|
| 429 breaker 稳态 `record_success`（RMW+fsync） | **14.83 ms/次** | 每次健康调用都重写 durable JSON |
| batch claim 创建+release 周期 | **29.00 ms/批** | 生产模型 batch=1 ⇒ 每行一次 |
| call/batch audit JSONL append | 1.98 / 1.94 ms | 每次调用/每 batch |
| SQLite connect/close | 7.94 ms | 每事务一个新连接 |
| per-row `claim` + `renew_lease` + `complete` | 20.87 + 8.16 + 20.87 = **49.90 ms/行** | 主线程串行 ⇒ 上限 ≈20.0 行/s |
| per-thread 默认 TLS context 构建 | **~107 ms CPU/线程** | 256 worker ≈27s GIL 串行 CPU（cProfile #1） |

结论：上一轮“单次调用 45–50ms 客户端开销”**主因不是持久化**；客户端路径的真凶是
每 worker 线程重建默认 TLS context。但生产 tick 主线程仍受 3 个 SQLite 事务/行限制。

### 9.2 256 档 20/512 错误分类（优化前）

`c=256, calls=512, latency=1.0s`，两次独立测量 32/512 与 57/512 失败：
**全部为连接阶段 `URLError.reason: ConnectionRefusedError [WinError 10061]`；
假 Provider 收到 0/32 与 0/57 的请求；0 超时/0 reset/0 HTTP 响应/0 解析错误。**
受控 A/B（只改“每 opener 新建 TLS context vs 进程级共享”一项）：
新建 → 28 errors / 17.6 QPS；共享 → **0 errors / 137.6 QPS**。
因此该错误与持久化无关，与每线程 TLS context 重建强相关的连接风暴吻合；
内核级 ECONNREFUSED 机制本身**未证明**（列为未验证）。

### 9.3 已实施的安全优化（每项先 RED）

1. `PRAGMA journal_mode=WAL` 每库每进程只执行一次（connect 7.94 → 0.95 ms）；
2. 429 breaker 决策字段指纹不变时跳过 durable 重写（14.83 → **0.49 ms/次，0 次写盘**）；
   所有 open/probe/close/ramp 转换仍持久化；
3. `release_batch` 对自己刚创建的新鲜 claim 不再回读 JSON（29.00 → **2.82 ms/批**）；
   外来/过期 claim 仍校验；并加固“半写 claim 文件不被抢”的 60s fail-closed grace；
4. 进程级共享 `ssl.SSLContext`（保留 per-thread opener 与 `ProxyHandler({})` 无代理红线）；
5. 新发现并修复：**Windows 并发 append 同一 audit JSONL 会丢行**（16/30 次丢 1–2 行，
   无异常）→ 按路径 in-process append lock，30/30 次 32 行完整。

### 9.4 优化后

| 指标 | 优化前 | 优化后 |
|---|---:|---:|
| breaker 稳态 `record_success` | 14.83 ms | **0.49 ms** |
| batch claim 生命周期 | 29.00 ms | **2.82 ms** |
| 主线程 3 事务序列（batch=1） | 49.90 ms/行 ≈20.0 行/s | **38.22 ms/行 ≈26.2 行/s** |
| gate+adapter 真实线程吞吐（32 并发/0.25s） | 37.4 calls/s | **104.6 calls/s** |
| 256 档 / 512 calls / 1.0s | 20–57 errors，14.2 QPS | **0/512 errors，140.5 QPS；Provider 观测在途 256** |

- **50 calls/s 未作为业务 SLO 宣称**：客户端路径已超过；但生产 tick 主线程仍受
  “每行 claim/renew/complete 3 个事务”限制约 26 行/s。该 3 事务分发点位于
  `incremental_price_audit.py` 的 MODEL 调度，本轮**刻意未改**（合并事务需要单独的
  崩溃恢复/多进程回归与独立评审，属下一轮候选，不为了指标破坏持久化）。
- 保持：并发上限 256、prompt/模型参数/解析/判定/contract hash 不变；
  DETAIL/招商局行为未改；SQLite 原子性、claim 唯一性、breaker 数学、审计完整性由
  新增故障测试覆盖（单进程/多进程/进程被杀/半写文件/重复 claim/429 探针/重启恢复）。
- 未验证：`LIVE_PROVIDER_NOT_VERIFIED`（无授权隔离配额，未对真实 Provider 发压）。

## 10. F2：DETAIL 认证中断不再被逐行吞掉

- 复现（RED 测试实测）：3 行待 DETAIL + 全局认证中断 → tick 发出 **3 次无效请求**、
  全部持久化为 RETRYABLE_FAILED、tick 结束 `PENDING_RETRY`；closeout 不进入
  `WAITING_USER`，甚至在认证中断下走到 materialize/FINALIZED；状态显示 `BLOCKED`。
- 修复：`_stage` 在持久化“退款 + RETRYABLE_FAILED”后**立即终止 DETAIL 阶段并抛出原
  认证异常**；tick 返回 `FAILED` + 原始诊断；closeout 按 auth 分类首轮停止于
  `WAITING_USER`；runtime 状态机把 auth FAILED 映射为 `WAITING_USER`（其他 FAILED 仍 `BLOCKED`）；
  durable counter `detail_auth_unavailable` 记录该 tick。
- 独立审查后补强：`CnncAuthError`（provider 侧别名，DETAIL 的 refresh/verify 路径可直接抛出）
  同样按 tick-level 认证中断处理；分类逻辑收敛到单一来源 `app/services/cnnc_auth_outage.py`，
  workflow/closeout/status 三处不再各写一套。
- 测试：新增 7 项 RED→GREEN（RED：4 failed/1 guard passed，含真实 publication 复现；
  `CnncAuthError` 别名用例在同批加入）；相关 auth/detail/closeout 38 passed，
  completion/status/closeout 69 passed，第二轮审查修复后 171 passed。
- **DETAIL 请求行为未改**：并发、跨进程锁、0.5 秒间隔、URL、Cookie 获取/刷新、请求头、
  页面访问方式、重试策略均无 diff；本修复只做分类、传播与状态处理。

## 11. F3 / F4：fail-closed

- F3：`FinalizeReadiness.ready` 纳入 `detail_terminal`。普通 finalize / observe mode /
  publication 路径均不能在 DETAIL 未终结时收口；review mode 与 force-finalize 保留各自
  显式门禁；`is_recoverable_finalize_wait` 语义不变；合法已完成的零计数流程、CWX 例外、
  customer-absent 合法 skip 不受影响。
- F4：`normalize_counts` 只接受“四计数齐全 + 非负 int”的 proven 形状，不再把缺失/未知
  计数默认 0；`assess_completeness({})`、缺失键、None、bool、str、float、负数、未知键
  一律 fail-closed 为 enforced `BLOCKED / COMPLETENESS_COUNTS_UNPROVEN`（observe mode 也
  不可绕过）；已持久化旧 block 走只读兼容降级（never COMPLETE、不抛异常）；
  `validate_durable_completeness` 拒绝新写入未证计数。
- 独立审查后补强：持久化 block 的损坏 sibling 字段（thresholds / unrecorded rows /
  snapshot id / schema version / business_skips）不再让只读投影抛异常，统一 fail-closed
  为 BLOCKED。
- 测试：RED 107 failed / 16 passed（含 observe mode 真实写出并 FINALIZED 的复现）→
  新文件 123 passed；相关既有 8 文件 167 passed；所有 finalize/completion 消费者
  475 passed / 5 skipped；store 57 passed。

## 12. 环境与测试基线（独立验证）

- 本机默认 PATH 无 `pwsh`；使用仓库 `TESTING.md` 指定的 E 盘便携 **PowerShell 7.4.6**。
- 上一轮 7 个失败 **100% 为环境性**：`tests/test_runtime_artifact_retention.py` 的
  `shutil.which("pwsh")=None` 断言/`TypeError`；PS7 在 PATH 即 21/21 通过
  （PS7+UTF8 与 PS7-only 均通过；UTF-8 不是这 7 项的决定因素）。
- `82a8c35` pristine worktree + PS7 7.4.6 + UTF-8 完整 pytest：
  **`5064 passed, 10 skipped, 1 xfailed, 0 failed in 1641.00s`**（上一轮为 5057 passed/7 failed）。
- CI：`.github/workflows/critical-safety-tests.yml` 跑在 `windows-latest`（自带 PS7 7.6.10）
  且用 `shell: pwsh`、`PYTHONUTF8=1`，**CI 环境支持 PowerShell Core**；但
  `tests/test_runtime_artifact_retention.py` 不在 CI 测试清单内，因此 CI 从未暴露这 7 个
  环境失败（建议后续单独补入 CI 清单，本轮不改 CI 范围）。
- 其他门禁（`82a8c35`）：`node tests\js\run_dashboard_js_tests.js` ALL PASS（297 assertions）；
  PowerShell Parser 23 个 `.ps1` 0 错误；`compileall` exit 0；`git diff --check` exit 0；
  新增行 secret scan 0 命中。

## 13. 独立审查（Standards / Spec 双轴）

两个审查由**未参与实现的独立上下文**执行（代码审查 skill 的双轴流程），结论与修复：

| 轴 | 结论 | 处理 |
|---|---|---|
| Standards | Critical：`AGENTS.md §7` 要求参数/验证变化同步 runbook/TESTING，但本轮提升模型并发 12→256 后 TESTING/三个 runbook 仍写 12，且 `run_capacity.py --profile c256-sensitivity` 已失效；另有两个新 env 仅在 audit 文档；上文 F2/F3/F4 行过期 | **本轮修复**：TESTING.md、STEP_1_PRICE_AUDIT.md、STEP_1_INCREMENTAL_SCHEDULER.md、STEP_1_SAME_PRODUCT_BINARY_POLICY.md、CAPACITY_10K.md 与本报告已同步（§7-§15）；新 env 已入 scheduler runbook |
| Standards | Important：认证中断分类三处重复且 `CnncAuthError` 别名未按 tick-level 处理（refresh 路径可直抛，导致不退款、不传播） | **已修** `805b48c`：单一 `cnnc_auth_outage` 分类器 + `CnncAuthError` 别名 + RED 测试 |
| Standards | Minor：持久化损坏字段可让只读投影抛异常；claim 创建 OSError 后残留进程内所有权可能误删他人 claim；profile 工具无回归测试；WAL 缓存/统计竞态等 | **已修** `805b48c`/`e3d860f`（F4 安全解码、claim 所有权、profile contract 测试）；其余（WAL 原地替换未复验、breaker 读未加锁为既有 advisory、late-lane 统计竞态已加 closed 保护）记录为已知边界 |
| Spec | A/B/C/D/E（只读并发、MODEL、F2、F3、F4）逐项 **PASS**，无 Critical 代码缺陷 | 无需返工；DETAIL diff 证明未改、写路径串行、无新任务系统 |
| Spec | Important：全天增量 10K 未完成；最终 HEAD 完整回归/双轴审查证据未齐；Issue/PR 文档仍停留在第一轮 | **已完成**：10K 模拟完成（§14）；文档同步完成（`04348dd`）；最终 HEAD 完整回归在本轮收尾执行（结果见 Issue #55 最终评论与最终提交） |

## 14. 全天增量 10K

**结论（离线容量验证，非真实 Provider/招商局/DB）**：在文档化的外部边界上界延迟与健康边界下，
10,000 行按生产节奏增量到达没有把流水线拖垮——**日终 backlog = 0，`FINALIZED` + `COMPLETE`，
四计数全 0，冻结/出表 10,000 行，0 丢行 / 0 额外行 / 0 重复 POST，34 条合法重复保留**。
完整方法与指标见 `docs/audits/ISSUE55_INCREMENTAL_10K_20261210.md`（commit `627b503` + `5986195`），
驱动 `tools/capacity_lab/incremental_day.py`，命令：

```powershell
& E:\Python314\python.exe -B -m tools.capacity_lab.incremental_day --rows 10000 --mode both
```

| 指标 | baseline | 12:00 硬杀后重启 |
|---|---|---|
| 行到达 / 冻结 / 出表 | 10,000 / 10,000 / 10,000 | 10,000 / 10,000 / 10,000 |
| DETAIL 完成 / 失败 / 重试（边界请求） | 9,967 / 0 / 0（680） | 9,967 / 0 / 1（681，幂等重放被杀 claim） |
| MODEL 完成 / 失败 / 重试（边界调用） | 9,967 / 0 / 0（9,967） | 同左 |
| 爬虫任务提交 / 重复建任务尝试 | 385 / 0 | 385 / 0 |
| 远端完成 / 18:00 未完成 / 日终未完成 | 385 / 0 / 0 | 385 / 0 / 0 |
| harvest sweep / job / 恢复 crawl SUCCESS | 249 / 1,155 / 9,966 | 246 / … / 9,966 |
| 收口 | `FINALIZED` / `COMPLETE` / 四计数 0 | 同左 |
| lost / extra / 跨 mall+任务身份错配 | 0 / 0 / 0 | 0 / 0 / 0 |
| 18:00 → 日终 backlog | 0 / 0 | 0 / 0 |
| 最终冻结 artifact identity multiset SHA256 | `20cd1164…f40ce` | **完全相同**（与 `shape.generate` 期望一致） |

- 到达模型：09:00 初始 500 行 + 每 180s 80 行（≈1,600 行/h，含确定性 burst），共 120 批，
  10,000 行在 14:57 全部到达；discover 每次只暴露已到达前缀且 `saas_count/customer_count` 一致。
- 调度按 `docs/runbooks/STEP_1_INCREMENTAL_SCHEDULER.md`：09:00-16:45 每 15 分钟 tick、
  17:00-17:57 每 3 分钟、18:00-20:00 每 5 分钟 closeout、20:35 safety，720s/1680s 预算，
  `IgnoreNew`，18:00 cutoff，600s stability freeze；0 个唤醒被丢弃。
- 12:00（到达 54%）在 DETAIL 回调内硬杀：durable CLAIMED 遗留、首个 tick
  `recovered_stage_claims=1`；重建 store/lock/边界替身后与 baseline 最终 artifact
  identity multiset **完全相同**，仅 DETAIL 请求 680→681（幂等重放）与 harvest sweep 249→246
  （空闲 sweep 的 tick 边界位移，完成/成功计数不变），均可解释。
- 容量结论：处理能力跟得上到达（18:00 前 backlog 已为 0）；最大**聚合**本地阶段是
  **submit（40.1%）**，因为增量到达把 10,000 行碎片化为 **385 个爬虫任务**
  （单快照口径约 109 个）——增量模式的优化重点应从“单任务延迟”转向“任务碎片化 /
  提交与回收次数”；DETAIL 单请求最慢（5.22s/doc，仍有约 6.3x 余量）；该数字是
  fake-boundary + 虚拟时钟 + L/C 聚合投影，**不是真实 Provider/招商局实测**。

## 15. 第二轮结论

- 招商局只读 ≤3 路并发：已实现、已测、有配置与观测；写路径仍串行。
- MODEL：已完成逐项测量、256 档错误分类与 4+1 项安全优化；主线程持久化仍是生产 tick
  的真实剩余瓶颈（诚实记录，不宣称 50 rows/s）。
- F2/F3/F4：已修复并 fail-closed；独立审查发现的 Important 代码问题已修。
- 未验证：`LIVE_PROVIDER_NOT_VERIFIED`、`LIVE_REMOTE_NOT_VERIFIED`；
  真实 Provider / 真实招商局 / 生产库均未发压或写入；PR 保持 Draft、未合并、未部署。
