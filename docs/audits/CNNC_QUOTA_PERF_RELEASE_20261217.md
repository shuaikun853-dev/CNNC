# CNNC QUOTA / SQLite / 招商局聚合 / 全链路监控专项综合验收报告（2026-12-17）

> 详细原始证据在 E 盘 `E:\_zcode_tmp\cnnc-quota-perf-20261217\`（非仓库），生产备份在
> `E:\.A中核运维\_release_backups\`。本文件只保留可复核结论与索引，不包含任何凭证。

## 0. 最终状态

```text
QUOTA_RACE_FIXED=YES
SQLITE_OPTIMIZED=YES
CRAWLER_BATCH_OPTIMIZED=YES
PERFORMANCE_MONITORING_COMPLETED=YES
AUTH_RECOVERY_VERIFIED=YES
PROVIDER_QUOTA_VERIFIED=NO
MODEL_CONCURRENCY_VERIFIED=YES
ZHAOSHANG_CONCURRENCY_VERIFIED=YES
CAPACITY_10K_SIMULATION_PASSED=YES
CAPACITY_10K_PRODUCTION_VERIFIED=NO
FULL_BUSINESS_FLOW_VERIFIED=NO
DATA_INTEGRITY_PASSED=YES
FULL_REGRESSION_PASSED=YES
AUDIT_ROUNDS=2
AUDIT_PASSED=YES
GITHUB_CI_PASSED=YES
MERGED=YES
DEPLOYED=YES
PRODUCTION_SMOKE_TEST=PASS
ROLLBACK_READY=YES
REMAINING_CRITICAL=0
REMAINING_IMPORTANT=0
REMAINING_EXTERNAL_LIMITATIONS=Provider真实并发配额未确认；中核Token 8h TTL/手工登录；2026-12-17生产仍有22项人工阻塞且未生成Excel；真实生产10K容量/FULL_BUSINESS_FLOW未验证
```

## 1. 基线与隔离

- 生产目录 `E:\.A中核运维\cnnc-prod-runtime`（junction `runtime -> cnnc-ops-agent\runtime`）：
  HEAD `e31894c87f71853732be0dcff9616f0ef64dcaaa`、分支 `fix/cnnc-new-portal-auth-20261207`、
  与 GitHub 同名分支一致；`main` 为旧基线 `4c36b4e...`，**没有把 main 当生产**。
- 生产工作树部署前仅有 2 个 `app/.../__pycache__/...pyc` 用户改动，未清理、未提交。
- GitHub 仓库 `https://github.com/shuaikun853-dev/CNNC`；隔离 worktree
  `E:\.A中核运维\cnnc-quota-perf-20261217`，分支 `fix/cnnc-quota-perf-release-20261217`；
  只读对照 worktree `cnnc-quota-perf-baseline-20261217`（e31894c）。所有临时/证据/缓存均在 E 盘。
- 历史文档 `CNNC_FINAL_PRODUCTION_RELEASE_20261211.md` 在仓库/历史中未找到，已用
  `ISSUE55_FINAL_ACCEPTANCE_20261211.md`、`CNNC_FINAL_BUSINESS_RECOVERY_AND_PERFORMANCE_20261213.md`
  等实际存在的审计与 TESTING.md 核对，不编造缺失文档内容。

## 2. 实际修复内容

### 2.1 QUOTA-RACE-01（P1，已修复）

- 复现（基线 e31894c，隔离 E 盘）：并发读/写探针 4 readers + writer：reader 分别 27/35/40/30 次
  `ProviderQuotaStateError ... PermissionError [Errno 13]`，writer 1430 次迭代中 1036 次
  `ProviderQuotaUnavailable ... [WinError 5]`；精确 pytest 节点并发替换第 3 次尝试失败（`failure-3.log`）。
  证据：`baseline-race-probe.log`、`baseline-exact-repro.log`、`baseline-exact-failure-3.log`。
- 方案对比：不使用全局读写锁（会把正常 admission 串行化且更新等待读者）；选**有界重试**：读/原子替换
  仅对 Windows 瞬时共享冲突（WinError 5/32/33、PermissionError/EACCES/EPERM/EBUSY）重试，
  2 ms 起、50 ms 封顶指数退避、2 s 总预算、最多 128 次尝试；耗尽早抛原有
  `ProviderQuotaStateError`/`ProviderQuotaUnavailable` 并保留原始 cause，**绝不回退 256**。
- 读失败对损坏 JSON、非法 UTF-8、错误 quota/generation/provider_scope 立即 fail closed，不重试、不当未初始化；
  非瞬时 I/O 不重试。写用一次性写入/fsync 临时文件后原子 `os.replace`，重试只重试替换；临时文件清理
  异常只计数、不遮盖原始异常。保留 generation、marker 两阶段保护、槽位回收、控制锁与显式配额更新流程。
  `_clear_stale_quota_marker` 删除失败现在 fail closed，不再无限空转。
- 修复后：原并发探针 4 readers 各约 3400 次读、312 次写**全部 0 错误**；精确测试复现 6/6 通过
  （`fixed-race-probe.log`、`fixed-exact-repro.log`，均 0 write_errors）。
- 新回归 `tests/test_issue55_quota_io_reliability.py`（19 项）覆盖：故障注入读/写瞬时成功、预算耗尽、
  永久拒绝、非瞬时、损坏 JSON/UTF-8/错 scope/错 quota/generation、清理不遮盖；真实 Windows 多进程
  同时读、读与替换竞争、多进程首次初始化（原 `test_issue55_quota_authority.py` 41 项全过）、
  配额更新与 admission 并发、不同显式配额冲突、强杀/崩溃重建、并发上限、不同 runtime root 共池。

### 2.2 SQLite 持久化（P1，已实施并经对照测量）

- 重新测量发现：MODEL 批大小=1 时每批原为 `claim（含lease校验）→ renew_lease → complete`
  三次立即事务；本次将 **lease 校验+续期合入 `claim_stage_work_batch(renew_lease_ttl=...)`
  的同一个 BEGIN IMMEDIATE 事务**，删除 model loop 每批 dispatch 前独立 `store.renew_lease()`。
  保留 `_validate_lease` 的 owner/generation/expiry fencing、过期抛 `StaleLease` 并整事务回滚、
  `max(existing, new_expiry)` 单调语义；DETAIL/其它阶段 `renew_lease` 不变。写入/claim/lease/幂等/恢复语义不变。
- 新增轻量只读观测：`DailyAuditStore._transaction` 记录事务数、commit 耗时、BEGIN 锁等待、busy 计数；
  `sqlite_metrics_snapshot()` 可读；仅在既有的 `update_daily_metrics` 后原子写一次
  `sqlite_metrics.json` sidecar（每 tick 一次，不在每条业务记录同步写盘，失败不影响业务）。
- 对照（同机 E 盘、临时隔离库、32 并发、batch=1、真实 `_stage_model_batches`，回调=0ms）：

| 数据量 | 基线耗时 | 候选耗时 | 基线行/秒 | 候选行/秒 | 吞吐提升 |
|---:|---:|---:|---:|---:|---:|
| 1000 | 28.317 s | 25.847 s | 35.315 | 38.690 | +9.6% |
| 6000 | 166.744 s | 156.457 s | 35.983 | 38.349 | +6.6% |
| 10000 | 331.485 s | 305.335 s | 30.167 | 32.751 | +8.6% |

  10000/1000/6000 各 `works_success=行数`、`PRAGMA integrity_check=ok`。微基准逐行单事务序列：
  **20.87 → 16.212 ms/行，47.92 → 61.68 行/s（+28.7%，耗时 −22.3%）**；`write_transaction` 中位
  3.717→3.368 ms（同机噪声范围内）。优化幅度有限但方向稳定；不宣称已达到外部 Provider 吞吐。
- 新回归 `tests/test_issue55_model_lease_transaction.py` 覆盖 lease 同行延长、过期原子拒绝、
  不缩短 expiry、真实 MODEL stage 中 renew 独立调用=0；现有 store/tick/多进程/强杀/锁竞争/
  重启续跑/结果一致性套件（见 §4）全部通过。

### 2.3 招商局爬虫任务聚合（P1，已修复并经 10K 模拟）

- 生产 runtime 的 `TickConfig` 开启 `crawl_submit_aggregation_enabled=True`；默认目标
  `crawl_submit_target_members=100`（per mall pending 数达到即放行）、最长等待
  `crawl_submit_max_wait_seconds=3600`、cutoff 前 `3600s` 内全部放行、
  **低流量阈值 `crawl_submit_low_flow_threshold_members=200` 时立即提交**（不强制等待到齐）。
- 每个 tick 仍调用 `ensure_crawl_work`（新增可空 `pending_since`、`source_row_json` 锚点）。
  延迟期间，`_submit` 额外扫描本 run **全部** 未绑定 `PENDING/RETRYABLE_FAILED` crawl_work（不只当前快照），
  用 `source_row_json` 重建成员并入同一 planner；解决首轮审计 I-1：商品行消失/改链后旧 pending
  永久卡住、closeout 永不 FINALIZED。无源快照的旧孤儿行 fail-closed 报错可见。
- 放行时用**所有 pending 成员**重跑既有 planner（仍由 `CnncBatchZhaoshangAdapter.prepare_jobs`
  按 `(mall_key, mall_source_id, mall_name)` 分组≤100 切片，再走既有 finalize/prepare_remote_intent/
  link/dispatch）；不改 task 生命周期、SUBMIT_UNKNOWN、Priority、claim/recovery、DETAIL 频率/锁、
  招商局读≤3 路限制；不跨商城或业务身份合并、不丢/不重复 URL。
- 隔离 10,000 行全天实验（真实 tick/closeout/materialize + 真实 SQLite + 假外网 + 虚拟钟）。
  **模拟不是生产**：基线 385 tasks（平均 25.886 URL/任务）→ 候选 242 tasks（平均 41.182，−37.1%）；
  submit 虚拟 4369.75→2746.7s（−37.1%），harvest 2471.7→1553.64s（−37.1%），
  wait 平均 0→570.2s、P95 0→900s、max 0→4500s（以首次快照可见→提交；pending_since 口径 528/894/4454s）。
  两个候选运行（normal 与 12:00 强杀重启）均 FINALIZED/COMPLETE、10,000 published、0 丢行、0 重复 POST/
  重复提交、crawl/remote identity 9966 精确对齐、34 合法重复保留、重启前后任务数相同（242）。
  1000 行低流量对照：295→295 tasks（低流量立刻提交，wait 0s，无延迟回归）。
  证据：`lab/baseline10000/`、`lab/fixed10000-v2/`、`lab/fixed1000-v2/`、`bench/analyze_lab_metrics.py`；
  新回归 `tests/test_crawl_submit_aggregation.py`（8 项，含孤儿/改链/低流量/跨商城/幂等/target/cutoff）。

### 2.4 全链路性能监控（P1，已完成并接入现有 Dashboard）

- 新增 `app/services/performance_monitor.py`（只读派生既有 `model_call_audit.jsonl`、当日 SQLite、
  auth ledger/state、`sqlite_metrics.json`），由 `build_dashboard_summary()` 的 `performance` 区块
  和既有 FastAPI `/dashboard/api/summary` 输出；未新建独立监控系统、未在每条记录写盘。
- 已实现：MODEL 请求/成功/失败/成功率/outcome、429、按 batch_key 重复的 retry 估计、超时（error_type）、
  实际在途峰值（interval sweep）、平均并发与活跃时段/全天窗口、QPS、P50/P95/P99、`slot_wait_ms`
  （`ModelCallTicket`/audit 新增加性字段）；`model_claim_ms/model_complete_ms/model_persist_ms`；
  配额读/写重试与失败快照；DETAIL processed/attempts/success_rate/响应耗时/状态；auth ledger 事件与当前状态；
  招商局任务数/平均大小/状态/未完成/远端异常/回收耗时/最终完成比例/排队等待/最近 tick 实际读取并发；
  SQLite tx_count/commit/lock_wait/busy/持久化吞吐代理；业务总量/已处理/积压/缺价/失败链接/阶段跨度。
  未知一律 `None` → 前端“暂无数据”；真实 0 仍显示 0；区分 `day`/`latest_tick`/`configured`，
  并在 UI 文案标注“配置并发上限（非实际）”“活跃时段 QPS”。Dashboard 新增中文瓶颈句：
  当日实测为“当前主要不是模型算得慢：有 22 项招商局/远端任务需人工处理（另缺价 26 条；客户链接失败 13 条）…”。
- 生产只读投影（部署前真实数据，2026-12-17 约 18:38 时点）：MODEL requests 1239、success 1239、failed 0、
  rate_limited 0、retry 3、timeouts 0、P50 2595.382ms、P95 10609.597ms、P99 17803.519ms、
  实际峰值在途 165、活跃时段平均并发 26.9492、活跃时段 QPS 6.9747/s（活跃合并区间 177.642s；
  全天含空闲窗口口径 QPS 0.0452、avg 0.1745，窗口 27438.799s）；配置上限 256（产品/策略，不是 Provider 授权）；
  最新 tick model_max_inflight 2（旧代码）；provider_quota null→unverified；DETAIL success 1386/1386；
  auth ledger 当日 `CNNC_AUTH_REFRESHED` 2、人工登录需求事件 0；招商局 157 tasks/avg 9.535/未完成0/
  远端 manual 9；SQLite sidecar 与 slot wait 因新代码部署前旧数据无字段显示“暂无数据”。证据
  `prod-performance-20261217-v2.json`。前端 JS（`performanceView/renderPerf`）与新增 JS 测试通过。
- 明确未实现/暂无数据：收口耗时、Excel 生成耗时无独立计时；真实生产审计历史行缺 `slot_wait_ms`；
  ledger 无法区分自动刷新还是人工登录后发布（显示“刷新成功事件”而非伪造自动次数）。

### 2.5 Provider 配额核实

- 生产 `data/model.env` 仅设 `TITLE_MATCH_MODEL_MAX_CONCURRENCY=256`，**没有**
  `TITLE_MATCH_MODEL_PROVIDER_MAX_CONCURRENCY`；生产 `_model_gate/f128858de9a31b1b/`（由生产
  base_url+model 计算的 scope）有 251 个已创建 slot 文件，**无 provider_quota.json**；`provider_quota=null`/
  `PROVIDER_QUOTA_VERIFIED=NO`。因此 256 是产品/代码硬上限，不是服务商授权。
- 官方模型列表 2026-12-17 可查：`doubao-seed-2-0-mini-260428` 最大 RPM 30000、TPM 5000000，
  非刚性（受平台负载/调用方式影响），**未公开账户并发连接数**：[模型列表](https://ark.volcengine.com/region:cn-beijing/docs/model-list#2)、
  [模型详情](https://docs.volcengine.com/docs/zh/ark/model-list.md#3)。无可授权控制台凭证/账户级并发配额，未编造、
  未改生产模型配置或并发。
- 入口核对：Scheduler/Closeout→wrapper `-RuntimeRoot` + `CNNC_MODEL_RUNTIME_ROOT`；Excel入口加载
  `data/model.env`；Dashboard/JSON/人工入口默认从同一 prod repo runtime root，work_01 线程上限≤4 且
  HTTP 必经共享 gate；custom runtime root 与 env 冲突时 `ModelGateConfigurationError` fail closed（不会悄悄分池）；
  业务日期不进入槽位路径，不同日期共池（`tests/test_issue55_quota_authority.py::test_production_entry_roots_are_identical` 等）。
  未发现本轮可确认的路径分池代码缺陷；配置传递的已知前提是异 checkout/自定义 root 必须显式设置
  `CNNC_MODEL_GATE_ROOT`/`CNNC_MODEL_RUNTIME_ROOT`（文档已记录，不改默认以防生产/测试混池）。
- 后续核实方式：在火山引擎控制台用项目主账号查“方舟→模型限流/配额/账户级并发/账单用量”与官方工单；
  未经授权不写共享 quota 文档；确认后按既有 `set_provider_quota` 静默流程及各入口重启一致更新。

### 2.6 认证长期稳定（已由既有修复+本轮验证闭合）

- AUTH-01～11 / AUD-01～08 既有机制未重写；本轮全量回归覆盖 29 个认证文件与跨进程测试（见 §4），
  未发现新认证缺陷。生产 2026-12-17 证据：09:00 `auth-preflight: SSO_LOGIN_REQUIRED` →
  10:00 `CURL_REFRESH_OK`/`CNNC_AUTH_OK`（自动刷新恢复并进入业务）→ 17:42 再次
  `SSO_LOGIN_REQUIRED`（8h TTL 用尽，外部限制）→ 17:42 人工重新登录（state `obtained_at=2026-12-17T09:42:12Z`）
  → 此后多次 `auth-preflight: CNNC_AUTH_OK`，当日 DETAIL/MODEL 最终 completed 1386。
  ledger 当日 2 条 `CNNC_AUTH_REFRESHED`（不单独区分自动/人工发布）。未绕过验证码/不伪造 Token；
  中核门户无正式续期能力（8h TTL、无 refresh_token、单会话）为外部产品限制，需人工重新登录。
- Dashboard 认证状态复用既有 30s 只读 poller/状态接口；本轮只读投影的 auth 字段未写任何凭证。

### 2.7 完整业务流程与 10,000 容量

- 生产 2026-12-17 最新读取（2026-12-17T10:30:10Z 状态）：run `FINALIZING`、frozen snapshot 22、
  discovered/processed 1386、DETAIL completed 1386、MODEL completed 1386、crawl SUCCESS 1468、
  crawl MANUAL_REQUIRED 1 + TERMINAL_FAILED 12、remote COMPLETED 148 + MANUAL_REQUIRED 9、crawl pending 0。
  `final.computed_pending=22`（13 个 customer-link/crawl 人工 + 9 个远端任务人工）、
  `missing_page_price_rows=26`、`failed_customer_link_rows=13`、`finalized=false`、`output_exists=false`、
  18:15/18:20/18:25… closeout 以 exit 2 停止（fail closed，没有伪造完成/提前出表）。这是**人工评审阻塞**，
  不是当日 14:00 运行中快照（当时 detail/model 1299、running 20、pending 41）的“未完成即 bug”；
  后续该日已继续处理到 1386，仍因 22 项人工阻塞不能收口/出表 → `FULL_BUSINESS_FLOW_VERIFIED=NO`。
  证据：生产 `state.sqlite3` 只读核对、`daily_status.json`、`scheduler_logs/2026-12-17.log`。
- 隔离模拟（非生产）：10,000 行正常增量 + 12:00 强杀重启均 10000/10000 到达、FINALIZED/COMPLETE、
  四计数全 0、Excel/工程 manifest 生成（10000 行）、0 丢失/0 额外/0 非预期重复、34 合法重复保留、
  0 重复提交/0 跨商城绑定、重启与基线结果一致（详见 §2.3/§4）。历史/现有 18 项故障场景与相关测试覆盖
  超时、429、锁竞争、强杀、回调丢失、重复任务/结果、预算、并发竞争等；本轮新增的 SQLite 锁/多进程/
  删除行恢复有专门测试。真实生产 10K 日未发生也无授权制造 → `CAPACITY_10K_PRODUCTION_VERIFIED=NO`。

### 2.8 架构治理

- 审查历史 PR #47：仍 OPEN（`refactor/cnnc-governance-audited-20260922`，15905 增/11441 删，落后生产
  77 commit/领先6，未合并）；按用户要求**不直接合并**旧候选，仅借鉴其边界清单。
- 本轮局部治理：`DailyAuditStore` 仍为深 module，新增 lease 续期融入 claim 的事务 API；crawl 聚合策略
  抽成纯函数 `_crawl_submit_flush_reason` 可测试；性能投影独立只读 module，不改业务写入路径；
  不引入新服务/中间件/数据库/依赖。历史大重写技术债（dashboard/projection 拆分等）记录不扩大。

## 3. 审计（正式最多两轮，实际 2 轮）

- 第一轮（独立上下文双轴并行）：
  - **Standards**：`STANDARDS_AUDIT_VERDICT: PASS`，Critical 0 / Important 0；Minor：docs quota_io 名称
    不一致（已改为真实 5 个键）、聚合孤儿风险（合并入 Spec I-1）、bottleneck 终态误诊（已修）、
    `provider_quota` 字段未持久化（仍如实 unverified）、测试仅假 planner（增加真实路径验证文档）、
    若干命名/smell（记录）。
  - **Spec**：`SPEC_AUDIT_VERDICT: FAIL`，Critical 0 / Important 3：I-1 延迟 pending 孤儿可永久阻塞收口；
    I-2 低流量/等待策略未满足及时性；I-3 10K 全流程与等待指标证据缺口。均一次性集中修复。
- 整改提交 `b925996`：`source_row_json` + 全量 pending 扫描恢复；低流量阈值 200 立即提交；
  新测试与 1000/10000 v2 证据；顺带修正文档 128 次/终态文案。`1fb0464` 仅补文档。
- 第二轮（同一 Spec 独立审查员定点复核）：**I-1 PASS / I-2 PASS / I-3 PASS，ROUND2_VERDICT: PASS**，
  新 Critical=0、新 Important=0；未扩展审计范围。正式审计结束；`AUDIT_ROUNDS=2`、`AUDIT_PASSED=YES`。

## 4. 测试与对照矩阵

- 最终候选（`1fb0464`，代码同 `b925996`）全仓库：**5615 passed, 10 skipped, 1 xfailed, 0 failed
  in 1098.66s（18:18）**（日志 `full-regression-final.log`）；`10 skipped/1 xfailed` 为仓库既有环境/兼容用例，
  无失败、未删除或降低断言。`FULL_REGRESSION_PASSED=YES`。
- 新增/相关：`test_issue55_quota_io_reliability.py`（19）、`test_issue55_model_lease_transaction.py`（5）、
  `test_crawl_submit_aggregation.py`（8）、`test_performance_monitor.py`（4）；
  dashboard API/scheduler gate/audit spill/model retry：119 passed；capacity/incremental：186 passed；
  quota authority + crawl decoupling：29 passed；daily store + dashboard projection：133 passed；
  JS `node tests\js\run_dashboard_js_tests.js`：ALL PASS（含 performanceView 未知/零/配置分离检查）。
- `python -B -m compileall -q app scripts tools tests` 通过；`git diff --check` 通过；`TESTING.md` 文档预算
  5 passed；工作树仅保留打包产物无关变更已清理，无源文件改动未提交（除本报告文档外）。
- PowerShell 7 使用 `E:\_zcode_tmp\pwsh7\pwsh.exe`（7.4.6）并前置 PATH；不拿 PowerShell 5.1 冒充。

## 5. 性能对比（强制表）

| 指标 | 基线 / 修复前 | 候选 / 修复后 | 口径与证据 |
|---|---:|---:|---|
| MODEL QPS | 无修复前独立模型 A/B；模型语义未改 | 真实生产当日活跃时段 6.9747 次/秒（全天窗口 0.0452） | `prod-performance-20261217-v2.json`；`model_call_audit.jsonl` 1239 次全 ok，非生产压测 |
| MODEL P95 | 未做 A/B | 真实生产当日 10609.597 ms（P50 2595.382/P99 17803.519） | 同上；部署后新流量未验证 |
| MODEL 实际并发峰值 | 未改并发语义（产品硬上限 256） | 真实生产当日 165；配置上限 256；活跃时段平均 26.9492 | interval sweep + `model_max_inflight` latest tick；非 Provider 授权 |
| SQLite 每秒处理数量 | 微基准 47.92 行/s；1000/6000/10000 阶段 35.315/35.983/30.167 | 微基准 61.68 行/s；阶段 38.690/38.349/32.751 | 隔离库、32 并发、batch=1、回调0ms；`bench-results/` |
| SQLite 事务耗时 | 每行 `claim→renew→complete` 中位 20.87 ms（write tx 3.717 ms） | 每行 `claim(含续租)→complete` 16.212 ms（write tx 3.368 ms） | 25 samples+3 warmup；同机同盘 E；微基准噪声已披露 |
| 招商局任务数量（10K） | 385 | 242（−37.1%） | 隔离 10K 模拟；`lab/baseline10000` vs `lab/fixed10000-v2` |
| 招商局任务平均等待时间 | 0 s（P95 0 / max 0） | 570.2 s（P95 900 / max 4500；pending_since 口径 528/894/4454） | 同 10K 模拟；首观测→提交 pass，虚拟时间；低流量 1000 行 0s |
| 招商局回收耗时 | 虚拟 harvest 2471.7 s | 虚拟 harvest 1553.64 s（−37.1%） | 同上；真实生产回收时长未单独验证 |
| 10000 条模拟处理耗时 | 真实 529.376 s（虚拟 32700 s，18:05 收口） | 真实 501.728 s；重启 511.238 s（虚拟 32700 s，18:05 收口） | 隔离假边界+虚拟钟；不是生产耗时 |
| 最终 Excel 生成耗时 | 未单独打点（虚拟收口 pass 6.0 s） | 未单独打点（虚拟收口 pass 6.0 s；workbook/manifest 已发布） | 不把未知当 0；详见 `incremental_day_baseline.json` |
| 失败率 | 模拟 0；生产 MODEL 0/1239 | 模拟 0；生产当日部署前代码 0/1239 | 生产 audit outcome；模拟 errors=[] |
| 重复任务数量 | 0（duplicate_submit_attempts=0） | 0 | 10K 模拟 identity 与 `crawl_identity` |
| 丢失数据数量 | 0；10000 published | 0；10000 published、extra=0、lost=0 | artifact identity multiset/order；重启一致 |

补充：6000 行（166.744→156.457s，+6.6%）、1000 行（28.317→25.847s，+9.6%）；微基准
`bench-results/baseline/ops/sqlite-ops.json` vs `bench-results/fixed/ops/sqlite-ops.json`。
同一环境同数据，结果存在 E 盘抖动，不把单次绝对数当 SLO；真实生产容量只用历史/自然流量核对。

## 6. 生产部署与上线后验证

- GitHub：分支 `fix/cnnc-quota-perf-release-20261217` 的 push CI run **50039221288** 成功（`CNNC Critical Safety Tests`，
  head `1fb0464`）；PR **#62** 于 2026-12-17T11:25:05Z 以 merge commit
  **`2ada5e2beace4bb03a21e35c3e18bb25295917bc`** 合入生产分支 `fix/cnnc-new-portal-auth-20261207`。
  生产目录 fetch 确认 `origin` 同名分支指向该 SHA。
- 部署前已暂停并记录 `CNNC-PriceAudit-Incremental`、`CNNC-CustomerPrewarm-{Dispatch,Local,Scan}`、
  `CNNC-Dashboard-HealthCheck`（`disabled-tasks.json`）；等待运行中的 Prewarm 完成后备份并部署。
  备份目录 **`E:\.A中核运维\_release_backups\quota-perf-release-20261217-192700`**：git head/branch/status/
  `git diff --binary`、modified-working-files（2 个 pyc）、config（`data/model.env` 等本地备份）、
  10 个 CNNC 计划任务 XML、`scheduled-tasks.json`、health/process、SQLite 一致性在线备份
  （`sqlite/state.sqlite3`，`PRAGMA integrity_check=ok`，sha256 `85c386f0...`，manifest 中记录）
  + `PREFLIGHT.json`。**没有**把旧 SQLite 用于回滚；回滚脚本明确 code-only。
- 部署：`git merge --ff-only 2ada5e2...`（e31894c → 2ada5e2，19 files changed +3171/−58；保留原 2 个 pyc
  本地改动未覆盖）；重启 `CNNC-Dashboard-ReadOnly`；恢复 5 个暂停任务到 Ready；所有 6 个相关任务状态
  见 `DEPLOY.json`。部署后生产 HEAD `2ada5e2...`；Dashboard `/health` = `status: ok`、`readonly_mode:true`；
  `/dashboard/api/summary` 200 且 `performance` 区块存在（模型 1239 等派生正常，中文瓶颈句 22 项人工、
  缺价26、客户链接失败13），证明新代码被常驻 Dashboard 加载。
- 新代码自然流量首次运行（19:30:01–19:31:11 closeout，exit 2 仍为同一 22 项人工阻塞，不是上线回归）：
  `sqlite_metrics.json` 已生成（pid 27296，tx_count 5528，commit_ms_avg 0.905，commit_ms_max 49.95，
  lock_wait_ms_max 16.931，busy_count 0，tx_per_second 184.579，更新时间 19:31:05）；只读检查确认
  `crawl_work` 新列 `pending_since`/`source_row_json` 已迁移存在；run 仍 FINALIZING、frozen_snapshot=22、
  updated_at 19:31:07。全部证据在 `E:\_zcode_tmp\cnnc-quota-perf-20261217\DEPLOY.json` 与备份 `DEPLOY.json`。
- 回滚：备份内 `ROLLBACK.py` 已 `--check`（preconditions_ok=true，target deployed SHA 2ada5e2→old e31894c，
  `ROLLBACK_CHECK.txt`）；执行模式仅 `git reset --hard` 到 e31894c + 重启 Dashboard + health 探针，
  **不恢复旧数据库**、不重放任何外部请求；备份保留以便操作者随时确认。
- 上线后有限观察：新版本是否被调度进程加载（SQLite sidecar+DDL 迁移）+ Dashboard payload 已实测；
  MODEL/DETAIL/招商局当次 closeout 无新任务自然流量（当日已在人工阻塞态，未制造生产流量），
  真实生产 429/并发/新 slot_wait 字段在部署后的自然调用仍为 **NOT_VERIFIED**；原有计划任务正常
  （恢复后主任务下次触发 Ready）；未发现上线回归。

## 7. 未验证与外部限制

- `PROVIDER_QUOTA_VERIFIED=NO`：无账户级并发授权证据；官方只给非刚性 RPM/TPM；保留256产品硬上限，
  不把无429/256峰值当 Provider 授权。
- 真实生产 10,000 条容量未制造、不可验证（无授权生产压测）；10000 条结果为隔离假边界模拟。
- 2026-12-17 当日生产 `FINALIZED=false`、`output_exists=false`，被 22 项人工阻塞（13 crawl/customer-link+
  9 remote manual）与 26 条缺价/13 条客户链接失败卡在 FINALIZING；系统诚实 fail closed，未伪造完成。
  需人工在 Dashboard 任务/缺价清单中核实处理（不得用回滚数据库掩盖新业务数据）。
- 中核 Token 8h TTL/无正式续期/单会话：需人工重新登录；自动刷新只能在凭证有效时续期。
  本轮未修改真实凭据/登录态/账号设置。
- 真实 Provider 429/P95/QPS、真实招商局回收耗时与真实生产 Excel 生成耗时未由本轮自然流量覆盖。

## 8. 证据索引（E 盘）

`E:\_zcode_tmp\cnnc-quota-perf-20261217\`：`baseline-race-probe.log`、`fixed-race-probe.log`、
`baseline-exact-repro.log`、`baseline-exact-failure-3.log`、`fixed-exact-repro.log`；
`bench-results/{baseline,fixed}/ops/sqlite-ops.json`、`bench-results/{baseline,fixed}/model{1000,6000,10000}/`；
`lab/baseline10000/`、`lab/fixed10000-v2/`、`lab/fixed1000-v2/`；`prod-performance-20261217-v2.json`；
`bench/analyze_lab_metrics.py`；`SPEC_FOR_AUDIT_20261217.md`；`full-regression-final.log`；
`release/`（备份/部署/回滚证据）。历史审计：`cnnc-auth-final-audit-20261217/`（既有 auth 修复证据）。
